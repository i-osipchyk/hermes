"""A project in ``tmp_path`` and scripted roles that walk an idea through the pipeline,
writing through the real guards (permissions, plan lock, transitions)."""

from __future__ import annotations

import json
import random
from datetime import UTC, datetime, timedelta

from hermes.research.artifacts import Lessons, Validation
from hermes.research.driver import Driver, DriverConfig, ScriptedRunner, role_env
from hermes.research.ledger import RunLedger, RunMeta
from hermes.research.lessons_review import record_lessons_review
from hermes.research.spec_review import record_spec_review
from tests.artifact_helpers import good_spec

T0 = datetime(2023, 1, 2, tzinfo=UTC)


def save_run(ledger: RunLedger, key: str, idea: str, variant: str | None, seed: int,
             kind: str = "trial", ticker: str = "T") -> None:
    rng, eq, equity = random.Random(seed), 10_000.0, []
    for i in range(120):
        eq *= 1 + rng.gauss(0.0004, 0.01)
        equity.append(((T0 + timedelta(days=i, hours=20)).isoformat(), eq))
    meta = RunMeta(strategy="s1", strategy_hash="h", source="memory", ticker=ticker, universe=None,
                   start=T0.isoformat(), end=(T0 + timedelta(days=120)).isoformat(), params={},
                   sizer="", unconstrained=False, created_at=(T0 + timedelta(minutes=seed)).isoformat(),
                   idea=idea, kind=kind, variant=variant)
    trades = [{"side": "sell", "entry_time": (T0 + timedelta(days=seed % 50 + 7 * j)).isoformat()}
              for j in range(10)]
    ledger.save(key, {"equity_curve": equity, "trades": trades, "metrics": {"sharpe": 0.8}}, meta)


