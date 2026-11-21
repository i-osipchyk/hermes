"""Is the fetched history enough for the window the spec asks for? (workflow review item 2)

Deterministic, over the rows of ``data_report.json`` (the fetch step runs it): the first bar, the
holdout cut and the bar count are facts the fetch already recorded. ``spec_mismatch`` goes back to
the Researcher (the spec asks for something the data is not); ``too_short`` ends the idea, because
more infrastructure does not make history longer.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

from .holdout import MIN_IN_SAMPLE


@dataclass
class WindowCheck:
    verdict: str = "ok"                      # ok | spec_mismatch | too_short
    problems: list[str] = field(default_factory=list)
    errors: list[dict] = field(default_factory=list)      # {kind, instrument, timeframe, detail}


def _day(value: object) -> date:
    return datetime.fromisoformat(str(value)).date()


def check_window(window: dict, rows: list[dict]) -> WindowCheck:
    start, end = date.fromisoformat(window["start"]), date.fromisoformat(window["end"])
    out = WindowCheck()
    current = ["", ""]

    def flag(verdict: str, problem: str) -> None:
        if verdict == "too_short" or out.verdict == "ok":      # too_short outranks spec_mismatch
            out.verdict = verdict
        out.problems.append(problem)
        out.errors.append({"kind": verdict, "instrument": current[0], "timeframe": current[1],
                           "detail": problem})

    for r in rows:
        name = f"{r['instrument']} {r['timeframe']}"
        current[:] = [r["instrument"], r["timeframe"]]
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
