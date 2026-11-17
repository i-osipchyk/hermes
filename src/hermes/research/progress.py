"""What the workflow is doing, as it does it.

A pipeline step can run for minutes inside an agent; without this the terminal is silent until it
ends, and a refusal the agent hit at second ten (the shell guard turning its write down) is
invisible until the step has failed three times. ``Progress`` writes one timestamped line per
event to the console (stderr, so ``--json`` keeps stdout a single document) **and** to
``research/ideas/<id>/pipeline.log``, so a second terminal can ``tail -f`` it and the record
outlives the session.

``describe_event`` turns one event of ``claude -p --output-format stream-json`` into the line(s)
worth showing: each tool the agent calls (the command, the file, the search), what it says in a
sentence, and — above all — every tool call that was refused. Successful results and internal
bookkeeping are left out; the transcript (``session_id`` in ``run.jsonl``) has the rest.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any, TextIO

_MAX = 160


def _first_line(text: Any, limit: int = _MAX) -> str:
    one = str(text).strip().splitlines()[0] if str(text).strip() else ""
    return one if len(one) <= limit else one[: limit - 1] + "…"


def _summary(name: str, inp: dict) -> str:
    if name == "Bash":
        return _first_line(inp.get("command", ""))
    for key in ("file_path", "path", "pattern", "query", "url"):
        if inp.get(key):
            return _first_line(inp[key])
    return _first_line(inp)


def describe_event(ev: dict) -> list[str]:
    """The lines worth showing for one stream-json event (none for most of them)."""
    kind = ev.get("type")
    msg = ev.get("message")
    blocks = msg.get("content") if isinstance(msg, dict) else None
    if not isinstance(blocks, list):
        return []
    out: list[str] = []
    for b in blocks:
        t = b.get("type")
        if kind == "assistant" and t == "tool_use":
            out.append(f"{b.get('name', '?')}  {_summary(b.get('name', ''), b.get('input') or {})}")
        elif kind == "assistant" and t == "text" and str(b.get("text", "")).strip():
            out.append(f'says  "{_first_line(b["text"], 140)}"')
        elif kind == "user" and t == "tool_result" and b.get("is_error"):
            content = b.get("content")
            if isinstance(content, list):
                content = " ".join(str(c.get("text", c)) if isinstance(c, dict) else str(c)
                                   for c in content)
            out.append(f"⚠ {_first_line(content)}")
    return out


class Progress:
    """Console + per-idea log. ``stream=None`` logs only (the default for tests and ``--quiet``)."""

    def __init__(self, ideas_dir: Path | str, stream: TextIO | None = None,
                 clock: Callable[[], datetime] = datetime.now):
        self.ideas_dir, self.stream, self.clock = Path(ideas_dir), stream, clock

    def log_path(self, idea: str) -> Path:
        return self.ideas_dir / idea / "pipeline.log"

    def emit(self, idea: str, text: str, *, indent: int = 0) -> None:
        now, pad = self.clock(), "  " * indent
        if self.stream is not None:
            print(f"{now:%H:%M:%S} {pad}{text}", file=self.stream, flush=True)
        path = self.log_path(idea)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(f"{now:%Y-%m-%d %H:%M:%S} {pad}{text}\n")

    def activity(self, idea: str, ev: dict) -> None:
        for line in describe_event(ev):
            self.emit(idea, f"· {line}", indent=2)


def console() -> TextIO:
    return sys.stderr
