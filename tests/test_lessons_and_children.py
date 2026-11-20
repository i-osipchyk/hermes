"""Reflection has a shape, and what it proposes goes somewhere: a lessons.json that says nothing
is refused, and each next hypothesis becomes a raw child idea (parent set, informed_by includes
the parent, deduped, capped) so deflation counts what it learned from."""

import json

import pytest

from hermes.research.artifacts import Lessons, validate_lessons
from hermes.research.children import MAX_CHILDREN, read_children, spawn_children
from tests.pipeline_helpers import Project

FAIL = {"kind": "no_edge", "assumption": "the break continues"}


def _good(**kw) -> Lessons:
    base = dict(tested={"clusters": ["c1"]}, outcome="the edge did not survive costs",
                failure=FAIL, would_change_my_mind="a spread under 0.2", next_hypotheses=[])
    base.update(kw)
    return Lessons(**base)


def _problems(lessons, status="rejected", has_runs=True):
    return validate_lessons(lessons, idea_status=status, has_runs=has_runs)


# --- the shape ---------------------------------------------------------------


def test_a_complete_reflection_is_valid():
    assert _problems(_good()) == []


def test_an_empty_reflection_is_refused_item_by_item():
    problems = _problems(Lessons())
    text = "; ".join(problems)
    for needle in ("outcome", "would_change_my_mind", "tested", "failure"):
        assert needle in text, (needle, problems)


def test_a_validated_idea_needs_no_failure_and_an_idea_with_no_runs_needs_no_tested():
    assert _problems(_good(failure=None), status="validated") == []
    assert _problems(_good(tested={}), has_runs=False) == []


def test_a_failure_kind_must_be_one_of_the_known_kinds():
    assert any("kind" in p for p in _problems(_good(failure={"kind": "bad luck",
                                                             "assumption": "x"})))


def test_a_hypothesis_needs_a_title_a_claim_and_an_informed_by_list():
    bad = _good(next_hypotheses=[{"title": "", "hypothesis": "x", "informed_by": []},
                                 {"title": "t", "hypothesis": "", "informed_by": []},
                                 {"title": "t", "hypothesis": "h"}])
    assert len(_problems(bad)) == 3
    assert _problems(_good(next_hypotheses=[{"title": "t", "hypothesis": "h",
                                             "informed_by": []}])) == []


# --- the driver refuses a hollow reflection ------------------------------------


@pytest.fixture
def proj(tmp_path):
    return Project(tmp_path)


def test_the_driver_retries_a_hollow_reflection_then_parks(proj):
    idea = proj.idea()
    proj.runner.scripts[("researcher", "reflect")] = lambda i, p: proj.store.write(
        i, "lessons", Lessons(outcome="done"))

    summary = proj.driver.run(idea)

    assert summary.stopped == "stalled" and "would_change_my_mind" in summary.detail


# --- children ------------------------------------------------------------------


def _decided(proj, hypotheses):
    idea = proj.idea()
    proj.store.write(idea, "lessons", _good(failure=None, next_hypotheses=hypotheses),
                     role="researcher")
    return idea


H = [{"title": "Gold London breakout only on high-ATR days",
      "hypothesis": "the first break of the London range continues only when ATR is above median",
      "informed_by": []},
     {"title": "Silver mean reversion after a two-sigma gap",
      "hypothesis": "silver gaps beyond two sigma retrace within a day", "informed_by": []}]


def test_each_hypothesis_becomes_a_raw_child_that_remembers_where_it_came_from(proj):
    parent = _decided(proj, H)

    out = spawn_children(parent, book=proj.book, store=proj.store)

    assert len(out["spawned"]) == 2 and out["skipped"] == []
    for row in out["spawned"]:
        child = proj.book.get(row["id"])
        assert child.status == "raw" and child.parent == parent
        assert parent in child.informed_by and child.source == "data"
        assert child.title and child.hypothesis
    assert read_children(proj.store.root, parent)["spawned"] == out["spawned"]


def test_declared_informed_by_is_kept_and_an_unknown_id_is_dropped_and_said(proj):
    other = proj.idea()
    parent = _decided(proj, [{**H[0], "informed_by": [other, "deadbeef"]}])

    out = spawn_children(parent, book=proj.book, store=proj.store)

    child = proj.book.get(out["spawned"][0]["id"])
    assert set(child.informed_by) == {parent, other}
    assert "deadbeef" in out["spawned"][0]["dropped_informed_by"]


def test_a_hypothesis_that_restates_an_existing_idea_is_skipped_with_the_reason(proj):
    existing = proj.book.add(H[0]["title"], hypothesis=H[0]["hypothesis"], source="data")
    parent = _decided(proj, [H[0], H[1]])

    out = spawn_children(parent, book=proj.book, store=proj.store)

    assert [r["title"] for r in out["spawned"]] == [H[1]["title"]]
    assert existing.id in out["skipped"][0]["reason"]


def test_no_more_than_the_cap_are_spawned_and_the_rest_are_recorded(proj):
    many = [{"title": t, "hypothesis": h, "informed_by": []} for t, h in [
        ("Copper momentum after inventory draws", "copper trends when warehouse stocks fall"),
        ("Wheat seasonality into harvest", "wheat weakens from June to August on supply"),
        ("Cocoa reversal after limit moves", "cocoa mean reverts after extreme daily moves"),
        ("Coffee frost premium decay", "coffee spikes on frost scares then fades within weeks"),
        ("Lumber housing starts lead", "lumber follows housing permits with a lag"),
        ("Cotton planting report gaps", "cotton gaps on acreage surprises and keeps going")]]
    parent = _decided(proj, many)

    out = spawn_children(parent, book=proj.book, store=proj.store)

    assert len(out["spawned"]) == MAX_CHILDREN
    assert len(out["skipped"]) == len(many) - MAX_CHILDREN and "cap" in out["skipped"][0]["reason"]


def test_a_decided_idea_spawns_once_and_then_the_pipeline_moves_on(proj):
    idea = proj.idea()
    proj.runner.scripts[("researcher", "reflect")] = lambda i, p: proj.store.write(
        i, "lessons", _good(failure=None, next_hypotheses=H))

    summary = proj.driver.run(idea)

    assert summary.stopped == "parked"                        # the forward-test approval
    kids = [i for i in proj.book.all() if i.parent == idea]
    assert len(kids) == 2
    steps = [r["step"] for r in proj.run_log(idea) if r["role"] == "driver"]
    assert steps.index("spawn_children") < steps.index("request_forward_test")
    assert json.loads((proj.cfg.ideas_dir / idea / "children.json").read_text())["spawned"]

    proj.driver.run(idea)                                      # resume: nothing is spawned twice
    assert len([i for i in proj.book.all() if i.parent == idea]) == 2


def test_a_title_the_validator_dropped_is_skipped_with_its_reason_and_an_undecided_one_is_kept(
        proj):
    from hermes.research.lessons_review import record_lessons_review
    parent = _decided(proj, H)
    record_lessons_review(proj.store, parent, approved=True, objections=[], reviewer="v",
                          children=[{"title": H[0]["title"], "decision": "drop",
                                     "reason": "gross edge is below the round-trip cost"}])

    out = spawn_children(parent, book=proj.book, store=proj.store)

    assert [r["title"] for r in out["spawned"]] == [H[1]["title"]]
    assert out["skipped"] == [{"title": H[0]["title"], "reason":
                               "screened out by the Validator: gross edge is below the "
                               "round-trip cost"}]
