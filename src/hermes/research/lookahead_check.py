"""Truncation test for look-ahead (docs/deterministic-checks-plan.md § 6b).

Run a strategy on the full window, then on data cut at time T. Every decision made before T must
be identical. A past decision that changes when the future is added means the strategy used the
future. The check computes; nothing here judges code.
"""

from __future__ import annotations

import json
import random
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

CUT_FRACTIONS = (0.4, 0.6, 0.8)
SEED = 20261119


@dataclass
class LookaheadResult:
    status: str                              # "passed" | "failed" | "not_measured"
    cuts: list[datetime] = field(default_factory=list)
    first_difference: str | None = None
    reason: str = ""


def _all_subclasses(cls: type) -> list[type]:
    out = []
    for sub in cls.__subclasses__():
        out.append(sub)
        out.extend(_all_subclasses(sub))
    return out


@contextmanager
def _future_hidden(cutoff: datetime) -> Iterator[None]:
    """For the length of the block no ``DataSource`` returns a bar stamped after ``cutoff``.

    Patching the classes, not ``bt.source``, because a strategy file builds its own source and
    hands the same object to itself and to the Backtest; swapping ``bt.source`` would leave the
    strategy's copy seeing everything. A read that bypasses ``DataSource`` (a file, a URL) is not
    covered; that is the static scan's job (plan § 6c).
    """
    from ..data import DataSource

    patched: list[tuple[type, Any]] = []
    for cls in [DataSource, *_all_subclasses(DataSource)]:
        original = cls.__dict__.get("history")
        if original is None:
            continue

        def clamped(self, instrument, timeframe, start, end, *a, _orig=original, **kw):
            bars = _orig(self, instrument, timeframe, start, min(end, cutoff), *a, **kw)
            return [b for b in bars if b.timestamp <= cutoff]

        patched.append((cls, original))
        cls.history = clamped  # type: ignore[method-assign]
    try:
        yield
    finally:
        for cls, original in patched:
            cls.history = original  # type: ignore[method-assign]


def _entries(result: Any, before: datetime) -> list[tuple]:
    return sorted((t.entry_time, t.side.name, t.size, t.entry_price)
                  for t in result.trades if t.entry_time < before)


def _first_difference(want: list[tuple], got: list[tuple], cut: datetime) -> str:
    for w, g in zip(want, got, strict=False):
        if w != g:
            return f"cut {cut:%Y-%m-%d %H:%M}: full run entered {w}, truncated run {g} (different)"
    if len(want) > len(got):
        return f"cut {cut:%Y-%m-%d %H:%M}: full run entered {want[len(got)]}, truncated run did not (missing)"
    return f"cut {cut:%Y-%m-%d %H:%M}: truncated run entered {got[len(want)]}, full run did not (extra)"


def check_lookahead(build: Callable[..., Any], *, start: datetime, end: datetime,
                    bar: timedelta = timedelta(hours=1)) -> LookaheadResult:
    reference = build(start=start, end=end).run()
    rng = random.Random(SEED)
    span = end - start
    cuts = [start + span * (f + rng.uniform(-0.02, 0.02)) for f in CUT_FRACTIONS]
    measured = False
    for cut in cuts:
        horizon = cut - bar
        want = _entries(reference, horizon)
        with _future_hidden(cut):
            got = _entries(build(start=start, end=cut).run(), horizon)
        measured = measured or bool(want)
        if want != got:
            return LookaheadResult("failed", cuts, _first_difference(want, got, cut),
                                   f"decisions before {cut:%Y-%m-%d %H:%M} changed when the "
                                   "future was removed")
    if not measured:
        return LookaheadResult("not_measured", cuts, reason="no decision before any cut")
    return LookaheadResult("passed", cuts)


# --- the static scan (plan § 6c) -----------------------------------------------------------

_BANNED_MODULES = {"requests", "urllib", "http", "socket", "subprocess", "httpx", "aiohttp"}
_BANNED_NAMES = {"BarCache": "the bar cache"}
_BANNED_ATTRS = {"read_csv", "read_parquet", "read_json", "read_feather", "read_pickle",
                 "read_excel", "read_text", "read_bytes", "urlopen"}
