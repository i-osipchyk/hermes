"""Stage B of the variant loop: the code review and the look-ahead result live in
``reviews.jsonl``, with the old ``code_review.json`` / ``lookahead.json`` carried over once."""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from hermes.research.artifacts import ArtifactPermission, ArtifactStore
from hermes.research.code_review import (
    code_state,
    open_objections,
    read_reviews,
    record_review,
    rounds,
    strategy_names,
    variant_diff,
)
from hermes.research.lookahead_check import (
    LookaheadResult,
    latest_lookahead,
    read_lookahead,
    record_lookahead,
)
from hermes.research.loop import loop_variants
from hermes.research.reviews import ReviewLog, open_log

IDEA = "i1"


@pytest.fixture
def store(tmp_path):
    return ArtifactStore(tmp_path / "ideas")


@pytest.fixture
def sdir(tmp_path):
    d = tmp_path / "strategies"
    d.mkdir()
    (d / "s.py").write_text("x = 1\n")
    return d


def idea(strategy="s"):
    return SimpleNamespace(id=IDEA, strategy=strategy)


# --- ReviewLog filters -----------------------------------------------------------------


def test_entries_and_rounds_can_be_narrowed_by_an_extra_field(store):
    log = ReviewLog(store.root, IDEA)
    log.append("code", subject="a", approved=False, objections=["x"], reviewer="v", strategy="s")
    log.append("code", subject="b", approved=False, objections=["x"], reviewer="v", strategy="t")
    log.append("code", subject="c", approved=True, objections=[], reviewer="v", strategy="s")
    assert [e["subject"] for e in log.entries("code", strategy="s")] == ["a", "c"]
    assert [e["round"] for e in log.entries("code")] == [1, 1, 2]     # rounds per strategy
    assert log.latest("code", "a", strategy="s")["verdict"] == "objected"
    assert log.latest("code", "a", strategy="t") is None


# --- the code review -------------------------------------------------------------------


def test_a_code_review_is_a_code_entry_with_the_files_hash(store, sdir):
    r = record_review(store, IDEA, "s", sdir, approved=False, objections=["reads close[+1]"],
                      reviewer="v", role="validator")
    (e,) = ReviewLog(store.root, IDEA).entries("code")
    assert (e["strategy"], e["verdict"], e["subject"]) == ("s", "objected", r["hash"])
    assert read_reviews(store.root, IDEA) == [r]
    assert {"strategy", "hash", "approved", "objections", "reviewer", "at"} <= set(r)


def test_only_the_validator_writes_a_code_review(store, sdir):
    with pytest.raises(ArtifactPermission):
        record_review(store, IDEA, "s", sdir, approved=True, objections=[], reviewer="q",
                      role="quant")
    assert read_reviews(store.root, IDEA) == []


def test_a_review_is_of_the_file_as_it_is_and_an_edit_makes_it_pending_again(store, sdir):
    record_review(store, IDEA, "s", sdir, approved=True, objections=[], reviewer="v")
    record_lookahead(store.root, IDEA, "s", sdir / "s.py", LookaheadResult("passed"))
    assert code_state(idea(), None, store, sdir).ready
    (sdir / "s.py").write_text("x = 2\n")
    st = code_state(idea(), None, store, sdir)
    assert st.pending == ["s"] and st.unchecked == ["s"] and not st.ready


def test_rounds_count_objections_and_leaks_per_strategy(store, sdir):
    (sdir / "t.py").write_text("y = 1\n")
    record_review(store, IDEA, "s", sdir, approved=False, objections=["a"], reviewer="v")
    record_lookahead(store.root, IDEA, "s", sdir / "s.py",
                     LookaheadResult("failed", first_difference="differs"))
    record_review(store, IDEA, "t", sdir, approved=False, objections=["a"], reviewer="v")
    assert rounds(store, IDEA, "s") == 2 and rounds(store, IDEA, "t") == 1
    assert open_objections(store, IDEA, "s", sdir) == ["a"]


