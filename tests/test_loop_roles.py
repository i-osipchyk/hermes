"""Stage D of the variant loop: ``reflect_iteration`` (the Quant proposes one change) and
``review_iteration`` (the Validator rules and, on ``continue``, approves that proposal).
Seam: the inbox handlers and the driver's verification, over a real store and review log."""

from __future__ import annotations

import json

import pytest

from hermes.research import inbox
from hermes.research.artifacts import Measurements, Proposal, Validation
from hermes.research.code_review import find_strategy
from hermes.research.ledger import strategy_hash
from hermes.research.loop import loop_state, record_proposal
from hermes.research.pipeline import Action
from hermes.research.reviews import ReviewLog
from hermes.research.roles import STEP_ROLE, load_role
from tests.artifact_helpers import good_spec
from tests.pipeline_helpers import Project, save_run

PROPOSE = dict(iteration=1, recommendation="propose", reading="entry fails in 2015-2017",
               axis="entry", change="break of the Tokyo range", variant_name="s1_v1",
               would_count_against="no gain in the second half of the window")


@pytest.fixture
def lab(tmp_path):
    p = Project(tmp_path)
    idea = p.idea()
    p.store.write(idea, "spec", good_spec(), role="researcher")
    p.book.update(idea, strategy="s1")
    (p.cfg.strategies_dir / "s1.py").write_text("# s1\n")
    return p, idea


def ctx(p):
    return inbox.Context(p.store, p.book, p.ledger, p.cfg.strategies_dir)


def hand_over(p, idea, role, step, data):
    path = inbox.inbox_dir(p.cfg.ideas_dir, idea) / inbox.spec_for(role, step).file
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return inbox.commit(role, step, idea, path, ctx=ctx(p))


def state(p, idea):
    def h(name):
        path = find_strategy(p.cfg.strategies_dir, name)
        return strategy_hash(path) if path else None
    return loop_state(p.book.get(idea), p.store.read(idea, "spec"), p.store, file_hash=h)


def measured(p, idea, iteration=0, *, recommendation="continue", verdict=""):
    """Variant ``iteration`` is run, checked and reviewed; its numbers are in."""
    name = "s1" if iteration == 0 else f"s1_v{iteration}"
    (p.cfg.strategies_dir / f"{name}.py").write_text(f"# {name}\n")
    h = strategy_hash(p.cfg.strategies_dir / f"{name}.py")
    log = ReviewLog(p.store.root, idea)
    log.append("lookahead", subject=h, approved=True, objections=[], reviewer="hermes",
               iteration=iteration)
    log.append("code", subject=h, approved=True, objections=[], reviewer="validator",
               iteration=iteration)
    save_run(p.ledger, f"{idea}-v{iteration}", idea, f"v{iteration}", iteration + 1)
    p.store.write_mechanical(idea, Validation(recommendation=recommendation, verdict=verdict,
                                              candidate_run=f"{idea}-v{iteration}"),
                             role="validator")
    p.store.write(idea, "measurements", Measurements(iteration=iteration, variant=name,
                                                     run_key=f"{idea}-v{iteration}"),
                  role="driver")


def verdict(**kw):
    base = dict(verdict="continue", rationale="the entry looks like where the edge lives",
                override_reason="", objections=[], failure=None)
    base.update(kw)
    return base


# --- reflect_iteration -----------------------------------------------------------------


def test_the_quant_hands_over_a_proposal_through_the_inbox(lab):
    p, idea = lab
    measured(p, idea)
    assert hand_over(p, idea, "quant", "reflect_iteration", PROPOSE) == []
    assert p.store.read(idea, "proposal").axis == "entry"
    assert state(p, idea).phase == "review_iteration"


@pytest.mark.parametrize("change,needle", [
    (dict(axis="exit"), "not open"),
    (dict(axis="instrument"), "instrument"),
    (dict(iteration=2, variant_name="s1_v2"), "v1"),         # the next variant is v1
    (dict(variant_name="s1"), "_v1"),
    (dict(variant_name="../x/s1_v1"), "identifier"),
    (dict(variant_name="s1 v1"), "identifier"),
    (dict(change=""), "change"),
])
def test_a_bad_proposal_is_refused_with_the_reason(lab, change, needle):
    p, idea = lab
    measured(p, idea)
    problems = hand_over(p, idea, "quant", "reflect_iteration", {**PROPOSE, **change})
    assert problems and any(needle in x for x in problems)
    assert p.store.read(idea, "proposal") is None