_CACHE_PREFIXES = ("hermes.data.cache", "hermes.data.holdout")


def scan_strategy(path: Path | str) -> list[str]:
    """Reads that bypass the Backtest's data sources, where the truncation test cannot see them.

    An allow-list over the AST, not a sandbox: it stops accidents, not a determined author.
    Strategies may build their own ``DataSource`` (the truncation test covers that) and load a
    sibling base file; they may not open files, fetch URLs, spawn processes, read the
    environment or touch the bar cache.
    """
    import ast

    tree = ast.parse(Path(path).read_text(), filename=str(path))
    out: list[str] = []
    docstrings = {id(n.body[0].value) for n in ast.walk(tree)
                  if isinstance(n, ast.Module | ast.FunctionDef | ast.ClassDef) and n.body
                  and isinstance(n.body[0], ast.Expr)}

    def flag(node: ast.AST, what: str) -> None:
        out.append(f"line {node.lineno}: {what}")  # type: ignore[attr-defined]

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for a in node.names:
                if a.name.split(".")[0] in _BANNED_MODULES:
                    flag(node, f"imports {a.name}; read data through the Backtest's source")
                if a.name.startswith(_CACHE_PREFIXES):
                    flag(node, f"imports {a.name}, the bar cache")
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod.split(".")[0] in _BANNED_MODULES:
                flag(node, f"imports from {mod}; read data through the Backtest's source")
            if mod.startswith(_CACHE_PREFIXES):
                flag(node, f"imports from {mod}, the bar cache")
            for a in node.names:
                if a.name in _BANNED_NAMES:
                    flag(node, f"imports {a.name}, {_BANNED_NAMES[a.name]}")
        elif isinstance(node, ast.Call):
            f = node.func
            if isinstance(f, ast.Name) and f.id == "open":
                flag(node, "calls open(); a file read is invisible to the truncation test")
            elif isinstance(f, ast.Attribute) and f.attr in _BANNED_ATTRS:
                flag(node, f"calls .{f.attr}(); a file read is invisible to the truncation test")
        elif isinstance(node, ast.Attribute):
            if (node.attr == "environ" and isinstance(node.value, ast.Name)
                    and node.value.id == "os"):
                flag(node, "reads os.environ")
        elif (isinstance(node, ast.Constant) and isinstance(node.value, str)
              and id(node) not in docstrings):
            if ".hermes_cache" in node.value:
                flag(node, "names .hermes_cache, the bar cache")
    return sorted(set(out), key=lambda m: int(m.split(":")[0].split()[1]))


# --- the result log: ``lookahead`` entries of reviews.jsonl ---------------------------------

def read_lookahead(ideas_dir: Path | str, idea_id: str) -> list[dict]:
    """Every result, oldest first, as ``{strategy, hash, status, cuts, first_difference, reason,
    at}``."""
    from .reviews import open_log

    return [{"strategy": e.get("strategy"), "hash": e["subject"],
             "status": e.get("status", "failed" if e["verdict"] == "objected" else "passed"),
             "cuts": e.get("cuts", []), "first_difference": e.get("first_difference"),
             "reason": e.get("reason", ""), "at": e["at"]}
            for e in open_log(ideas_dir, idea_id).entries("lookahead")]


def record_lookahead(ideas_dir: Path | str, idea_id: str, name: str, path: Path | str,
                     result: LookaheadResult, *, iteration: int | None = None) -> None:
    """Append the result for the file as it is right now (keyed by ``strategy_hash``, like the
    code review: any edit makes it unchecked again). A failed check is an objection; a
    ``not_measured`` one is not, but is recorded as it was."""
    from .ledger import strategy_hash
    from .reviews import open_log

    failed = result.status == "failed"
    objections = [result.first_difference or result.reason or "the truncation test failed"] \
        if failed else []
    from .loop import current_iteration

    log = open_log(ideas_dir, idea_id)
    log.append(
        "lookahead", subject=strategy_hash(Path(path)), approved=not failed,
        objections=objections, reviewer="hermes", strategy=name,
        iteration=current_iteration(log) if iteration is None else iteration,
        status=result.status, cuts=[c.isoformat() for c in result.cuts],
        first_difference=result.first_difference, reason=result.reason)


