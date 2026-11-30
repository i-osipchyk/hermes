"""Phase 3 steps 7-8 (library side): the thesis template, ``next_action``, the status report
and ``reopen``. Everything is a pure function of files on disk, so a crash costs nothing:
"resume" is "call next_action again"."""

from __future__ import annotations

import json

import pytest

from hermes.research.approvals import ApprovalBook
from hermes.research.artifacts import ArtifactStore, Lessons, Validation
from hermes.research.code_review import record_review
from hermes.research.ideas import IdeaBook, IllegalTransition
from hermes.research.ledger import RunLedger
from hermes.research.lessons_review import record_lessons_review
from hermes.research.lookahead_check import LookaheadResult, record_lookahead
from hermes.research.pipeline import Action, next_action, status_report
from hermes.research.thesis import HEADINGS, Thesis, due, ensure_template, read_thesis
from tests.artifact_helpers import good_spec

FAIL = {"kind": "no_edge", "assumption": "x"}


@pytest.fixture
def book(tmp_path):
    return IdeaBook(tmp_path / "ideas.json", holdout_dir=tmp_path / "ideas")


@pytest.fixture
def store(book):
    return ArtifactStore(book.ideas_dir)


def _at(book, status, **kw):
    idea = book.add(kw.pop("title", "x"), source=kw.pop("source", "discretionary"))
    ideas = book._load()
    for i in ideas:
        if i.id == idea.id:
            i.status = status
            for k, v in kw.items():
                setattr(i, k, v)
    book._save(ideas)
    return book.get(idea.id)


# --- next_action ----------------------------------------------------------------


def _act(idea, store, **kw):
    a = next_action(idea, store, **kw)
    return None if a is None else (a.role, a.step)


_WINDOW = {"start": "2012-01-01", "end": "2024-01-01"}
_SOURCES = {"XAUUSD": "pepperstone"}
_SEEN = {"instruments": ["XAUUSD"], "timeframes": ["1h"], "sources": _SOURCES, "window": _WINDOW}


def _put(store, idea, name, **doc):
    (store.root / idea.id).mkdir(parents=True, exist_ok=True)
    (store.root / idea.id / name).write_text(json.dumps(doc))


def _report(store, idea, verdict="ok", **over):
    _put(store, idea, "data_report.json",
         **{"verdict": verdict, "errors": [], "rows": [], **_SEEN, **over})


def _approve(store, idea):
    from hermes.research.spec_review import record_spec_review
    record_spec_review(store, idea.id, approved=True, objections=[], reviewer="v")


def test_a_raw_idea_needs_a_spec_then_its_review_then_the_fetch_with_its_report(book, store):
    idea = _at(book, "raw")
    assert _act(idea, store) == ("researcher", "write_spec")
    store.write(idea.id, "spec", good_spec(), role="researcher")
    assert _act(idea, store) == ("validator", "review_spec")      # sources are reviewed first
    _approve(store, idea)
    assert _act(idea, store) == ("driver", "fetch_data")          # then, and only then, fetched
    _report(store, idea)
    assert _act(idea, store) == ("researcher", "mark_quantified")


def test_a_spec_that_names_no_source_is_written_again_before_anything_else(book, store):
    idea = _at(book, "raw")
    store.write(idea.id, "spec", good_spec(sources={}), role="researcher")
    assert _act(idea, store) == ("researcher", "write_spec")
    store.write(idea.id, "spec", good_spec(sources={"XAUUSD": "nowhere"}), role="researcher")
    assert _act(idea, store) == ("researcher", "write_spec")


@pytest.mark.parametrize("over", [
    {"instruments": ["NAS100"]},
    {"timeframes": ["5m"]},
    {"sources": {"XAUUSD": "yfinance"}},
    {"window": {"start": "2015-01-01", "end": "2024-01-01"}},
])
def test_a_report_for_another_spec_is_not_trusted(book, store, over):
    idea = _at(book, "raw")
    store.write(idea.id, "spec", good_spec(), role="researcher")
    _approve(store, idea)
    _report(store, idea, **over)
    assert _act(idea, store) == ("driver", "fetch_data")
    _report(store, idea)
    assert _act(idea, store) == ("researcher", "mark_quantified")