def test_an_iteration_is_recorded_when_given(store, sdir):
    record_review(store, IDEA, "s", sdir, approved=True, objections=[], reviewer="v",
                  iteration=2)
    record_lookahead(store.root, IDEA, "s", sdir / "s.py", LookaheadResult("passed"),
                     iteration=2)
    log = ReviewLog(store.root, IDEA)
    assert [e["iteration"] for e in log.entries()] == [2, 2]


# --- the look-ahead result -------------------------------------------------------------


def test_a_lookahead_result_is_a_lookahead_entry(store, sdir):
    record_lookahead(store.root, IDEA, "s", sdir / "s.py",
                     LookaheadResult("failed", first_difference="cut 1: differs", reason="r"))
    (e,) = ReviewLog(store.root, IDEA).entries("lookahead")
    assert e["verdict"] == "objected" and e["objections"] == ["cut 1: differs"]
    (r,) = read_lookahead(store.root, IDEA)
    assert (r["strategy"], r["status"], r["first_difference"]) == ("s", "failed", "cut 1: differs")
    assert latest_lookahead([r], "s", r["hash"]) is r


def test_a_not_measured_result_is_recorded_as_neither_leaky_nor_unchecked(store, sdir):
    record_lookahead(store.root, IDEA, "s", sdir / "s.py",
                     LookaheadResult("not_measured", reason="no decision before any cut"))
    record_review(store, IDEA, "s", sdir, approved=True, objections=[], reviewer="v")
    st = code_state(idea(), None, store, sdir)
    assert st.unchecked == [] and st.leaky == [] and st.ready


# --- the old files are carried over ----------------------------------------------------


def test_the_old_code_review_and_lookahead_files_are_carried_over_once(store, sdir):
    d = store.root / IDEA
    d.mkdir(parents=True)
    (d / "code_review.json").write_text(json.dumps({"reviews": [
        {"strategy": "s", "hash": "h1", "approved": False, "objections": ["bad"],
         "reviewer": "v", "at": "2026-01-01T00:00:00+00:00"},
        {"strategy": "s", "hash": "h2", "approved": True, "objections": [], "reviewer": "v",
         "at": "2026-01-02T00:00:00+00:00"}]}))
    (d / "lookahead.json").write_text(json.dumps({"results": [
        {"strategy": "s", "hash": "h2", "status": "passed", "cuts": [], "first_difference": None,
         "reason": "", "at": "2026-01-02T00:00:00+00:00"}]}))
    reviews = read_reviews(store.root, IDEA)
    assert [(r["hash"], r["approved"], r["at"][:10]) for r in reviews] == [
        ("h1", False, "2026-01-01"), ("h2", True, "2026-01-02")]
    assert read_lookahead(store.root, IDEA)[0]["status"] == "passed"
    assert not (d / "code_review.json").exists() and (d / "code_review.migrated.json").exists()
    assert (d / "lookahead.migrated.json").exists()
    assert len(open_log(store.root, IDEA).entries("code")) == 2      # not carried over twice


# --- strategy names and the diff -------------------------------------------------------


def test_the_variants_of_the_loop_are_files_the_idea_rests_on(store):
    ReviewLog(store.root, IDEA).append("proposal", subject="p", approved=True, objections=[],
                                       reviewer="v", iteration=1, axis="entry",
                                       variant_name="s_v1")
    assert loop_variants(store, IDEA) == ["s_v1"]
    assert strategy_names(idea(), None, loop_variants=["s_v1"]) == ["s", "s_v1"]


def test_a_variant_is_shown_as_a_diff_against_the_last_approved_file(sdir):
    (sdir / "s_v1.py").write_text("x = 1\ny = 2\n")
    d = variant_diff(sdir, "s_v1", "s")
    assert "+y = 2" in d and "--- s.py" in d and "+++ s_v1.py" in d
    assert variant_diff(sdir, "s_v1", "ghost") == ""
    assert variant_diff(sdir, "ghost", "s") == ""
