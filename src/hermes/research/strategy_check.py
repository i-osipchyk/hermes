"""Is this strategy file *built* before it is called ``coded``?

``coded`` used to mean "a file exists". Now the file is imported, its factory called twice, its
parameters declared and its base timeframe resolved — the things that fail without needing
any data — so a file that cannot be built is caught while the Quant can still fix it instead
of at the first ``hermes run`` inside ``testing``. Running on bars is still the first
``hermes run``: a synthetic source cannot stand in for an instrument the strategy prices in
ticks or sessions, and a false failure here would stall good ideas.

Loading a strategy *executes* it, and the file was written by an agent. So the driver runs
``check_strategy_isolated`` in a subprocess with ``HERMES_RESEARCH=1`` (the holdout cache guard)
rather than importing it into the owner's process.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from ..core import Timeframe

TIMEOUT_S = 120.0


def check_strategy(strategies_dir: Path | str, name: str, spec: Any = None) -> list[str]:
    """Problems that stop ``name`` from being built (empty = builds). Runs in this process."""
    from .discovery import declared_parameters, default_config, discover_all
    from .holdout import base_timeframe

    working, broken = discover_all(Path(strategies_dir))
    for b in broken:
        if b.name == name:
            return [f"{name}.py does not import: {b.error}"]
    entry = next((e for e in working if e.name == name), None)
    if entry is None:
        return [f"no strategy named {name!r} under {strategies_dir} (a file with `build_backtest`)"]
    if entry.is_universe:
        return []                        # a universe file builds a portfolio; imports are enough
    try:
        first, second = default_config(entry), default_config(entry)
    except Exception as e:  # noqa: BLE001 — the factory is the agent's code
        return [f"build_backtest() raised {type(e).__name__}: {e}"]
    problems = []
    if first.strategy is second.strategy:
        problems.append("build_backtest() returns the same Strategy instance every call; "
                        "construct a fresh one each time so re-runs start clean")
    try:
        declared = declared_parameters(entry)
    except Exception as e:  # noqa: BLE001
        return [*problems, f"setup() raised {type(e).__name__}: {e}"]
    try:
        base = base_timeframe(first)
    except Exception as e:  # noqa: BLE001
        return [*problems, f"no base timeframe: {e}"]
    if spec is not None:
        wanted = set()
        for tf in spec.timeframes:
            try:
                wanted.add(Timeframe.parse(tf).seconds)
            except Exception:  # noqa: BLE001 — a spec timeframe we cannot parse is not this check's
                continue
        if wanted and base.seconds not in wanted:
            problems.append(f"the strategy's base timeframe is {base} but the spec's timeframes "
                            f"are {', '.join(spec.timeframes)}")
        if len(declared) > len(spec.parameters) and not (
                spec.extra_parameters_justification or "").strip():
            problems.append(f"the strategy declares {len(declared)} parameter(s) but the spec "
                            f"names {len(spec.parameters)}; an extra tunable is a knob to overfit "
                            "(prefer a hard-coded constant, or justify it in the spec)")
    return problems


def check_strategy_isolated(strategies_dir: Path | str, name: str, spec: Any = None) -> list[str]:
    """``check_strategy`` in a subprocess with the research environment, so a strategy's own
    top-level code never runs inside the driver."""
    payload = json.dumps({"dir": str(strategies_dir), "name": name,
                          "spec": spec.__dict__ if spec is not None else None}, default=str)
    env = {**os.environ, "HERMES_RESEARCH": "1", "HERMES_ROLE": "quant"}
    try:
        done = subprocess.run([sys.executable, "-m", "hermes.research.strategy_check"],
                              input=payload, capture_output=True, text=True, timeout=TIMEOUT_S,
                              env=env)
    except subprocess.TimeoutExpired:
        return [f"building {name} took more than {TIMEOUT_S:.0f}s (an import or setup that never "
                "returns?)"]
    last = done.stdout.strip().splitlines()[-1:] or [""]
    try:
        return list(json.loads(last[0])["problems"])
    except (json.JSONDecodeError, KeyError):
        tail = (done.stderr or done.stdout).strip().splitlines()[-3:]
        return [f"{name} could not be built: " + " | ".join(tail or [f"exit {done.returncode}"])]


class _SpecView:
    def __init__(self, d: dict):
        self.__dict__.update(d)


def _main() -> None:
    req = json.loads(sys.stdin.read())
    spec = _SpecView(req["spec"]) if req.get("spec") else None
    print(json.dumps({"problems": check_strategy(req["dir"], req["name"], spec)}))


if __name__ == "__main__":
    _main()