def test_a_window_that_does_not_match_the_data_goes_back_to_the_researcher(book, store):
    idea = _at(book, "raw")
    store.write(idea.id, "spec", good_spec(), role="researcher")
    _approve(store, idea)
    _report(store, idea, "spec_mismatch", errors=[{"kind": "spec_mismatch", "detail": "x"}])
    assert _act(idea, store) == ("researcher", "write_spec")


@pytest.mark.parametrize("verdict", ["owner_action", "fetch_failed"])
def test_a_report_that_blocks_for_setup_or_network_is_fetched_again_not_trusted(
        book, store, verdict):
    idea = _at(book, "raw")
    store.write(idea.id, "spec", good_spec(), role="researcher")
    _approve(store, idea)
    _report(store, idea, verdict, errors=[{"kind": "credentials", "detail": "x"}])
    assert _act(idea, store) == ("driver", "fetch_data")


def test_a_book_idea_with_a_spec_but_no_link_needs_a_source_before_it_is_quantified(book, store):
    idea = _at(book, "raw", source="book")
    store.write(idea.id, "spec", good_spec(), role="researcher")
    assert _act(idea, store) == ("researcher", "write_spec")
    book.update(idea.id, links=["https://ssrn.com/x"])
    assert _act(book.get(idea.id), store) == ("validator", "review_spec")


def _checked_and_read(store, idea, tmp_path, name="s", *, iteration=0):
    record_lookahead(store.root, idea.id, name, tmp_path / f"{name}.py", LookaheadResult("passed"),
                     iteration=iteration)
    record_review(store, idea.id, name, tmp_path, approved=True, objections=[], reviewer="v",
                  role="validator", iteration=iteration)


def test_a_quantified_idea_walks_write_check_read_and_coding(book, store, tmp_path):
    idea = _at(book, "quantified")
    store.write(idea.id, "spec", good_spec(), role="researcher")
    assert _act(idea, store) == ("quant", "write_variant")          # the idea names no strategy
    idea = _at(book, "quantified", strategy="s")
    store.write(idea.id, "spec", good_spec(), role="researcher")
    assert _act(idea, store, strategies_dir=tmp_path) == ("quant", "write_variant")   # no file
    (tmp_path / "s.py").write_text("# strategy\n")
    assert _act(idea, store, strategies_dir=tmp_path) == ("driver", "check_lookahead")
    record_lookahead(store.root, idea.id, "s", tmp_path / "s.py",
                     LookaheadResult("failed", first_difference="d", reason="r"))
    assert _act(idea, store, strategies_dir=tmp_path) == ("quant", "fix_variant")   # leaky
    (tmp_path / "s.py").write_text("# strategy, fixed\n")
    assert _act(idea, store, strategies_dir=tmp_path) == ("driver", "check_lookahead")
    record_lookahead(store.root, idea.id, "s", tmp_path / "s.py", LookaheadResult("passed"))
    assert _act(idea, store, strategies_dir=tmp_path) == ("validator", "review_code")
    record_review(store, idea.id, "s", tmp_path, approved=False, objections=["x"], reviewer="v",
                  role="validator")
    assert _act(idea, store, strategies_dir=tmp_path) == ("quant", "fix_variant")   # objected
    (tmp_path / "s.py").write_text("# strategy, fixed again\n")
    record_lookahead(store.root, idea.id, "s", tmp_path / "s.py", LookaheadResult("passed"))
    record_review(store, idea.id, "s", tmp_path, approved=True, objections=[], reviewer="v",
                  role="validator")
    assert _act(idea, store, strategies_dir=tmp_path) == ("quant", "mark_coded")


def test_a_coded_idea_with_a_read_variant_is_ready_to_start_testing(book, store, tmp_path):
    idea = _at(book, "coded", strategy="s")
    store.write(idea.id, "spec", good_spec(), role="researcher")
    (tmp_path / "s.py").write_text("# strategy\n")
    _checked_and_read(store, idea, tmp_path)
    assert _act(idea, store, strategies_dir=tmp_path) == ("quant", "mark_testing")


