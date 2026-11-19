"""Is the fetched history enough for the window the spec asks for? (workflow review item 2)

Deterministic, over ``data_fetch.json`` rows: the first bar, the holdout cut and the bar count are
facts the fetch already recorded. ``spec_mismatch`` goes back to the Researcher (the spec asks for
something the data is not); ``too_short`` ends the idea, because more infrastructure does not make
history longer.
"""

from __future__ import annotations

import json
from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .data_check import matches_spec, spec_stamp
from .holdout import MIN_IN_SAMPLE


@dataclass
class WindowCheck:
    verdict: str = "ok"                      # ok | spec_mismatch | too_short
    problems: list[str] = field(default_factory=list)


def _day(value: object) -> date:
    return datetime.fromisoformat(str(value)).date()


def check_window(window: dict, rows: list[dict]) -> WindowCheck:
    start, end = date.fromisoformat(window["start"]), date.fromisoformat(window["end"])
    out = WindowCheck()

    def flag(verdict: str, problem: str) -> None:
        if verdict == "too_short" or out.verdict == "ok":      # too_short outranks spec_mismatch
            out.verdict = verdict
        out.problems.append(problem)

    for r in rows:
        name = f"{r['instrument']} {r['timeframe']}"
        if not r.get("bars"):
            flag("too_short", f"{name}: no bars were fetched")
            continue
        first = _day(r["first"])
        if first > start:
            flag("spec_mismatch", f"{name}: data starts {first}, the spec's window starts {start}")
        if not r.get("holdout_start"):
            flag("too_short", f"{name}: no holdout can be carved: the history is too short")
            continue
        held = _day(r["holdout_start"])
        if end > held:
            flag("spec_mismatch", f"{name}: the spec's window ends {end}, inside the holdout, "
                                  f"which starts {held}")
        if held - max(first, start) < MIN_IN_SAMPLE:
            flag("too_short", f"{name}: the in-sample span {max(first, start)} to {held} is "
                              f"under {MIN_IN_SAMPLE.days} days")
    return out


def data_window_path(ideas_dir: Path | str, idea_id: str) -> Path:
    return Path(ideas_dir) / idea_id / "data_window.json"


def read_data_window(ideas_dir: Path | str, idea_id: str) -> dict | None:
    path = data_window_path(ideas_dir, idea_id)
    return json.loads(path.read_text()) if path.exists() else None


def write_data_window(ideas_dir: Path | str, idea_id: str, check: WindowCheck, spec: Any) -> Path:
    path = data_window_path(ideas_dir, idea_id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({**asdict(check), "window": dict(spec.window), **spec_stamp(spec)},
                               indent=2, allow_nan=False) + "\n")
    return path


def window_current(doc: dict | None, spec: Any) -> bool:
    """A window check holds only for the instruments, timeframes and window it was run for."""
    return matches_spec(doc, spec) and doc is not None and doc.get("window") == dict(spec.window)
