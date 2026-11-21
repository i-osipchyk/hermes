"""Phase 4 steps 1–2 (docs/phase-4-roles-and-pipeline-plan.md §1, acceptance 1, 2, 3, 9, 10).

Seam: ``Driver.run`` with a ``ScriptedRunner`` — no agent is ever started. The scripted roles
write through the real ``ArtifactStore`` and ``IdeaBook`` guards."""

import json

import pytest

from hermes.research.artifacts import Spec
from hermes.research.driver import EXIT_PAUSED
from hermes.research.roles import RunResult
from tests.artifact_helpers import good_spec
from tests.pipeline_helpers import Project


@pytest.fixture
def proj(tmp_path):
    return Project(tmp_path)


def test_a_raw_idea_is_driven_to_validated_with_every_artifact_valid(proj):
    idea = proj.idea()

    summary = proj.driver.run(idea)

    assert summary.stopped == "parked" and summary.approval
    assert proj.approvals.get(summary.approval).kind == "forward_test"
    assert proj.book.get(idea).status == "awaiting_approval"      # parked on the forward test
    assert proj.book.get(idea).resume_status == "validated"
    for name in ("spec", "plan", "validation", "lessons"):
        assert proj.store.read(idea, name) is not None, name
    assert proj.unlocked == [f"{idea}-v1"]
    assert proj.history(idea) == [("raw", "quantified", "driver"), ("quantified", "coded", "driver"),
                                  ("coded", "testing", "driver"), ("testing", "validated", "driver"),
                                  ("validated", "awaiting_approval", "driver")]
    assert summary.exit_code == 0


def test_the_run_log_is_the_audit_trail(proj):
    idea = proj.idea()
    proj.driver.run(idea)
    rows = proj.run_log(idea)
    assert [r["step"] for r in rows if r["role"] != "driver"] == [
        "write_spec", "review_spec", "write_plan", "review_plan", "write_strategy",
        "review_code",
        "run_variants", "validate", "reflect", "review_lessons"]
    assert all({"at", "step", "role", "attempt", "outcome", "duration_s"} <= r.keys()
               for r in rows)
    assert {r["outcome"] for r in rows} == {"verified", "done", "parked"}
    assert rows[0]["session_id"] == "scripted"


def test_a_crash_resumes_without_repeating_what_finished(tmp_path):
    clean = Project(tmp_path / "clean")
    clean_idea = clean.idea()
    clean.driver.run(clean_idea)

    proj = Project(tmp_path / "crash")
    idea = proj.idea()
    scripts = proj.runner.scripts
    boom = scripts[("quant", "write_plan")]

    def crash(i, p):
        raise RuntimeError("the machine went away")

    scripts[("quant", "write_plan")] = crash
    with pytest.raises(RuntimeError):
        proj.driver.run(idea)
    assert proj.store.read(idea, "spec") is not None and proj.store.read(idea, "plan") is None

    scripts[("quant", "write_plan")] = boom
    proj.runner.calls.clear()
    summary = proj.driver.run(idea)

    assert "write_spec" not in [c["step"] for c in proj.runner.calls]     # nothing repeated
    assert summary.stopped == "parked" and proj.book.get(idea).resume_status == "validated"
    assert [h["to"] for h in proj.book.get(idea).history] == [
        h["to"] for h in clean.book.get(clean_idea).history]


def test_a_clean_exit_that_wrote_an_invalid_spec_is_retried_then_parked(proj):
    idea = proj.idea()
    proj.runner.scripts[("researcher", "write_spec")] = lambda i, p: proj.store.write(
        i, "spec", Spec(claim="only a claim"))

    summary = proj.driver.run(idea)

    calls = [c for c in proj.runner.calls if c["step"] == "write_spec"]
    assert len(calls) == 3                                            # 1 try + 2 retries
    assert "entry is missing" in calls[1]["prompt"] and "falsifier is missing" in calls[2]["prompt"]
    assert summary.stopped == "stalled" and summary.exit_code == 2
    approval = proj.approvals.get(summary.approval)
    assert approval.kind == "other" and "driver_stalled" in approval.question
    assert proj.book.get(idea).status == "awaiting_approval"
    assert proj.book.get(idea).resume_status == "raw"