def test_testing_runs_and_measures_then_the_quant_reflects_then_the_validator_rules(
        book, store, tmp_path):
    from hermes.research.artifacts import Measurements, Proposal

    idea = _at(book, "testing", strategy="s")
    store.write(idea.id, "spec", good_spec(), role="researcher")
    (tmp_path / "s.py").write_text("# strategy\n")
    _checked_and_read(store, idea, tmp_path)
    assert _act(idea, store, strategies_dir=tmp_path) == ("driver", "fetch_data")   # warmed first
    _report(store, idea)
    assert _act(idea, store, strategies_dir=tmp_path) == ("driver", "run_and_measure")
    store.write_mechanical(idea.id, Validation(recommendation="continue"), role="validator")
    store.write(idea.id, "measurements", Measurements(iteration=0), role="driver")
    assert _act(idea, store, strategies_dir=tmp_path) == ("quant", "reflect_iteration")
    store.write(idea.id, "proposal", Proposal(iteration=1, recommendation="stop", reading="x"),
                role="quant")
    assert _act(idea, store, strategies_dir=tmp_path) == ("validator", "review_iteration")


def test_a_computed_reject_goes_straight_to_the_validator(book, store, tmp_path):
    from hermes.research.artifacts import Measurements

    idea = _at(book, "testing", strategy="s")
    store.write(idea.id, "spec", good_spec(), role="researcher")
    (tmp_path / "s.py").write_text("# strategy\n")
    _checked_and_read(store, idea, tmp_path)
    _report(store, idea)
    store.write_mechanical(idea.id, Validation(recommendation="reject"), role="validator")
    store.write(idea.id, "measurements", Measurements(iteration=0), role="driver")
    assert _act(idea, store, strategies_dir=tmp_path) == ("validator", "review_iteration")


@pytest.mark.parametrize("verdict,expected", [
    ("reject", ("driver", "reject_idea")),
    ("ready_for_unlock", ("driver", "request_holdout_unlock")),
])
def test_the_validators_verdict_decides_what_follows(book, store, tmp_path, verdict, expected):
    from hermes.research.artifacts import Measurements

    idea = _at(book, "testing", strategy="s")
    store.write(idea.id, "spec", good_spec(), role="researcher")
    (tmp_path / "s.py").write_text("# strategy\n")
    _checked_and_read(store, idea, tmp_path)
    _report(store, idea)
    store.write_mechanical(idea.id, Validation(recommendation="ready_for_unlock",
                                               verdict=verdict), role="validator")
    store.write(idea.id, "measurements", Measurements(iteration=0), role="driver")
    assert _act(idea, store, strategies_dir=tmp_path) == expected


def _children_done(store, idea_id):
    (store.root / idea_id).mkdir(parents=True, exist_ok=True)
    (store.root / idea_id / "children.json").write_text('{"spawned": [], "skipped": []}')


def test_blocked_and_decided_ideas(book, store):
    assert _act(_at(book, "needs_infra"), store) == ("developer", "build_infra")
    assert _act(_at(book, "awaiting_approval", approval_id="a1"), store) == (
        "owner", "answer_approval")
    rejected = _at(book, "rejected")
    assert _act(rejected, store) == ("researcher", "reflect")
    store.write(rejected.id, "lessons", Lessons(outcome="x"), role="researcher")
    assert _act(rejected, store) == ("validator", "review_lessons")    # read before it seeds
    record_lessons_review(store, rejected.id, approved=True, objections=[], reviewer="v")
    assert _act(rejected, store) == ("driver", "spawn_children")       # what it proposed -> backlog
    _children_done(store, rejected.id)
    assert _act(rejected, store) is None
    validated = _at(book, "validated")
    assert _act(validated, store) == ("researcher", "reflect")
    store.write(validated.id, "lessons", Lessons(outcome="x"), role="researcher")
    record_lessons_review(store, validated.id, approved=True, objections=[], reviewer="v")
    assert _act(validated, store) == ("driver", "spawn_children")
    _children_done(store, validated.id)
    assert _act(validated, store) == ("driver", "request_forward_test")
    assert _act(_at(book, "parked"), store) is None
    assert _act(_at(book, "ready_to_forward_test"), store) is None


