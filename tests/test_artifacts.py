"""Phase 3 step 3 (docs/phase-3-memory-and-state-plan.md): per-idea artifacts.

Seams: ``ArtifactStore`` (typed read/write, role permissions, plan lock), ``validate_spec`` /
``validate_plan`` (structural checks only), and the ``quantified`` / ``testing`` transitions
of ``IdeaBook``, which now need a valid spec and a locked, reviewed plan."""

from __future__ import annotations

import json
from dataclasses import replace

import pytest

from hermes.research.artifacts import (
    PLAN_AXES,
    ArtifactPermission,
    ArtifactStore,
    Lessons,
    PlanLocked,
    PlanReview,
    Validation,
    plan_rounds,
    validate_plan,
    validate_spec,
    variants_hash,
)
from hermes.research.ideas import IdeaBook, IllegalTransition
from tests.artifact_helpers import good_plan, good_spec


@pytest.fixture
def store(tmp_path):
    return ArtifactStore(tmp_path / "ideas")


# --- the store -----------------------------------------------------------------


def test_an_artifact_round_trips_and_carries_a_schema_version(store):
    store.write("i1", "spec", good_spec(), role="researcher")
    got = store.read("i1", "spec")
    assert got == good_spec() and got.schema_version == 2
    assert json.loads((store.root / "i1" / "spec.json").read_text())["schema_version"] == 2


def test_a_missing_artifact_reads_as_none(store):
    assert store.read("i1", "lessons") is None


def test_an_older_file_with_unknown_and_missing_keys_still_loads(store):
    path = store.root / "i1" / "spec.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"claim": "c", "from_the_future": 1}))
    got = store.read("i1", "spec")
    assert got.claim == "c" and got.falsifier == "" and got.parameters == []


def test_files_are_strict_json_and_nonfinite_numbers_survive(store):
    store.write("i1", "validation", Validation(verdict="continue", dsr=float("nan")),
                role="validator")
    text = (store.root / "i1" / "validation.json").read_text()
    json.loads(text, parse_constant=lambda c: pytest.fail(f"bare {c}"))
    assert store.read("i1", "validation").dsr != store.read("i1", "validation").dsr


def test_a_write_leaves_no_temp_file_behind(store):
    store.write("i1", "spec", good_spec(), role="researcher")
    assert [p.name for p in (store.root / "i1").iterdir()] == ["spec.json"]


def test_an_unknown_artifact_name_is_refused(store):
    with pytest.raises(ValueError, match="unknown artifact"):
        store.write("i1", "notes", good_spec(), role="researcher")


# --- who may write what --------------------------------------------------------


@pytest.mark.parametrize("name,artifact,allowed,denied", [
    ("spec", good_spec(), ["researcher", "quant"], ["validator", "developer"]),
    ("plan", good_plan(), ["quant", "validator"], ["researcher"]),
    ("validation", Validation(verdict="continue"), ["validator"], ["quant", "researcher"]),
    ("lessons", Lessons(outcome="rejected"), ["researcher"], ["quant", "validator"]),
])
def test_each_artifact_has_its_writers(store, name, artifact, allowed, denied):
    for role in allowed:
        store.write("i1", name, artifact, role=role)
    for role in denied:
        with pytest.raises(ArtifactPermission, match=role):
            store.write("i1", name, artifact, role=role)


def test_the_role_comes_from_the_environment_at_call_time(store, monkeypatch):
    monkeypatch.setenv("HERMES_ROLE", "quant")
    with pytest.raises(ArtifactPermission):
        store.write("i1", "validation", Validation(verdict="continue"))
    monkeypatch.setenv("HERMES_ROLE", "validator")
    store.write("i1", "validation", Validation(verdict="continue"))


def test_the_owner_with_no_role_can_write_anything(store, monkeypatch):
    monkeypatch.delenv("HERMES_ROLE", raising=False)
    store.write("i1", "validation", Validation(verdict="continue"))
    monkeypatch.setenv("HERMES_ROLE", "owner")
    store.write("i1", "lessons", Lessons(outcome="x"))


# --- the plan lock -------------------------------------------------------------


def test_a_plan_is_unlocked_until_the_validator_approves_it(store):
    store.write("i1", "plan", good_plan(), role="quant")
    assert store.read("i1", "plan").locked_hash is None