def test_a_runner_that_reports_failure_is_retried_too(proj):
    idea = proj.idea()
    attempts = []

    def flaky(i, p):
        attempts.append(1)
        if len(attempts) < 2:
            return RunResult(ok=False, error="tool crashed")
        proj.store.write(i, "spec", __import__("tests.artifact_helpers",
                                                fromlist=["good_spec"]).good_spec())

    proj.runner.scripts[("researcher", "write_spec")] = flaky
    proj.driver.run(idea, max_steps=2)
    assert len(attempts) == 2 and proj.store.read(idea, "spec") is not None


# --- limits ----------------------------------------------------------------------


def test_max_steps_stops_resumably(proj):
    idea = proj.idea()
    first = proj.driver.run(idea, max_steps=3)
    assert first.stopped == "max_steps" and first.exit_code == 0 and len(first.steps) == 3
    second = proj.driver.run(idea)
    assert second.stopped == "parked" and proj.book.get(idea).resume_status == "validated"


def test_step_runs_exactly_one(proj):
    idea = proj.idea()
    summary = proj.driver.step(idea)
    assert len(summary.steps) == 1 and summary.steps[0]["step"] == "write_spec"


def test_until_stops_before_the_named_step(proj):
    idea = proj.idea()
    summary = proj.driver.run(idea, until="run_variants")
    assert summary.stopped == "until" and proj.book.get(idea).status == "testing"
    assert not proj.ledger.entries()


def test_the_token_limit_pauses_and_a_later_run_picks_up(proj):
    idea = proj.idea()
    good = proj.runner.scripts[("quant", "write_plan")]
    proj.runner.scripts[("quant", "write_plan")] = lambda i, p: RunResult(
        ok=False, paused=True, reset_at="3pm", error="usage limit reached")

    summary = proj.driver.run(idea)

    assert summary.stopped == "paused" and summary.exit_code == EXIT_PAUSED
    assert "3pm" in summary.detail
    assert proj.run_log(idea)[-1]["outcome"] == "paused"
    assert proj.store.read(idea, "spec") is not None                  # finished work is intact
    proj.runner.scripts[("quant", "write_plan")] = good
    assert proj.driver.run(idea).stopped == "parked"


def test_a_dry_run_runs_no_role_and_changes_nothing(proj):
    idea = proj.idea()
    summary = proj.driver.run(idea, dry_run=True)
    assert summary.stopped == "dry_run" and proj.runner.calls == []
    assert [s["step"] for s in summary.steps] == ["write_spec"]
    assert proj.book.get(idea).status == "raw" and proj.run_log(idea) == []

    proj.driver.run(idea, max_steps=1)                                # spec written
    assert [s["step"] for s in proj.driver.run(idea, dry_run=True).steps] == ["check_data"]
    assert proj.book.get(idea).status == "raw"                        # still nothing changed


# --- approvals do not block, and answering resumes ----------------------------------


def test_a_pending_approval_stops_the_driver_naming_it_and_answering_resumes(proj):
    idea = proj.idea()
    proj.driver.run(idea, max_steps=2)
    approval = proj.approvals.park(idea, "instrument_change", "trade EURUSD instead?",
                                   "yes, the spec says so")

    summary = proj.driver.run(idea)

    assert summary.stopped == "parked" and summary.exit_code == 0
    assert summary.approval == approval.id and "EURUSD" in summary.detail
    assert proj.runner.calls[-1]["step"] != "write_plan"

    proj.approvals.answer(approval.id, "approved", "ok")
    nxt = proj.driver.run(idea)
    assert nxt.stopped == "parked" and proj.approvals.get(nxt.approval).kind == "forward_test"
    assert proj.book.get(idea).resume_status == "validated"


def test_the_prompt_carries_the_step_and_the_context_pack(proj):
    idea = proj.idea()
    proj.driver.run(idea, max_steps=1)
    prompt = proj.runner.calls[0]["prompt"]
    assert "write_spec" in prompt and "## idea" in prompt and idea in prompt


def test_the_run_log_is_strict_json(proj):
    idea = proj.idea()
    proj.driver.run(idea, max_steps=2)
    for line in (proj.cfg.ideas_dir / idea / "run.jsonl").read_text().splitlines():
        json.loads(line, parse_constant=lambda c: pytest.fail(c))


