"""Phase 4 step 3: role definitions and the real runner's launch/parse, with no agent started."""

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest

from hermes.research.roles import (
    ROLE_NAMES,
    STEP_ROLE,
    ClaudeCodeRunner,
    load_role,
    parse_result,
)


@pytest.mark.parametrize("role", ROLE_NAMES)
def test_every_role_definition_loads(role):
    rd = load_role(role)
    assert rd.role == role and rd.model in ("opus", "sonnet", "haiku") and rd.prompt


def test_the_models_are_the_agreed_split():
    assert {r: load_role(r).model for r in ROLE_NAMES} == {
        "researcher": "opus", "quant": "sonnet", "validator": "opus", "developer": "sonnet",
        "mechanical": "haiku"}


def test_the_quant_cannot_read_verdicts():
    assert any("validation" in t for t in load_role("quant").tools_deny)


@pytest.mark.parametrize("role", ["researcher", "quant", "validator"])
def test_the_roles_that_hand_over_artifacts_may_write_files_and_the_hook_gates_where(role):
    """``Write`` and ``Edit`` are allowed and not denied; the PreToolUse hook (inbox.check_path)
    is what restricts the path, because acceptEdits would auto-approve any path in the repo."""
    rd = load_role(role)
    assert {"Write", "Edit"} <= set(rd.tools_allow)
    assert not {"Write", "Edit"} & set(rd.tools_deny)


@pytest.mark.parametrize("role", ["developer", "mechanical"])
def test_the_other_roles_get_no_inbox_route(role):
    assert role not in __import__("hermes.research.roles", fromlist=["INBOX_ROLES"]).INBOX_ROLES


@pytest.mark.parametrize("role", ["researcher", "quant", "validator"])
def test_the_prompts_no_longer_teach_toml_or_heredocs(role):
    prompt = load_role(role).prompt
    assert "TOML" not in prompt and "heredoc" not in prompt and "--file -" not in prompt
    assert "inbox" in prompt


@pytest.mark.parametrize("role", ["researcher", "quant", "validator"])
def test_no_agent_commits_an_artifact_through_the_cli_any_more(role):
    """`pipeline write`, `approve-plan`, `amend-plan` and `review-code` are the owner's and the
    tests'; an agent's artifacts go through the inbox, where the hook checks them."""
    rd = load_role(role)
    for sub in ("pipeline write", "pipeline approve-plan", "pipeline amend-plan",
                "pipeline review-code"):
        for prefix in ("hermes", ".venv/bin/hermes"):
            assert f"Bash({prefix} {sub}:*)" not in rd.tools_allow, (role, sub)
            assert f"Bash({prefix} {sub}:*)" in rd.tools_deny, (role, sub)


def _cmds(prefixes, subs):
    return [f"Bash({p} {x}:*)" for p in prefixes for x in subs]


def test_only_the_developer_may_run_arbitrary_python():
    """Python in a role's shell is every guard bypassed at once: bars, ideas.json, verdicts."""
    for role in ROLE_NAMES:
        rd = load_role(role)
        has_python = any("python" in t or t == "Bash" for t in rd.tools_allow)
        assert has_python == (role == "developer"), role


def test_the_validator_may_read_and_judge_but_not_run_trials():
    v = load_role("validator")
    assert "Bash(hermes:*)" not in v.tools_allow and "Bash(.venv/bin/hermes:*)" not in v.tools_allow
    for sub in ("runs", "show", "analyze", "trials", "pipeline context", "pipeline validate",
                "pipeline schema"):
        assert f"Bash(hermes {sub}:*)" in v.tools_allow, sub
    for sub in ("run", "holdout", "ideas set"):
        assert f"Bash(hermes {sub}:*)" in v.tools_deny, sub
        assert f"Bash(.venv/bin/hermes {sub}:*)" in v.tools_deny, sub


def test_only_the_validator_writes_a_code_review_and_it_does_so_through_the_inbox():
    from hermes.research.inbox import spec_for

    assert spec_for("validator", "review_code").artifact == "code_review"
    assert spec_for("quant", "fix_strategy") is None and spec_for("researcher", "review_code") is None
    for role in ("quant", "researcher"):
        assert "Bash(hermes pipeline review-code:*)" in load_role(role).tools_deny, role
        assert "Bash(.venv/bin/hermes pipeline review-code:*)" in load_role(role).tools_deny, role