def test_next_action_is_pure_and_resumes_from_what_is_on_disk(book, store):
    idea = _at(book, "raw")
    first = next_action(idea, store)
    assert next_action(idea, store) == first and isinstance(first, Action)
    store.write(idea.id, "spec", good_spec(), role="researcher")   # "a crash", then a new call
    assert next_action(idea, store).step == "review_spec"
    assert first.produces == ("spec.json",)


# --- the thesis ---------------------------------------------------------------


def test_the_template_has_fixed_headings_and_is_not_overwritten(tmp_path):
    path = tmp_path / "thesis.md"
    ensure_template(path)
    thesis = read_thesis(path)
    assert tuple(thesis.sections) == HEADINGS and thesis.front["ideas_included"] == []
    path.write_text(path.read_text() + "\nhand-written\n")
    ensure_template(path)
    assert "hand-written" in path.read_text()


def test_a_heading_and_a_tag_excerpt_can_be_read(tmp_path):
    path = tmp_path / "thesis.md"
    path.write_text("---\nupdated: 2026-01-01T00:00:00+00:00\nideas_included: [\"a\"]\n---\n"
                    "# Thesis\n## Survived\n- dip buy holds (equities)\n- gold orb (gold)\n"
                    "## Failed\nnothing about fx\n## Open questions\n")
    thesis = read_thesis(path)
    assert thesis.front["updated"] == "2026-01-01T00:00:00+00:00"
    assert thesis.front["ideas_included"] == ["a"]
    assert "dip buy" in thesis.section("Survived")
    excerpt = thesis.excerpt(["gold"])
    assert "gold orb" in excerpt and "dip buy" not in excerpt and "Survived" in excerpt
    assert Thesis.empty().excerpt(["gold"]) == ""


def test_the_thesis_is_due_after_five_new_lessons_or_an_empty_queue(tmp_path, book, store):
    path = tmp_path / "thesis.md"
    ensure_template(path)
    for n in range(4):
        idea = _at(book, "rejected", title=f"r{n}")
        store.write(idea.id, "lessons", Lessons(outcome="x"), role="researcher")
    open_idea = _at(book, "raw", title="still open")
    assert due(book, store, path) is False
    idea = _at(book, "rejected", title="r5")
    store.write(idea.id, "lessons", Lessons(outcome="x"), role="researcher")
    assert due(book, store, path) is True
    # lessons older than the thesis do not count
    path.write_text(path.read_text().replace('updated: ""', 'updated: "2999-01-01T00:00:00+00:00"'))
    assert due(book, store, path) is False
    book.remove(open_idea.id)                       # the queue is now empty
    assert due(book, store, path) is True


# --- reopen ----------------------------------------------------------------------


def test_reopen_needs_a_reason_and_is_the_only_way_out_of_rejected(book, store):
    idea = _at(book, "rejected")
    with pytest.raises(IllegalTransition):
        book.update(idea.id, status="quantified")
    with pytest.raises(ValueError, match="reason"):
        book.reopen(idea.id, "")
    with pytest.raises(IllegalTransition, match="spec"):
        book.reopen(idea.id, "new data")
    store.write(idea.id, "spec", good_spec(), role="researcher")
    done = book.reopen(idea.id, "new data arrived")
    assert done.status == "quantified"
    assert done.history[-1]["reason"] == "reopen: new data arrived"
    with pytest.raises(IllegalTransition):
        book.reopen(done.id, "again")               # only rejected ideas can be reopened


# --- the status report ----------------------------------------------------------