def test_a_writer_cannot_forge_an_approval(store):
    forged = good_plan(locked_hash="abc", review={"approved": True, "reviewer": "me"})
    store.write("i1", "plan", forged, role="quant")
    plan = store.read("i1", "plan")
    assert plan.locked_hash is None and plan.review.get("approved") is not True


def test_only_the_validator_can_approve_a_plan(store):
    store.write("i1", "plan", good_plan(), role="quant")
    with pytest.raises(ArtifactPermission):
        store.approve_plan("i1", reviewer="q", role="quant")
    plan = store.approve_plan("i1", reviewer="validator-1", role="validator")
    assert plan.locked_hash and plan.review == {
        "approved": True, "objections": [], "reviewer": "validator-1"}


def test_an_invalid_plan_cannot_be_approved(store):
    store.write("i1", "plan", good_plan(budget={"max_clusters": 4, "max_extensions": 9}),
                role="quant")
    with pytest.raises(ValueError, match="extensions"):
        store.approve_plan("i1", reviewer="v", role="validator")


def test_editing_the_variants_of_a_locked_plan_raises(store):
    store.write("i1", "plan", good_plan(), role="quant")
    locked = store.approve_plan("i1", reviewer="v", role="validator")
    edited = replace(locked, variants=locked.variants + [
        {"id": "v3", "axis": "exit", "change": "x", "tests": "y", "decision_rule": "z"}])
    with pytest.raises(PlanLocked):
        store.write("i1", "plan", edited, role="quant")
    assert len(store.read("i1", "plan").variants) == 3    # the baseline and two variants


def test_rewriting_a_locked_plan_without_touching_variants_keeps_the_lock(store):
    store.write("i1", "plan", good_plan(), role="quant")
    locked = store.approve_plan("i1", reviewer="v", role="validator")
    store.write("i1", "plan", replace(locked, budget={"max_clusters": 6, "max_extensions": 3}),
                role="quant")
    assert store.read("i1", "plan").locked_hash == locked.locked_hash


def test_an_amendment_unlocks_the_plan_and_needs_review_again(store):
    store.write("i1", "plan", good_plan(), role="quant")
    locked = store.approve_plan("i1", reviewer="v", role="validator")
    new = replace(locked, variants=locked.variants[:1])
    amended = store.amend_plan("i1", new, role="quant")
    assert amended.locked_hash is None and amended.review.get("approved") is not True
    assert amended.amendments[-1]["replaced_hash"] == locked.locked_hash
    store.approve_plan("i1", reviewer="v", role="validator")


# --- the structural validators ------------------------------------------------


def test_a_good_spec_and_a_good_plan_have_no_problems():
    assert validate_spec(good_spec()) == []
    assert validate_plan(good_plan()) == []


def test_a_spec_must_carry_a_parseable_window_that_starts_before_it_ends():
    assert any("window" in p for p in validate_spec(good_spec(window={})))
    assert any("window" in p for p in validate_spec(
        good_spec(window={"start": "not-a-date", "end": "2024-01-01"})))
    assert any("window" in p for p in validate_spec(
        good_spec(window={"start": "2024-01-01", "end": "2020-01-01"})))
    assert validate_spec(good_spec(window={"start": "2012-01-01", "end": "2024-01-01"})) == []


def test_a_number_in_the_rules_must_be_named():
    problems = validate_spec(good_spec(exit="exit after 8 bars or at the stop"))
    assert any("8" in p and "exit" in p for p in problems), problems


def test_a_named_number_is_accepted_wherever_it_appears():
    assert validate_spec(good_spec(entry="buy 3 bars after the break",
                                   invented_numbers=[{"name": "delay", "value": 3, "why": "w"},
                                                     {"name": "hold", "value": 6, "why": "w"},
                                                     {"name": "risk", "value": 1, "why": "w"}])) == []


def test_a_time_of_day_is_one_number_not_two():
    """15:30 is a single invented number; splitting it into 15 and 30 made every intraday spec
    name digits nobody chose."""
    times = [{"name": "entry time", "value": "15:30", "why": "30 min before the close"},
             {"name": "exit time", "value": "16:00", "why": "the close"},
             {"name": "risk", "value": 1, "why": "house risk"}]
    spec = good_spec(entry="buy at 15:30 ET", exit="sell at 16:00 ET", invented_numbers=times,
                     parameters=[])
    assert validate_spec(spec) == []


