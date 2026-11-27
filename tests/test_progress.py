"""You can see what the workflow is doing: a timestamped line per step, retry and verification
problem, and — inside the long agent steps — each tool the agent calls and each thing the
permission guard refuses. The same lines go to `research/ideas/<id>/pipeline.log`, so a second
terminal can `tail -f` it. (The first live run had no output for minutes, and then failed on a
permission refusal that would have been visible at once.)"""

import io
import json
import subprocess
import sys
import threading

import pytest

from hermes.cli import main
from hermes.research.progress import Progress, describe_event
from hermes.research.roles import ClaudeCodeRunner, parse_result
from tests.pipeline_helpers import Project


def _assistant(*blocks):
    return {"type": "assistant", "message": {"content": list(blocks)}}


def _tool(name, **inp):
    return _assistant({"type": "tool_use", "name": name, "input": inp})


# --- what an agent event says -----------------------------------------------------------


def test_a_shell_command_is_shown_as_the_command():
    assert describe_event(_tool("Bash", command="hermes pipeline schema spec\nsecond line")) == [
        "Bash  hermes pipeline schema spec"]


def test_file_and_web_tools_show_their_target():
    assert describe_event(_tool("Read", file_path="/a/b.py")) == ["Read  /a/b.py"]
    assert describe_event(_tool("WebSearch", query="market intraday momentum")) == [
        "WebSearch  market intraday momentum"]
    assert describe_event(_tool("WebFetch", url="https://ssrn.com/x")) == [
        "WebFetch  https://ssrn.com/x"]
    assert describe_event(_tool("Grep", pattern="US500")) == ["Grep  US500"]


def test_a_long_command_is_cut_and_a_heredoc_shows_only_its_first_line():
    long = "echo " + "x" * 400
    assert len(describe_event(_tool("Bash", command=long))[0]) <= 175


def test_what_the_agent_says_is_shown_briefly():
    out = describe_event(_assistant({"type": "text", "text": "The guard still trips.\nMore detail"}))
    assert out == ['says  "The guard still trips."']


def test_a_refused_tool_call_is_a_warning_not_silence():
    ev = {"type": "user", "message": {"content": [{
        "type": "tool_result", "is_error": True,
        "content": "Contains brace with quote character (expansion obfuscation)"}]}}
    assert describe_event(ev) == ["⚠ Contains brace with quote character (expansion obfuscation)"]


def test_a_successful_result_and_internal_events_say_nothing():
    ok = {"type": "user", "message": {"content": [{"type": "tool_result", "is_error": False,
                                                   "content": "hello"}]}}
    assert describe_event(ok) == []
    for ev in ({"type": "system", "subtype": "init"}, {"type": "system", "subtype":
               "thinking_tokens"}, {"type": "rate_limit_event"}, {"type": "result"},
               {"type": "assistant", "message": "not a dict"}):
        assert describe_event(ev) == []


# --- the sink ---------------------------------------------------------------------------


def test_lines_go_to_the_stream_and_to_the_ideas_log(tmp_path):
    out = io.StringIO()
    p = Progress(tmp_path, stream=out)
    p.emit("abc", "▶ write_spec")
    p.emit("abc", "✔ done", indent=2)
    shown = out.getvalue().splitlines()
    assert shown[0].endswith("▶ write_spec") and shown[1].endswith("  ✔ done")
    assert len(shown[0].split()[0]) == 8                       # HH:MM:SS
    logged = (tmp_path / "abc" / "pipeline.log").read_text().splitlines()
    assert logged[0].endswith("▶ write_spec") and logged[0].count("-") >= 2   # a dated line


def test_without_a_stream_it_only_logs(tmp_path, capsys):
    Progress(tmp_path, stream=None).emit("abc", "quiet")
    assert capsys.readouterr().err == "" and (tmp_path / "abc" / "pipeline.log").exists()


# --- the runner streams events ----------------------------------------------------------

_STREAM = "\n".join(json.dumps(e) for e in [
    {"type": "system", "subtype": "init"},
    {"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Bash",
                                                   "input": {"command": "hermes pipeline status"}}]}},
    {"type": "result", "subtype": "success", "is_error": False, "result": "done",
     "session_id": "s1", "num_turns": 3, "permission_denials": [{"tool_name": "Bash"}],
     "usage": {"input_tokens": 10, "output_tokens": 5, "cache_read_input_tokens": 100}},
])


