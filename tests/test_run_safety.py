"""Money and unattended runs. Found by testing the real CLI, not by a failure: a bad key was
classified as an ordinary step failure (three retries, then the idea parks, and an unattended queue
would park every idea in turn); an API key in the environment makes `claude -p` bill the API
instead of the subscription; nothing bounded one idea across invocations; and a blip in the data
fetch became an approval you had to answer."""

import json

import pytest

from hermes.research.roles import ClaudeCodeRunner, RunResult, parse_result
from tests.pipeline_helpers import Project

AUTH = "Invalid API key · Fix external API key"


def _stream(msg):
    return "\n".join(json.dumps(e) for e in [
        {"type": "result", "is_error": True, "result": msg, "session_id": "s"}])


# --- classifying what went wrong ----------------------------------------------------------


@pytest.mark.parametrize("msg", [AUTH, "Please run /login", "OAuth token has expired",
                                 "authentication_error: invalid x-api-key"])
def test_an_authentication_failure_is_its_own_kind(msg):
    r = parse_result(_stream(msg), "", 1)
    assert r.reason == "auth" and not r.ok and not r.paused


@pytest.mark.parametrize("msg", ["API Error: 529 overloaded_error", "ECONNRESET", "API Error: 503",
                                 "Could not connect to api.anthropic.com", "socket hang up"])
def test_a_network_or_service_blip_is_transient(msg):
    assert parse_result(_stream(msg), "", 1).reason == "transient"


def test_the_subscription_limit_is_still_a_pause_and_wins_over_the_others():
    r = parse_result(_stream("You've hit your 5-hour limit · resets 9:10pm (Europe/Paris)"), "", 1)
    assert r.paused and r.reason == "limit"


def test_an_error_that_just_mentions_a_quota_is_an_ordinary_failure():
    r = parse_result(_stream("the data provider's daily quota is exhausted"), "", 1)
    assert not r.paused and r.reason == ""


# --- what the driver does about it ---------------------------------------------------------


@pytest.fixture
def proj(tmp_path):
    return Project(tmp_path)


def test_an_auth_failure_pauses_the_run_at_once_with_no_retries_and_nothing_parked(proj):
    idea = proj.idea()
    proj.runner.scripts[("researcher", "write_spec")] = lambda i, p: RunResult(
        ok=False, error=AUTH, reason="auth")

    summary = proj.driver.run(idea)

    assert summary.stopped == "paused" and summary.exit_code == 3
    assert "log in" in summary.detail.lower() and "/login" in summary.detail
    assert len([c for c in proj.runner.calls if c["step"] == "write_spec"]) == 1
    assert not proj.approvals.all() and proj.book.get(idea).status == "raw"


def test_a_transient_blip_is_waited_out_and_does_not_use_an_attempt(proj):
    idea = proj.idea()
    good = proj.runner.scripts[("researcher", "write_spec")]
    state = {"n": 0}

    def flaky(i, p):
        state["n"] += 1
        if state["n"] <= 2:
            return RunResult(ok=False, error="API Error: 529 overloaded_error", reason="transient")
        return good(i, p)

    proj.runner.scripts[("researcher", "write_spec")] = flaky
    summary = proj.driver.run(idea, until="write_variant")

    assert summary.stopped == "until" and state["n"] == 3
    assert proj.sleeps == [30.0, 120.0]                    # waited, twice, in order
    log = [json.loads(ln) for ln in (proj.cfg.ideas_dir / idea / "run.jsonl").read_text().splitlines()]
    assert [r["outcome"] for r in log if r["step"] == "write_spec"][:2] == ["transient", "transient"]
    assert [r["attempt"] for r in log if r["step"] == "write_spec" and r["outcome"] == "verified"] == [1]


def test_a_blip_that_does_not_clear_pauses_the_run_instead_of_stalling_the_idea(proj):
    idea = proj.idea()
    proj.runner.scripts[("researcher", "write_spec")] = lambda i, p: RunResult(
        ok=False, error="ECONNRESET", reason="transient")

    summary = proj.driver.run(idea)

    assert summary.stopped == "paused" and "network or service" in summary.detail
    assert proj.sleeps == [30.0, 120.0, 300.0] and not proj.approvals.all()


# --- the data fetch -----------------------------------------------------------------------