def test_an_unnamed_time_of_day_is_reported_as_one_token():
    problems = validate_spec(good_spec(entry="buy at 15:30 ET"))
    assert any("15:30" in p for p in problems), problems
    assert not any("number 15 " in p or "number 30 " in p for p in problems), problems


def test_a_leading_zero_and_the_old_way_of_naming_both_parts_still_work():
    named = [{"name": "t", "value": "9:30", "why": "open"}, {"name": "h", "value": 6, "why": "w"},
             {"name": "r", "value": 1, "why": "w"}]
    assert validate_spec(good_spec(entry="buy at 09:30", invented_numbers=named,
                                   parameters=[])) == []
    parts = [{"name": "h", "value": 15, "why": "w"}, {"name": "m", "value": 30, "why": "w"},
             {"name": "hold", "value": 6, "why": "w"}, {"name": "r", "value": 1, "why": "w"}]
    assert validate_spec(good_spec(entry="buy at 15:30", invented_numbers=parts,
                                   parameters=[])) == []


def test_more_than_three_parameters_need_a_justification():
    params = [{"name": f"p{i}", "value": i} for i in range(4)]
    assert any("parameter" in p for p in validate_spec(good_spec(parameters=params)))
    assert validate_spec(good_spec(parameters=params,
                                   extra_parameters_justification="each is a physical constant")) == []


def test_a_spec_needs_a_falsifier_a_claim_and_a_lookahead_statement():
    problems = validate_spec(good_spec(falsifier="", claim="", lookahead=""))
    for word in ("falsifier", "claim", "look-ahead"):
        assert any(word in p for p in problems), (word, problems)


def test_the_axis_vocabulary_is_closed_and_a_parameter_nudge_is_not_an_axis():
    assert set(PLAN_AXES) == {"entry", "exit", "regime_filter", "instrument", "timeframe",
                              "horizon"}
    nudge = good_plan(variants=[{"id": "v1", "axis": "parameter", "change": "fast 10 -> 12",
                                 "tests": "t", "decision_rule": "r"}])
    assert any("nudge" in p for p in validate_plan(nudge))
    odd = good_plan(variants=[{"id": "v1", "axis": "vibes", "change": "c", "tests": "t",
                               "decision_rule": "r"}])
    assert any("vibes" in p for p in validate_plan(odd))


def test_every_variant_needs_a_decision_rule_and_a_unique_id():
    bad = good_plan(variants=[
        {"id": "v1", "axis": "entry", "change": "c", "tests": "t", "decision_rule": ""},
        {"id": "v1", "axis": "exit", "change": "c", "tests": "t", "decision_rule": "r"}])
    problems = validate_plan(bad)
    assert any("decision_rule" in p for p in problems) and any("duplicate" in p for p in problems)


def test_a_plan_needs_a_variant_and_a_bounded_budget():
    assert validate_plan(good_plan(variants=[]))
    assert any("extensions" in p for p in
               validate_plan(good_plan(budget={"max_clusters": 4, "max_extensions": 4})))


# --- the transitions that depend on them --------------------------------------


@pytest.fixture
def book(tmp_path):
    return IdeaBook(tmp_path / "ideas.json", holdout_dir=tmp_path / "ideas")


def test_ideas_dir_is_the_artifact_directory(book, tmp_path):
    assert book.ideas_dir == tmp_path / "ideas"


def test_quantified_needs_a_valid_spec(book):
    idea = book.add("x", source="discretionary")
    with pytest.raises(IllegalTransition, match="spec"):
        book.update(idea.id, status="quantified")
    ArtifactStore(book.ideas_dir).write(idea.id, "spec", good_spec(falsifier=""), role="researcher")
    with pytest.raises(IllegalTransition, match="falsifier"):
        book.update(idea.id, status="quantified")
    ArtifactStore(book.ideas_dir).write(idea.id, "spec", good_spec(), role="researcher")
    assert book.update(idea.id, status="quantified").status == "quantified"


