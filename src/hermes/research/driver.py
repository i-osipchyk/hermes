"""The driver — one idea, from where it is to a verdict (phase 4 §1, ADR-0018).

A loop around the pure ``next_action``: ask what is next, do it, ask again. The driver keeps
**no state of its own** beyond ``run.jsonl`` (an audit trail, not a resume point), so a crash —
or a token limit — resumes by calling it again; finished steps left their artifacts and are not
repeated. Three things it will not do:

* **Trust an agent's "done".** A role step is verified against the files it should have
  produced (``_verify``); a clean exit that wrote an invalid spec is retried with the problem
  list, then the idea parks with a ``driver_stalled`` approval. Outputs are checked, not exit codes.
* **Wait.** An owner decision parks the idea and the driver stops (exit 0); answering resumes it.
* **Decide.** Transition steps (``mark_*``, ``reject_idea``, ``unlock_holdout``) are library calls
  made as ``HERMES_ROLE=driver`` once their preconditions hold; judgement is always a role's.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from . import inbox
from .approvals import ApprovalBook
from .artifacts import (
    ArtifactStore,
    validate_lessons,
    validate_spec,
)
from .children import spawn_children
from .code_review import MAX_CODE_ROUNDS, find_strategy, read_requests, rounds
from .context import build_context, render_context
from .data_fetch import (
    read_data_report,
    real_warm,
    report_current,
    report_rows,
    sources_of,
    warm_rows,
    watching,
    write_data_report,
)
from .dev_flow import DevFlow, ExtensionLimit
from .ideas import IdeaBook, IllegalTransition, lacks_source_link
from .jsonsafe import encode_nonfinite
from .ledger import RunLedger, strategy_hash
from .lessons_review import MAX_LESSON_ROUNDS, lessons_rounds, lessons_state
from .locking import LockHeld, file_lock
from .lookahead_check import (
    LookaheadResult,
    check_lookahead_isolated,
    lookahead_window,
    record_lookahead,
    scan_strategy,
)
from .loop import LoopState, approved_proposals, loop_state, loop_variants
from .pipeline import Action, _unlock_approved, next_action
from .progress import Progress
from .reads import ReadsLog
from .reviews import open_log
from .roles import ROLES_DIR, STEP_ROLE, RoleRunner, RunResult, load_role
from .source_catalogue import preflight
from .spec_review import MAX_SPEC_ROUNDS, spec_rounds, spec_state
from .transcripts import TranscriptSink, header_fields, secret_values
from .trials import TrialRegistry
from .validation_fill import REQUIRED_AXES, fill_loop, unmeasured_required
from .violations import ViolationLog
from .window_check import check_window

EXIT_PAUSED = 3
DEFAULT_MAX_STEPS = 40
DEFAULT_MAX_ATTEMPTS = 3          # 1 try + 2 retries

# Steps the driver performs itself: a library call, no agent.
TRANSITION_STEPS = {"mark_quantified": "quantified", "mark_coded": "coded",
                    "mark_testing": "testing", "resume_from_infra": "quantified"}
_DRIVER_STEPS = (*TRANSITION_STEPS, "reject_idea", "unlock_holdout", "run_instruments",
                 "request_holdout_unlock", "request_forward_test", "spawn_children", "fetch_data",
                 "check_lookahead", "run_and_measure")


def _rel(path: Path, base: Path) -> str:
    """``path`` relative to the ideas folder (what ``run.jsonl`` stores), or as given."""
    try:
        return str(path.relative_to(base))
    except ValueError:
        return str(path)


def _model(role: str) -> str:
    try:
        return load_role(role).model
    except (KeyError, ValueError, OSError):
        return role                                  # a scripted role in a test


@contextmanager
def role_env(role: str, idea: str | None = None) -> Iterator[None]:
    """Set ``HERMES_ROLE`` (and ``HERMES_IDEA``) for a block, as the real runner does for a
    subprocess, so library guards see who is acting."""
    keys = {"HERMES_ROLE": role, **({"HERMES_IDEA": idea} if idea else {})}
    saved = {k: os.environ.get(k) for k in keys}
    os.environ.update(keys)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


class DriverError(RuntimeError):
    """The driver could not read what Hermes itself produced: not the strategy's fault."""


def _json_document(text: str) -> dict:
    """The JSON document ``hermes ... --json`` printed: indented over many lines or on one,
    possibly after other output. The last line alone is wrong for an indented document ("}"):
    the first real run failed on exactly that."""
    lines = text.strip().splitlines()
    for i in range(len(lines) - 1, -1, -1):
        if lines[i].startswith("{"):
            try:
                doc = json.loads("\n".join(lines[i:]))
            except ValueError:
                continue
            if isinstance(doc, dict):
                return doc
    raise DriverError(f"no JSON document in the output (last line: "
                      f"{(lines[-1] if lines else '')[:80]!r})")


def _machine_failure(e: BaseException) -> bool:
    """The network or the disk failed, or the driver misread Hermes' own output, not the
    strategy: a Quant cannot fix it, so it is no ``run_error`` (a missing file the strategy
    itself opens still is one)."""
    import errno
    return isinstance(e, ConnectionError | TimeoutError | DriverError) or (
        isinstance(e, OSError) and e.errno in (errno.ENOSPC, errno.EDQUOT, errno.EIO, errno.EROFS))


@dataclass
class DriverConfig:
    ideas_file: Path = Path("research/ideas.json")
    ideas_dir: Path = Path("research/ideas")
    approvals_file: Path = Path("research/approvals.json")
    thesis_file: Path = Path("research/thesis.md")
    runs_dir: Path | None = None
    strategies_dir: Path = Path("strategies")
    repo: Path = field(default_factory=Path.cwd)
    max_steps: int = DEFAULT_MAX_STEPS
    max_attempts: int = DEFAULT_MAX_ATTEMPTS
    sleep: Callable[[float], None] = time.sleep         # injected in tests
    # waits before a network or service blip pauses the run (it is not the step's fault)
    transient_backoff: tuple[float, ...] = (30.0, 120.0, 300.0)
    fetch_retries: int = 2                  # extra tries for a failed data fetch; the cache keeps its ranges
    fetch_backoff: tuple[float, ...] = (15.0, 60.0)
    # one idea's steps and tokens across every invocation, before it asks for another budget
    max_idea_steps: int = 150
    max_idea_tokens: int = 20_000_000
    cache_root: Path = Path(".hermes_cache/bars")
    null_n: int = 200            # time-shifted replays of the null axis (the costly part of validate)
    fetch_tick_s: float = 30.0   # how often a long data fetch says how far it has got


@dataclass
class RunSummary:
    idea: str
    stopped: str                     # done | parked | max_steps | until | stalled | paused | dry_run | owner
    steps: list[dict] = field(default_factory=list)
    detail: str = ""
    approval: str | None = None

    @property
    def exit_code(self) -> int:
        return {"paused": EXIT_PAUSED, "stalled": 2, "locked": 2}.get(self.stopped, 0)

    def to_dict(self) -> dict:
        return {"idea": self.idea, "stopped": self.stopped, "detail": self.detail,
                "approval": self.approval, "steps": self.steps}


