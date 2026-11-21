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

from . import data_check as _data_check
from . import inbox
from .approvals import ApprovalBook
from .artifacts import (
    ArtifactStore,
    validate_lessons,
    validate_plan,
    validate_spec,
    validate_validation,
)
from .children import spawn_children
from .code_review import MAX_CODE_ROUNDS, code_state, find_strategy, read_requests, rounds
from .context import build_context, render_context
from .data_check import DataCheck, check_spec_data, write_data_check
from .data_fetch import read_data_fetch, real_warm, warm_rows, watching, write_data_fetch
from .dev_flow import DevFlow, ExtensionLimit
from .ideas import IdeaBook, IllegalTransition, lacks_source_link
from .jsonsafe import encode_nonfinite
from .ledger import RunLedger
from .lessons_review import MAX_LESSON_ROUNDS, lessons_rounds, lessons_state
from .locking import LockHeld, file_lock
from .lookahead_check import (
    LookaheadResult,
    check_lookahead_isolated,
    lookahead_window,
    record_lookahead,
    scan_strategy,
)
from .pipeline import Action, next_action, ran_variants, variants_without_trades
from .progress import Progress
from .reads import ReadsLog
from .roles import STEP_ROLE, RoleRunner, RunResult, load_role
from .spec_review import MAX_SPEC_ROUNDS, spec_rounds, spec_state
from .trials import TrialRegistry
from .validation_fill import REQUIRED_AXES, best_candidate, unmeasured_required
from .violations import ViolationLog
from .window_check import (
    check_window,
    read_data_window,
    window_current,
    write_data_window,
)

EXIT_PAUSED = 3
DEFAULT_MAX_STEPS = 40
DEFAULT_MAX_ATTEMPTS = 3          # 1 try + 2 retries

# Steps the driver performs itself: a library call, no agent.
TRANSITION_STEPS = {"mark_quantified": "quantified", "mark_coded": "coded",
                    "mark_testing": "testing", "resume_from_infra": "quantified"}