def test_a_used_up_axis_cannot_be_proposed_again(lab):
    p, idea = lab
    for i in (1, 2):
        record_proposal(p.store, idea, Proposal(**{**PROPOSE, "iteration": i,
                                                   "variant_name": f"s1_v{i}"}),
                        reviewer="validator")
    measured(p, idea, 2)
    problems = hand_over(p, idea, "quant", "reflect_iteration",
                         {**PROPOSE, "iteration": 3, "variant_name": "s1_v3"})
    assert any("used up" in x for x in problems)


def test_the_validator_cannot_write_a_proposal(lab):
    p, idea = lab
    assert inbox.check_path("validator", "reflect_iteration", idea,
                            inbox.inbox_dir(p.cfg.ideas_dir, idea) / "proposal.json",
                            ideas_dir=p.cfg.ideas_dir)


# --- review_iteration ------------------------------------------------------------------


def test_a_continue_approves_the_proposal_and_starts_the_next_iteration(lab):
    p, idea = lab
    measured(p, idea)
    hand_over(p, idea, "quant", "reflect_iteration", PROPOSE)
    assert hand_over(p, idea, "validator", "review_iteration", verdict()) == []
    (e,) = ReviewLog(p.store.root, idea).entries("proposal")
    assert (e["axis"], e["variant_name"], e["iteration"]) == ("entry", "s1_v1", 1)
    assert "edge lives" in e["rationale"]
    st = state(p, idea)
    assert (st.iteration, st.variant, st.phase) == (1, "s1_v1", "write_variant")
    assert p.store.read(idea, "validation").verdict == "continue"


def test_a_continue_needs_a_proposal_to_approve(lab):
    p, idea = lab
    measured(p, idea)
    problems = hand_over(p, idea, "validator", "review_iteration", verdict())
    assert any("proposal" in x for x in problems)
    assert p.store.read(idea, "validation").verdict == ""        # nothing was written


def test_a_continue_cannot_approve_a_stop(lab):
    p, idea = lab
    measured(p, idea)
    hand_over(p, idea, "quant", "reflect_iteration",
              dict(iteration=1, recommendation="stop", reading="no edge in any variant"))
    problems = hand_over(p, idea, "validator", "review_iteration", verdict())
    assert any("stop" in x for x in problems)


def test_a_continue_is_refused_when_no_axis_has_capacity_left(lab):
    p, idea = lab
    p.store.write(idea, "spec", good_spec(axes=[{"axis": "entry", "reason": "r"}], fixed=[
        {"axis": a, "why": "w"} for a in
        ("exit", "instrument", "timeframe", "horizon", "regime_filter")]), role="researcher")
    for i in (1, 2):
        record_proposal(p.store, idea, Proposal(**{**PROPOSE, "iteration": i,
                                                   "variant_name": f"s1_v{i}"}),
                        reviewer="validator")
    measured(p, idea, 2)
    # whatever the Quant said: there is nothing to approve
    p.store.write(idea, "proposal", Proposal(**{**PROPOSE, "iteration": 3,
                                                "variant_name": "s1_v3"}), role="quant")
    problems = hand_over(p, idea, "validator", "review_iteration", verdict())
    assert any("capacity" in x for x in problems)


def test_a_reject_ends_the_loop_without_a_proposal(lab):
    p, idea = lab
    measured(p, idea, recommendation="reject")
    assert hand_over(p, idea, "validator", "review_iteration", verdict(
        verdict="reject", failure={"kind": "no_edge", "assumption": "the break continues"})) == []
    assert state(p, idea).phase == "done"
    assert ReviewLog(p.store.root, idea).entries("proposal") == []


def test_a_verdict_looser_than_the_computed_recommendation_is_refused(lab):
    p, idea = lab
    measured(p, idea, recommendation="reject")
    problems = hand_over(p, idea, "validator", "review_iteration", verdict())
    assert any("more permissive" in x for x in problems)