class ScriptedRunner:
    """A fake agent for tests: ``{(role, step): fn(idea, prompt)}``. The script runs with
    ``HERMES_ROLE`` set, so it writes through the real artifact and idea guards. A script may
    return a ``RunResult`` (to simulate a failure or the token limit); an exception propagates,
    which is how a test crashes the run."""

    def __init__(self, scripts: dict[tuple[str, str], Callable[[str, str], Any]]):
        self.scripts = scripts
        self.calls: list[dict] = []

    def run(self, role: str, idea: str, step: str, prompt: str, *,
            cwd: Path | None = None, on_event: Callable[[dict], None] | None = None) -> RunResult:
        self.calls.append({"role": role, "idea": idea, "step": step, "prompt": prompt, "cwd": cwd})
        fn = self.scripts.get((role, step))
        if fn is None:
            return RunResult(ok=False, error=f"no script for {role}:{step}")
        with role_env(role, idea):
            out = fn(idea, prompt)
        return out if isinstance(out, RunResult) else RunResult(
            tokens=10, session_id="scripted", model="scripted")


class Driver:
    def __init__(self, cfg: DriverConfig, runner: RoleRunner, *,
                 unlocker: Callable[[str, str], None] | None = None,
                 filler: Callable[..., Any] | None = None,
                 devflow: DevFlow | None = None,
                 preflighter: Callable[[Any], list[dict]] | None = None,
                 analyzer: Callable[[str, str], None] | None = None,
                 strategy_checker: Callable[[str, Any], list[str]] | None = None,
                 progress: Progress | None = None,
                 fetcher: Callable[[str, str, str], dict] | None = None,
                 lookahead_checker: Callable[[str, str], LookaheadResult] | None = None,
                 variant_runner: Callable[[str, str, str, str, str | None], dict] | None = None,
                 instrument_runner: Callable[[str, str, str, str], dict] | None = None):
        self.cfg, self.runner = cfg, runner
        self.book = IdeaBook(cfg.ideas_file, holdout_dir=cfg.ideas_dir)
        self.store = ArtifactStore(cfg.ideas_dir)
        self.ledger = RunLedger(cfg.runs_dir)
        self.approvals = ApprovalBook(cfg.approvals_file, self.book)
        self.unlocker = unlocker or self._cli_unlock
        self.filler = filler
        self.preflighter = preflighter or preflight
        self.analyzer = analyzer or self._cli_analyze
        self.strategy_checker = strategy_checker or self._check_strategy
        self.fetcher = fetcher or real_warm(cfg.cache_root)
        self.lookahead_checker = lookahead_checker or self._check_lookahead
        self.variant_runner = variant_runner or self._cli_run
        self.instrument_runner = instrument_runner or self._cli_instrument_run
        self.progress = progress or Progress(cfg.ideas_dir)    # log only unless given a console
        self.devflow = devflow or DevFlow(cfg.repo, cfg.ideas_dir)

    # --- the loop ---------------------------------------------------------------------

    def next(self, idea_id: str) -> Action | None:
        idea = self.book.get(idea_id)
        return next_action(idea, self.store, strategies_dir=self.cfg.strategies_dir, approvals=self.approvals)

    def run(self, idea_id: str, *, until: str | None = None, max_steps: int | None = None,
            dry_run: bool = False) -> RunSummary:
        idea_id = self.book.get(idea_id).id
        limit = max_steps if max_steps is not None else self.cfg.max_steps
        summary = RunSummary(idea_id, "max_steps")
        if dry_run:
            return self._preview(idea_id, summary)
        try:
            with file_lock(self.cfg.ideas_dir / idea_id / ".driver.lock", blocking=False,
                           note=f"pid {os.getpid()}"):
                return self._run_locked(idea_id, summary, until, limit)
        except LockHeld as e:
            return self._stop(summary, "locked", f"another driver is already running this idea "
                              f"({e.holder or 'pid unknown'}); two would race on its files. Wait "
                              "for it, or stop it first")

    def _run_locked(self, idea_id: str, summary: RunSummary, until: str | None,
                    limit: int) -> RunSummary:
        head = self.book.get(idea_id)
        self._say(idea_id, f"━ idea {idea_id}  {head.title[:70]}  [{head.status}]")
        for warning in getattr(self.runner, "warnings", lambda: [])():
            self._say(idea_id, f"⚠ {warning}", 1)
        for _ in range(limit):
            over = self._holdout_attempts(idea_id) or self._over_budget(idea_id)
            if over is not None:
                return self._stop(summary, "parked", over.detail, over.approval)
            idea = self.book.get(idea_id)
            if idea.status == "awaiting_approval":
                a = self.approvals.get(idea.approval_id) if idea.approval_id else None
                return self._stop(summary, "parked", f"waiting on approval {idea.approval_id}: "
                                  f"{a.question if a else ''}", idea.approval_id)
            act = self.next(idea_id)
            if act is None:
                return self._stop(summary, "done", f"nothing left to do at {idea.status}")
            if until and act.step == until:
                return self._stop(summary, "until", f"next step is {act.step}")
            if act.role == "owner":
                return self._stop(summary, "owner", f"{act.step}: waiting on the owner "
                                  f"(`hermes pipeline approvals`)")
            outcome = self._perform(idea_id, act)
            summary.steps.append(outcome)
            status = outcome["outcome"]
            if status in ("paused", "stalled", "parked"):
                return self._stop(summary, status, outcome.get("detail", ""),
                                  outcome.get("approval"))
        return self._stop(summary, "max_steps", f"stopped after {limit} steps; run again to resume")

    def step(self, idea_id: str) -> RunSummary:
        return self.run(idea_id, max_steps=1)

    def _say(self, idea_id: str, text: str, indent: int = 0) -> None:
        self.progress.emit(idea_id, text, indent=indent)

    def _stop(self, summary: RunSummary, why: str, detail: str = "",
              approval: str | None = None) -> RunSummary:
        summary.stopped, summary.detail, summary.approval = why, detail, approval
        if why != "dry_run":
            mark = {"done": "✔", "parked": "⏸", "paused": "⏸", "owner": "⏸", "stalled": "■",
                    "locked": "■"}.get(
                why, "■")
            self._say(summary.idea, f"{mark} stopped: {why}" + (f" — {detail}" if detail else ""))
        return summary

    def _preview(self, idea_id: str, summary: RunSummary) -> RunSummary:
        """What the driver would do with the files as they are: no role runs, nothing changes.
        Consecutive driver transitions are previewed by advancing a copy of the idea."""
        idea = self.book.get(idea_id)
        for _ in range(10):
            act = next_action(idea, self.store,
                              strategies_dir=self.cfg.strategies_dir,
                              approvals=self.approvals)
            if act is None or idea.status == "awaiting_approval":
                break
            summary.steps.append({"step": act.step, "role": act.role, "outcome": "would"})
            if act.step in TRANSITION_STEPS:
                idea = replace(idea, status=TRANSITION_STEPS[act.step])
                continue
            break
        return self._stop(summary, "dry_run", "no role was run and nothing changed")

    # --- one step ---------------------------------------------------------------------

    def _perform(self, idea_id: str, act: Action) -> dict:
        t0 = time.monotonic()
        if act.step in _DRIVER_STEPS:
            self._say(idea_id, f"⚙ {act.step}  (driver)")
            try:
                with role_env("driver", idea_id):
                    override = self._transition(idea_id, act)
            except (IllegalTransition, ValueError, RuntimeError, OSError, SystemExit) as e:
                return self._stall(idea_id, act, [f"{act.step}: {e}"], 1, t0)
            self._log(idea_id, step=act.step, role="driver", attempt=1, outcome="done",
                      duration_s=time.monotonic() - t0)
            took = f"{time.monotonic() - t0:.0f}s"
            if override and override.get("outcome") == "parked":
                self._say(idea_id, f"⏸ {act.step}: parked — {override.get('detail', '')}", 1)
            elif override:
                self._say(idea_id, f"✔ {act.step}  {took}", 1)
            else:
                self._say(idea_id, f"✔ {act.step}  {took}  → {self.book.get(idea_id).status}", 1)
            if override:
                self._log(idea_id, step=act.step, role="driver", attempt=1,
                          outcome=override["outcome"], duration_s=time.monotonic() - t0,
                          detail=override.get("detail", ""))
                return override
            return {"step": act.step, "role": "driver", "outcome": "done"}
        if act.step == "write_spec" and self._spec_objected(idea_id):
            n = spec_rounds(self.store, idea_id)
            if n > MAX_SPEC_ROUNDS:
                return self._stall(idea_id, act, [
                    f"the spec review did not converge: {n} rounds of objections; "
                    "read reviews.jsonl and decide"], n, t0)
        if act.step == "reflect" and self._lessons_objected(idea_id):
            n = lessons_rounds(self.store, idea_id)
            if n > MAX_LESSON_ROUNDS:
                return self._stall(idea_id, act, [
                    f"the lessons review did not converge: {n} rounds of objections; "
                    "read lessons_review.json and decide"], n, t0)
        if act.step == "fix_variant":
            st = self.loop_state(idea_id)
            worst = rounds(self.store, idea_id, st.variant, since=self._owner_resumed_at(idea_id))
            if worst >= MAX_CODE_ROUNDS:
                return self._stall(idea_id, act, [
                    f"{st.variant_id} did not converge: {worst} rounds of objections, leaks and "
                    f"crashes in {st.variant}; read reviews.jsonl and decide"], worst, t0)
        return self._role_step(idea_id, act, t0)

    def _owner_resumed_at(self, idea_id: str) -> str | None:
        """When the owner last approved one of this idea's ``other`` approvals (a stall or a
        park): the code-review loop counts its rounds from there, so an approved stall is not
        stalled again by the objections the owner has already read."""
        times = [a.answered_at for a in self.approvals.all(idea=idea_id)
                 if a.kind == "other" and a.status == "approved" and a.answered_at]
        return max(times) if times else None

    def _fetch_data(self, idea_id: str) -> dict | None:
        """Fetch what the spec names, from the sources it names, and write ``data_report.json``.

        Preflight first (credentials, modules: offline, instant); missing setup parks an owner
        approval and nothing is downloaded. Then the fetch, then the window check. ``too_short``
        ends the idea; ``spec_mismatch`` goes back to the Researcher through ``next_action``; a
        fetch that fails after its retries is recorded and stalls the run, and the next run
        resumes from the cache."""
        spec = self.store.read(idea_id, "spec")
        sources = sources_of(spec, self.cfg.ideas_dir, idea_id)
        if not spec.sources and sources:
            spec = replace(spec, sources=sources)          # an older spec: the old check's choice
        errors = self.preflighter(spec)
        rows: list[dict] = []
        if not errors:
            rows, errors = self._download(idea_id, spec, sources)
        report = write_data_report(self.cfg.ideas_dir, idea_id, spec, rows=rows, errors=errors)
        path = self.cfg.ideas_dir / idea_id / "data_report.json"
        self._say(idea_id, f"data: {report['verdict']}", 1)
        for e in errors:
            self._say(idea_id, f"· {e['kind']}: {e['detail'][:200]}", 2)
        verdict = report["verdict"]
        if verdict == "owner_action":
            detail = "; ".join(e["detail"] for e in errors if e["kind"] == "credentials")
            a = self.approvals.park(
                idea_id, "other", f"data not available (needs_credentials): {detail}",
                "set the missing credentials (or change the source in the spec), then approve "
                "to fetch again; the pipeline will not proceed on data it cannot fetch",
                evidence=[str(path)])
            return {"step": "fetch_data", "role": "driver", "outcome": "parked",
                    "approval": a.id, "detail": f"approval {a.id}: {a.question}"}
        if verdict == "fetch_failed":
            raise RuntimeError("the data fetch failed: " + "; ".join(e["detail"] for e in errors)
                               + " (data_report.json; the cache keeps what was fetched, so run "
                               "again to resume)")
        if verdict == "too_short":
            detail = "; ".join(e["detail"] for e in errors if e["kind"] == "too_short")
            self.book.update(idea_id, status="rejected", verdict=detail,
                             reason="driver: fetch_data", failure={
                                 "kind": "data_limit", "detail": detail,
                                 "assumption": "the history is long enough to test and hold out"})
        return None

    def _download(self, idea_id: str, spec: Any, sources: dict[str, str]
                  ) -> tuple[list[dict], list[dict]]:
        """The fetch proper, then the window check over what came back: (rows, errors)."""
        def start(source: str, ticker: str, tf: str) -> None:
            self._say(idea_id, f"fetching {ticker} {tf} from {source} — the first fetch reads the "
                      "whole history to place the holdout, so this can take many minutes; "
                      "it resumes where the cache left off", 1)

        def done(row: dict) -> None:
            self._say(idea_id, f"✔ {row['instrument']} {row['timeframe']}: "
                      + (f"{row['bars']:,} bars " if row.get("bars") else "")
                      + (f"{str(row.get('first'))[:10]} → {str(row.get('last'))[:10]}, "
                         if row.get("first") else "")
                      + (f"holdout starts {str(row['holdout_start'])[:10]}"
                         if row.get("holdout_start") else "no holdout carved (history too short)")
                      + f"  ({row['seconds']:.0f}s)", 2)

        def warm(source: str, ticker: str, tf: str) -> dict:
            waits = list(self.cfg.fetch_backoff)[: self.cfg.fetch_retries]
            while True:
                try:
                    with watching(lambda m: self._say(idea_id, m, 2), self.cfg.cache_root, source,
                                  ticker, tf, self.cfg.fetch_tick_s):
                        return self.fetcher(source, ticker, tf)
                except Exception as e:  # noqa: BLE001 — a network blip: the cache keeps its ranges
                    if not waits:
                        raise
                    wait = waits.pop(0)
                    self._say(idea_id, f"⏳ fetching {ticker} {tf} failed ({str(e)[:100]}); the cache "
                              f"keeps what it has — trying again in {wait:.0f}s", 2)
                    self.cfg.sleep(wait)

        rows: list[dict] = []
        try:
            rows = warm_rows(spec, sources, warm=warm, on_start=start, on_done=done)
        except Exception as e:  # noqa: BLE001 — recorded in the report, then the run stalls
            return rows, [{"kind": "fetch_failed", "detail": f"{type(e).__name__}: {e}"}]
        return rows, check_window(spec.window, rows).errors

    def _check_lookahead(self, idea_id: str, name: str) -> LookaheadResult:
        """The truncation test on one strategy file, in a subprocess, over the 12 months before
        the holdout (read from what the fetch recorded)."""
        rows = report_rows(self.cfg.ideas_dir, idea_id)
        window = lookahead_window(rows, self._ticker(name))
        if window is None:
            return LookaheadResult("not_measured", reason="no holdout was carved, so there is no "
                                   "in-sample window to test on")
        return check_lookahead_isolated(self.cfg.strategies_dir, name, window)

    def _ticker(self, name: str) -> str:
        """The strategy's own default symbol, for picking its row of the fetch; '' if unknown."""
        try:
            from .discovery import default_config, discover_all
            working, _ = discover_all(Path(self.cfg.strategies_dir))
            entry = next((e for e in working if e.name == name), None)
            return default_config(entry).symbol.ticker if entry and not entry.is_universe else ""
        except Exception:  # noqa: BLE001 — the factory is the agent's code; fall back to row 0
            return ""

    def _run_lookahead(self, idea_id: str) -> None:
        """Test the variant the loop is on: the static scan first (reads that bypass the data
        sources, which the truncation test cannot see), then the truncation test. Both are
        recorded as a ``lookahead`` entry of the review log; a failure sends the file back to the
        Quant."""
        st = self.loop_state(idea_id)
        for name in [st.variant] if st.phase == "check_lookahead" else []:
            path = find_strategy(self.cfg.strategies_dir, name)
            if path is None:
                continue
            scan = scan_strategy(path)
            if scan:
                result = LookaheadResult("failed", first_difference="; ".join(scan[:5]),
                                         reason="the file reads data in a way the truncation "
                                                "test cannot see: " + "; ".join(scan[:5]))
            else:
                result = self.lookahead_checker(idea_id, name)
            record_lookahead(self.cfg.ideas_dir, idea_id, name, path, result,
                             iteration=st.iteration)
            self._say(idea_id, f"look-ahead check {name}: {result.status}"
                      + (f" — {result.reason}" if result.status != "passed" else ""), 1)

    def _check_strategy(self, name: str, spec: Any) -> list[str]:
        from .strategy_check import check_strategy_isolated
        return check_strategy_isolated(self.cfg.strategies_dir, name, spec)

    def _variant_problems(self, idea_id: str, *, fixing: bool = False) -> list[str]:
        """What is still wrong with the variant the loop is on after the Quant wrote or fixed it:
        no file, a file identical to the last variant, a fix that changed nothing, or a file that
        does not build."""
        st = self.loop_state(idea_id)
        name = st.variant
        if not name:
            return ["the idea has no strategy (`hermes ideas set <idea> --strategy <name>`)"]
        path = find_strategy(self.cfg.strategies_dir, name)
        if path is None:
            return [f"strategy file {name}.py is not under {self.cfg.strategies_dir}"]
        if fixing and st.phase == "fix_variant":
            return [self._why_unfixed(idea_id, st, strategy_hash(path))]
        if not fixing and st.iteration > 0:
            names = [self.book.get(idea_id).strategy, *loop_variants(self.store, idea_id)]
            before = find_strategy(self.cfg.strategies_dir, names[-2])
            if before is not None and strategy_hash(before) == strategy_hash(path):
                return [f"{name}.py is identical to {names[-2]}.py: write the change the "
                        "approved proposal names"]
        spec = self.store.read(idea_id, "spec")
        return [f"{name}: {p}" for p in self.strategy_checker(name, spec)]

    def _why_unfixed(self, idea_id: str, st: LoopState, file_hash: str) -> str:
        log = open_log(self.store.root, idea_id)
        err = log.current("run_error", st.iteration)
        if err is not None and err["subject"] == file_hash and err["verdict"] == "objected":
            return (f"{st.variant} is unchanged since it crashed: {err['objections'][0][:300]}")
        if log.state("lookahead", st.iteration, file_hash) == "objected":
            return (f"{st.variant} is unchanged since its look-ahead check failed; read "
                    "`lookahead` in your context and remove what lets a decision see the future")
        return f"{st.variant} is unchanged since the objections; fix what the review asked for"

    def _strategy_problems(self, idea_id: str) -> list[str]:
        """Build every strategy file the idea rests on (v0, the approved variants, queued files)."""
        from .code_review import strategy_names

        idea = self.book.get(idea_id)
        spec = self.store.read(idea_id, "spec")
        out: list[str] = []
        for name in strategy_names(idea, read_requests(self.store.root, idea_id),
                                   loop_variants(self.store, idea_id)):
            out += [f"{name}: {p}" for p in self.strategy_checker(name, spec)]
        return out

    def _run_instruments(self, idea_id: str) -> dict | None:
        """The frozen candidate on each of the spec's other instruments, as diagnostics (ADR-0024).
        A run that cannot be made is a row with its reason, not a stall: the owner reads it. The
        network or the disk failing is a stall, as for any run."""
        from .instruments import build_report, other_instruments, write_report

        v = self.store.read(idea_id, "validation")
        spec = self.store.read(idea_id, "spec")
        cand = self.ledger.load(v.candidate_run)
        if cand is None:
            raise RuntimeError(f"the candidate run {v.candidate_run} is not in the ledger")
        name, done, errors = cand.meta.strategy, [], {}
        for ticker in other_instruments(spec, cand.meta.ticker):
            note = (f"instrument check before the holdout unlock: the frozen candidate "
                    f"{v.candidate_run[:8]} ({name}) on {ticker}, a spec instrument; "
                    "a diagnostic, nothing is chosen between instruments")
            self._say(idea_id, f"▶ {name} on {ticker}", 1)
            try:
                payload = self.instrument_runner(idea_id, name, ticker, note)
            except SystemExit as e:
                errors[ticker] = str(e.code)[:300]
                continue
            except Exception as e:  # noqa: BLE001 — a strategy or data problem on this instrument
                if _machine_failure(e):
                    raise
                errors[ticker] = f"{type(e).__name__}: {e}"[:300]
                continue
            rec = self.ledger.load(payload["run_key"])
            if rec is None or not payload.get("num_trades"):
                errors[ticker] = "the run made no trades"
                continue
            done.append((ticker, rec))
        write_report(self.cfg.ideas_dir, idea_id,
                     build_report(v.candidate_run, name, cand, done, errors))
        return None

    def _request_holdout_unlock(self, idea_id: str) -> dict:
        """Park the owner's decision to spend the one holdout look, with the computed digest."""
        from .unlock_digest import build_unlock_digest, unlock_question

        registry = TrialRegistry(self.ledger, self.book, ReadsLog(self.cfg.ideas_dir))
        digest = build_unlock_digest(idea_id, book=self.book, store=self.store,
                                     ledger=self.ledger, registry=registry,
                                     ideas_dir=self.cfg.ideas_dir)
        a = self.approvals.park(idea_id, "holdout_unlock", unlock_question(digest),
                                digest["recommendation"], evidence=digest["evidence"],
                                digest=digest)
        return {"step": "request_holdout_unlock", "role": "driver", "outcome": "parked",
                "approval": a.id, "detail": f"holdout_unlock approval {a.id}: {a.question}"}

    def _request_forward_test(self, idea_id: str) -> dict:
        """Park the owner's decision on a validated idea with a computed digest: the numbers, the
        Researcher's reading, and whether it is a new bet or one already in the book."""
        from .forward_digest import build_forward_digest, forward_question

        digest = build_forward_digest(idea_id, book=self.book, store=self.store,
                                      ledger=self.ledger)
        a = self.approvals.park(idea_id, "forward_test", forward_question(digest),
                                digest["recommendation"], evidence=digest["evidence"],
                                digest=digest)
        return {"step": "request_forward_test", "role": "driver", "outcome": "parked",
                "approval": a.id, "detail": f"forward_test approval {a.id}: {a.question}"}

    def _transition(self, idea_id: str, act: Action) -> dict | None:
        if act.step == "request_forward_test":
            return self._request_forward_test(idea_id)
        if act.step == "fetch_data":
            return self._fetch_data(idea_id)
        if act.step == "check_lookahead":
            self._run_lookahead(idea_id)
            return None
        if act.step == "run_and_measure":
            return self._run_and_measure(idea_id)
        if act.step == "spawn_children":
            spawn_children(idea_id, book=self.book, store=self.store)
            return None
        if act.step == "mark_coded":                  # coded means it builds, not that a file exists
            problems = self._strategy_problems(idea_id)
            if problems:
                raise RuntimeError("the strategy does not build: " + "; ".join(problems))
        if act.step in TRANSITION_STEPS:
            self.book.update(idea_id, status=TRANSITION_STEPS[act.step],
                             reason=f"driver: {act.step}")
        elif act.step == "reject_idea":
            v = self.store.read(idea_id, "validation")
            self.book.update(idea_id, status="rejected", verdict=v.rationale, failure=v.failure,
                             reason="validator verdict: reject")
        elif act.step == "run_instruments":
            return self._run_instruments(idea_id)
        elif act.step == "request_holdout_unlock":
            return self._request_holdout_unlock(idea_id)
        elif act.step == "unlock_holdout":
            v = self.store.read(idea_id, "validation")
            if not _unlock_approved(self.approvals, idea_id, v.candidate_run):
                raise RuntimeError("the owner has not approved spending the holdout look on "
                                   f"{v.candidate_run}; it is never spent on a role's word")
            self.unlocker(idea_id, v.candidate_run)
            if self.book.get(idea_id).status not in ("validated", "rejected"):
                raise RuntimeError("the holdout unlock left the idea undecided")

    def _window_problems(self, idea_id: str) -> list[str]:
        """What the data could not give the spec's window, while the spec still asks for it."""
        spec = self.store.read(idea_id, "spec")
        doc = read_data_report(self.cfg.ideas_dir, idea_id)
        if spec is None or doc is None or doc.get("verdict") != "spec_mismatch":
            return []
        if not report_current(doc, spec):
            return []                                  # the spec was changed: fetched again
        return [f"the fetched data does not fit the spec's window: {e['detail']}; change the "
                "window, the instruments, the timeframes or the source"
                for e in doc.get("errors", []) if e["kind"] == "spec_mismatch"]

    def _source_problems(self, idea_id: str) -> list[str]:
        """The idea has no source link, and every idea but a discretionary or data one needs one."""
        if not lacks_source_link(self.book.get(idea_id)):
            return []
        return ["no source link recorded: `hermes ideas set <idea> --link <url>` with the "
                "paper, book or data page the idea comes from (search for it; if there is "
                "none, say so in your reply)"]

    def _role_step(self, idea_id: str, act: Action, t0: float) -> dict:
        role, step, cwd, problems = act.role, act.step, None, []
        if step == "write_spec":
            problems = self._window_problems(idea_id)
            spec = self.store.read(idea_id, "spec")
            if spec is not None and not validate_spec(spec):
                problems += self._source_problems(idea_id)   # a good spec that only lacks a link
        if step == "build_infra":
            try:
                cwd = Path(self.devflow.start(idea_id).worktree)
            except ExtensionLimit as e:
                return self._park_infra(idea_id, str(e))
            except RuntimeError as e:
                return self._stall(idea_id, act, [str(e)], 1, t0)

        for attempt in range(1, self.cfg.max_attempts + 1):
            inbox.clear(self.cfg.ideas_dir, idea_id)      # nothing stale is ever committed
            prompt = self._prompt(idea_id, role, step, act, problems, cwd)
            self._say(idea_id, f"▶ {step}  {role}/{_model(role)}  attempt "
                      f"{attempt}/{self.cfg.max_attempts}")
            started = time.monotonic()
            result = self._run_role(role, idea_id, step, prompt, cwd, attempt)
            took = time.monotonic() - started
            self._say(idea_id, f"finished in {took:.0f}s"
                      + (f" · {result.tokens // 1000}k tokens" if result.tokens else "")
                      + (f" · {result.turns} turns" if result.turns else "")
                      + (f" · {result.denials} tool call(s) refused" if result.denials else ""), 1)
            if result.paused or result.reason in ("auth", "transient"):
                detail = {
                    "auth": "authentication failed (" + (result.error or "")[:120] + "); every step "
                            "would fail the same way. Log in again (`claude`, then /login) and "
                            "run again",
                    "transient": "network or service trouble that did not clear after "
                                 f"{len(self.cfg.transient_backoff)} waits (" + (result.error or "")[:120]
                                 + "); run again when it is back",
                }.get(result.reason, "the subscription limit was hit"
                      + (f" (resets {result.reset_at})" if result.reset_at else "")
                      + "; run again to resume")
                self._say(idea_id, f"⏸ {detail}", 1)
                self._log(idea_id, step=step, role=role, model=result.model, attempt=attempt,
                          outcome="paused", duration_s=took, tokens=result.tokens,
                          session_id=result.session_id, transcript=result.transcript,
                          turns=result.turns, denials=result.denials, reset_at=result.reset_at,
                          reason=result.reason or "limit")
                return {"step": step, "role": role, "outcome": "paused", "detail": detail}
            problems = [result.error or "the role reported failure"] if not result.ok \
                else self._verify(idea_id, step)
            approval = None
            if not problems and step == "build_infra":
                try:
                    approval = self.devflow.submit(idea_id, self.approvals)
                except Exception as e:  # noqa: BLE001 — a gate failure or a missing record → retry
                    problems = [getattr(e, "output", None) or str(e)]
            self._log(idea_id, step=step, role=role, model=result.model, attempt=attempt,
                      outcome="verified" if not problems else "failed: " + "; ".join(problems)[:200],
                      duration_s=took, tokens=result.tokens, session_id=result.session_id,
                      transcript=result.transcript, turns=result.turns, denials=result.denials)
            if problems:
                self._say(idea_id, "✘ not accepted:", 1)
                for p in problems:
                    self._say(idea_id, f"- {p[:300]}", 2)
                if attempt < self.cfg.max_attempts:
                    self._say(idea_id, "↻ retrying with that list", 1)
            else:
                self._say(idea_id, f"✔ {step} verified", 1)
            if not problems:
                if step == "review_iteration" and self.loop_state(idea_id).phase == "done":
                    self.store.seal(idea_id, "validation")
                if approval is not None:
                    return {"step": step, "role": role, "outcome": "parked",
                            "approval": approval.id,
                            "detail": f"{approval.kind} approval {approval.id}: {approval.question}"}
                return {"step": step, "role": role, "outcome": "done", "attempts": attempt}
        return self._stall(idea_id, act, problems, self.cfg.max_attempts, t0)

    def _run_role(self, role: str, idea_id: str, step: str, prompt: str, cwd: Path | None,
                  attempt: int) -> RunResult:
        """One agent run. A network or service blip is waited out and the same attempt tried
        again (it is not the step's fault, so it does not use an attempt); the waits are bounded,
        and what is left over pauses the run."""
        waits = list(self.cfg.transient_backoff)
        sink = self._open_transcript(role, idea_id, step, prompt, attempt)
        on_event = self._on_event(idea_id, sink)
        try:
            while True:
                result = self.runner.run(role, idea_id, step, prompt, cwd=cwd, on_event=on_event)
                if result.reason != "transient" or not waits:
                    return replace(result, transcript=_rel(sink.path, self.cfg.ideas_dir))
                wait = waits.pop(0)
                self._say(idea_id, f"⏳ network or service trouble ({(result.error or '')[:100]}); "
                          f"waiting {wait:.0f}s, then the same attempt again (not counted)", 1)
                self._log(idea_id, step=step, role=role, attempt=attempt, outcome="transient",
                          detail=(result.error or "")[:200], waited_s=wait)
                self.cfg.sleep(wait)
        finally:
            sink.close()

    def _open_transcript(self, role: str, idea_id: str, step: str, prompt: str,
                         attempt: int) -> TranscriptSink:
        """The attempt's record (ADR-0021): the exact prompt first, then every event. A failure
        to write it warns and never stops the step."""
        sink = TranscriptSink(
            TranscriptSink.next_path(self.cfg.ideas_dir, idea_id, step, attempt),
            secrets=secret_values(), warn=lambda m: self._say(idea_id, f"⚠ {m}", 1))
        try:
            rd = load_role(role)
            sink.header(**header_fields(rd, idea=idea_id, step=step, attempt=attempt,
                                        prompt=prompt, roles_dir=ROLES_DIR, repo=self.cfg.repo))
        except Exception as e:  # noqa: BLE001 — observability must not break the run
            sink.warn(f"transcript header not written ({e}); the step continues")
        return sink

    def _on_event(self, idea_id: str, sink: TranscriptSink):
        def handle(ev: dict) -> None:
            sink.event(ev)
            self.progress.activity(idea_id, ev)
        return handle

    # --- a ceiling per idea, across invocations ----------------------------------------

    def _spent(self, idea_id: str) -> tuple[int, int]:
        path = self.cfg.ideas_dir / idea_id / "run.jsonl"
        steps = tokens = 0
        if path.exists():
            for line in path.read_text().splitlines():
                try:
                    row = json.loads(line)
                except json.JSONDecodeError:
                    continue
                tokens += int(row.get("tokens") or 0)           # spent is spent, even on a pause
                if row.get("outcome") not in ("transient", "paused"):
                    steps += 1                                   # a wait is not a step
        return steps, tokens

    def _holdout_attempts(self, idea_id: str) -> RunSummary | None:
        """A read of held-out data that went through Hermes code (``violations.jsonl``) stops the
        idea for the owner, rather than leaving the agent to try another route. Each approval
        covers the attempts logged when it was raised (the ``n=`` in its question); a later
        attempt parks the idea again."""
        log = ViolationLog(self.cfg.ideas_dir)
        attempts = log.count(idea_id)
        if attempts == 0 or self.book.get(idea_id).status == "awaiting_approval":
            return None
        covered = max((int(a.question.rsplit("n=", 1)[1])
                       for a in self.approvals.all(idea=idea_id)
                       if a.question.startswith("holdout_violation")), default=0)
        if attempts <= covered:
            return None
        with role_env("driver", idea_id):
            a = self.approvals.park(
                idea_id, "other",
                f"holdout_violation: attempts to read held-out data, n={attempts}",
                "read violations.jsonl: if it was an accident, approve to carry on; "
                "if the agent is working around the holdout, deny to park the idea",
                evidence=[str(log.path(idea_id))])
        self._say(idea_id, f"■ {a.question}", 1)
        return RunSummary(idea_id, "parked", detail=f"approval {a.id}: {a.question}", approval=a.id)

    def _over_budget(self, idea_id: str) -> RunSummary | None:
        """``max_idea_steps`` and ``max_idea_tokens`` bound one idea across every invocation. A
        `continue` verdict that never converges, or variants that collapse into one cluster, would
        otherwise loop for as long as someone keeps running it. Each budget you approve extends
        both ceilings by one more base amount."""
        granted = sum(1 for a in self.approvals.all(idea=idea_id)
                      if a.question.startswith("idea_budget") and a.status == "approved")
        steps, tokens = self._spent(idea_id)
        cap_steps = self.cfg.max_idea_steps * (1 + granted)
        cap_tokens = self.cfg.max_idea_tokens * (1 + granted)
        if steps < cap_steps and tokens < cap_tokens:
            return None
        if self.book.get(idea_id).status == "awaiting_approval":
            return None
        with role_env("driver", idea_id):
            a = self.approvals.park(
                idea_id, "other",
                f"idea_budget used: {steps} steps (cap {cap_steps}), {tokens // 1000}k tokens "
                f"(cap {cap_tokens // 1000}k)",
                "read run.jsonl and pipeline.log: if the idea is converging, approve to extend the "
                "budget by one more base amount; if it is looping, deny to park it",
                evidence=[str(self.cfg.ideas_dir / idea_id / "run.jsonl")])
        self._say(idea_id, f"■ {a.question}", 1)
        return RunSummary(idea_id, "parked", detail=f"approval {a.id}: {a.question}", approval=a.id)

    # --- verification: outputs, not exit codes -----------------------------------------

    def _spec_objected(self, idea_id: str) -> bool:
        spec = self.store.read(idea_id, "spec")
        return spec is not None and spec_state(spec, self.store, idea_id) == "objected"

    def _lessons_objected(self, idea_id: str) -> bool:
        les = self.store.read(idea_id, "lessons")
        return les is not None and lessons_state(les, self.store, idea_id) == "objected"

    def _verify(self, idea_id: str, step: str) -> list[str]:
        s = self.store
        if step == "write_spec":
            spec = s.read(idea_id, "spec")
            if spec is None:
                return ["spec.json was not written"]
            return (validate_spec(spec) or self._window_problems(idea_id)
                    or self._source_problems(idea_id))
        if step == "review_spec":
            spec = s.read(idea_id, "spec")
            if spec is None or spec_state(spec, s, idea_id) == "pending":
                return ["the spec was neither approved nor given objections"]
            return []
        if step == "review_lessons":
            les = s.read(idea_id, "lessons")
            if les is None or lessons_state(les, s, idea_id) == "pending":
                return ["the lessons were neither approved nor given objections"]
            return []
        if step == "write_variant":
            return self._variant_problems(idea_id)
        if step == "review_code":
            st = self.loop_state(idea_id)
            if st.phase == "review_code":
                return [f"not reviewed yet: {st.variant} "
                        "(`hermes pipeline review-code <idea> --strategy <name> --approve` or "
                        "`--object <text>`)"]
            return []
        if step == "fix_variant":
            return self._variant_problems(idea_id, fixing=True)
        if step == "reflect_iteration":
            st = self.loop_state(idea_id)
            if st.phase != "reflect_iteration":
                return []
            p = s.read(idea_id, "proposal")
            if p is not None and p.iteration == st.iteration + 1:
                return ["proposal.json is unchanged since the Validator sent it back: change "
                        "the proposal to answer `proposal_reviews` in your context"]
            return [f"proposal.json for v{st.iteration + 1} was not written (an inbox file "
                    "`proposal.json`; `hermes pipeline schema proposal` prints the shape)"]
        if step == "review_iteration":
            if self.loop_state(idea_id).phase == "review_iteration":
                return ["no ruling was recorded: write the inbox file `iteration_review.json` "
                        "(`hermes pipeline schema iteration_review`); a `continue` needs the "
                        "Quant's proposal to approve"]
            return []
        if step == "reflect":
            lessons = s.read(idea_id, "lessons")
            if lessons is None:
                return ["lessons.json was not written"]
            return validate_lessons(
                lessons, idea_status=self.book.get(idea_id).status,
                has_runs=any(e.meta.idea == idea_id for e in self.ledger.entries()))
        if step == "build_infra":
            return []                              # verified by DevFlow.submit
        return []

    # --- parking and logging -----------------------------------------------------------

    def _stall(self, idea_id: str, act: Action, problems: list[str], attempts: int,
               t0: float) -> dict:
        why = "; ".join(problems)[:300]
        self._say(idea_id, f"■ {act.step} stalled after {attempts} attempt(s): {why}", 1)
        self._log(idea_id, step=act.step, role=act.role, attempt=attempts, outcome="stalled",
                  duration_s=time.monotonic() - t0, detail=why)
        try:
            with role_env("driver", idea_id):
                a = self.approvals.park(
                    idea_id, "other", f"driver_stalled at {act.step} after {attempts} "
                    f"attempt(s): {why}",
                    "read run.jsonl and the artifacts; fix or deny to park",
                    evidence=[str(self.cfg.ideas_dir / idea_id / "run.jsonl")])
            approval = a.id
        except (ValueError, IllegalTransition):
            approval = None
        return {"step": act.step, "role": act.role, "outcome": "stalled", "detail": why,
                "approval": approval}

    def _park_infra(self, idea_id: str, why: str) -> dict:
        with role_env("driver", idea_id):
            self.book.update(idea_id, status="parked", reason=why, failure={
                "kind": "infra", "assumption": "the capability can be built within limits",
                "detail": why})
        self._log(idea_id, step="build_infra", role="developer", attempt=1,
                  outcome="parked: " + why, duration_s=0.0)
        return {"step": "build_infra", "role": "developer", "outcome": "parked", "detail": why}

    def _log(self, idea_id: str, **fields: Any) -> None:
        path = self.cfg.ideas_dir / idea_id / "run.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        row = {"at": datetime.now(UTC).isoformat(), **fields}
        with path.open("a") as f:
            f.write(json.dumps(encode_nonfinite(row), allow_nan=False, default=str) + "\n")

    # --- prompt, validation fill, unlock ------------------------------------------------

    def context(self, idea_id: str) -> dict:
        reads = ReadsLog(self.cfg.ideas_dir)
        return build_context(idea_id, book=self.book, store=self.store, ledger=self.ledger,
                             registry=TrialRegistry(self.ledger, self.book, reads),
                             approvals=self.approvals, reads=reads,
                             thesis_path=self.cfg.thesis_file,
                             strategies_dir=self.cfg.strategies_dir)

    def _prompt(self, idea_id: str, role: str, step: str, act: Action, problems: list[str],
                cwd: Path | None) -> str:
        parts = [f"# Step `{step}` as {role} — idea {idea_id}",
                 f"It should produce: {', '.join(act.produces) or '(see your role)'}."]
        spec = inbox.spec_for(role, step)
        if spec:
            target = inbox.inbox_dir(self.cfg.ideas_dir, idea_id) / spec.file
            parts.append(
                f"Hand it over with the Write tool: Write {target} "
                f"(JSON; `hermes pipeline schema {spec.artifact}` prints the shape). "
                "A hook checks the file when you write it and tells you what to fix; fix it with "
                "Edit in this same session. Do not write the artifact anywhere else.")
        if cwd:
            parts.append(f"Work only in the git worktree {cwd}.")
        if problems:
            parts += ["", "The previous attempt failed verification. Fix exactly this:"]
            parts += [f"- {p}" for p in problems]
        context = self.context(idea_id)
        if role == "quant" and step == "reflect_iteration":
            context.pop("validation", None)   # the Quant proposes from the numbers, not the verdict
        parts += ["", render_context(context)]
        return "\n".join(parts)

    # --- the variant loop: run and measure -----------------------------------------------

    def loop_state(self, idea_id: str) -> LoopState:
        def file_hash(name: str) -> str | None:
            path = find_strategy(self.cfg.strategies_dir, name)
            return strategy_hash(path) if path else None

        return loop_state(self.book.get(idea_id), self.store.read(idea_id, "spec"), self.store,
                          file_hash=file_hash)

    def _variant_note(self, idea_id: str, st: LoopState) -> str:
        """Why this variant was run: the spec's own rule (v0), or the change its approved
        proposal named."""
        if st.iteration == 0:
            return "v0: the rule as specified"
        entry = next(e for e in reversed(approved_proposals(open_log(self.store.root, idea_id)))
                     if e["iteration"] == st.iteration)
        return f"{st.variant_id}: {entry['axis']} — {entry.get('change', '')}"

    def _run_and_measure(self, idea_id: str) -> dict | None:
        """One deterministic pass: ``hermes run`` the current variant, ``hermes analyze`` the
        run, compare trial clusters, then write the numbers (``measurements.json``) and the
        computed half of ``validation.json``. The marker that the pass finished is
        ``measurements.json``, written last, so a crash anywhere re-runs it (a run is cached).

        A crash of the strategy, or a variant that never trades, is a ``run_error`` entry in the
        review log keyed to the file's hash: the variant goes to ``fix_variant`` and the entry
        stops counting the moment the file changes."""
        st = self.loop_state(idea_id)
        name, vid = st.variant, st.variant_id
        path = find_strategy(self.cfg.strategies_dir, name)
        if path is None:
            raise RuntimeError(f"strategy file {name}.py is not under {self.cfg.strategies_dir}")
        file_hash = strategy_hash(path)
        approval = self._advisor_approval(idea_id, vid)
        try:
            payload = self.variant_runner(idea_id, name, vid, self._variant_note(idea_id, st),
                                          approval)
        except SystemExit as e:
            model = getattr(e, "advisor_model", None)
            if model is not None:
                return self._advisor_gate(idea_id, vid, model, str(e.code))
            return self._run_error(idea_id, st, file_hash, str(e.code))
        except Exception as e:  # noqa: BLE001 — the agent's strategy code: any crash is its fix
            if _machine_failure(e):          # not the strategy's: the step stalls, nothing to fix
                raise
            return self._run_error(idea_id, st, file_hash, f"{type(e).__name__}: {e}")
        if not payload.get("num_trades"):
            return self._run_error(idea_id, st, file_hash, (
                f"{vid} ran but produced no trades, so there is nothing to judge: find out why "
                "with `hermes run … --diagnostic` (a window with no data, a filter that never "
                "fires, a bug) and fix the strategy"))
        key = payload["run_key"]
        if unmeasured_required(self.ledger, key):
            self.analyzer(idea_id, key)
        registry = TrialRegistry(self.ledger, self.book, ReadsLog(self.cfg.ideas_dir))
        measurements, validation = fill_loop(
            idea_id, iteration=st.iteration, variant=name, run_key=key, book=self.book,
            store=self.store, ledger=self.ledger, registry=registry,
            reads=ReadsLog(self.cfg.ideas_dir))
        if self.filler is not None:          # a seam for the computed half (tests)
            validation = self.filler(idea_id, self)
        self.store.write_mechanical(idea_id, validation, role="validator")
        self.store.write(idea_id, "measurements", measurements, role="driver")
        return None

    def _run_error(self, idea_id: str, st: LoopState, file_hash: str, message: str) -> None:
        open_log(self.store.root, idea_id).append(
            "run_error", subject=file_hash, approved=False, objections=[message[-2000:]],
            reviewer="hermes", iteration=st.iteration, strategy=st.variant)
        self._say(idea_id, f"✘ {st.variant_id} failed to run: {message[-200:]}", 1)
        return None

    def _advisor_approval(self, idea_id: str, vid: str) -> str | None:
        """The approved advisor approval for this variant, if the owner gave one."""
        for a in reversed(self.approvals.all(idea=idea_id)):
            if a.kind == "advisor" and a.status == "approved" \
                    and (a.estimate or {}).get("variant") == vid:
                return a.id
        return None

    def _advisor_gate(self, idea_id: str, vid: str, model: str, refusal: str) -> dict:
        """A variant with an AI Advisor needs its own approval, with an estimate: the signal
        count comes from an advisor-off diagnostic run of the variant, the price from past billed
        calls, plus what the idea has already spent (the gate compares cumulative spend)."""
        from .advisor_estimate import estimate_advisor, history_tokens, spent_for_idea

        if self.book.get(idea_id).status == "awaiting_approval":      # the CLI already parked one
            a = self.approvals.get(self.book.get(idea_id).approval_id)
            return {"step": "run_and_measure", "role": "driver", "outcome": "parked",
                    "approval": a.id, "detail": f"{a.kind} approval {a.id}: {a.question}"}
        diag = [e for e in self.ledger.entries()
                if e.meta.idea == idea_id and e.meta.variant == vid and e.meta.kind == "diagnostic"]
        rec = self.ledger.load(diag[-1].key) if diag else None
        if rec is None:
            raise RuntimeError(
                f"{vid} uses an AI Advisor ({refusal}) and has no advisor-off run to count its "
                f"signals from: run it with the advisor off as a diagnostic "
                f"(`hermes run <strategy> --idea {idea_id} --variant {vid} --diagnostic`), "
                "then this step estimates the cost and asks for approval")
        est = estimate_advisor(model=model, signals=len(rec.trades),
                               history=history_tokens(self.ledger, model))
        spent = spent_for_idea(self.ledger, idea_id, model)
        for k in ("low", "high"):
            if est.get(k) is not None:
                est[k] = round(spent + est[k], 4)
        est.update(variant=vid, spent_before=round(spent, 4))
        a = self.approvals.park(
            idea_id, "advisor",
            f"run {vid} with the {model} advisor? ~{est['calls']} billed call(s)",
            "approve if the variant is worth its estimated cost", estimate=est)
        return {"step": "run_and_measure", "role": "driver", "outcome": "parked",
                "approval": a.id, "detail": f"advisor approval {a.id}: {a.question}"}

    def _cli_run(self, idea_id: str, name: str, variant: str, note: str,
                 approval: str | None) -> dict:
        """``hermes run <name> --idea <id> --variant <v> --note …`` in process. Raises
        ``SystemExit`` (with its reason) for a refused request, whatever the strategy raised, and
        returns the
        run's JSON payload (``run_key``, ``metrics``) otherwise; no trades is ``num_trades`` 0."""
        import contextlib
        import io

        from ..cli import EXIT_EMPTY, EXIT_OK, _load_env, build_parser
        argv = ["run", name, "--idea", idea_id, "--variant", variant, "--note", note, "--json",
                "--ideas-file", str(self.cfg.ideas_file), "--dir", str(self.cfg.strategies_dir),
                "--approvals-file", str(self.cfg.approvals_file)]
        if self.cfg.runs_dir:
            argv += ["--runs-dir", str(self.cfg.runs_dir)]
        if approval:
            argv += ["--advisor-approval", approval]
        _load_env()
        args = build_parser().parse_args(argv)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = int(args.func(args))      # not ``main``: it would swallow the refusal's reason
        if code not in (EXIT_OK, EXIT_EMPTY):
            raise SystemExit(f"hermes run {name} failed (exit {code})")
        payload = _json_document(out.getvalue())
        return {"run_key": payload["run_key"],
                "num_trades": (payload.get("metrics") or {}).get("num_trades", 0)}

    def _cli_instrument_run(self, idea_id: str, name: str, ticker: str, note: str) -> dict:
        """``hermes run <name> --symbol <ticker> --idea <id> --diagnostic --note …``: the frozen
        strategy file on another instrument, not counted as a trial."""
        import contextlib
        import io

        from ..cli import EXIT_EMPTY, EXIT_OK, _load_env, build_parser
        argv = ["run", name, "--symbol", ticker, "--idea", idea_id, "--diagnostic", "--note", note,
                "--json", "--ideas-file", str(self.cfg.ideas_file), "--dir",
                str(self.cfg.strategies_dir), "--approvals-file", str(self.cfg.approvals_file)]
        if self.cfg.runs_dir:
            argv += ["--runs-dir", str(self.cfg.runs_dir)]
        _load_env()
        args = build_parser().parse_args(argv)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = int(args.func(args))
        if code not in (EXIT_OK, EXIT_EMPTY):
            raise SystemExit(f"hermes run {name} --symbol {ticker} failed (exit {code})")
        payload = _json_document(out.getvalue())
        return {"run_key": payload["run_key"],
                "num_trades": (payload.get("metrics") or {}).get("num_trades", 0)}

    def _cli_analyze(self, idea_id: str, run_key: str) -> None:
        """``hermes analyze <key> --axes validation,deflation,null,costs``: the null test replays the
        backtest many times, so this is the expensive part of the step. The analysis writes
        ``analysis.json``; the fill reads it."""
        import contextlib
        import io

        from ..cli import EXIT_EMPTY, EXIT_OK, main
        argv = ["analyze", run_key, "--axes", ",".join(REQUIRED_AXES), "--json",
                "--ideas-file", str(self.cfg.ideas_file), "--dir", str(self.cfg.strategies_dir),
                "--null-n", str(self.cfg.null_n)]
        if self.cfg.runs_dir:
            argv += ["--runs-dir", str(self.cfg.runs_dir)]
        with contextlib.redirect_stdout(io.StringIO()):
            code = main(argv)
        if code not in (EXIT_OK, EXIT_EMPTY):       # EXIT_EMPTY: an axis could not run; the fill says so
            raise RuntimeError(f"hermes analyze {run_key} failed (exit {code})")

    def _cli_unlock(self, idea_id: str, run_key: str) -> None:
        from ..cli import EXIT_EMPTY, EXIT_OK, main
        argv = ["holdout", "unlock", idea_id, "--run-key", run_key, "--json",
                "--ideas-file", str(self.cfg.ideas_file), "--out-dir", str(self.cfg.ideas_dir),
                "--dir", str(self.cfg.strategies_dir)]
        if self.cfg.runs_dir:
            argv += ["--runs-dir", str(self.cfg.runs_dir)]
        code = main(argv)
        if code not in (EXIT_OK, EXIT_EMPTY):         # EXIT_EMPTY is a failed holdout: a result
            raise RuntimeError(f"holdout unlock failed (exit {code})")


__all__ = ["Driver", "DriverConfig", "RunSummary", "ScriptedRunner", "role_env", "EXIT_PAUSED",
           "STEP_ROLE"]
