"""Role definitions and the agent boundary (phase 4 §1–2).

A **role** is a Markdown file in ``research/roles/`` — frontmatter (model, tool allow/deny
lists, skills, what it may write) and a standing prompt — versioned with the code, not kept in
anyone's ``~/.claude``. A **RoleRunner** is the one seam between the driver and an agent:
``ClaudeCodeRunner`` launches ``claude -p`` (headless, per ADR-0008/0010), ``ScriptedRunner``
(in ``driver``) stands in for it in tests, so no test starts an agent.

Boundaries live in what the runner sets, not in the prompt: ``HERMES_ROLE`` (artifact
permissions), ``HERMES_IDEA`` (the reads log), and the tool allow/deny lists.
Honest limit (as ADR-0012): an agent with a shell and a determined intent can step around env
vars; ``history``, ``reads.jsonl`` and ``run.jsonl`` make that visible after the fact.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import tempfile
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol

ROLES_DIR = Path(__file__).parent / "roles"
ROLE_NAMES = ("researcher", "quant", "validator", "developer", "mechanical")
INBOX_ROLES = ("researcher", "quant", "validator")   # hand artifacts over through the inbox
# Which role performs which step (the driver's own transitions are not here).
STEP_ROLE = {
    "write_spec": "researcher", "reflect": "researcher",
    "review_code": "validator", "review_spec": "validator",
    "review_lessons": "validator",
    "build_infra": "developer",
    "reflect_iteration": "quant", "review_iteration": "validator",
    "write_variant": "quant", "fix_variant": "quant",
}
# What a stopped-by-the-subscription message looks like. Observed live (2026-11-17): the run
# printed "You've hit your 5-hour limit · resets 9:10pm (Europe/Paris)" as an error result. Detection
# is by message (the CLI gives no structured code); a miss is a failed step (retried, then
# parked), never silent success.
_LIMIT = re.compile(
    r"usage limit|limit reached|hit your [\w\- ]{0,20}limit|\d[\w\-]* limit reached"
    r"|resets? (?:at|in|on)? ?(?:\w{3} )?\d|try again later", re.I)
# Failures that are not the subscription limit and not the step's fault. An authentication failure
# will fail every step the same way until you log in; a network or service error usually clears.
# Neither is a reason to retry three times and park the idea.
_AUTH = re.compile(r"invalid api key|please run /login|not logged in|authentication[_ ]?(?:error|failed)"
                   r"|unauthorized|oauth token (?:has )?expired|invalid (?:x-api-key|bearer)", re.I)
_TRANSIENT = re.compile(r"overloaded|econnreset|etimedout|enotfound|econnrefused|could not connect"
                        r"|connection (?:error|reset|refused|closed)|socket hang up|service unavailable"
                        r"|api error: (?:429|5\d\d)|rate[_ ]limit_error|temporarily unavailable"
                        r"|network (?:error|is unreachable)", re.I)
# Credentials that make `claude -p` bill the API per token instead of using the subscription login
# (and an API key takes precedence over the login). Roles are meant to run on the subscription.
API_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL",
           "CLAUDE_CODE_USE_BEDROCK", "CLAUDE_CODE_USE_VERTEX", "CLAUDE_CODE_USE_FOUNDRY",
           "AWS_BEARER_TOKEN_BEDROCK")
_RESET = re.compile(r"resets?\s+(?:at\s+|in\s+|on\s+)?([^.\n]+)", re.I)


@dataclass(frozen=True)
class RoleDef:
    role: str
    model: str
    tools_allow: tuple[str, ...] = ()
    tools_deny: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    writes: tuple[str, ...] = ()
    prompt: str = ""


@dataclass(frozen=True)
class RunResult:
    ok: bool = True
    paused: bool = False                 # the subscription limit was hit: resumable, not failed
    reset_at: str | None = None
    tokens: int | None = None
    session_id: str | None = None
    error: str = ""
    model: str = ""
    turns: int = 0
    denials: int = 0                     # tool calls the permission guard refused
    reason: str = ""                     # "limit" | "auth" | "transient" when not the step's fault
    transcript: str = ""                 # the attempt's transcript file (set by the driver)


class RoleRunner(Protocol):
    def run(self, role: str, idea: str, step: str, prompt: str, *,
            cwd: Path | None = None,
            on_event: Callable[[dict], None] | None = None) -> RunResult: ...


def load_role(role: str, roles_dir: Path = ROLES_DIR) -> RoleDef:
    path = Path(roles_dir) / f"{role}.md"
    if not path.exists():
        raise KeyError(f"no role definition {path}")
    text = path.read_text()
    m = re.match(r"---\n(.*?)\n---\n(.*)", text, re.S)
    if not m:
        raise ValueError(f"{path}: missing frontmatter")
    meta: dict[str, Any] = {}
    for line in m.group(1).splitlines():
        key, _, value = line.partition(":")
        value = value.strip()
        meta[key.strip()] = json.loads(value) if value.startswith("[") else value
    if meta.get("role") != role:
        raise ValueError(f"{path}: frontmatter role {meta.get('role')!r} != {role!r}")
    return RoleDef(role=role, model=meta["model"], tools_allow=tuple(meta.get("tools_allow", ())),
                   tools_deny=tuple(meta.get("tools_deny", ())), skills=tuple(meta.get("skills", ())),
                   writes=tuple(meta.get("writes", ())), prompt=m.group(2).strip())


def _result_event(stdout: str) -> dict[str, Any]:
    """The final ``result`` of ``--output-format stream-json`` (one JSON object per line), or the
    single document ``--output-format json`` prints."""
    if not stdout.strip():
        return {}
    try:
        whole = json.loads(stdout)
        return whole if isinstance(whole, dict) else {}
    except json.JSONDecodeError:
        pass
    found: dict[str, Any] = {}
    for line in stdout.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(ev, dict) and ev.get("type") == "result":
            found = ev
    return found


def parse_result(stdout: str, stderr: str, returncode: int, model: str = "") -> RunResult:
    """Read ``claude -p --output-format json``: ``result``, ``is_error``, ``session_id``,
    ``usage``. A subscription-limit message is a *pause*, not a failure."""
    data = _result_event(stdout)
    text = " ".join(str(x) for x in (data.get("result"), stderr, stdout if not data else "") if x)
    usage = data.get("usage") or {}
    tokens = None
    if usage:
        tokens = sum(int(usage.get(k) or 0) for k in ("input_tokens", "output_tokens",
                                                       "cache_creation_input_tokens",
                                                       "cache_read_input_tokens"))
    sid = data.get("session_id")
    turns = int(data.get("num_turns") or 0)
    denials = len(data.get("permission_denials") or [])
    failed = bool(returncode) or bool(data.get("is_error"))
    if failed and _LIMIT.search(text):
        reset = _RESET.search(text)
        return RunResult(ok=False, paused=True, reset_at=reset.group(1).strip() if reset else None,
                         tokens=tokens, session_id=sid, error=text[:300], model=model,
                         turns=turns, denials=denials, reason="limit")
    if failed and _AUTH.search(text):
        return RunResult(ok=False, tokens=tokens, session_id=sid, error=text[:300], model=model,
                         turns=turns, denials=denials, reason="auth")
    if failed and _TRANSIENT.search(text):
        return RunResult(ok=False, tokens=tokens, session_id=sid, error=text[:300], model=model,
                         turns=turns, denials=denials, reason="transient")
    return RunResult(ok=not failed, tokens=tokens, session_id=sid, model=model,
                     error=text[:300] if failed else "", turns=turns, denials=denials)


@dataclass
class ClaudeCodeRunner:
    """Launch one role step as a fresh headless ``claude -p`` session in the repo."""

    repo: Path = field(default_factory=Path.cwd)
    roles_dir: Path = ROLES_DIR
    timeout_s: float = 0.0               # 0 → HERMES_ROLE_TIMEOUT (default 1800)
    runner: Any = None                   # subprocess.run stand-in, for tests
    # where the hooks find the artifacts (the driver's own paths, set by ``hermes pipeline run``)
    ideas_dir: Path = Path("research/ideas")
    ideas_file: Path = Path("research/ideas.json")
    runs_dir: Path | None = None
    strategies_dir: Path = Path("strategies")

    def hook_settings(self, role: str) -> dict | None:
        """The ``--settings`` document for a role that hands artifacts over through the inbox:
        a PreToolUse path gate and a PostToolUse check-and-commit, both ``hermes pipeline hook``.
        Per role and per session, so the repo's own ``.claude/settings.json`` is untouched."""
        if role not in INBOX_ROLES:
            return None
        def at_repo(p: Path) -> str:        # absolute: the agent's shell may ``cd`` away from the repo
            return str(Path(self.repo) / p)

        tail = ["--ideas-dir", at_repo(self.ideas_dir), "--ideas-file", at_repo(self.ideas_file),
                "--dir", at_repo(self.strategies_dir)]
        if self.runs_dir:
            tail += ["--runs-dir", at_repo(self.runs_dir)]

        def entry(phase: str) -> list[dict]:
            argv = [str(Path(self.repo) / ".venv" / "bin" / "hermes"), "pipeline", "hook", phase,
                    *tail]
            cmd = " ".join(shlex.quote(a) for a in argv)
            return [{"matcher": "Write|Edit|MultiEdit",
                     "hooks": [{"type": "command", "command": cmd}]}]

        return {"hooks": {"PreToolUse": entry("pre"), "PostToolUse": entry("post")}}

    def command(self, rd: RoleDef, prompt: str, session_id: str,
                settings: Path | None = None) -> list[str]:
        cmd = ["claude", "-p", prompt, "--model", rd.model, "--output-format", "stream-json",
               "--verbose", "--permission-mode", "acceptEdits", "--session-id", session_id,
               "--append-system-prompt", rd.prompt]
        if rd.tools_allow:
            cmd += ["--allowedTools", *rd.tools_allow]
        if rd.tools_deny:
            cmd += ["--disallowedTools", *rd.tools_deny]
        if settings is not None:
            cmd += ["--settings", str(settings)]
        return cmd

    def api_credentials(self) -> list[str]:
        """API credentials in the environment that would make role sessions bill the API. They
        are removed for the session unless ``HERMES_ROLE_ALLOW_API=1`` says that is wanted."""
        if os.environ.get("HERMES_ROLE_ALLOW_API") == "1":
            return []
        return [k for k in API_ENV if os.environ.get(k)]

    def warnings(self) -> list[str]:
        found = self.api_credentials()
        return ([f"{', '.join(found)} is set in this environment; role sessions run on your "
                 "subscription, so it is removed for them (HERMES_ROLE_ALLOW_API=1 to bill the "
                 "API instead)"] if found else [])

    def env(self, role: str, idea: str, step: str = "") -> dict[str, str]:
        env = {**os.environ, "HERMES_ROLE": role, "HERMES_IDEA": idea, "HERMES_RESEARCH": "1",
               "HERMES_STEP": step}
        for k in self.api_credentials():
            env.pop(k, None)
        venv_bin = Path(self.repo) / ".venv" / "bin"
        if venv_bin.is_dir():             # so `hermes` is this repo's, whatever env launched the driver
            env["PATH"] = f"{venv_bin}{os.pathsep}{env.get('PATH', '')}"
            env["VIRTUAL_ENV"] = str(venv_bin.parent)
        return env

    def _argv(self, cmd: list[str]) -> list[str]:
        """The argv actually executed (a test swaps in a stand-in for ``claude``)."""
        return cmd

    def _stream(self, cmd: list[str], cwd: str, env: dict[str, str], timeout: float,
                on_event: Callable[[dict], None] | None) -> subprocess.CompletedProcess:
        """Run ``claude`` and hand each stream-json event to ``on_event`` *as it arrives*, so a
        step that takes minutes narrates itself. Kills the process on a timeout or an interrupt."""
        proc = subprocess.Popen(self._argv(cmd), cwd=cwd, env=env, text=True,
                                stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        errors: list[str] = []
        drain = threading.Thread(target=lambda: errors.extend(proc.stderr or []), daemon=True)
        drain.start()
        timed_out = threading.Event()

        def expire() -> None:
            timed_out.set()
            proc.kill()

        timer = threading.Timer(timeout, expire)
        timer.start()
        lines: list[str] = []
        try:
            for line in proc.stdout or []:
                lines.append(line)
                if on_event is not None:
                    try:
                        on_event(json.loads(line))
                    except (json.JSONDecodeError, TypeError):
                        pass
            proc.wait()
        finally:
            timer.cancel()
            if proc.poll() is None:            # an interrupt, or a callback that raised
                proc.kill()
                proc.wait()
            drain.join(timeout=2)
        if timed_out.is_set():
            raise subprocess.TimeoutExpired(cmd, timeout)
        return subprocess.CompletedProcess(cmd, proc.returncode, "".join(lines), "".join(errors))

    def run(self, role: str, idea: str, step: str, prompt: str, *,
            cwd: Path | None = None,
            on_event: Callable[[dict], None] | None = None) -> RunResult:
        rd = load_role(role, self.roles_dir)
        sid = str(uuid.uuid4())
        timeout = self.timeout_s or float(os.environ.get("HERMES_ROLE_TIMEOUT") or 1800)
        where, env = str(cwd or self.repo), self.env(role, idea, step)
        hooks = self.hook_settings(role)
        tmp = Path(tempfile.mkdtemp(prefix="hermes-hooks-")) if hooks else None
        settings = None
        if tmp is not None:
            settings = tmp / f"{role}.settings.json"
            settings.write_text(json.dumps(hooks))
        cmd = self.command(rd, prompt, sid, settings)
        try:
            return self._launch(cmd, rd, sid, where, env, timeout, on_event)
        finally:
            if tmp is not None:
                shutil.rmtree(tmp, ignore_errors=True)

    def _launch(self, cmd: list[str], rd: RoleDef, sid: str, where: str, env: dict[str, str],
                timeout: float, on_event: Callable[[dict], None] | None) -> RunResult:
        try:
            if self.runner is not None:         # a stand-in for subprocess.run (tests)
                done = self.runner(cmd, cwd=where, env=env, capture_output=True, text=True,
                                   timeout=timeout)
                if on_event is not None:
                    for line in (done.stdout or "").splitlines():
                        try:
                            on_event(json.loads(line))
                        except (json.JSONDecodeError, TypeError):
                            pass
            else:
                done = self._stream(cmd, where, env, timeout, on_event)
        except subprocess.TimeoutExpired:
            return RunResult(ok=False, session_id=sid, model=rd.model,
                             error=f"timed out after {timeout:.0f}s")
        except FileNotFoundError:
            return RunResult(ok=False, session_id=sid, model=rd.model,
                             error="the `claude` CLI is not installed")
        out = parse_result(done.stdout, done.stderr, done.returncode, rd.model)
        return out if out.session_id else RunResult(**{**out.__dict__, "session_id": sid})
