"""The variant loop's state (docs/variant-loop-migration.md, stage A): ``Proposal`` and its
validator, and ``loop_state``, a pure function of the idea's files and ``reviews.jsonl``."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from hermes.research.artifacts import (
    MAX_AXIS_USES,
    ArtifactStore,
    Measurements,
    Proposal,
    Validation,
    validate_proposal,
)
from hermes.research.loop import (
    LoopState,
    loop_state,
    proposal_hash,
    record_proposal,
)
from hermes.research.reviews import ReviewLog
from tests.artifact_helpers import good_spec

IDEA = "i1"


@pytest.fixture
def store(tmp_path):
    return ArtifactStore(tmp_path / "ideas")


def proposal(**kw) -> Proposal:
    base = dict(iteration=1, recommendation="propose", reading="entry fails in 2015-2017",
                axis="entry", change="break of the Tokyo range", variant_name="strat_v1",
                would_count_against="no gain in the second half of the in-sample window")
    base.update(kw)
    return Proposal(**base)


# --- validate_proposal -----------------------------------------------------------------


def test_a_good_proposal_has_no_problems():
    assert validate_proposal(proposal(), good_spec(), {}) == []


def test_the_axis_must_be_open_in_the_spec():
    probs = validate_proposal(proposal(axis="exit"), good_spec(), {})
    assert any("exit" in p and "open" in p for p in probs)


def test_the_instrument_and_parameter_nudges_are_not_axes():
    assert any("instrument" in p for p in validate_proposal(
        proposal(axis="instrument"), good_spec(), {}))
    assert any("nudge" in p for p in validate_proposal(
        proposal(axis="threshold"), good_spec(), {}))


def test_an_axis_is_used_at_most_twice():
    used = {"entry": MAX_AXIS_USES}
    assert any("entry" in p and "used" in p for p in validate_proposal(
        proposal(), good_spec(), used))
    assert validate_proposal(proposal(), good_spec(), {"entry": MAX_AXIS_USES - 1}) == []


def test_a_propose_needs_every_field():
    probs = validate_proposal(proposal(change="", would_count_against="", reading=""),
                              good_spec(), {})
    for field in ("change", "would_count_against", "reading"):
        assert any(field in p for p in probs)


def test_the_variant_name_ends_in_its_iteration_and_is_new():
    assert any("_v2" in p for p in validate_proposal(
        proposal(iteration=2, variant_name="strat_v1"), good_spec(), {}))
    assert any("already" in p for p in validate_proposal(
        proposal(), good_spec(), {}, used_names={"strat_v1"}))


def test_a_stop_needs_only_a_reading():
    stop = Proposal(iteration=1, recommendation="stop", reading="no edge in any variant")
    assert validate_proposal(stop, good_spec(), {}) == []
    assert validate_proposal(Proposal(iteration=1, recommendation="stop"), good_spec(), {})


def test_the_recommendation_is_propose_or_stop():
    assert validate_proposal(proposal(recommendation="maybe"), good_spec(), {})


def test_the_iteration_starts_at_one():
    assert validate_proposal(proposal(iteration=0, variant_name="strat_v0"), good_spec(), {})


# --- the store -------------------------------------------------------------------------


def test_only_the_quant_writes_a_proposal_and_only_the_driver_measurements(store):
    from hermes.research.artifacts import ArtifactPermission
    store.write(IDEA, "proposal", proposal(), role="quant")
    assert store.read(IDEA, "proposal").axis == "entry"
    with pytest.raises(ArtifactPermission):
        store.write(IDEA, "proposal", proposal(), role="validator")
    store.write(IDEA, "measurements", Measurements(iteration=0, variant="strat"), role="driver")
    with pytest.raises(ArtifactPermission):
        store.write(IDEA, "measurements", Measurements(), role="quant")


# --- record_proposal -------------------------------------------------------------------


def test_recording_a_proposal_appends_an_approved_entry_with_the_axis(store):
    p = proposal()
    e = record_proposal(store, IDEA, p, reviewer="validator")
    assert (e["kind"], e["iteration"], e["verdict"]) == ("proposal", 1, "approved")
    assert (e["axis"], e["variant_name"]) == ("entry", "strat_v1")
    assert e["subject"] == proposal_hash(p)


def test_a_stop_cannot_be_recorded_as_an_approved_variant(store):
    with pytest.raises(ValueError, match="stop"):
        record_proposal(store, IDEA, Proposal(iteration=1, recommendation="stop", reading="x"),
                        reviewer="validator")


# --- loop_state ------------------------------------------------------------------------


class World:
    """Hashes of variant files, as ``loop_state``'s caller would compute them."""

    def __init__(self) -> None:
        self.files: dict[str, str] = {}

    def __call__(self, name: str) -> str | None:
        return self.files.get(name)