def test_testing_needs_a_locked_reviewed_plan(book):
    idea = book.add("x", source="discretionary")
    store = ArtifactStore(book.ideas_dir)
    store.write(idea.id, "spec", good_spec(), role="researcher")
    for status in ("quantified", "coded"):
        book.update(idea.id, status=status)
    with pytest.raises(IllegalTransition, match="plan"):
        book.update(idea.id, status="testing")
    store.write(idea.id, "plan", good_plan(), role="quant")
    with pytest.raises(IllegalTransition, match="reviewed"):
        book.update(idea.id, status="testing")
    store.approve_plan(idea.id, reviewer="v", role="validator")
    assert book.update(idea.id, status="testing").status == "testing"


def test_resuming_from_park_is_not_re_judged(book):
    """A legacy idea parked at `testing` (no plan) goes back to where it was."""
    idea = book.add("x", source="discretionary")
    ideas = book._load()
    ideas[0].status = "testing"
    book._save(ideas)
    book.update(idea.id, status="parked")
    assert book.update(idea.id, status="testing").status == "testing"


# --- validation.json: `tier` became `evidence` -----------------------------------


@pytest.mark.parametrize("tier,evidence", [("deployable", "sufficient"), ("credible", "sufficient"),
                                           ("exploratory", "insufficient"), ("", "insufficient")])
def test_an_old_validation_file_with_a_tier_reads_as_evidence(store, tier, evidence):
    path = store.root / "i1" / "validation.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"verdict": "reject", "tier": tier, "schema_version": 1}))

    got = store.read("i1", "validation")

    assert got.evidence == evidence and not hasattr(got, "tier")


def test_a_new_validation_file_keeps_its_own_evidence(store):
    store.write("i1", "validation", Validation(evidence="sufficient"), role="validator")
    assert store.read("i1", "validation").evidence == "sufficient"


# --- plan_review.json: the review history survives the rewrite ----------------------


def _object(store, objections, **plan_kw):
    """The Validator sends the plan back, as the CLI does: a plan carrying its objections."""
    plan = store.read("i1", "plan")
    store.write("i1", "plan", replace(plan, review={"approved": False, "objections": objections,
                                                    "reviewer": "v1"}, **plan_kw),
                role="validator")


def test_objections_survive_the_quants_rewrite(store):
    store.write("i1", "plan", good_plan(), role="quant")
    _object(store, ["sample floor of 30 trades", "v1 has no lookback"])

    store.write("i1", "plan", good_plan(), role="quant")      # the fix replaces the whole file

    assert store.read("i1", "plan").review.get("objections") == []
    log = store.read("i1", "plan_review").reviews
    assert len(log) == 1 and log[0]["approved"] is False
    assert log[0]["objections"] == ["sample floor of 30 trades", "v1 has no lookback"]
    assert log[0]["reviewer"] == "v1" and log[0]["at"]


def test_object_rewrite_object_approve_is_three_entries_with_the_hash_each_read(store):
    store.write("i1", "plan", good_plan(), role="quant")
    first = variants_hash(store.read("i1", "plan").variants)
    _object(store, ["too thin"])
    fixed = good_plan(variants=good_plan().variants[:2])
    store.write("i1", "plan", fixed, role="quant")
    second = variants_hash(fixed.variants)
    _object(store, ["still no tolerance"])
    store.write("i1", "plan", fixed, role="quant")
    locked = store.approve_plan("i1", reviewer="v1", role="validator")

    log = store.read("i1", "plan_review").reviews

    assert [e["approved"] for e in log] == [False, False, True]
    assert [e["plan_hash"] for e in log] == [first, second, locked.locked_hash]
    assert log[2]["plan_hash"] == variants_hash(fixed.variants) and log[2]["objections"] == []


def test_a_re_review_after_an_amendment_is_told_apart_by_its_amendment_count(store):
    store.write("i1", "plan", good_plan(), role="quant")
    locked = store.approve_plan("i1", reviewer="v1", role="validator")
    store.amend_plan("i1", replace(locked, variants=locked.variants[:2]), role="quant")
    store.approve_plan("i1", reviewer="v1", role="validator")

    log = store.read("i1", "plan_review").reviews

    assert [e["amendments"] for e in log] == [0, 1]
    assert log[0]["plan_hash"] != log[1]["plan_hash"]


def test_a_quant_write_that_claims_objections_is_not_logged(store):
    store.write("i1", "plan", good_plan(review={"approved": False, "objections": ["forged"]}),
                role="quant")
    assert store.read("i1", "plan_review") is None


