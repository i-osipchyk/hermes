"""Fetch the data before the Quant needs it, in the driver, where it is free and visible.

The first ``hermes run`` of an idea freezes the holdout, and placing the cut reads an
instrument's **whole history** (ADR-0012): ~740k bars of 5m US500, many minutes the first time.
Inside an agent step that was twelve minutes of the agent polling (every turn costing tokens)
against a 30-minute timeout. Here it is a driver step: narrated, resumable (the cache keeps every
range it has fetched), and costs no tokens. It warms exactly the (source, instrument, timeframe)
rows the data check settled on, and writes ``data_fetch.json`` so it is not repeated.
"""

from __future__ import annotations

import json
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .data_check import _cached, read_data_check, spec_stamp


def data_fetch_path(ideas_dir: Path | str, idea_id: str) -> Path:
    return Path(ideas_dir) / idea_id / "data_fetch.json"


def fetched(ideas_dir: Path | str, idea_id: str) -> bool:
    return data_fetch_path(ideas_dir, idea_id).exists()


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


def warm_rows(ideas_dir: Path | str, idea_id: str, *,
              warm: Callable[[str, str, str], dict],
              on_start: Callable[[str, str, str], None] | None = None,
              on_done: Callable[[dict], None] | None = None) -> list[dict]:
    """Warm each distinct (source, instrument, timeframe) the data check found a source for."""
    check = read_data_check(ideas_dir, idea_id) or {}
    seen: set[tuple[str, str, str]] = set()
    out: list[dict] = []
    for r in check.get("rows", []):
        key = (r.get("source") or "", r["instrument"], r["timeframe"])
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


def read_data_fetch(ideas_dir: Path | str, idea_id: str) -> dict | None:
    path = data_fetch_path(ideas_dir, idea_id)
    return json.loads(path.read_text()) if path.exists() else None


def write_data_fetch(ideas_dir: Path | str, idea_id: str, rows: list[dict],
                     spec: Any = None) -> Path:
    path = data_fetch_path(ideas_dir, idea_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {"rows": rows, "at": datetime.now(UTC).isoformat(),
           **(spec_stamp(spec) if spec is not None else {})}
    path.write_text(json.dumps(doc, indent=2, allow_nan=False, default=str) + "\n")
    return path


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
