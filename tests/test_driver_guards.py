"""Phase 4 steps 3–4 (acceptance 4, 5): the boundaries the driver enforces, not the prompt."""

import os

import pytest

from hermes.research.artifacts import ArtifactPermission, Validation
from hermes.research.driver import role_env
from tests.artifact_helpers import good_spec
from tests.pipeline_helpers import Project


@pytest.fixture
def proj(tmp_path):
    return Project(tmp_path)


def test_a_quant_cannot_write_the_validators_file(proj):
    idea = proj.idea()
    seen = {}

    def greedy(i, p):
        try:
            proj.store.write(i, "validation", Validation(verdict="ready_for_unlock"))
        except ArtifactPermission as e:
            seen["error"] = str(e)
        proj._write_variant(i, p)

    proj.runner.scripts[("quant", "write_variant")] = greedy
    proj.driver.run(idea, max_steps=7)

    assert "quant" in seen["error"] and proj.store.read(idea, "validation") is None


def test_the_role_environment_is_restored_after_a_step(proj):
    before = os.environ.get("HERMES_ROLE")
    with role_env("quant", "x"):
        assert os.environ["HERMES_ROLE"] == "quant" and os.environ["HERMES_IDEA"] == "x"
    assert os.environ.get("HERMES_ROLE") == before and "HERMES_IDEA" not in os.environ


def test_the_validators_verdict_is_read_only_on_disk_once_the_loop_is_done(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="reflect")                              # verdict written
    assert not os.access(proj.store.path(idea, "validation"), os.W_OK)
    with pytest.raises(ArtifactPermission, match="sealed"):
        proj.store.write(idea, "validation", proj.store.read(idea, "validation"), role="validator")


def test_a_spec_the_validator_objects_to_goes_back_to_the_researcher_then_on(proj):
    from hermes.research.spec_review import record_spec_review
    idea = proj.idea()
    reviews = []

    def review(i, p):
        reviews.append(1)
        if len(reviews) == 1:
            record_spec_review(proj.store, i, approved=False, objections=["exit is not in the idea"],
                               reviewer="v")
        else:
            record_spec_review(proj.store, i, approved=True, objections=[], reviewer="v")

    def rewrite(i, p):
        n = len([c for c in proj.runner.calls if c["step"] == "write_spec"])
        proj.store.write(i, "spec", good_spec(falsifier=f"no net excess return, take {n}"))

    proj.runner.scripts[("validator", "review_spec")] = review
    proj.runner.scripts[("researcher", "write_spec")] = rewrite
    proj.driver.run(idea, until="write_variant")

    steps = [c["step"] for c in proj.runner.calls]
    assert steps[:4] == ["write_spec", "review_spec", "write_spec", "review_spec"]
    assert "exit is not in the idea" in proj.runner.calls[2]["prompt"]


def test_two_rewrites_after_spec_objections_then_an_approval_is_parked_not_a_third(proj):
    from hermes.research.spec_review import record_spec_review
    idea = proj.idea()

    proj.runner.scripts[("validator", "review_spec")] = lambda i, p: record_spec_review(
        proj.store, i, approved=False, objections=["still wrong"], reviewer="v")
    proj.runner.scripts[("researcher", "write_spec")] = lambda i, p: proj.store.write(
        i, "spec", good_spec(falsifier=f"take {len(proj.runner.calls)}"))

    summary = proj.driver.run(idea)

    assert summary.stopped == "stalled"
    assert [c["step"] for c in proj.runner.calls].count("write_spec") == 3
    assert proj.approvals.all(idea=idea, pending_only=True)


def test_lessons_the_validator_objects_to_are_rewritten_once_then_an_approval_is_parked(proj):
    from hermes.research.artifacts import Lessons
    from hermes.research.lessons_review import record_lessons_review
    idea = proj.idea()

    proj.runner.scripts[("researcher", "reflect")] = lambda i, p: proj.store.write(
        i, "lessons", Lessons(outcome=f"take {len(proj.runner.calls)}",
                              tested={"clusters": ["c1"]},
                              failure={"kind": "no_edge", "assumption": "x"},
                              would_change_my_mind="a net edge"))
    proj.runner.scripts[("validator", "review_lessons")] = lambda i, p: record_lessons_review(
        proj.store, i, approved=False, objections=["the spread is half the loss"], reviewer="v")

    summary = proj.driver.run(idea)

    assert summary.stopped == "stalled"
    calls = [c["step"] for c in proj.runner.calls]
    assert calls.count("reflect") == 2 and calls.count("review_lessons") == 2
    assert not [i for i in proj.book.all() if i.parent == idea]      # nothing seeded