@pytest.fixture
def world():
    return World()


def idea(strategy: str = "strat"):
    return SimpleNamespace(id=IDEA, strategy=strategy)


def state(store, world, spec=None, strategy: str = "strat") -> LoopState:
    return loop_state(idea(strategy), spec or good_spec(), store, file_hash=world)


def log(store) -> ReviewLog:
    return ReviewLog(store.root, IDEA)


def clean_and_approved(store, name_hash: str, iteration: int) -> None:
    log(store).append("lookahead", subject=name_hash, approved=True, objections=[],
                      reviewer="hermes", iteration=iteration)
    log(store).append("code", subject=name_hash, approved=True, objections=[],
                      reviewer="validator", iteration=iteration)


def measured(store, iteration: int, *, recommendation: str = "continue", verdict: str = "") -> None:
    store.write(IDEA, "measurements", Measurements(iteration=iteration), role="driver")
    store.write_mechanical(IDEA, Validation(recommendation=recommendation, verdict=verdict),
                           role="validator")


def test_a_new_idea_starts_by_writing_variant_zero(store, world):
    st = state(store, world)
    assert (st.iteration, st.phase, st.variant) == (0, "write_variant", "strat")


def test_no_strategy_name_means_write_the_variant(store, world):
    assert state(store, world, strategy="").phase == "write_variant"


def test_a_written_variant_is_checked_for_lookahead_then_reviewed(store, world):
    world.files["strat"] = "h1"
    assert state(store, world).phase == "check_lookahead"
    log(store).append("lookahead", subject="h1", approved=True, objections=[],
                      reviewer="hermes", iteration=0)
    assert state(store, world).phase == "review_code"


def test_a_leak_or_an_objection_sends_the_variant_to_fix(store, world):
    world.files["strat"] = "h1"
    log(store).append("lookahead", subject="h1", approved=False, objections=["uses close[+1]"],
                      reviewer="hermes", iteration=0)
    assert state(store, world).phase == "fix_variant"
    log(store).append("lookahead", subject="h1", approved=True, objections=[],
                      reviewer="hermes", iteration=0)
    log(store).append("code", subject="h1", approved=False, objections=["entry is wrong"],
                      reviewer="validator", iteration=0)
    assert state(store, world).phase == "fix_variant"


def test_an_edit_makes_the_variant_unchecked_again(store, world):
    world.files["strat"] = "h1"
    clean_and_approved(store, "h1", 0)
    assert state(store, world).phase == "run_and_measure"
    world.files["strat"] = "h2"
    assert state(store, world).phase == "check_lookahead"


def test_a_crash_sends_the_variant_to_fix_until_the_file_changes(store, world):
    world.files["strat"] = "h1"
    clean_and_approved(store, "h1", 0)
    log(store).append("run_error", subject="h1", approved=False, objections=["KeyError: 'close'"],
                      reviewer="hermes", iteration=0)
    assert state(store, world).phase == "fix_variant"
    world.files["strat"] = "h2"
    assert state(store, world).phase == "check_lookahead"


def test_a_retracted_crash_no_longer_sends_the_variant_to_fix(store, world):
    from hermes.research.loop import retract_run_error

    world.files["strat"] = "h1"
    clean_and_approved(store, "h1", 0)
    log(store).append("run_error", subject="h1", approved=False, objections=["driver bug"],
                      reviewer="hermes", iteration=0, strategy="strat")
    assert state(store, world).phase == "fix_variant"

    entry = retract_run_error(log(store), subject="h1", iteration=0, strategy="strat",
                              reason="the driver misread the run's output; not the strategy")

    assert state(store, world).phase == "run_and_measure"
    assert entry["retracted"].startswith("the driver misread") and entry["verdict"] == "approved"
    assert len(log(store).entries("run_error")) == 2          # the record keeps both


def test_a_crash_after_a_retraction_sends_the_variant_to_fix_again(store, world):
    from hermes.research.loop import retract_run_error

    world.files["strat"] = "h1"
    clean_and_approved(store, "h1", 0)
    log(store).append("run_error", subject="h1", approved=False, objections=["first"],
                      reviewer="hermes", iteration=0, strategy="strat")
    retract_run_error(log(store), subject="h1", iteration=0, strategy="strat", reason="r")
    log(store).append("run_error", subject="h1", approved=False, objections=["a real one"],
                      reviewer="hermes", iteration=0, strategy="strat")
    assert state(store, world).phase == "fix_variant"