def test_write_spec_is_sent_back_for_a_missing_link_and_the_retry_adds_it(proj):
    idea = proj.book.add("index momentum", source="book").id
    calls = []

    def write_spec(i, p):
        calls.append(p)
        proj.store.write(i, "spec", good_spec())
        if len(calls) > 1:                     # the retry carries the problem list
            proj.book.update(i, links=["https://ssrn.com/x"])

    proj.runner.scripts[("researcher", "write_spec")] = write_spec

    summary = proj.driver.run(idea, until="write_plan")

    assert summary.stopped == "until" and len(calls) == 2
    assert "no source link recorded" in calls[1] and "no source link" not in calls[0]
    assert proj.book.get(idea).status == "quantified"
    assert not [r for r in proj.run_log(idea) if r["step"] == "add_source"]


def test_a_role_that_does_not_record_a_link_is_retried_then_parked(proj):
    idea = proj.book.add("index momentum", source="book").id
    proj.runner.scripts[("researcher", "write_spec")] = lambda i, p: proj.store.write(
        i, "spec", good_spec())

    summary = proj.driver.run(idea)

    assert summary.stopped == "stalled" and "link" in summary.detail


# --- the data check between the spec and `quantified` -------------------------------


def test_the_data_check_runs_between_the_spec_and_quantified_and_is_recorded(proj):
    idea = proj.idea()
    summary = proj.driver.run(idea, until="write_plan")
    assert summary.stopped == "until"
    assert [r["step"] for r in proj.run_log(idea) if r["role"] == "driver"] == [
        "check_data", "fetch_data", "check_window", "mark_quantified"]
    saved = json.loads((proj.cfg.ideas_dir / idea / "data_check.json").read_text())
    assert saved["verdict"] == "ok" and saved["rows"][0]["state"] == "cached"


def test_missing_credentials_park_an_owner_approval_and_answering_rechecks(proj):
    idea = proj.idea()
    proj.data_verdict = "owner_action"

    summary = proj.driver.run(idea)

    assert summary.stopped == "parked" and summary.approval
    approval = proj.approvals.get(summary.approval)
    assert approval.kind == "other" and "needs_credentials" in approval.question
    assert proj.book.get(idea).status == "awaiting_approval"

    proj.data_verdict = "ok"                                  # the owner fixed the environment
    proj.approvals.answer(summary.approval, "approved", "credentials set")
    assert proj.book.get(idea).status == "raw"
    assert proj.driver.run(idea, until="write_plan").stopped == "until"
    assert proj.book.get(idea).status == "quantified"


def test_a_still_missing_credential_parks_again_instead_of_slipping_through(proj):
    idea = proj.idea()
    proj.data_verdict = "owner_action"
    first = proj.driver.run(idea)
    proj.approvals.answer(first.approval, "approved", "i think i set them")

    second = proj.driver.run(idea)

    assert second.stopped == "parked" and second.approval != first.approval


def test_missing_capability_sends_the_idea_to_the_developer_with_the_gap_named(proj):
    idea = proj.idea()
    proj.data_verdict = "needs_infra"

    proj.driver.run(idea, max_steps=2)

    got = proj.book.get(idea)
    assert got.status == "needs_infra"
    assert got.failure["kind"] == "infra" and "unavailable" in got.failure["detail"]
    assert proj.driver.next(idea).role == "developer"


# --- the analysis the verdict rests on is run before it is read ---------------------


def test_validate_measures_the_candidate_before_filling_the_recommendation(proj):
    idea = proj.idea()
    order = []
    inner = proj.analyze
    proj.driver.analyzer = lambda i, k: (order.append("analyze"), inner(i, k))
    filler = proj.driver.filler
    proj.driver.filler = lambda i, d: (order.append("fill"), filler(i, d))[1]

    proj.driver.run(idea)

    assert order == ["analyze", "fill"]
    assert proj.analyzed and proj.analyzed[0][0] == idea
    assert proj.analyzed[0][1] in {f"{idea}-v0", f"{idea}-v1", f"{idea}-v2"}      # a cluster representative


