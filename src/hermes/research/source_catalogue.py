"""The data sources a spec may name, and the rule for when to use which.

The Researcher picks a source per instrument and writes it in ``spec.sources``; the driver
fetches exactly that. So the choice is reviewed with the rest of the spec, and the fetch has no
heuristic of its own to second-guess it. This module is the one place both sides read:

* ``catalogue()`` is what the Researcher is shown (name, when to use it, what it needs);
* ``source_problems(spec)`` is the shape check ``validate_spec`` runs, before any download:
  every instrument has a source, the source exists, and it serves the spec's timeframes;
* ``preflight(spec)`` is the cheap, offline check the fetch step runs first: credentials set,
  modules installed. A failure here costs nothing, where discovering it mid-fetch cost minutes
  (and a missing module once looked like "no such instrument").
"""

from __future__ import annotations

import os
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass, field
from typing import Any

from ..core import Timeframe
from .data_check import CREDENTIALS, EXTRAS, MODULES, _has_module


@dataclass(frozen=True)
class SourceInfo:
    name: str
    use_when: str
    credentials: tuple[str, ...] = ()
    modules: tuple[str, ...] = ()
    extra: str = ""                       # the uv extra that installs ``modules``
    timeframes: tuple[str, ...] = field(default=())     # filled from the live source


# What a source is *for*. The timeframes come from the source itself, so they cannot drift.
_USE_WHEN: dict[str, str] = {
    "pepperstone": (
        "CFD indices (US500, NAS100, GER40…), FX pairs and metals (XAUUSD): long intraday "
        "history (5m back to about 2014). The default for any index, FX or gold idea. Prices "
        "are broker quotes, so costs are spreads. Needs cTrader credentials."),
    "yfinance": (
        "US stocks and ETFs, free and with no credentials. Daily bars go back decades; "
        "intraday bars only cover the last weeks to a couple of years, so use it for daily "
        "ideas, not for deep intraday history."),
    "binance": (
        "Crypto spot pairs (BTCUSDT…): deep history on every timeframe from 1m. No "
        "credentials for market data."),
    "binance-futures": (
        "Crypto perpetual futures (BTCUSDT…): use when funding, leverage or the perp itself is "
        "the point of the idea. No credentials for market data."),
}


def _source_names() -> list[str]:
    from .sources import source_names
    return source_names()


def _timeframes(name: str) -> tuple[str, ...]:
    from .sources import build_source
    return tuple(sorted(str(t) for t in build_source(name).supported_timeframes()))


def catalogue() -> list[SourceInfo]:
    """Every selectable source, with what the Researcher needs to choose between them."""
    return [SourceInfo(n, _USE_WHEN.get(n, "no guidance written yet: ask before using it"),
                       CREDENTIALS.get(n, ()), MODULES.get(n, ()), EXTRAS.get(n, ""),
                       _timeframes(n))
            for n in _source_names()]


def catalogue_doc() -> list[dict]:
    """The catalogue as plain data, for the Researcher's context pack."""
    return [asdict(s) for s in catalogue()]


def source_problems(spec: Any, *, known: Mapping[str, tuple[str, ...]] | None = None) -> list[str]:
    """Problems with the spec's ``sources`` (empty = fine). ``known`` maps a source name to the
    timeframes it serves; by default it is the live registry."""
    if known is None:
        known = {s.name: s.timeframes for s in catalogue()}
    sources = spec.sources if isinstance(spec.sources, dict) else {}
    out = []
    for ticker in spec.instruments:
        name = sources.get(ticker)
        if not name:
            out.append(f"sources has no entry for {ticker}: name the data source to fetch it "
                       f"from, one of {', '.join(known)}")
            continue
        if name not in known:
            out.append(f"sources[{ticker}] is {name!r}, which is not a known source "
                       f"({', '.join(known)})")
            continue
        wrong = [tf for tf in spec.timeframes
                 if _canonical(tf) not in {_canonical(t) for t in known[name]}]
        if wrong:
            out.append(f"{name} does not serve {', '.join(wrong)} bars (it serves "
                       f"{', '.join(known[name])}) — choose another source for {ticker}")
    out.extend(f"sources names {t!r}, which is not one of the spec's instruments"
               for t in sources if t not in spec.instruments)
    return out


def _canonical(tf: str) -> str:
    try:
        return str(Timeframe.parse(tf))
    except (ValueError, KeyError):
        return tf


def preflight(spec: Any, *, env: Mapping[str, str] | None = None,
              has_module: Callable[[str], bool] | None = None) -> list[dict]:
    """What would stop the fetch before it began: missing credentials or modules, per source.
    Offline and instant. Each error is ``{kind: "credentials", source, instrument, detail}``."""
    env = os.environ if env is None else env
    has_module = has_module or _has_module
    out = []
    for ticker in spec.instruments:
        name = spec.sources.get(ticker, "") if isinstance(spec.sources, dict) else ""
        if not name:
            continue
        missing = [v for v in CREDENTIALS.get(name, ()) if not env.get(v)]
        absent = [m for m in MODULES.get(name, ()) if not has_module(m)]
        if absent:
            extra = EXTRAS.get(name)
            missing.append(f"{', '.join(absent)} installed"
                           + (f" (`uv sync --extra {extra}`)" if extra else ""))
        if missing:
            out.append({"kind": "credentials", "source": name, "instrument": ticker,
                        "detail": f"{name} needs {', '.join(missing)}"})
    return out