def test_a_stream_of_events_is_parsed_from_its_result_line():
    r = parse_result(_STREAM, "", 0, "opus")
    assert r.ok and r.tokens == 115 and r.session_id == "s1"
    assert r.turns == 3 and r.denials == 1


def test_a_usage_limit_inside_a_stream_is_still_a_pause():
    lines = _STREAM.splitlines()[:-1] + [json.dumps({
        "type": "result", "is_error": True,
        "result": "Claude usage limit reached. Your limit resets at 3pm."})]
    r = parse_result("\n".join(lines), "", 1)
    assert r.paused and r.reset_at.startswith("3pm")


def test_the_command_asks_for_a_stream_of_events():
    cmd = ClaudeCodeRunner().command(
        __import__("hermes.research.roles", fromlist=["load_role"]).load_role("quant"), "p", "sid")
    assert cmd[cmd.index("--output-format") + 1] == "stream-json" and "--verbose" in cmd


def test_an_injected_runner_still_works_and_its_events_are_forwarded():
    seen = []

    def fake(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, stdout=_STREAM, stderr="")

    r = ClaudeCodeRunner(runner=fake).run("quant", "i1", "s", "p", on_event=seen.append)
    assert r.ok and r.session_id == "s1"
    assert [e["type"] for e in seen] == ["system", "assistant", "result"]


def test_the_real_streaming_path_forwards_events_as_they_arrive(tmp_path):
    """A stand-in `claude` that prints events with a pause between them: the first must reach
    the callback before the process has finished."""
    script = tmp_path / "fake_claude.py"
    script.write_text(
        "import json, sys, time\n"
        "print(json.dumps({'type':'assistant','message':{'content':[{'type':'tool_use',"
        "'name':'Bash','input':{'command':'first'}}]}}), flush=True)\n"
        "time.sleep(0.6)\n"
        "print(json.dumps({'type':'result','is_error':False,'result':'ok','session_id':'z',"
        "'usage':{'input_tokens':1,'output_tokens':1}}), flush=True)\n")
    first_seen_at, done_at = [], []
    runner = ClaudeCodeRunner(repo=tmp_path)
    runner._argv = lambda cmd: [sys.executable, str(script)]
    import time
    t0 = time.monotonic()
    r = runner.run("quant", "i", "s", "p",
                   on_event=lambda e: first_seen_at.append(time.monotonic() - t0)
                   if e["type"] == "assistant" else None)
    done_at.append(time.monotonic() - t0)
    assert r.ok and r.session_id == "z"
    assert first_seen_at and first_seen_at[0] < done_at[0] - 0.3     # streamed, not buffered


def test_a_timeout_kills_the_streaming_process_and_reports_it(tmp_path, monkeypatch):
    script = tmp_path / "slow.py"
    script.write_text("import time\ntime.sleep(30)\n")
    runner = ClaudeCodeRunner(repo=tmp_path, timeout_s=0.5)
    runner._argv = lambda cmd: [sys.executable, str(script)]
    r = runner.run("quant", "i", "s", "p")
    assert not r.ok and "timed out" in r.error
    assert threading.active_count() < 20


# --- the driver narrates ----------------------------------------------------------------


@pytest.fixture
def proj(tmp_path):
    return Project(tmp_path)


def _log(proj, idea):
    return (proj.cfg.ideas_dir / idea / "pipeline.log").read_text()


def test_every_step_is_announced_with_its_role_and_outcome(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="run_and_measure")
    log = _log(proj, idea)
    for needle in ("write_spec", "researcher", "write_variant", "review_code", "fetch_data",
                   "mark_quantified", "verified"):
        assert needle in log, needle


def test_a_failed_verification_shows_each_problem_and_the_retry(proj):
    idea = proj.idea()
    proj.runner.scripts[("researcher", "write_spec")] = lambda i, p: None      # writes nothing
    proj.driver.run(idea)
    log = _log(proj, idea)
    assert "attempt 1/3" in log and "attempt 3/3" in log
    assert "spec.json was not written" in log and "stalled" in log