def test_nothing_is_analysed_when_the_stored_analysis_already_covers_the_axes(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="validate")
    key = proj.driver.next(idea) and f"{idea}-v1"
    d = proj.ledger.path / key
    axes = [{"axis": a, "ran": True, "note": "", "data": {}, "error": None}
            for a in ("validation", "deflation", "null", "costs")]
    (d / "analysis.json").write_text(json.dumps({"run_key": key, "axes": axes}))
    # whichever cluster is the candidate, the other one is analysed; cover both
    for other in (f"{idea}-v0", f"{idea}-v2"):
        (proj.ledger.path / other / "analysis.json").write_text(json.dumps(
            {"run_key": other, "axes": axes}))

    proj.driver.run(idea)

    assert proj.analyzed == []


def test_a_failing_analysis_stalls_the_step_rather_than_filling_on_nothing(proj):
    idea = proj.idea()

    def boom(i, k):
        raise RuntimeError("analyze failed (exit 1)")

    proj.driver.analyzer = boom
    summary = proj.driver.run(idea)

    assert summary.stopped == "stalled" and "analy" in summary.detail


def test_a_role_step_is_told_which_inbox_file_to_write(proj):
    idea = proj.idea()
    proj.driver.run(idea, max_steps=1)
    prompt = proj.runner.calls[0]["prompt"]
    path = proj.cfg.ideas_dir / idea / "inbox" / "spec.json"
    assert f"Write {path}" in prompt and "Write tool" in prompt


def test_a_step_with_no_inbox_file_is_not_told_to_write_one(proj):
    idea = proj.idea()
    proj.driver.run(idea)
    quant = [c for c in proj.runner.calls if c["step"] == "write_strategy"]
    assert quant and "inbox" not in quant[0]["prompt"]


def test_a_stale_inbox_file_is_removed_before_the_step_so_it_is_never_committed(proj):
    idea = proj.idea()
    stale = proj.cfg.ideas_dir / idea / "inbox" / "spec.json"
    stale.parent.mkdir(parents=True)
    stale.write_text('{"claim": "left over from an earlier session"}')
    seen = {}
    real = proj.runner.scripts[("researcher", "write_spec")]

    def script(i, p):
        seen["stale_present"] = stale.exists()
        return real(i, p)

    proj.runner.scripts[("researcher", "write_spec")] = script
    proj.driver.run(idea, max_steps=1)
    assert seen["stale_present"] is False


# --- the full fetch and the window check, before the idea is quantified --------------


def test_history_too_short_for_a_holdout_rejects_the_idea_before_a_quant_is_spent(proj):
    idea = proj.idea()
    proj.fetch_row = {**proj.fetch_row, "holdout_start": None}

    summary = proj.driver.run(idea)

    got = proj.book.get(idea)
    assert got.status == "rejected" and got.failure["kind"] == "data_limit"
    assert "XAUUSD 1h" in got.verdict and "holdout" in got.verdict
    assert not [c for c in proj.runner.calls if c["role"] == "quant"]
    assert summary.stopped != "stalled"


def test_a_window_the_data_cannot_cover_goes_back_to_the_researcher_once_then_passes(proj):
    idea = proj.idea()
    proj.fetch_row = {**proj.fetch_row, "first": "2013-05-01T00:00:00+00:00"}
    rewrites = []

    def write_spec(i, prompt):
        rewrites.append(prompt)
        window = {"start": "2014-01-01", "end": "2024-01-01"} if len(rewrites) > 1 else None
        proj.store.write(i, "spec", good_spec(**({"window": window} if window else {})))

    proj.runner.scripts[("researcher", "write_spec")] = write_spec

    proj.driver.run(idea, until="write_plan")

    assert len(rewrites) == 2
    assert "data starts 2013-05-01" in rewrites[1]
    assert proj.book.get(idea).status == "quantified"


def test_a_researcher_who_leaves_the_mismatched_window_alone_stalls(proj):
    idea = proj.idea()
    proj.fetch_row = {**proj.fetch_row, "first": "2013-05-01T00:00:00+00:00"}

    summary = proj.driver.run(idea, until="write_plan")

    assert summary.stopped == "stalled" and "window" in summary.detail