_DRIVER_STEPS = (*TRANSITION_STEPS, "reject_idea", "unlock_holdout", "check_data",
                 "request_forward_test", "spawn_children", "fetch_data", "check_window",
                 "check_lookahead")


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
    probe: bool = False          # fetch a week of bars to confirm an instrument; the CLI turns it on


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
                 data_checker: Callable[[Any], DataCheck] | None = None,
                 analyzer: Callable[[str, str], None] | None = None,
                 strategy_checker: Callable[[str, Any], list[str]] | None = None,
                 progress: Progress | None = None,
                 fetcher: Callable[[str, str, str], dict] | None = None,
                 lookahead_checker: Callable[[str, str], LookaheadResult] | None = None):
        self.cfg, self.runner = cfg, runner
        self.book = IdeaBook(cfg.ideas_file, holdout_dir=cfg.ideas_dir)
        self.store = ArtifactStore(cfg.ideas_dir)
        self.ledger = RunLedger(cfg.runs_dir)
        self.approvals = ApprovalBook(cfg.approvals_file, self.book)
        self.unlocker = unlocker or self._cli_unlock
        self.filler = filler
        self.data_checker = data_checker or self._default_data_check
        self.analyzer = analyzer or self._cli_analyze
        self.strategy_checker = strategy_checker or self._check_strategy
        self.fetcher = fetcher or real_warm(cfg.cache_root)
        self.lookahead_checker = lookahead_checker or self._check_lookahead
        self.progress = progress or Progress(cfg.ideas_dir)    # log only unless given a console
        self.devflow = devflow or DevFlow(cfg.repo, cfg.ideas_dir)

    # --- the loop ---------------------------------------------------------------------

    def next(self, idea_id: str) -> Action | None:
        idea = self.book.get(idea_id)
        return next_action(idea, self.store, ran_variants=ran_variants(self.ledger, idea.id),
                           strategies_dir=self.cfg.strategies_dir, approvals=self.approvals)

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
        ran = ran_variants(self.ledger, idea.id)
        for _ in range(10):
            act = next_action(idea, self.store, ran_variants=ran,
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
                    "read spec_review.json and decide"], n, t0)
        if act.step == "reflect" and self._lessons_objected(idea_id):
            n = lessons_rounds(self.store, idea_id)
            if n > MAX_LESSON_ROUNDS:
                return self._stall(idea_id, act, [
                    f"the lessons review did not converge: {n} rounds of objections; "
                    "read lessons_review.json and decide"], n, t0)
        if act.step == "fix_strategy":
            idea = self.book.get(idea_id)
            st = code_state(idea, self.store.read(idea_id, "plan"), self.store,
                            self.cfg.strategies_dir)
            worst = max((rounds(self.store, idea_id, n) for n in st.objected), default=0)
            if worst >= MAX_CODE_ROUNDS:
                return self._stall(idea_id, act, [
                    f"the code review did not converge: {worst} rounds of objections to "
                    f"{', '.join(st.objected)}; read code_review.json and decide"], worst, t0)
        return self._role_step(idea_id, act, t0)

    def _default_data_check(self, spec: Any) -> DataCheck:
        return check_spec_data(spec, cache_root=self.cfg.cache_root,
                               probe=_data_check.real_probe if self.cfg.probe else None)

    def _check_data(self, idea_id: str) -> dict | None:
        """Is the data the spec names obtainable, and whose problem is it if not? Recorded in
        ``data_check.json``. ``ok`` continues; missing credentials park an owner approval and a
        later answer re-checks; a missing capability goes to the Developer."""
        spec = self.store.read(idea_id, "spec")
        check = self.data_checker(spec)
        path = write_data_check(self.cfg.ideas_dir, idea_id, check, spec)
        self._say(idea_id, f"data check: {check.verdict}", 1)
        for r in check.rows:
            self._say(idea_id, f"· {r.instrument} {r.timeframe}: {r.state}"
                      + (f" via {r.source}" if r.source else "")
                      + (f" ({r.bars} bars)" if r.bars else "")
                      + (f" — {r.detail[:200]}" if r.detail and check.verdict != "ok" else ""), 2)
        if check.verdict == "ok":
            return None
        if check.verdict == "owner_action":
            a = self.approvals.park(
                idea_id, "other", f"data not available (needs_credentials): {check.summary()}",
                "set the missing credentials (or choose another instrument), then approve to "
                "re-check; the pipeline will not proceed on data it cannot fetch",
                evidence=[str(path)])
            return {"step": "check_data", "role": "driver", "outcome": "parked",
                    "approval": a.id, "detail": f"approval {a.id}: {a.question}"}
        self.book.update(idea_id, status="quantified", reason="driver: check_data")
        self.book.update(idea_id, status="needs_infra", reason="driver: check_data", failure={
            "kind": "infra", "assumption": "the data the spec needs can be fetched",
            "detail": check.summary()})
        return None

    def _fetch_data(self, idea_id: str) -> None:
        """Warm the cache for the rows the data check settled on, before the Quant needs it. The
        first fetch of an instrument reads its whole history to place the holdout, so it can
        take many minutes; it resumes where the cache left off if interrupted."""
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

        rows = warm_rows(self.cfg.ideas_dir, idea_id, warm=warm, on_start=start, on_done=done)
        write_data_fetch(self.cfg.ideas_dir, idea_id, rows, self.store.read(idea_id, "spec"))

    def _check_window(self, idea_id: str) -> None:
        """Does the fetched history cover the window the spec asks for, with a holdout carved?
        ``too_short`` ends the idea here (more infrastructure does not make history longer);
        ``spec_mismatch`` goes back to the Researcher with the problems."""
        spec = self.store.read(idea_id, "spec")
        rows = (read_data_fetch(self.cfg.ideas_dir, idea_id) or {}).get("rows", [])
        check = check_window(spec.window, rows)
        write_data_window(self.cfg.ideas_dir, idea_id, check, spec)
        self._say(idea_id, f"window check: {check.verdict}", 1)
        for p in check.problems:
            self._say(idea_id, f"· {p}", 2)
        if check.verdict == "too_short":
            detail = "; ".join(check.problems)
            self.book.update(idea_id, status="rejected", verdict=detail,
                             reason="driver: check_window", failure={
                                 "kind": "data_limit", "detail": detail,
                                 "assumption": "the history is long enough to test and hold out"})

    def _check_lookahead(self, idea_id: str, name: str) -> LookaheadResult:
        """The truncation test on one strategy file, in a subprocess, over the 12 months before
        the holdout (read from what the fetch recorded)."""
        rows = (read_data_fetch(self.cfg.ideas_dir, idea_id) or {}).get("rows", [])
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
        """Test every strategy file that has no result yet: the static scan first (reads that
        bypass the data sources, which the truncation test cannot see), then the truncation test.
        Both are recorded in ``lookahead.json``; a failure sends the file back to the Quant."""
        idea = self.book.get(idea_id)
        st = code_state(idea, self.store.read(idea_id, "plan"), self.store, self.cfg.strategies_dir)
        for name in st.unchecked:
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
            record_lookahead(self.cfg.ideas_dir, idea_id, name, path, result)
            self._say(idea_id, f"look-ahead check {name}: {result.status}"
                      + (f" — {result.reason}" if result.status != "passed" else ""), 1)

    def _check_strategy(self, name: str, spec: Any) -> list[str]:
        from .strategy_check import check_strategy_isolated
        return check_strategy_isolated(self.cfg.strategies_dir, name, spec)

    def _strategy_problems(self, idea_id: str) -> list[str]:
        """Build every strategy file the idea rests on (its own, and any a plan variant names)."""
        from .code_review import strategy_names

        idea = self.book.get(idea_id)
        spec = self.store.read(idea_id, "spec")
        out: list[str] = []
        for name in strategy_names(idea, self.store.read(idea_id, "plan"),
                                   read_requests(self.store.root, idea_id)):
            out += [f"{name}: {p}" for p in self.strategy_checker(name, spec)]
        return out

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
        if act.step == "check_data":
            return self._check_data(idea_id)
        if act.step == "request_forward_test":
            return self._request_forward_test(idea_id)
        if act.step == "fetch_data":
            self._fetch_data(idea_id)
            return None
        if act.step == "check_window":
            self._check_window(idea_id)
            return None
        if act.step == "check_lookahead":
            self._run_lookahead(idea_id)
            return None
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
        elif act.step == "unlock_holdout":
            v = self.store.read(idea_id, "validation")
            self.unlocker(idea_id, v.candidate_run)
            if self.book.get(idea_id).status not in ("validated", "rejected"):
                raise RuntimeError("the holdout unlock left the idea undecided")

    def _window_problems(self, idea_id: str) -> list[str]:
        """What the data could not give the spec's window, while the spec still asks for it."""
        spec = self.store.read(idea_id, "spec")
        doc = read_data_window(self.cfg.ideas_dir, idea_id)
        if spec is None or doc is None or doc.get("verdict") != "spec_mismatch":
            return []
        if not window_current(doc, spec):
            return []                                  # the spec was changed: checked again
        return [f"the fetched data does not fit the spec's window: {p}; change the window, "
                "the instruments or the timeframes" for p in doc.get("problems", [])]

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
        pre = self._precheck(idea_id, act)
        if pre:                                    # refused mechanically, before the Validator
            role, step = "quant", "write_plan"
            problems = [f"the plan cannot be reviewed yet: {p}" for p in pre]
        if step == "validate":
            self._say(idea_id, "⚙ measuring the candidate and filling the numbers  (driver; "
                      "the null test replays the backtest, so this takes a while)")
            try:
                self._fill(idea_id)
            except (ValueError, OSError, KeyError, RuntimeError) as e:
                return self._stall(idea_id, act, [f"could not compute the validation: {e}"], 1, t0)
            self._say(idea_id, "✔ numbers filled", 1)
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
                          session_id=result.session_id, reset_at=result.reset_at,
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
                      duration_s=took, tokens=result.tokens, session_id=result.session_id)
            if problems:
                self._say(idea_id, "✘ not accepted:", 1)
                for p in problems:
                    self._say(idea_id, f"- {p[:300]}", 2)
                if attempt < self.cfg.max_attempts:
                    self._say(idea_id, "↻ retrying with that list", 1)
            else:
                self._say(idea_id, f"✔ {step} verified", 1)
            if not problems:
                if step == "review_plan" and self._locked(idea_id):
                    self.store.seal(idea_id, "plan")
                if step == "validate":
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
        while True:
            result = self.runner.run(role, idea_id, step, prompt, cwd=cwd,
                                     on_event=lambda ev: self.progress.activity(idea_id, ev))
            if result.reason != "transient" or not waits:
                return result
            wait = waits.pop(0)
            self._say(idea_id, f"⏳ network or service trouble ({(result.error or '')[:100]}); "
                      f"waiting {wait:.0f}s, then the same attempt again (not counted)", 1)
            self._log(idea_id, step=step, role=role, attempt=attempt, outcome="transient",
                      detail=(result.error or "")[:200], waited_s=wait)
            self.cfg.sleep(wait)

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

    def _locked(self, idea_id: str) -> bool:
        plan = self.store.read(idea_id, "plan")
        from .pipeline import _locked
        return _locked(plan)

    def _spec_objected(self, idea_id: str) -> bool:
        spec = self.store.read(idea_id, "spec")
        return spec is not None and spec_state(spec, self.store, idea_id) == "objected"

    def _lessons_objected(self, idea_id: str) -> bool:
        les = self.store.read(idea_id, "lessons")
        return les is not None and lessons_state(les, self.store, idea_id) == "objected"

    def _precheck(self, idea_id: str, act: Action) -> list[str]:
        if act.step != "review_plan":
            return []
        plan = self.store.read(idea_id, "plan")
        return validate_plan(plan) if plan is not None else ["there is no plan.json"]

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
        if step == "write_plan":
            plan = s.read(idea_id, "plan")
            return ["plan.json was not written"] if plan is None else validate_plan(plan)
        if step == "review_plan":
            plan = s.read(idea_id, "plan")
            if plan is None:
                return ["plan.json is missing"]
            if self._locked(idea_id) or plan.review.get("objections"):
                return []                          # approved, or sent back with objections
            return ["the plan was neither approved nor given objections"]
        if step == "write_strategy":
            name = self.book.get(idea_id).strategy
            if not name:
                return ["the idea has no strategy (`hermes ideas set <idea> --strategy <name>`)"]
            if not list(Path(self.cfg.strategies_dir).rglob(f"{name}.py")):
                return [f"strategy file {name}.py is not under {self.cfg.strategies_dir}"]
            return self._strategy_problems(idea_id)         # it builds, not just exists
        if step == "run_variants":
            plan = s.read(idea_id, "plan")
            ran = ran_variants(self.ledger, idea_id)
            missing = [v["id"] for v in (plan.variants if plan else []) if v["id"] not in ran]
            if not missing:
                return []
            st = code_state(self.book.get(idea_id), plan, s, self.cfg.strategies_dir)
            if st.pending or st.objected:       # the code changed to fix it: it is read before it runs
                return []
            silent = [v for v in missing if v in variants_without_trades(self.ledger, idea_id)]
            if silent:
                return [f"variant(s) {', '.join(silent)} ran but produced no trades, so there is "
                        "nothing to judge. Find out why with `hermes run … --diagnostic` (a window "
                        "with no data, a filter that never fires, a bug) and fix the strategy; "
                        "an edit is read by the Validator before it runs again"]
            return [f"variants not run: {', '.join(missing)}"]
        if step in ("review_code", "fix_strategy"):
            idea = self.book.get(idea_id)
            st = code_state(idea, s.read(idea_id, "plan"), s, self.cfg.strategies_dir)
            if st.missing:
                return [f"strategy file(s) not found under {self.cfg.strategies_dir}: "
                        f"{', '.join(st.missing)}"]
            if step == "review_code" and st.pending:
                return [f"not reviewed yet: {', '.join(st.pending)} "
                        "(`hermes pipeline review-code <idea> --strategy <name> --approve` or "
                        "`--object <text>`)"]
            if step == "fix_strategy" and st.leaky:
                return [f"{', '.join(st.leaky)} is unchanged since its look-ahead check failed; "
                        "read `lookahead` in your context and remove what lets a decision see "
                        "the future"]
            if step == "fix_strategy" and st.objected:
                return [f"{', '.join(st.objected)} is unchanged since the objections; "
                        "fix what the review asked for"]
            return self._strategy_problems(idea_id) if step == "fix_strategy" else []
        if step == "validate":
            v = s.read(idea_id, "validation")
            return ["validation.json was not written"] if v is None else validate_validation(v)
        if step == "amend_plan":
            plan = s.read(idea_id, "plan")
            if plan is None or self._locked(idea_id):
                return ["the plan was not amended (`hermes pipeline amend-plan`)"]
            return validate_plan(plan)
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
        parts += ["", render_context(self.context(idea_id))]
        return "\n".join(parts)

    def _measure_candidate(self, idea_id: str, registry: TrialRegistry) -> None:
        """Run the axes the recommendation needs on the candidate, if its stored analysis lacks
        them. Without this the first fill answers "not measured: validation, deflation, null",
        the Validator says ``continue``, and the Quant is sent to amend a plan that was fine."""
        key, _sharpe = best_candidate(idea_id, ledger=self.ledger, registry=registry)
        if key and unmeasured_required(self.ledger, key):
            self.analyzer(idea_id, key)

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

    def _fill(self, idea_id: str) -> None:
        registry = TrialRegistry(self.ledger, self.book, ReadsLog(self.cfg.ideas_dir))
        self._measure_candidate(idea_id, registry)
        if self.filler is None:
            from .validation_fill import fill_validation
            validation = fill_validation(idea_id, book=self.book, store=self.store,
                                         ledger=self.ledger, registry=registry,
                                         reads=ReadsLog(self.cfg.ideas_dir))
        else:
            validation = self.filler(idea_id, self)
        self.store.write_mechanical(idea_id, validation, role="validator")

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
