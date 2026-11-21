"""Fetch the data the spec names, from the source the spec names, and report on it.

This is one driver step, after the spec review has approved the sources and before the idea is
``quantified``. It does, in order:

1. **preflight** — credentials and modules for each named source (offline, instant). A failure
   parks an owner approval; nothing is downloaded.
2. **fetch** — each (source, instrument, timeframe) into the bar cache. The first fetch of an
   instrument reads its whole history to place the holdout (ADR-0012): ~740k bars of 5m US500,
   many minutes. Narrated, resumable (the cache keeps every range), and no tokens are spent.
3. **window check** — the fetched history against the spec's window and the holdout.

All of it lands in ``data_report.json``: a ``verdict`` and a list of typed ``errors`` next to the
per-row facts (bars, first, last, holdout start). Anything but ``ok`` blocks the idea, and the
kind of error says whose problem it is (see ``ERROR_KINDS``).
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .data_check import _cached, matches_spec, spec_stamp

# The worst verdict wins. Who each one is for:
#   owner_action  — credentials/modules missing: the owner sets them, then approves a retry
#   fetch_failed  — the download itself failed after retries: look at the detail, then re-run
#   spec_mismatch — the data cannot give the spec's window: back to the Researcher
#   too_short     — history cannot hold a test and a holdout: the idea ends (data_limit)
ERROR_KINDS = ("credentials", "fetch_failed", "spec_mismatch", "too_short")
_VERDICT = {"credentials": "owner_action", "fetch_failed": "fetch_failed",
            "spec_mismatch": "spec_mismatch", "too_short": "too_short"}
_RANK = {"ok": 0, "spec_mismatch": 1, "fetch_failed": 2, "owner_action": 3, "too_short": 4}


def data_report_path(ideas_dir: Path | str, idea_id: str) -> Path:
    return Path(ideas_dir) / idea_id / "data_report.json"


def data_fetch_path(ideas_dir: Path | str, idea_id: str) -> Path:
    """The file older ideas have instead of ``data_report.json``; still read, never written."""
    return Path(ideas_dir) / idea_id / "data_fetch.json"


def read_data_report(ideas_dir: Path | str, idea_id: str) -> dict | None:
    path = data_report_path(ideas_dir, idea_id)
    return json.loads(path.read_text()) if path.exists() else None


def read_data_fetch(ideas_dir: Path | str, idea_id: str) -> dict | None:
    path = data_fetch_path(ideas_dir, idea_id)
    return json.loads(path.read_text()) if path.exists() else None


def report_rows(ideas_dir: Path | str, idea_id: str) -> list[dict]:
    """The per-instrument facts the fetch recorded: from the report, else the old file."""
    doc = read_data_report(ideas_dir, idea_id) or read_data_fetch(ideas_dir, idea_id) or {}
    return list(doc.get("rows", []))


def fetched(ideas_dir: Path | str, idea_id: str) -> bool:
    """The data is in the cache and nothing was wrong with it (or an older idea fetched it)."""
    doc = read_data_report(ideas_dir, idea_id)
    if doc is not None:
        return doc.get("verdict") == "ok"
    return data_fetch_path(ideas_dir, idea_id).exists()


def report_current(doc: dict | None, spec: Any) -> bool:
    """A report holds only for the instruments, timeframes, sources and window it was made for."""
    return (doc is not None and matches_spec(doc, spec)
            and doc.get("sources") == dict(spec.sources)
            and doc.get("window") == dict(spec.window))


def verdict_of(errors: list[dict]) -> str:
    worst = "ok"
    for e in errors:
        v = _VERDICT[e["kind"]]
        if _RANK[v] > _RANK[worst]:
            worst = v
    return worst


def sources_of(spec: Any, ideas_dir: Path | str, idea_id: str) -> dict[str, str]:
    """Instrument -> source: the spec's, or for a spec written before sources existed, the one
    the old data check settled on."""
    if spec.sources:
        return dict(spec.sources)
    path = Path(ideas_dir) / idea_id / "data_check.json"
    try:
        rows = json.loads(path.read_text()).get("rows", [])
    except (OSError, json.JSONDecodeError):
        return {}
    return {r["instrument"]: r["source"] for r in rows if r.get("source")}


def cache_progress(cache_root: Path | str, source: str, ticker: str, tf: str) -> str | None:
    """How far a fetch has got: the date the latest checked range reaches, or None."""
    path = Path(cache_root) / source / f"{ticker}_{tf}.checked.json"
    try:
        intervals = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError):
        return None
    if not intervals:
        return None
    return datetime.fromtimestamp(max(b for _a, b in intervals), tz=UTC).date().isoformat()


def warm_rows(spec: Any, sources: dict[str, str], *,
              warm: Callable[[str, str, str], dict],
              on_start: Callable[[str, str, str], None] | None = None,
              on_done: Callable[[dict], None] | None = None) -> list[dict]:
    """Warm each distinct (source, instrument, timeframe) the spec names, with the spec's source."""
    seen: set[tuple[str, str, str]] = set()
    out: list[dict] = []
    for ticker in spec.instruments:
        for tf in spec.timeframes:
            key = (sources.get(ticker, ""), ticker, tf)
            if not key[0] or key in seen:
                continue
            seen.add(key)
            if on_start:
                on_start(*key)
            t0 = datetime.now(UTC)
            result = warm(*key)
            row = {"instrument": key[1], "timeframe": key[2], "source": key[0],
                   "seconds": round((datetime.now(UTC) - t0).total_seconds(), 1), **result}
            out.append(row)
            if on_done:
                on_done(row)
    return out


