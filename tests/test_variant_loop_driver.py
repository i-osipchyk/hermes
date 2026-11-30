"""Stage E of the variant loop, end to end: ``Driver.run`` walks an idea through spec, variants
and verdict with scripted roles that write through the real guards. No plan stage exists."""

from __future__ import annotations

import pytest

from hermes.research.reviews import ReviewLog
from tests.pipeline_helpers import Project

PROPOSAL = {"recommendation": "propose", "reading": "the entry fails in 2015-2017",
            "axis": "entry", "change": "break of the Tokyo range",
            "would_count_against": "no gain in the second half of the window"}


@pytest.fixture
def proj(tmp_path):
    return Project(tmp_path)


def script_two_iterations(proj, *, second: str):
    """v0, then a proposal the Validator approves, then v1, then ``second`` as the verdict."""
    state = {"reflections": 0, "reviews": 0}

    def reflect(i, p):
        state["reflections"] += 1
        n = proj.state(i).iteration
        if n == 0:
            proj._inbox(i, "quant", "reflect_iteration", {
                **PROPOSAL, "iteration": 1, "variant_name": "s1_v1"})
        else:
            proj._inbox(i, "quant", "reflect_iteration", {
                "iteration": n + 1, "recommendation": "stop", "reading": "no new diagnosis"})

    def review(i, p):
        state["reviews"] += 1
        n = proj.state(i).iteration
        if n == 0:
            proj._inbox(i, "validator", "review_iteration", {
                "verdict": "continue", "rationale": "the entry is where the edge may live"})
        else:
            proj._inbox(i, "validator", "review_iteration", {
                "verdict": second, "rationale": "read the numbers",
                "failure": {"kind": "no_edge", "assumption": "the break continues"}
                if second == "reject" else None})

    proj.runner.scripts[("quant", "reflect_iteration")] = reflect
    proj.runner.scripts[("validator", "review_iteration")] = review
    proj.recommendation = "continue"
    return state


def test_a_continue_runs_the_next_variant_and_a_reject_ends_the_idea(proj):
    state = script_two_iterations(proj, second="reject")
    proj.recommendation = "continue"
    # the computed recommendation of iteration 1 is what the Validator may not loosen
    real = proj.fill
    proj.driver.filler = lambda i, d: (
        __import__("dataclasses").replace(real(i, d), recommendation=(
            "continue" if proj.state(i).iteration == 0 else "reject")))
    idea = proj.idea()

    summary = proj.driver.run(idea)

    assert summary.stopped == "done" and proj.book.get(idea).status == "rejected"
    steps = [r["step"] for r in proj.run_log(idea)]
    start = steps.index("write_variant")
    assert steps[start:start + 8] == [
        "write_variant", "check_lookahead", "review_code", "mark_coded", "mark_testing",
        "run_and_measure", "reflect_iteration", "review_iteration"]
    assert [v for _, v, _, _ in proj.variant_runs] == ["v0", "v1"]
    assert [e["variant_name"] for e in ReviewLog(proj.store.root, idea).entries("proposal")] == [
        "s1_v1"]
    # variant 1 was written, checked and read as its own file, as a diff, under the same loop
    assert (proj.cfg.strategies_dir / "s1_v1.py").exists()
    assert proj.state(idea).iteration == 1 and proj.state(idea).phase == "done"
    assert "reject" in proj.store.read(idea, "validation").verdict
    assert state["reflections"] == 1                  # iteration 1 was a computed reject: skipped


def test_every_variant_is_a_trial_with_its_own_id_and_note(proj):
    script_two_iterations(proj, second="reject")
    real = proj.fill
    proj.driver.filler = lambda i, d: __import__("dataclasses").replace(
        real(i, d), recommendation="continue" if proj.state(i).iteration == 0 else "reject")
    idea = proj.idea()
    proj.driver.run(idea)
    assert [(v, note.split(":")[0]) for _, v, note, _ in proj.variant_runs] == [
        ("v0", "v0"), ("v1", "v1")]
    assert "break of the Tokyo range" in proj.variant_runs[1][2]
    kinds = {e.meta.variant: e.meta.kind for e in proj.ledger.entries() if e.meta.idea == idea}
    assert kinds == {"v0": "trial", "v1": "trial"}


def test_a_driver_run_stops_on_a_ready_for_unlock_and_asks_the_owner_first(proj):
    idea = proj.idea()
    proj.recommendation = "ready_for_unlock"
    summary = proj.driver.run(idea)
    assert proj.unlocked == [] and summary.stopped == "parked"          # ADR-0024: not on its own
    assert proj.approvals.get(summary.approval).kind == "holdout_unlock"


def test_an_approved_unlock_spends_the_look_on_the_candidate(proj):
    idea = proj.idea()
    proj.recommendation = "ready_for_unlock"
    proj.run(idea)
    assert proj.unlocked == [f"{idea}-v0"]
