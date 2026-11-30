"""The spec's other instruments: the frozen candidate run on each one before the holdout is asked for.

A spec names the instruments the claim covers, and a falsifier that usually says something about
them ("any instrument with a negative net mean R"). The variant loop runs one symbol, so before
this stage nothing measured the rest and the owner was asked to spend the one holdout look on a
claim that was only tested on one market (ADR-0024).

``instruments.json`` is written by the driver, never by a role: the candidate's own run plus one
diagnostic run of the same frozen strategy file per other instrument, with the numbers an owner
reads (trades, Sharpe, net mean R, mean R by year). Diagnostics are not trials (ADR-0013): nothing
is chosen between them, the rule is the same file.
"""

from __future__ import annotations

import json
import statistics
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .locking import atomic_write_text

REPORT = "instruments.json"


def report_path(ideas_dir: Path | str, idea_id: str) -> Path:
    return Path(ideas_dir) / idea_id / REPORT


def read_report(ideas_dir: Path | str, idea_id: str) -> dict | None:
    path = report_path(ideas_dir, idea_id)
    return json.loads(path.read_text()) if path.exists() else None


def write_report(ideas_dir: Path | str, idea_id: str, doc: dict) -> Path:
    path = report_path(ideas_dir, idea_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_text(path, json.dumps(doc, indent=2) + "\n")
    return path


def other_instruments(spec: Any, candidate_ticker: str) -> list[str]:
    """The spec's instruments the candidate run did not cover, in the spec's order."""
    seen: list[str] = []
    for t in getattr(spec, "instruments", None) or []:
        if t != candidate_ticker and t not in seen:
            seen.append(t)
    return seen


def is_current(report: dict | None, candidate_run: str, wanted: list[str]) -> bool:
    """The report was made for this candidate and covers every instrument asked for. A run that
    failed is recorded as an error row and counts as done: the owner reads why."""
    if not report or report.get("candidate_run") != candidate_run:
        return False
    have = {r["ticker"] for r in report.get("rows", [])}
    return all(t in have for t in wanted)


def _r_multiple(trade: dict) -> float | None:
    """Net profit in units of the initial risk (size times the distance to the stop)."""
    stop, size, entry = trade.get("stop_loss"), trade.get("size"), trade.get("entry_price")
    if stop is None or not size or entry is None:
        return None
    risk = abs(entry - stop) * size
    return None if risk <= 0 else trade["net_pnl"] / risk


def run_stats(record: Any) -> dict:
    """What an owner reads of one run: trades, Sharpe and return, and the net mean R overall and
    by exit year. ``None`` where the run's trades carry no stop to measure R against."""
    trades = record.result.get("trades") or []
    rs, by_year = [], {}
    for t in trades:
        r = _r_multiple(t)
        if r is None:
            continue
        rs.append(r)
        by_year.setdefault(str(t["exit_time"])[:4], []).append(r)
    m = record.metrics
    return {
        "run_key": record.key, "trades": len(trades), "sharpe": m.get("sharpe"),
        "total_return": m.get("total_return"),
        "net_mean_r": statistics.fmean(rs) if rs else None,
        "mean_r_by_year": {y: {"trades": len(v), "mean_r": statistics.fmean(v)}
                           for y, v in sorted(by_year.items())},
    }


def build_report(candidate_run: str, strategy: str, candidate: Any, others: list[tuple[str, Any]],
                 errors: dict[str, str]) -> dict:
    """``others`` are ``(ticker, run record)`` of the diagnostic runs; ``errors`` maps a ticker
    whose run could not be made to why."""
    rows = [{"ticker": candidate.meta.ticker, "role": "candidate", "error": None,
             **run_stats(candidate)}]
    rows += [{"ticker": t, "role": "diagnostic", "error": None, **run_stats(rec)}
             for t, rec in others]
    rows += [{"ticker": t, "role": "diagnostic", "error": why, "run_key": None, "trades": 0,
              "sharpe": None, "total_return": None, "net_mean_r": None, "mean_r_by_year": {}}
             for t, why in errors.items()]
    return {"candidate_run": candidate_run, "strategy": strategy,
            "at": datetime.now(UTC).isoformat(), "rows": rows}


def losers(report: dict | None) -> list[str]:
    """Instruments where the frozen rule lost (net mean R or Sharpe at or below zero), for the
    digest's recommendation. A row that could not be run is not a loser, it is unmeasured."""
    out = []
    for r in (report or {}).get("rows", []):
        if r.get("error"):
            continue
        mr, sh = r.get("net_mean_r"), r.get("sharpe")
        if (mr is not None and mr <= 0) or (mr is None and sh is not None and sh <= 0):
            out.append(r["ticker"])
    return out


def unmeasured(report: dict | None) -> list[str]:
    return [r["ticker"] for r in (report or {}).get("rows", []) if r.get("error")]