def test_the_status_report_gathers_the_queue(tmp_path, book, store):
    approvals = ApprovalBook(tmp_path / "approvals.json", book)
    thesis = tmp_path / "thesis.md"
    ensure_template(thesis)
    ledger = RunLedger(tmp_path / "runs")
    waiting = _at(book, "coded", title="waits")
    approvals.park(waiting.id, "advisor", "Run it?", "yes")
    unreflected = _at(book, "rejected", title="decided")
    _at(book, "raw", title="fresh")

    report = status_report(book, store, approvals, ledger, thesis)

    assert report["by_status"]["raw"] == 1 and report["by_status"]["awaiting_approval"] == 1
    assert [a["idea"] for a in report["pending_approvals"]] == [waiting.id]
    assert report["awaiting_reflection"] == [unreflected.id]
    assert report["thesis_due"] is False
    steps = {n["idea"]: n["next_action"]["step"] for n in report["open"]}
    assert steps[waiting.id] == "answer_approval" and "write_spec" in steps.values()


# --- review_spec (workflow-review step 8) -----------------------------------------


def _spec_checked(book, store):
    """A raw idea whose spec is valid and whose data was fetched cleanly."""
    from hermes.research.spec_review import record_spec_review  # noqa: F401
    idea = _at(book, "raw")
    store.write(idea.id, "spec", good_spec(), role="researcher")
    _report(store, idea)
    return idea


def test_a_checked_spec_is_read_by_the_validator_before_the_idea_is_quantified(book, store):
    idea = _spec_checked(book, store)
    assert _act(idea, store) == ("validator", "review_spec")


def test_an_approved_spec_goes_on_to_mark_quantified(book, store):
    from hermes.research.spec_review import record_spec_review
    idea = _spec_checked(book, store)
    record_spec_review(store, idea.id, approved=True, objections=[], reviewer="v")
    assert _act(idea, store) == ("researcher", "mark_quantified")


def test_an_objection_sends_the_spec_back_and_a_rule_edit_makes_it_pending_again(book, store):
    from hermes.research.spec_review import record_spec_review
    idea = _spec_checked(book, store)
    record_spec_review(store, idea.id, approved=False, objections=["exit not in the idea"],
                       reviewer="v")
    assert _act(idea, store) == ("researcher", "write_spec")
    store.write(idea.id, "spec", good_spec(falsifier="no net excess return in 2012-2018"),
                role="researcher")
    assert _act(idea, store) == ("validator", "review_spec")


def test_editing_strategy_path_does_not_unreview_the_spec(book, store):
    from hermes.research.spec_review import record_spec_review
    idea = _spec_checked(book, store)
    record_spec_review(store, idea.id, approved=True, objections=[], reviewer="v")
    store.write(idea.id, "spec", good_spec(strategy_path="strategies/x/y.py"), role="researcher")
    assert _act(idea, store) == ("researcher", "mark_quantified")


# --- review_lessons (workflow-review step 9) --------------------------------------


def test_lessons_are_read_by_the_validator_before_children_are_spawned(book, store):
    idea = _at(book, "rejected")
    store.write(idea.id, "lessons", Lessons(outcome="spread explains the loss"), role="researcher")
    assert _act(idea, store) == ("validator", "review_lessons")


def test_an_objection_sends_the_lessons_back_and_a_rewrite_is_read_again(book, store):
    idea = _at(book, "rejected")
    store.write(idea.id, "lessons", Lessons(outcome="spread explains the loss"), role="researcher")
    record_lessons_review(store, idea.id, approved=False, reviewer="v",
                          objections=["the spread is half the loss, not all of it"])
    assert _act(idea, store) == ("researcher", "reflect")
    store.write(idea.id, "lessons", Lessons(outcome="spread explains half the loss"),
                role="researcher")
    assert _act(idea, store) == ("validator", "review_lessons")


def test_a_reflection_written_before_the_review_existed_is_reviewed_once_not_skipped(book, store):
    idea = _at(book, "validated")
    store.write(idea.id, "lessons", Lessons(outcome="x"), role="researcher")
    assert store.read(idea.id, "lessons_review") is None
    assert _act(idea, store) == ("validator", "review_lessons")