def test_ready_for_unlock_names_the_computed_candidate(lab):
    p, idea = lab
    measured(p, idea, recommendation="ready_for_unlock")
    assert hand_over(p, idea, "validator", "review_iteration",
                     verdict(verdict="ready_for_unlock")) == []
    assert p.store.read(idea, "validation").candidate_run == f"{idea}-v0"
    assert state(p, idea).phase == "done"


# --- revise: the Validator sends a proposal back ---------------------------------------------


def revise(*objections, **kw):
    return verdict(verdict="revise", objections=list(objections or ["the entry change is a tweak"]),
                   **kw)


def proposed(p, idea, **change):
    measured(p, idea)
    assert hand_over(p, idea, "quant", "reflect_iteration", {**PROPOSE, **change}) == []


def test_a_revise_sends_the_proposal_back_and_records_the_objections(lab):
    p, idea = lab
    proposed(p, idea)
    assert hand_over(p, idea, "validator", "review_iteration",
                     revise("this is a parameter search in disguise")) == []
    (e,) = ReviewLog(p.store.root, idea).entries("proposal")
    assert (e["verdict"], e["iteration"], e["round"]) == ("objected", 1, 1)
    assert e["objections"] == ["this is a parameter search in disguise"]
    assert p.store.read(idea, "validation").verdict == ""        # no verdict was spent
    st = state(p, idea)
    assert (st.iteration, st.phase) == (0, "reflect_iteration")
    assert st.capacity_left == 4 and st.axes_used == {}          # nothing was approved or spent


def test_the_quant_sees_the_objections_and_the_revised_proposal_is_read_again(lab):
    p, idea = lab
    proposed(p, idea)
    hand_over(p, idea, "validator", "review_iteration", revise("name the failure it answers"))
    assert p.driver._verify(idea, "reflect_iteration")           # unchanged: not accepted
    act = Action("quant", "reflect_iteration", ("measurements.json",), ("proposal.json",))
    assert "name the failure it answers" in p.driver._prompt(
        idea, "quant", "reflect_iteration", act, [], None)
    hand_over(p, idea, "quant", "reflect_iteration", {**PROPOSE, "change": "break of the Tokyo "
                                                                          "range at 09:00"})
    assert p.driver._verify(idea, "reflect_iteration") == []
    assert state(p, idea).phase == "review_iteration"


def test_a_continue_after_a_revise_approves_the_revised_proposal(lab):
    p, idea = lab
    proposed(p, idea)
    hand_over(p, idea, "validator", "review_iteration", revise())
    hand_over(p, idea, "quant", "reflect_iteration", {**PROPOSE, "change": "a different range"})
    assert hand_over(p, idea, "validator", "review_iteration", verdict()) == []
    log = ReviewLog(p.store.root, idea)
    assert [e["verdict"] for e in log.entries("proposal")] == ["objected", "approved"]
    assert log.entries("proposal")[-1]["change"] == "a different range"
    st = state(p, idea)
    assert (st.iteration, st.axes_used) == (1, {"entry": 1})      # spent once, not twice


def test_a_proposal_can_be_sent_back_only_twice(lab):
    p, idea = lab
    proposed(p, idea)
    for n in (1, 2):
        assert hand_over(p, idea, "validator", "review_iteration", revise()) == []
        hand_over(p, idea, "quant", "reflect_iteration", {**PROPOSE, "change": f"try {n}"})
    problems = hand_over(p, idea, "validator", "review_iteration", revise())
    assert any("approve it or end the idea" in x for x in problems)
    assert hand_over(p, idea, "validator", "review_iteration", verdict()) == []


@pytest.mark.parametrize("setup,needle", [
    ("none", "proposal"),
    ("stop", "stop"),
])
def test_a_revise_needs_a_variant_proposal_to_send_back(lab, setup, needle):
    p, idea = lab
    measured(p, idea)
    if setup == "stop":
        hand_over(p, idea, "quant", "reflect_iteration",
                  dict(iteration=1, recommendation="stop", reading="no edge in any variant"))
    problems = hand_over(p, idea, "validator", "review_iteration", revise())
    assert any(needle in x for x in problems)
    assert ReviewLog(p.store.root, idea).entries("proposal") == []