def test_the_decisions_that_belong_to_other_roles_are_denied_by_name():
    q, r = load_role("quant"), load_role("researcher")
    for sub in ("holdout", "pipeline approve-plan", "pipeline answer", "pipeline validate"):
        assert f"Bash(hermes {sub}:*)" in q.tools_deny, sub
    for sub in ("run", "holdout", "pipeline approve-plan", "pipeline answer"):
        assert f"Bash(hermes {sub}:*)" in r.tools_deny, sub


def test_the_developer_never_pushes():
    assert "Bash(git push:*)" in load_role("developer").tools_deny


def test_every_step_has_a_role_that_exists():
    assert set(STEP_ROLE.values()) <= set(ROLE_NAMES)


def test_a_role_file_with_the_wrong_name_is_rejected(tmp_path):
    (tmp_path / "quant.md").write_text('---\nrole: researcher\nmodel: opus\n---\nbody')
    with pytest.raises(ValueError, match="frontmatter role"):
        load_role("quant", tmp_path)


def test_the_command_sets_model_tools_system_prompt_and_session():
    runner = ClaudeCodeRunner()
    cmd = runner.command(load_role("validator"), "do it", "sid-1")
    assert cmd[:3] == ["claude", "-p", "do it"]
    assert cmd[cmd.index("--model") + 1] == "opus"
    assert "--output-format" in cmd and cmd[cmd.index("--session-id") + 1] == "sid-1"
    assert "--append-system-prompt" in cmd and "--allowedTools" in cmd
    assert cmd[cmd.index("--disallowedTools") + 1] == "NotebookEdit"


def test_the_subprocess_environment_carries_the_role_and_the_idea():
    env = ClaudeCodeRunner().env("quant", "abc123")
    assert (env["HERMES_ROLE"], env["HERMES_IDEA"], env["HERMES_RESEARCH"]) == (
        "quant", "abc123", "1")


def test_a_clean_result_is_parsed_with_tokens_and_session():
    out = json.dumps({"result": "done", "is_error": False, "session_id": "s9",
                      "usage": {"input_tokens": 10, "output_tokens": 5,
                                "cache_read_input_tokens": 100}})
    r = parse_result(out, "", 0, "opus")
    assert r.ok and r.tokens == 115 and r.session_id == "s9" and not r.paused


def test_a_usage_limit_is_a_pause_with_the_reset_time():
    out = json.dumps({"result": "Claude usage limit reached. Your limit resets at 3pm (Europe/Kyiv).",
                      "is_error": True})
    r = parse_result(out, "", 1)
    assert r.paused and not r.ok and r.reset_at.startswith("3pm")


def test_the_real_subscription_limit_message_is_a_pause(tmp_path):
    """Seen live (2026-11-17): "You've hit your 5-hour limit · resets 9:10pm (Europe/Paris)".
    It matched none of the patterns guessed beforehand, so the run retried three times and parked
    a stall approval instead of pausing."""
    msg = "You've hit your 5-hour limit · resets 9:10pm (Europe/Paris)"
    stream = "\n".join(json.dumps(e) for e in [
        {"type": "assistant", "message": {"content": [{"type": "text", "text": msg}]}},
        {"type": "result", "is_error": True, "result": msg, "session_id": "s"}])
    r = parse_result(stream, "", 1, "sonnet")
    assert r.paused and not r.ok
    assert r.reset_at == "9:10pm (Europe/Paris)"


def test_other_phrasings_of_the_weekly_and_session_limits_pause_too():
    for msg in ("You've hit your weekly limit · resets Mon 9:00am",
                "Claude AI usage limit reached|1731873600",
                "5-hour limit reached ∙ resets 3pm"):
        assert parse_result(json.dumps({"result": msg, "is_error": True}), "", 1).paused, msg


def test_an_error_that_merely_mentions_a_limit_of_something_else_is_not_a_pause():
    r = parse_result(json.dumps({"result": "the spread limit order was rejected",
                                 "is_error": True}), "", 1)
    assert not r.paused


def test_an_ordinary_error_is_a_failure_not_a_pause():
    r = parse_result(json.dumps({"result": "tool exploded", "is_error": True}), "", 1)
    assert not r.ok and not r.paused and "tool exploded" in r.error


def test_unparseable_output_with_a_nonzero_exit_is_a_failure():
    r = parse_result("garbage", "boom", 2)
    assert not r.ok and not r.paused