def latest_lookahead(results: list[dict], name: str, h: str) -> dict | None:
    for r in reversed(results):
        if r.get("strategy") == name and r.get("hash") == h:
            return r
    return None


# --- the window and the isolated runner ----------------------------------------------------

TIMEOUT_S = 900.0
WINDOW_DAYS = 365


def lookahead_window(rows: list[dict], ticker: str) -> dict | None:
    """The 12 months before the holdout (all in-sample history if shorter), from the fetched
    ``data_fetch.json`` rows; the row of the strategy's own instrument, else the first. ``None``
    when no holdout was carved: there is then nothing safe to read."""
    row = next((r for r in rows if r.get("instrument") == ticker), rows[0] if rows else None)
    if row is None or not row.get("holdout_start") or not row.get("first"):
        return None
    end = datetime.fromisoformat(str(row["holdout_start"])).date()
    first = datetime.fromisoformat(str(row["first"])).date()
    start = max(first, end - timedelta(days=WINDOW_DAYS))
    return {"start": start.isoformat(), "end": end.isoformat()}


def _utc(value: str) -> datetime:
    d = datetime.fromisoformat(value)
    return d if d.tzinfo else d.replace(tzinfo=UTC)


def check_lookahead_isolated(strategies_dir: Path | str, name: str, window: dict) -> LookaheadResult:
    """``check_lookahead`` on a strategy file, in a subprocess with the research environment, so
    the agent's code never runs inside the driver."""
    import os
    import subprocess
    import sys

    payload = json.dumps({"dir": str(strategies_dir), "name": name, **window})
    env = {**os.environ, "HERMES_RESEARCH": "1", "HERMES_ROLE": "quant"}
    try:
        done = subprocess.run([sys.executable, "-m", "hermes.research.lookahead_check"],
                              input=payload, capture_output=True, text=True, timeout=TIMEOUT_S,
                              env=env)
    except subprocess.TimeoutExpired:
        return LookaheadResult("not_measured",
                               reason=f"{name}: the check took more than {TIMEOUT_S:.0f}s")
    last = done.stdout.strip().splitlines()[-1:] or [""]
    try:
        doc = json.loads(last[0])
        return LookaheadResult(doc["status"], [_utc(c) for c in doc.get("cuts", [])],
                               doc.get("first_difference"), doc.get("reason", ""))
    except (json.JSONDecodeError, KeyError):
        tail = (done.stderr or done.stdout).strip().splitlines()[-3:]
        return LookaheadResult("not_measured", reason=f"{name} could not be run: "
                               + " | ".join(tail or [f"exit {done.returncode}"]))


def _run_one(req: dict) -> LookaheadResult:
    from dataclasses import replace

    from .discovery import discover_all
    from .holdout import base_timeframe

    name = req["name"]
    working, broken = discover_all(Path(req["dir"]))
    for b in broken:
        if b.name == name:
            return LookaheadResult("not_measured", reason=f"{name}.py does not import: {b.error}")
    entry = next((e for e in working if e.name == name), None)
    if entry is None:
        return LookaheadResult("not_measured", reason=f"no strategy named {name!r}")
    if entry.is_universe or entry.build_backtest is None:
        return LookaheadResult("not_measured", reason="a universe strategy is not tested for "
                               "look-ahead yet (the truncation test replays one Backtest)")
    factory = entry.build_backtest

    def build(**kw):
        return replace(factory(), **kw)

    bar = timedelta(seconds=base_timeframe(build()).seconds)
    return check_lookahead(build, start=_utc(req["start"]), end=_utc(req["end"]), bar=bar)


def _main() -> None:
    import sys

    req = json.loads(sys.stdin.read())
    try:
        r = _run_one(req)
    except Exception as e:  # noqa: BLE001 — the factory and the strategy are the agent's code
        r = LookaheadResult("not_measured", reason=f"{req.get('name')}: {type(e).__name__}: {e}")
    print(json.dumps({"status": r.status, "cuts": [c.isoformat() for c in r.cuts],
                      "first_difference": r.first_difference, "reason": r.reason}))


if __name__ == "__main__":
    _main()