def test_a_failed_fetch_is_retried_with_backoff_before_it_stalls(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="fetch_data")
    state = {"n": 0}
    inner = proj.fetch

    def flaky(source, ticker, tf):
        state["n"] += 1
        if state["n"] <= 2:
            raise ConnectionError("connection reset")
        return inner(source, ticker, tf)

    proj.driver.fetcher = flaky
    proj.driver.run(idea, max_steps=1)

    assert (proj.cfg.ideas_dir / idea / "data_report.json").exists()
    assert state["n"] == 3 and proj.sleeps == [15.0, 60.0]


def test_a_fetch_that_keeps_failing_still_stalls_after_the_retries(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="fetch_data")
    proj.fetch_error = ConnectionError("down")
    summary = proj.driver.run(idea, max_steps=1)
    assert summary.stopped == "stalled" and proj.sleeps == [15.0, 60.0]


# --- the budget per idea --------------------------------------------------------------------


def test_an_idea_over_its_step_budget_parks_for_your_decision(proj):
    idea = proj.idea()
    proj.cfg.max_idea_steps = 5
    summary = proj.driver.run(idea)

    assert summary.stopped == "parked" and summary.approval
    a = proj.approvals.get(summary.approval)
    assert a.question.startswith("idea_budget") and "cap 5" in a.question


def test_an_approved_budget_extends_both_ceilings_by_one_base_amount(proj):
    idea = proj.idea()
    proj.cfg.max_idea_steps = 5
    first = proj.driver.run(idea)
    proj.approvals.answer(first.approval, "approved", "it is converging")

    second = proj.driver.run(idea)                      # a cap of 10 now

    assert second.stopped == "parked" and second.approval != first.approval
    assert "cap 10" in proj.approvals.get(second.approval).question


def test_a_token_budget_counts_what_the_log_recorded(proj):
    idea = proj.idea()
    proj.cfg.max_idea_tokens = 100
    proj.driver.run(idea, max_steps=2)                  # scripted steps record 10 tokens each
    proj.cfg.max_idea_tokens = 15
    summary = proj.driver.run(idea)
    assert summary.stopped == "parked" and "tokens" in proj.approvals.get(summary.approval).question


def test_waiting_and_pausing_are_not_steps_against_the_budget(proj):
    idea = proj.idea()
    proj.runner.scripts[("researcher", "write_spec")] = lambda i, p: RunResult(
        ok=False, error="ECONNRESET", reason="transient")
    proj.driver.run(idea)
    steps, _ = proj.driver._spent(idea)
    assert steps == 0                                   # three waits and a pause: no step was taken


# --- API credentials ------------------------------------------------------------------------


@pytest.fixture
def clean_env(monkeypatch):
    for k in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
              "HERMES_ROLE_ALLOW_API"):
        monkeypatch.delenv(k, raising=False)


def test_an_api_key_is_removed_from_the_role_session_so_it_runs_on_the_subscription(
        tmp_path, monkeypatch, clean_env):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://proxy.example")
    runner = ClaudeCodeRunner(repo=tmp_path)
    env = runner.env("quant", "abc")
    assert "ANTHROPIC_API_KEY" not in env and "ANTHROPIC_BASE_URL" not in env
    assert env["HERMES_ROLE"] == "quant"
    assert "ANTHROPIC_API_KEY" in runner.warnings()[0]
    assert "sk-ant-secret" not in " ".join(runner.warnings())        # never echo the secret


def test_it_can_be_kept_on_purpose(tmp_path, monkeypatch, clean_env):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    monkeypatch.setenv("HERMES_ROLE_ALLOW_API", "1")
    runner = ClaudeCodeRunner(repo=tmp_path)
    assert runner.env("quant", "abc")["ANTHROPIC_API_KEY"] == "sk-ant-secret"
    assert runner.warnings() == []


def test_aws_credentials_are_left_alone_because_hermes_reads_the_ctrader_token_with_them(
        tmp_path, monkeypatch, clean_env):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIA-test")
    assert ClaudeCodeRunner(repo=tmp_path).env("quant", "abc")["AWS_ACCESS_KEY_ID"] == "AKIA-test"


def test_the_driver_says_so_when_it_removes_a_credential(proj, monkeypatch, clean_env):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret")
    idea = proj.idea()
    proj.runner.warnings = lambda: ClaudeCodeRunner(repo=proj.tmp).warnings()
    proj.driver.run(idea, max_steps=1)
    log = (proj.cfg.ideas_dir / idea / "pipeline.log").read_text()
    assert "ANTHROPIC_API_KEY is set" in log and "sk-ant-secret" not in log
