"""The record of a step (ADR-0021): the exact prompt and every stream event, per attempt, in
the idea's folder, with secrets masked, linked from ``run.jsonl`` and readable with
``hermes pipeline trace``. Observability never fails a step."""

from __future__ import annotations

import json

from hermes import cli
from hermes.research.driver import ScriptedRunner
from hermes.research.transcripts import (
    MASK,
    TranscriptSink,
    read_transcript,
    redact,
    secret_values,
)
from tests.test_pipeline_driver_cli import _pipeline, _scripted, lab  # noqa: F401


def _assistant(*blocks):
    return {"type": "assistant", "message": {"content": list(blocks)}}


class Narrating(ScriptedRunner):
    """A scripted role that also emits stream events, as a real session would."""

    def __init__(self, scripts, events):
        super().__init__(scripts)
        self.events = events

    def run(self, role, idea, step, prompt, *, cwd=None, on_event=None):
        for ev in self.events:
            if on_event:
                on_event(ev)
        return super().run(role, idea, step, prompt, cwd=cwd, on_event=on_event)


# --- redaction ------------------------------------------------------------------------------


def test_credential_looking_env_values_and_dotenv_are_masked(tmp_path):
    dotenv = tmp_path / ".env"
    dotenv.write_text("TIINGO_API_KEY=tiingo-secret-123\n# NOTE=ignored-value-xyz\nLOG=short\n")
    secrets = secret_values({"POLYGON_API_KEY": "poly-secret-456", "PATH": "/usr/bin:/bin"}, dotenv)

    text = "keys: tiingo-secret-123 and poly-secret-456 on /usr/bin:/bin, ignored-value-xyz"
    out = redact(text, secrets)

    assert "tiingo-secret-123" not in out and "poly-secret-456" not in out
    assert "/usr/bin:/bin" in out and "ignored-value-xyz" in out      # not credentials


def test_token_shapes_are_masked_without_knowing_the_value():
    out = redact("Authorization: Bearer abcdefghijklmnopqrstuvwx and sk-abcdefghijklmnop1234", [])
    assert out.count(MASK) == 2


# --- the sink ---------------------------------------------------------------------------------


def test_sink_writes_header_then_events_masked(tmp_path):
    sink = TranscriptSink(tmp_path / "t" / "001-x-a1.jsonl", secrets=["hunter2hunter2"])
    sink.header(prompt="use hunter2hunter2")
    sink.event({"type": "assistant", "text": "hunter2hunter2"})
    sink.close()

    rows = list(read_transcript(tmp_path / "t" / "001-x-a1.jsonl"))
    assert rows[0]["type"] == "hermes_header" and MASK in rows[0]["prompt"]
    assert "hunter2hunter2" not in json.dumps(rows)


def test_sink_failure_warns_once_and_never_raises(tmp_path):
    blocker = tmp_path / "t"
    blocker.write_text("a file where the folder should be")
    warned = []
    sink = TranscriptSink(blocker / "001.jsonl", warn=warned.append)

    sink.header(prompt="p")
    sink.event({"type": "x"})
    sink.close()

    assert len(warned) == 1


def test_numbering_continues_across_attempts(tmp_path):
    first = TranscriptSink.next_path(tmp_path, "i1", "write_spec", 1)
    first.parent.mkdir(parents=True)
    first.write_text("")
    assert first.name == "001-write_spec-a1.jsonl"
    assert TranscriptSink.next_path(tmp_path, "i1", "write_spec", 2).name == "002-write_spec-a2.jsonl"


# --- through the driver and the CLI -------------------------------------------------------------


def _run_one_step(lab, capsys, monkeypatch, events):  # noqa: F811
    idea = lab.book.add("x", source="discretionary").id
    _scripted(lab, monkeypatch)
    inner = cli._make_runner()
    narrating = Narrating(inner.scripts, events)
    monkeypatch.setattr(cli, "_make_runner", lambda: narrating)
    code, _, _ = _pipeline(lab, capsys, "step", idea)
    assert code == 0
    return idea


def test_a_step_leaves_its_prompt_and_events_and_run_jsonl_points_at_them(lab, capsys, monkeypatch):  # noqa: F811
    events = [_assistant({"type": "thinking", "thinking": "weigh the window"}),
              _assistant({"type": "text", "text": "spec written"})]
    idea = _run_one_step(lab, capsys, monkeypatch, events)

    files = sorted((lab.tmp / "ideas" / idea / "transcripts").glob("*.jsonl"))
    assert [f.name for f in files] == ["001-write_spec-a1.jsonl"]
    rows = list(read_transcript(files[0]))
    assert rows[0]["type"] == "hermes_header" and rows[0]["role"] == "researcher"
    assert "write_spec" in rows[0]["prompt"] and rows[0]["role_hash"]
    assert rows[1:] == events

    run_rows = [json.loads(ln) for ln in
                (lab.tmp / "ideas" / idea / "run.jsonl").read_text().splitlines()]
    assert run_rows[-1]["transcript"] == f"{idea}/transcripts/001-write_spec-a1.jsonl"


def test_trace_lists_then_shows_the_prompt_and_the_reasoning(lab, capsys, monkeypatch):  # noqa: F811
    events = [_assistant({"type": "thinking", "thinking": "weigh the window"})]
    idea = _run_one_step(lab, capsys, monkeypatch, events)

    code, listing, _ = _pipeline(lab, capsys, "trace", idea)
    assert code == 0 and listing["transcripts"] == ["001-write_spec-a1.jsonl"]

    code = cli.main(["pipeline", "trace", idea, "--step", "1", *lab.argv])
    out = capsys.readouterr().out
    assert code == 0 and "── prompt ──" in out and "💭  weigh the window" in out


def test_trace_of_a_missing_transcript_is_a_clear_error(lab, capsys):  # noqa: F811
    idea = lab.book.add("x", source="discretionary").id
    code = cli.main(["pipeline", "trace", idea, "--step", "7", *lab.argv])
    assert code != 0 and "no transcript 7" in capsys.readouterr().err


def test_a_broken_sink_does_not_fail_the_step(lab, capsys, monkeypatch, tmp_path):  # noqa: F811
    idea = lab.book.add("x", source="discretionary").id
    _scripted(lab, monkeypatch)
    (lab.tmp / "ideas" / idea).mkdir(parents=True)
    (lab.tmp / "ideas" / idea / "transcripts").write_text("not a folder")

    code, _, _ = _pipeline(lab, capsys, "step", idea)

    assert code == 0
    assert lab.store.read(idea, "spec") is not None