class Project:
    def __init__(self, tmp_path, *, runner=None, **driver_kw):
        self.tmp = tmp_path
        self.sleeps: list[float] = []              # waits the driver would have slept
        self.cfg = DriverConfig(
            ideas_file=tmp_path / "ideas.json", ideas_dir=tmp_path / "ideas",
            approvals_file=tmp_path / "approvals.json", thesis_file=tmp_path / "thesis.md",
            runs_dir=tmp_path / "runs", strategies_dir=tmp_path / "strategies",
            repo=tmp_path / "repo", sleep=self.sleeps.append)
        (tmp_path / "strategies").mkdir(parents=True, exist_ok=True)
        self.runner = runner or ScriptedRunner(self.happy_scripts())
        self.data_verdict = "ok"
        self.analyzed: list[tuple[str, str]] = []
        self.fetched: list[tuple[str, str, str]] = []
        self.fetch_error: Exception | None = None
        self.fetch_row: dict = {"holdout_start": "2025-01-01T00:00:00+00:00", "bars": 90_000,
                                "first": "2010-01-01T00:00:00+00:00",
                                "last": "2026-11-01T00:00:00+00:00"}
        self.lookahead_script: list = []            # results to hand out in order, then "passed"
        self.lookahead_calls: list[tuple[str, str]] = []
        self.variant_runs: list[tuple] = []
        driver_kw.setdefault("variant_runner", self.run_variant)
        driver_kw.setdefault("instrument_runner", self.run_instrument)
        self.instrument_runs: list[tuple[str, str]] = []
        self.driver = Driver(self.cfg, self.runner, unlocker=self.unlock, filler=self.fill,
                             lookahead_checker=self.lookahead,
                             preflighter=self.preflight, analyzer=self.analyze,
                             strategy_checker=lambda name, spec: [], fetcher=self.fetch, **driver_kw)
        self.book, self.store = self.driver.book, self.driver.store
        self.ledger, self.approvals = self.driver.ledger, self.driver.approvals
        self.unlocked: list[str] = []
        self.recommendation = "ready_for_unlock"

    def idea(self, **kw) -> str:
        return self.book.add("gold london break", source="discretionary", **kw).id

    # --- the scripted roles ----------------------------------------------------------

    def happy_scripts(self) -> dict:
        return {
            ("researcher", "write_spec"): lambda i, p: self.store.write(i, "spec", good_spec()),
            ("quant", "write_variant"): self._write_variant,
            ("quant", "fix_variant"): self._fix_variant,
            ("validator", "review_code"): self._review_code,
            ("quant", "reflect_iteration"): self._reflect_iteration,
            ("validator", "review_iteration"): self._review_iteration,
            ("validator", "review_lessons"): lambda i, p: record_lessons_review(
                self.store, i, approved=True, objections=[], reviewer="v"),
            ("validator", "review_spec"): lambda i, p: record_spec_review(
                self.store, i, approved=True, objections=[], reviewer="v"),
            ("researcher", "reflect"): lambda i, p: self.store.write(i, "lessons", Lessons(
                outcome="done", would_change_my_mind="a different instrument",
                tested={"clusters": ["c1"]},
                failure={"kind": "no_edge", "assumption": "momentum persists"})),
        }

    # --- the loop's scripted roles ---------------------------------------------------

    def state(self, idea):
        from hermes.research.code_review import find_strategy
        from hermes.research.ledger import strategy_hash
        from hermes.research.loop import loop_state

        def h(name):
            path = find_strategy(self.tmp / "strategies", name)
            return strategy_hash(path) if path else None
        return loop_state(self.book.get(idea), self.store.read(idea, "spec"), self.store,
                          file_hash=h)

    def _inbox(self, idea, role, step, data):
        from hermes.research import inbox
        path = inbox.inbox_dir(self.cfg.ideas_dir, idea) / inbox.spec_for(role, step).file
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data))
        problems = inbox.commit(role, step, idea, path, ctx=inbox.Context(
            self.store, self.book, self.ledger, self.cfg.strategies_dir))
        assert not problems, problems

    def _write_variant(self, idea, prompt):
        st = self.state(idea)
        (self.tmp / "strategies" / f"{st.variant or 's1'}.py").write_text(
            f"# variant {st.iteration}\n")
        if st.iteration == 0:
            self.book.update(idea, strategy="s1")

    def _fix_variant(self, idea, prompt):
        path = self.tmp / "strategies" / f"{self.state(idea).variant}.py"
        path.write_text(path.read_text() + "# fixed\n")

    def _review_code(self, idea, prompt):
        from hermes.research.code_review import record_review
        st = self.state(idea)
        record_review(self.store, idea, st.variant, self.tmp / "strategies",
                      approved=True, objections=[], reviewer="v", iteration=st.iteration)

    def _reflect_iteration(self, idea, prompt):
        n = self.state(idea).iteration
        self._inbox(idea, "quant", "reflect_iteration", {
            "iteration": n + 1, "recommendation": "stop", "reading": "nothing left to try"})

    def _review_iteration(self, idea, prompt):
        self._inbox(idea, "validator", "review_iteration", {
            "verdict": self.recommendation, "rationale": "the gate reads as recommended",
            "failure": {"kind": "no_edge", "assumption": "momentum persists"}
            if self.recommendation == "reject" else None})

    def run_variant(self, idea, name, variant, note, approval):
        """Stands for ``hermes run``: one run per variant, with trades."""
        self.variant_runs.append((name, variant, note, approval))
        key = f"{idea}-{variant}"
        save_run(self.ledger, key, idea, variant, 100 + 37 * len(self.variant_runs))
        return {"run_key": key, "num_trades": 10}

    def run_instrument(self, idea, name, ticker, note):
        """Stands for ``hermes run --symbol <ticker> --diagnostic``."""
        self.instrument_runs.append((name, ticker))
        key = f"{idea}-{ticker}"
        save_run(self.ledger, key, idea, None, 7 + len(self.instrument_runs), kind="diagnostic",
                 ticker=ticker)
        return {"run_key": key, "num_trades": 10}

    # --- the driver's seams ----------------------------------------------------------

    def fetch(self, source, ticker, tf):
        if self.fetch_error is not None:
            raise self.fetch_error
        self.fetched.append((source, ticker, tf))
        return dict(self.fetch_row)

    def lookahead(self, idea, name):
        from hermes.research.lookahead_check import LookaheadResult
        self.lookahead_calls.append((idea, name))
        return self.lookahead_script.pop(0) if self.lookahead_script else LookaheadResult("passed")

    def analyze(self, idea, run_key):
        self.analyzed.append((idea, run_key))

    def preflight(self, spec):
        if self.data_verdict == "owner_action":
            return [{"kind": "credentials", "source": "pepperstone", "instrument": "XAUUSD",
                     "detail": "pepperstone needs CTRADER_ACCOUNT_ID"}]
        return []

    def fill(self, idea, driver):
        return Validation(recommendation=self.recommendation, recommendation_reason="test",
                          candidate_run=f"{idea}-v0", evidence="sufficient")

    def unlock(self, idea, run_key):
        self.unlocked.append(run_key)
        path = self.cfg.ideas_dir / idea / "holdout.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"state": "done", "passed": True}))
        with role_env("driver"):
            self.book.update(idea, status="validated", verdict="held out")

    def run(self, idea, **kw):
        """``driver.run``, answering a ``holdout_unlock`` approval as the owner would (ADR-0024):
        for the tests of everything that happens past the unlock. A different approval, or any
        other stop, is returned as it is."""
        while True:
            summary = self.driver.run(idea, **kw)
            pending = [a for a in self.approvals.all(idea=idea, pending_only=True)
                       if a.kind == "holdout_unlock"]
            if summary.stopped != "parked" or not pending:
                return summary
            self.approvals.answer(pending[0].id, "approved", "test owner")

    def history(self, idea):
        return [(h["from"], h["to"], h["by"]) for h in self.book.get(idea).history]

    def run_log(self, idea):
        path = self.cfg.ideas_dir / idea / "run.jsonl"
        return [json.loads(ln) for ln in path.read_text().splitlines()] if path.exists() else []