def test_a_revise_needs_objections_and_cannot_be_looser_than_the_recommendation(lab):
    p, idea = lab
    proposed(p, idea)
    problems = hand_over(p, idea, "validator", "review_iteration", verdict(verdict="revise"))
    assert any("objection" in x for x in problems)
    p2, idea2 = lab[0], lab[1]
    measured(p2, idea2, recommendation="reject")
    problems = hand_over(p2, idea2, "validator", "review_iteration", revise())
    assert any("more permissive" in x for x in problems)


def test_rounds_of_objections_start_again_for_the_next_variant(lab):
    p, idea = lab
    proposed(p, idea)
    for n in (1, 2):
        hand_over(p, idea, "validator", "review_iteration", revise())
        hand_over(p, idea, "quant", "reflect_iteration", {**PROPOSE, "change": f"try {n}"})
    hand_over(p, idea, "validator", "review_iteration", verdict())
    measured(p, idea, 1)
    hand_over(p, idea, "quant", "reflect_iteration", {**PROPOSE, "iteration": 2, "axis": "regime_filter",
                                                      "variant_name": "s1_v2"})
    assert hand_over(p, idea, "validator", "review_iteration", revise()) == []


# --- roles, steps, verification --------------------------------------------------------


def test_the_new_steps_belong_to_the_quant_and_the_validator():
    assert STEP_ROLE["reflect_iteration"] == "quant"
    assert STEP_ROLE["review_iteration"] == "validator"
    for role, section in (("quant", "reflect_iteration"), ("validator", "review_iteration")):
        assert f"**{section}:**" in load_role(role).prompt


def test_the_quant_may_read_the_numbers_but_not_the_verdict_file():
    deny = " ".join(load_role("quant").tools_deny)
    assert "validation" in deny and "measurements" not in deny


def test_a_reflection_that_wrote_no_proposal_is_not_accepted(lab):
    p, idea = lab
    measured(p, idea)
    assert p.driver._verify(idea, "reflect_iteration")
    hand_over(p, idea, "quant", "reflect_iteration", PROPOSE)
    assert p.driver._verify(idea, "reflect_iteration") == []


def test_a_review_that_ruled_nothing_is_not_accepted(lab):
    p, idea = lab
    measured(p, idea)
    hand_over(p, idea, "quant", "reflect_iteration", PROPOSE)
    assert p.driver._verify(idea, "review_iteration")
    hand_over(p, idea, "validator", "review_iteration", verdict())
    assert p.driver._verify(idea, "review_iteration") == []


def test_the_quant_is_not_shown_the_verdict(lab):
    p, idea = lab
    measured(p, idea)
    p.store.write(idea, "validation", Validation(verdict="continue", recommendation="continue",
                                                 rationale="SECRET-RATIONALE"), role="validator")
    act = Action("quant", "reflect_iteration", ("measurements.json",), ("proposal.json",))
    quant = p.driver._prompt(idea, "quant", "reflect_iteration", act, [], None)
    assert "SECRET-RATIONALE" not in quant and "## measurements" in quant
    vact = Action("validator", "review_iteration", ("measurements.json",), ("validation.json",))
    assert "SECRET-RATIONALE" in p.driver._prompt(idea, "validator", "review_iteration",
                                                  vact, [], None)


def test_a_driver_run_of_the_two_role_steps_walks_an_idea_through_an_iteration(lab):
    p, idea = lab
    measured(p, idea)
    p.runner.scripts[("quant", "reflect_iteration")] = lambda i, pr: hand_over(
        p, i, "quant", "reflect_iteration", PROPOSE)
    p.runner.scripts[("validator", "review_iteration")] = lambda i, pr: hand_over(
        p, i, "validator", "review_iteration", verdict())
    assert state(p, idea).phase == "reflect_iteration"
    out = p.driver._perform(idea, Action("quant", "reflect_iteration", (), ("proposal.json",)))
    assert out["outcome"] == "done"
    out = p.driver._perform(idea, Action("validator", "review_iteration", (), ()))
    assert out["outcome"] == "done" and state(p, idea).iteration == 1