def test_a_checked_and_approved_variant_is_run_and_measured(store, world):
    world.files["strat"] = "h1"
    clean_and_approved(store, "h1", 0)
    assert state(store, world).phase == "run_and_measure"


def test_after_measuring_the_quant_reflects(store, world):
    world.files["strat"] = "h1"
    clean_and_approved(store, "h1", 0)
    measured(store, 0)
    assert state(store, world).phase == "reflect_iteration"


def test_a_proposal_for_the_next_variant_goes_to_the_validator(store, world):
    world.files["strat"] = "h1"
    clean_and_approved(store, "h1", 0)
    measured(store, 0)
    store.write(IDEA, "proposal", proposal(), role="quant")
    assert state(store, world).phase == "review_iteration"


def test_an_old_proposal_does_not_count_for_this_iteration(store, world):
    store.write(IDEA, "proposal", proposal(iteration=1), role="quant")
    record_proposal(store, IDEA, proposal(iteration=1), reviewer="validator")
    world.files["strat_v1"] = "h1"
    clean_and_approved(store, "h1", 1)
    measured(store, 1)
    assert state(store, world).phase == "reflect_iteration"       # proposal 1 is not proposal 2


def test_a_computed_reject_skips_the_reflection(store, world):
    world.files["strat"] = "h1"
    clean_and_approved(store, "h1", 0)
    measured(store, 0, recommendation="reject")
    st = state(store, world)
    assert (st.phase, st.skip_reflect) == ("review_iteration", True)


def test_no_capacity_left_skips_the_reflection(store, world):
    spec = good_spec(axes=[{"axis": "entry", "reason": "r"}],
                     fixed=[{"axis": a, "why": "w"} for a in
                            ("exit", "instrument", "timeframe", "horizon", "regime_filter")])
    for i in (1, 2):
        record_proposal(store, IDEA, proposal(iteration=i, variant_name=f"strat_v{i}"),
                        reviewer="validator")
    world.files["strat_v2"] = "h1"
    clean_and_approved(store, "h1", 2)
    measured(store, 2)
    st = state(store, world, spec)
    assert (st.capacity_left, st.skip_reflect, st.phase) == (0, True, "review_iteration")


def test_an_approved_proposal_starts_the_next_iteration_with_its_file(store, world):
    world.files["strat"] = "h1"
    clean_and_approved(store, "h1", 0)
    measured(store, 0)
    record_proposal(store, IDEA, proposal(), reviewer="validator")
    st = state(store, world)
    assert (st.iteration, st.variant, st.phase) == (1, "strat_v1", "write_variant")
    assert st.axes_used == {"entry": 1}
    world.files["strat_v1"] = "g1"
    assert state(store, world).phase == "check_lookahead"


def test_a_verdict_of_reject_or_unlock_ends_the_loop(store, world):
    world.files["strat"] = "h1"
    clean_and_approved(store, "h1", 0)
    for verdict in ("reject", "ready_for_unlock"):
        measured(store, 0, verdict=verdict)
        assert state(store, world).phase == "done"


def test_a_verdict_from_an_earlier_iteration_does_not_end_this_one(store, world):
    record_proposal(store, IDEA, proposal(), reviewer="validator")
    world.files["strat_v1"] = "g1"
    clean_and_approved(store, "g1", 1)
    measured(store, 0, verdict="reject")                  # about iteration 0
    assert state(store, world).phase == "run_and_measure"


def test_capacity_counts_what_each_open_axis_has_left(store, world):
    record_proposal(store, IDEA, proposal(iteration=1, variant_name="strat_v1"),
                    reviewer="validator")
    st = state(store, world)
    assert st.capacity_left == 2 * 2 - 1                  # two open axes, twice each, one used


def test_the_state_is_derived_from_files_so_a_second_call_agrees(store, world):
    world.files["strat"] = "h1"
    clean_and_approved(store, "h1", 0)
    assert state(store, world) == state(store, world)


def test_the_proposal_template_loads_as_a_proposal():
    import json

    from hermes.research.artifact_templates import TEMPLATES
    from hermes.research.artifacts import artifact_from_dict
    p = artifact_from_dict("proposal", json.loads(TEMPLATES["proposal"]))
    assert p.recommendation == "propose" and p.iteration == 1