def test_agent_activity_is_narrated_as_it_happens(proj):
    idea = proj.idea()
    inner = proj.runner.scripts[("researcher", "write_spec")]

    def run(role, i, step, prompt, *, cwd=None, on_event=None):
        if on_event:
            on_event(_tool("Bash", command="hermes pipeline schema spec"))
            on_event({"type": "user", "message": {"content": [{
                "type": "tool_result", "is_error": True, "content": "blocked by the guard"}]}})
        return orig(role, i, step, prompt, cwd=cwd)

    orig = proj.runner.run
    proj.runner.run = run
    proj.driver.run(idea, max_steps=1)
    log = _log(proj, idea)
    assert "Bash  hermes pipeline schema spec" in log and "⚠ blocked by the guard" in log
    assert inner is not None


def test_a_park_a_pause_and_the_end_are_narrated(proj):
    idea = proj.idea()
    proj.data_verdict = "owner_action"
    proj.driver.run(idea)
    log = _log(proj, idea)
    assert "parked" in log.lower() and "needs_credentials" in log


# --- the CLI ----------------------------------------------------------------------------


def test_the_cli_shows_progress_on_stderr_and_keeps_stdout_clean(proj, capsys, monkeypatch):
    from hermes import cli

    monkeypatch.setattr(cli, "_make_runner", lambda: proj.runner)
    idea = proj.idea()
    argv = ["pipeline", "run", idea, "--max-steps", "1", "--json",
            "--ideas-file", str(proj.cfg.ideas_file), "--ideas-dir", str(proj.cfg.ideas_dir),
            "--approvals-file", str(proj.cfg.approvals_file), "--dir", str(proj.cfg.strategies_dir),
            "--runs-dir", str(proj.cfg.runs_dir)]
    main(argv)
    out = capsys.readouterr()
    json.loads(out.out)                                        # stdout is still one document
    assert "write_spec" in out.err

    main([*argv, "--quiet"])
    assert capsys.readouterr().err == ""


def test_the_log_command_prints_the_tail(proj, capsys):
    idea = proj.idea()
    proj.driver.run(idea, max_steps=2)
    code = main(["pipeline", "log", idea, "-n", "3", "--ideas-file", str(proj.cfg.ideas_file),
                 "--ideas-dir", str(proj.cfg.ideas_dir),
                 "--approvals-file", str(proj.cfg.approvals_file)])
    shown = capsys.readouterr().out.strip().splitlines()
    assert code == 0 and 1 <= len(shown) <= 3


# --- how much of the agent is shown (ADR-0021) --------------------------------------------


def _thinking(text):
    return _assistant({"type": "thinking", "thinking": text})


def _result(content, is_error=False):
    return {"type": "user", "message": {"content": [{
        "type": "tool_result", "content": content, "is_error": is_error}]}}


def test_brief_is_unchanged_and_hides_thinking_and_results():
    assert describe_event(_thinking("pondering")) == []
    assert describe_event(_result("42 rows")) == []
    out = describe_event(_assistant({"type": "text", "text": "line one\nline two"}))
    assert out == ['says  "line one"']


def test_normal_shows_thinking_and_the_whole_of_what_the_agent_says():
    assert describe_event(_thinking("first\nsecond"), "normal") == ["💭  first", "    second"]
    out = describe_event(_assistant({"type": "text", "text": "line one\nline two"}), "normal")
    assert out == ["says  line one", "      line two"]


def test_normal_shows_the_head_of_a_result_and_full_shows_all_of_it():
    body = "\n".join(f"row {i}" for i in range(10))
    normal = describe_event(_result(body), "normal")
    assert normal[0] == "→  row 0" and normal[-1].strip() == "… 6 more line(s)"
    assert len(describe_event(_result(body), "full")) == 10


def test_normal_cuts_a_huge_block_and_full_does_not():
    text = "x" * 5000
    assert len(describe_event(_thinking(text), "normal")[0]) < 1600
    assert len(describe_event(_thinking(text), "full")[0]) > 5000


def test_progress_logs_what_its_detail_level_shows(tmp_path):
    p = Progress(tmp_path, detail="normal")
    p.activity("i1", _thinking("the guard keeps tripping"))
    assert "💭  the guard keeps tripping" in p.log_path("i1").read_text()
    with pytest.raises(ValueError):
        Progress(tmp_path, detail="loud")
