"""``reviews.jsonl``: one append-only log of the Validator's readings per idea. The spec review
is its first kind. Seam: ``ReviewLog`` and the ``spec_review`` functions built on it."""

from __future__ import annotations

import json

import pytest

from hermes.research.artifacts import ArtifactStore
from hermes.research.inbox import check_path
from hermes.research.reviews import ReviewLog
from hermes.research.spec_review import (
    open_spec_objections,
    record_spec_review,
    spec_hash,
    spec_rounds,
    spec_state,
)
from tests.artifact_helpers import good_spec


@pytest.fixture
def store(tmp_path):
    return ArtifactStore(tmp_path / "ideas")


def test_an_entry_has_kind_iteration_round_subject_verdict_and_objections(store):
    log = ReviewLog(store.root, "i1")
    e = log.append("spec", subject="abc", approved=False, objections=["exit is not in the idea"],
                   reviewer="v")
    assert {k: e[k] for k in ("kind", "iteration", "round", "subject", "verdict",
                              "objections")} == {
        "kind": "spec", "iteration": None, "round": 1, "subject": "abc", "verdict": "objected",
        "objections": ["exit is not in the idea"]}
    line = (store.root / "i1" / "reviews.jsonl").read_text().splitlines()
    assert len(line) == 1 and json.loads(line[0]) == e


def test_rounds_count_per_kind_and_iteration_and_start_again_each_iteration(store):
    log = ReviewLog(store.root, "i1")
    for it in (None, None, 1, 2, 2):
        log.append("spec" if it is None else "code", subject="s", approved=False,
                   objections=["o"], reviewer="v", iteration=it)
    assert [e["round"] for e in log.entries()] == [1, 2, 1, 1, 2]
    assert log.rounds("code", 2) == 2 and log.rounds("code", 1) == 1 and log.rounds("spec") == 2


def test_an_approval_with_objections_or_an_objection_without_any_is_refused(store):
    log = ReviewLog(store.root, "i1")
    with pytest.raises(ValueError):
        log.append("spec", subject="s", approved=True, objections=["o"], reviewer="v")
    with pytest.raises(ValueError):
        log.append("spec", subject="s", approved=False, objections=[], reviewer="v")
    assert log.entries() == []


def test_the_current_review_is_the_latest_entry_and_counts_only_for_the_same_subject(store):
    log = ReviewLog(store.root, "i1")
    assert log.state("spec", None, "h1") == "pending"
    log.append("spec", subject="h1", approved=True, objections=[], reviewer="v")
    assert log.state("spec", None, "h1") == "approved"
    assert log.state("spec", None, "h2") == "pending"        # the artifact moved on
    log.append("spec", subject="h2", approved=False, objections=["o"], reviewer="v")
    assert log.state("spec", None, "h2") == "objected"
    assert log.state("spec", None, "h1") == "pending"        # an old approval does not come back


def test_a_spec_review_is_pending_objected_then_approved_against_its_rule_hash(store):
    spec = good_spec()
    store.write("i1", "spec", spec, role="researcher")
    assert spec_state(spec, store, "i1") == "pending"
    record_spec_review(store, "i1", approved=False, objections=["no"], reviewer="v")
    assert spec_state(spec, store, "i1") == "objected"
    assert open_spec_objections(spec, store, "i1") == ["no"] and spec_rounds(store, "i1") == 1
    record_spec_review(store, "i1", approved=True, objections=[], reviewer="v")
    assert spec_state(spec, store, "i1") == "approved" and spec_rounds(store, "i1") == 1
    entry = ReviewLog(store.root, "i1").entries("spec")[-1]
    assert entry["subject"] == spec_hash(spec)


def test_editing_a_rule_makes_the_approved_spec_pending_again(store):
    spec = good_spec()
    store.write("i1", "spec", spec, role="researcher")
    record_spec_review(store, "i1", approved=True, objections=[], reviewer="v")
    edited = good_spec(exit="exit after 9 bars", invented_numbers=[
        {"name": "hold", "value": 9, "why": "w"}, {"name": "risk", "value": 1, "why": "w"}])
    assert spec_state(edited, store, "i1") == "pending"


def test_a_review_written_to_the_old_spec_review_json_is_carried_over_once(store):
    spec = good_spec()
    store.write("i1", "spec", spec, role="researcher")
    legacy = store.root / "i1" / "spec_review.json"
    legacy.write_text(json.dumps({"reviews": [
        {"spec_hash": "old", "approved": False, "objections": ["x"], "reviewer": "v", "at": "t"},
        {"spec_hash": spec_hash(spec), "approved": True, "objections": [], "reviewer": "v",
         "at": "t"}]}))
    assert spec_state(spec, store, "i1") == "approved" and spec_rounds(store, "i1") == 1
    assert spec_state(spec, store, "i1") == "approved"
    assert len(ReviewLog(store.root, "i1").entries("spec")) == 2     # not imported twice
    assert not legacy.exists() and (store.root / "i1" / "spec_review.migrated.json").exists()


def test_no_role_may_write_the_log_through_the_inbox_hook(store):
    for role, step in (("validator", "review_spec"), ("researcher", "write_spec"),
                       ("quant", "write_strategy")):
        why = check_path(role, step, "i1", store.root / "i1" / "reviews.jsonl",
                         ideas_dir=store.root)
        assert why, (role, step)