@pytest.mark.parametrize("role", ["researcher", "quant", "validator"])
def test_no_agent_can_write_the_review_log(store, role):
    with pytest.raises(ArtifactPermission):
        store.write("i1", "plan_review", PlanReview(reviews=[{"approved": True}]), role=role)


def test_a_missing_review_log_reads_as_none_and_plan_rounds_as_zero(store):
    assert store.read("i1", "plan_review") is None
    assert plan_rounds(store, "i1") == 0


def test_plan_rounds_counts_the_objections(store):
    store.write("i1", "plan", good_plan(), role="quant")
    _object(store, ["a"])
    store.write("i1", "plan", good_plan(), role="quant")
    _object(store, ["b"])
    store.write("i1", "plan", good_plan(), role="quant")
    store.approve_plan("i1", reviewer="v1", role="validator")
    assert plan_rounds(store, "i1") == 2


# --- explorable axes (spec schema 2) --------------------------------------------


def test_every_axis_is_either_open_or_fixed_exactly_once():
    spec = good_spec(axes=[{"axis": "entry", "reason": "r"}], fixed=[
        {"axis": "exit", "why": "w"}, {"axis": "instrument", "why": "w"},
        {"axis": "timeframe", "why": "w"}, {"axis": "horizon", "why": "w"}])
    assert any("regime_filter" in p for p in validate_spec(spec))          # missing from both
    both = good_spec(axes=[{"axis": "entry", "reason": "r"}, {"axis": "exit", "reason": "r"}])
    assert any("exit" in p and "both" in p for p in validate_spec(both))


def test_an_unknown_or_nudge_axis_is_refused():
    spec = good_spec(axes=[{"axis": "entry", "reason": "r"}, {"axis": "threshold", "reason": "r"}])
    assert any("threshold" in p for p in validate_spec(spec))


def test_the_instrument_is_always_fixed():
    spec = good_spec(
        axes=[{"axis": "instrument", "reason": "r"}, {"axis": "entry", "reason": "r"}],
        fixed=[{"axis": a, "why": "w"} for a in ("exit", "regime_filter", "timeframe", "horizon")])
    assert any("instrument" in p and "fixed" in p for p in validate_spec(spec))


def test_every_axis_needs_its_reason():
    spec = good_spec(axes=[{"axis": "entry", "reason": " "}, {"axis": "regime_filter",
                                                              "reason": "r"}])
    assert any("entry" in p and "reason" in p for p in validate_spec(spec))
    fixed = good_spec(fixed=[{"axis": a, "why": ""} for a in ("exit", "instrument", "timeframe",
                                                              "horizon")])
    assert any("exit" in p and "why" in p for p in validate_spec(fixed))


def test_an_open_timeframe_axis_names_options_the_spec_fetches():
    fixed = [{"axis": a, "why": "w"} for a in ("exit", "instrument", "horizon")]
    base = dict(timeframes=["1h", "4h"], fixed=fixed)
    ok = good_spec(axes=[{"axis": "entry", "reason": "r"}, {"axis": "regime_filter", "reason": "r"},
                         {"axis": "timeframe", "reason": "r", "options": ["4h"]}], **base)
    assert validate_spec(ok) == []
    none = good_spec(axes=[{"axis": "entry", "reason": "r"}, {"axis": "regime_filter", "reason": "r"},
                           {"axis": "timeframe", "reason": "r"}], **base)
    assert any("options" in p for p in validate_spec(none))
    unfetched = good_spec(axes=[{"axis": "entry", "reason": "r"}, {"axis": "regime_filter",
                                                                  "reason": "r"},
                                {"axis": "timeframe", "reason": "r", "options": ["15m"]}], **base)
    assert any("15m" in p for p in validate_spec(unfetched))


def test_a_spec_written_before_axes_existed_stays_valid():
    old = good_spec(axes=[], fixed=[], schema_version=1)
    assert validate_spec(old) == []


def test_editing_an_axis_makes_the_spec_unreviewed_again():
    from hermes.research.spec_review import spec_hash
    a = good_spec()
    b = good_spec(axes=[{"axis": "entry", "reason": "a different reason"},
                        {"axis": "regime_filter", "reason": "r"}])
    assert spec_hash(a) != spec_hash(b)
