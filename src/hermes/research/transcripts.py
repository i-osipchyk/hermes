"""The record of what an agent was asked and what it did (ADR-0021).

``pipeline.log`` is a narration: cut, filtered, for a person watching. This is the record. One
file per agent attempt, ``research/ideas/<id>/transcripts/<NNN>-<step>-a<attempt>.jsonl``:

* line 1 is a ``hermes_header`` — the exact prompt, role, model, tool lists, a hash of the role
  file, the git sha, the session id the run will use and the ``HERMES_*`` environment;
* every following line is one stream-json event from ``claude -p``, unmodified except that
  secrets are masked.

``run.jsonl`` rows point at the file (``transcript``). The folder is not committed
(``.gitignore``): it is bulky and may hold data. Writing is best effort — a failing sink warns
once and never fails the step.

Redaction is by *value*: any environment variable whose name looks like a credential, and
everything in ``.env``, is replaced wherever it appears, plus a few token shapes. It is a net,
not a guarantee — an agent can echo a secret it derived some other way.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, TextIO

from .progress import describe_event
from .roles import RoleDef

_SECRET_NAME = re.compile(r"KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|AUTH", re.I)
_SECRET_SHAPE = re.compile(r"sk-[A-Za-z0-9_\-]{16,}|Bearer\s+[A-Za-z0-9._\-]{16,}"
                           r"|AKIA[0-9A-Z]{16}")
_MIN_SECRET = 8          # shorter values would mask ordinary words
MASK = "[redacted]"


def secret_values(env: dict[str, str] | None = None, dotenv: Path | None = None) -> list[str]:
    """The values to mask: credential-looking environment variables and the contents of ``.env``."""
    env = dict(os.environ if env is None else env)
    found = {v for k, v in env.items() if _SECRET_NAME.search(k) and len(v) >= _MIN_SECRET}
    path = Path(".env") if dotenv is None else dotenv
    if path.is_file():
        for line in path.read_text().splitlines():
            key, sep, value = line.partition("=")
            value = value.strip().strip("'\"")
            if sep and not key.strip().startswith("#") and len(value) >= _MIN_SECRET:
                found.add(value)
    return sorted(found, key=len, reverse=True)       # longest first: a prefix never leaks a tail


def redact(text: str, secrets: list[str]) -> str:
    for s in secrets:
        text = text.replace(s, MASK)
    return _SECRET_SHAPE.sub(MASK, text)


def role_hash(role: str, roles_dir: Path) -> str:
    path = Path(roles_dir) / f"{role}.md"
    return hashlib.sha256(path.read_bytes()).hexdigest()[:12] if path.exists() else ""


def git_sha(repo: Path) -> str:
    try:
        done = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=repo, text=True,
                              capture_output=True, timeout=5)
        return done.stdout.strip() if done.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def transcripts_dir(ideas_dir: Path | str, idea: str) -> Path:
    return Path(ideas_dir) / idea / "transcripts"


@dataclass
class TranscriptSink:
    """One attempt's transcript. Use ``open`` then ``event`` per stream event, then ``close``."""

    path: Path
    secrets: list[str] = field(default_factory=list)
    warn: Callable[[str], None] = lambda _msg: None
    _fh: TextIO | None = None
    _failed: bool = False

    @classmethod
    def next_path(cls, ideas_dir: Path | str, idea: str, step: str, attempt: int) -> Path:
        folder = transcripts_dir(ideas_dir, idea)
        n = len(list(folder.glob("*.jsonl"))) + 1 if folder.is_dir() else 1
        return folder / f"{n:03d}-{step}-a{attempt}.jsonl"

    def _write(self, record: dict[str, Any]) -> None:
        if self._failed:
            return
        try:
            if self._fh is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._fh = self.path.open("a")
            self._fh.write(redact(json.dumps(record, default=str, ensure_ascii=False),
                                  self.secrets) + "\n")
            self._fh.flush()
        except OSError as e:
            self._failed = True
            self.warn(f"transcript not written ({e}); the step continues")

    def header(self, **fields: Any) -> None:
        self._write({"type": "hermes_header", **fields})

    def event(self, ev: dict) -> None:
        self._write(ev)

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except OSError:
                pass
            self._fh = None


def header_fields(rd: RoleDef, *, idea: str, step: str, attempt: int, prompt: str,
                  roles_dir: Path, repo: Path) -> dict[str, Any]:
    return {
        "idea": idea, "step": step, "attempt": attempt, "role": rd.role, "model": rd.model,
        "role_hash": role_hash(rd.role, roles_dir), "git_sha": git_sha(repo),
        "tools_allow": list(rd.tools_allow), "tools_deny": list(rd.tools_deny),
        "env": {k: v for k, v in os.environ.items() if k.startswith("HERMES_")},
        "prompt": prompt,
    }


# --- reading it back ----------------------------------------------------------------------


def read_transcript(path: Path) -> Iterator[dict]:
    for line in Path(path).read_text().splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(ev, dict):
            yield ev


def list_transcripts(ideas_dir: Path | str, idea: str) -> list[Path]:
    folder = transcripts_dir(ideas_dir, idea)
    return sorted(folder.glob("*.jsonl")) if folder.is_dir() else []


def find_transcript(ideas_dir: Path | str, idea: str, n: int) -> Path | None:
    prefix = f"{n:03d}-"
    return next((p for p in list_transcripts(ideas_dir, idea) if p.name.startswith(prefix)), None)


def render_transcript(path: Path, detail: str = "normal") -> list[str]:
    """The header (prompt and launch settings), then every event as the live view shows it."""
    lines: list[str] = []
    for ev in read_transcript(path):
        if ev.get("type") == "hermes_header":
            tools = ", ".join(ev.get("tools_allow") or []) or "(role default)"
            lines += [f"step {ev.get('step')}  {ev.get('role')}/{ev.get('model')}  "
                      f"attempt {ev.get('attempt')}  git {ev.get('git_sha') or '?'}  "
                      f"role-file {ev.get('role_hash') or '?'}",
                      f"tools allowed: {tools}", "── prompt ──", *str(ev.get("prompt", "")).splitlines(),
                      "── agent ──"]
        elif ev.get("type") == "result":
            lines.append(f"── result: {'error' if ev.get('is_error') else 'ok'} · "
                         f"{ev.get('num_turns', '?')} turns · session {ev.get('session_id', '?')}")
        else:
            lines += describe_event(ev, detail)
    return lines