def write_data_report(ideas_dir: Path | str, idea_id: str, spec: Any, *,
                      rows: list[dict], errors: list[dict]) -> dict:
    """Write ``data_report.json`` and return it. ``verdict`` is the worst of the errors."""
    path = data_report_path(ideas_dir, idea_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"verdict": verdict_of(errors), "errors": errors, "rows": rows,
           "window": dict(spec.window), "sources": dict(spec.sources),
           "at": datetime.now(UTC).isoformat(), **spec_stamp(spec)}
    path.write_text(json.dumps(doc, indent=2, allow_nan=False, default=str) + "\n")
    return doc


def real_warm(cache_root: Path | str) -> Callable[[str, str, str], dict]:
    """Fetch through the holdout guard: the first touch carves and freezes the holdout, reading
    the whole history into the cache; later runs read it from there."""
    def warm(source: str, ticker: str, tf: str) -> dict:
        from ..core import Symbol, Timeframe
        from .holdout import HoldoutSource
        from .sources import build_source

        guarded = HoldoutSource(build_source(source))
        timeframe = Timeframe.parse(tf)
        held = guarded.holdout_start(Symbol(ticker, source), timeframe)
        hit = _cached(Path(cache_root), ticker, timeframe)
        return {"holdout_start": held.isoformat() if held else None,
                "bars": hit[3] if hit else None, "first": hit[1] if hit else None,
                "last": hit[2] if hit else None}
    return warm


@contextmanager
def watching(say: Callable[[str], None], cache_root: Path | str, source: str, ticker: str,
             tf: str, every_s: float = 30.0) -> Iterator[None]:
    """While a long fetch runs, say how far it has got every ``every_s`` seconds."""
    stop = threading.Event()
    last: list[Any] = [None]

    def tick() -> None:
        while not stop.wait(every_s):
            now = cache_progress(cache_root, source, ticker, tf)
            if now and now != last[0]:
                last[0] = now
                say(f"· {ticker} {tf}: fetched through {now}")

    thread = threading.Thread(target=tick, daemon=True)
    thread.start()
    try:
        yield
    finally:
        stop.set()
        thread.join(timeout=2)