def test_run_launches_in_the_cwd_with_the_role_env_and_reports_the_result():
    seen = {}

    def fake(cmd, **kw):
        seen.update(cmd=cmd, **kw)
        return SimpleNamespace(stdout=json.dumps({"result": "ok", "session_id": "zz"}),
                               stderr="", returncode=0)

    r = ClaudeCodeRunner(runner=fake).run("quant", "i1", "write_plan", "prompt", cwd="/work")
    assert r.ok and r.session_id == "zz" and r.model == "sonnet"
    assert seen["cwd"] == "/work" and seen["env"]["HERMES_ROLE"] == "quant"
    assert seen["capture_output"] is True


def test_a_timeout_and_a_missing_cli_are_failures_not_crashes():
    def slow(cmd, **kw):
        raise subprocess.TimeoutExpired(cmd, 1)

    def missing(cmd, **kw):
        raise FileNotFoundError("claude")

    assert "timed out" in ClaudeCodeRunner(runner=slow).run("quant", "i", "s", "p").error
    assert "not installed" in ClaudeCodeRunner(runner=missing).run("quant", "i", "s", "p").error


# --- the inbox hooks (docs/agent-changes-plan.md §10c) ---------------------------------


def _launch(tmp_path, role, step="write_spec", **kw):
    """Run a role through a stand-in for ``claude``; return the command, its env and the settings
    file as it was while the session ran."""
    seen = {}

    def fake(cmd, **k):
        seen["cmd"], seen["env"] = cmd, k["env"]
        if "--settings" in cmd:
            seen["settings"] = json.loads(Path(cmd[cmd.index("--settings") + 1]).read_text())
        return SimpleNamespace(stdout="", stderr="", returncode=0)

    ClaudeCodeRunner(repo=tmp_path, runner=fake, **kw).run(role, "i1", step, "p")
    return seen


def test_the_runner_tells_the_hooks_which_step_this_is(tmp_path):
    assert _launch(tmp_path, "researcher", "write_spec")["env"]["HERMES_STEP"] == "write_spec"


@pytest.mark.parametrize("role", ["researcher", "quant", "validator"])
def test_an_inbox_role_session_runs_with_both_hooks_from_its_own_settings_file(tmp_path, role):
    seen = _launch(tmp_path, role)
    hooks = seen["settings"]["hooks"]
    for event, phase in (("PreToolUse", "pre"), ("PostToolUse", "post")):
        (entry,) = hooks[event]
        assert entry["matcher"] == "Write|Edit|MultiEdit"
        cmd = entry["hooks"][0]["command"]
        assert f"pipeline hook {phase}" in cmd and str(tmp_path / ".venv" / "bin" / "hermes") in cmd


def test_the_hooks_are_told_where_the_artifacts_live(tmp_path):
    seen = _launch(tmp_path, "quant", ideas_dir=tmp_path / "ids", ideas_file=tmp_path / "ids.json",
                   runs_dir=tmp_path / "rn", strategies_dir=tmp_path / "st")
    cmd = seen["settings"]["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
    for part in (f"--ideas-dir {tmp_path / 'ids'}", f"--ideas-file {tmp_path / 'ids.json'}",
                 f"--runs-dir {tmp_path / 'rn'}", f"--dir {tmp_path / 'st'}"):
        assert part in cmd


@pytest.mark.parametrize("role", ["developer", "mechanical"])
def test_a_role_that_does_not_hand_over_artifacts_has_no_hooks(tmp_path, role):
    assert "--settings" not in _launch(tmp_path, role)["cmd"]


def test_pipeline_run_points_the_runner_hooks_at_its_own_paths(tmp_path):
    from hermes import cli
    from hermes.research.driver import DriverConfig

    runner = ClaudeCodeRunner(repo=tmp_path)
    cfg = DriverConfig(ideas_file=tmp_path / "a.json", ideas_dir=tmp_path / "b",
                       runs_dir=tmp_path / "c", strategies_dir=tmp_path / "d")
    assert cli._aim_hooks(runner, cfg) is runner
    assert (runner.ideas_file, runner.ideas_dir, runner.runs_dir, runner.strategies_dir) == (
        tmp_path / "a.json", tmp_path / "b", tmp_path / "c", tmp_path / "d")


def test_a_scripted_runner_is_left_alone(tmp_path):
    from hermes import cli

    scripted = object()
    assert cli._aim_hooks(scripted, None) is scripted
