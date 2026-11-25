"""The Validator's files are sealed read-only after it writes them, and the computed
recommendation can only be tightened. Seam: ``ArtifactStore``."""

import os

import pytest

from hermes.research.artifacts import (
    ArtifactPermission,
    ArtifactStore,
    Validation,
    VerdictLoosened,
    validate_validation,
)


@pytest.fixture
def store(tmp_path):
    return ArtifactStore(tmp_path / "ideas")


def _filled(store, recommendation="continue"):
    store.write_mechanical("i1", Validation(recommendation=recommendation,
                                            recommendation_reason="gate", evidence="insufficient",
                                            candidate_run="k1"), role="validator")


def test_a_verdict_as_cautious_as_the_recommendation_is_kept(store):
    _filled(store, "continue")
    done = store.write("i1", "validation", Validation(verdict="continue", rationale="r"),
                       role="validator")
    assert done.verdict == "continue" and done.recommendation == "continue"


def test_a_verdict_more_permissive_than_the_recommendation_is_refused(store):
    _filled(store, "continue")
    with pytest.raises(VerdictLoosened, match="more permissive"):
        store.write("i1", "validation",
                    Validation(verdict="ready_for_unlock", rationale="looks fine"),
                    role="validator")
    assert store.read("i1", "validation").verdict == ""


def test_a_more_cautious_verdict_needs_a_reason(store):
    _filled(store, "ready_for_unlock")
    with pytest.raises(VerdictLoosened, match="override_reason"):
        store.write("i1", "validation", Validation(verdict="reject", rationale="r"),
                    role="validator")
    done = store.write("i1", "validation", Validation(
        verdict="reject", rationale="r", override_reason="the edge is one regime",
        failure={"kind": "regime_dependent", "assumption": "edge persists"}), role="validator")
    assert done.verdict == "reject"


def test_the_agent_cannot_rewrite_the_computed_fields(store):
    _filled(store, "continue")
    done = store.write("i1", "validation", Validation(
        verdict="continue", rationale="r", recommendation="ready_for_unlock", evidence="sufficient",
        candidate_run="other"), role="validator")
    assert (done.recommendation, done.evidence, done.candidate_run) == ("continue", "insufficient", "k1")


def test_only_the_validator_fills_validation(store):
    with pytest.raises(ArtifactPermission):
        store.write_mechanical("i1", Validation(), role="quant")


def test_a_sealed_file_cannot_be_written_again(store):
    _filled(store)
    store.write("i1", "validation", Validation(verdict="continue", rationale="r"),
                role="validator")
    store.seal("i1", "validation")
    assert not os.access(store.path("i1", "validation"), os.W_OK)
    with pytest.raises(ArtifactPermission, match="sealed"):
        store.write("i1", "validation", Validation(verdict="continue", rationale="x"),
                    role="validator")


def test_a_new_round_unseals_the_file_for_the_next_fill(store):
    _filled(store)
    store.seal("i1", "validation")
    assert store.is_sealed("i1", "validation")
    _filled(store, "reject")                        # write_mechanical unseals first
    assert not store.is_sealed("i1", "validation")
    assert store.read("i1", "validation").recommendation == "reject"


def test_validation_shape_needs_a_rationale_and_a_failure_for_reject():
    assert validate_validation(Validation(verdict="reject", rationale="r"))
    assert validate_validation(Validation(verdict="ready_for_unlock", rationale="r"))
    assert validate_validation(Validation(verdict="continue", rationale="")) == [
        "rationale is missing"]
    ok = Validation(verdict="reject", rationale="r",
                    failure={"kind": "no_edge", "assumption": "momentum"})
    assert validate_validation(ok) == []
