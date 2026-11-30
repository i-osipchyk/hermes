"""PortfolioBacktest: one shared capital pool across multiple instruments.

Each *leg* is a pre-configured :class:`Backtest` (one Strategy, one instrument).
All legs share a single :class:`~hermes.execution.Account`; the simulation clock is
synchronised so bar-by-bar margin is competed for in real time — a win on one symbol
grows the capital available to the next trade on any other.

Each leg's :class:`~hermes.execution.SimulatedVenue` is wired with a cross-leg margin
callback so the ``_can_afford`` gate accounts for all other legs' open notional.
The shared ``account.cash`` is always correct (every fill credits/debits it).
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime

from ..core import Symbol, Timeframe
from ..data import MultiTimeframeView
from ..execution import Account, CostModel, SimulatedVenue
from ..indicators import Indicator
from .engine import Backtest, _as_utc, _ref_lag, _seed_forming
from .result import BacktestResult


@dataclass
class _LegState:
    """Wired, ready-to-clock state for one portfolio leg."""

    strategy: object          # Strategy instance
    venue: SimulatedVenue
    view: MultiTimeframeView
    warm_needed: dict[Timeframe, int]
    tf_to_indicators: dict[Timeframe, list[Indicator]]
    closed_counts: dict[Timeframe, int]
    bars: list                # pre-fetched base bars (lead-in + trading window)
    start: datetime           # trading-window start (bars before this are Lead-in)
    ref_feeds: list           # [[ref_view, bars, pointer], ...]
    ref_tf_indicators: list   # [dict[Timeframe, list[Indicator]], ...] — one per reference
    ref_closed_counts: list   # [dict[Timeframe, int], ...] — one per reference
    trading: bool = False


@dataclass(slots=True)
class PortfolioResult:
    """Result of a :class:`PortfolioBacktest` run.

    ``result`` holds the true shared-equity curve (recomputed from the one Account) and
    every trade across all legs.  ``per_symbol`` breaks trades out by ticker so you can
    see each instrument's individual contribution.
    """

    result: BacktestResult
    per_symbol: dict[str, list] = field(default_factory=dict)  # ticker str -> list[Trade]
    # Legs the source returned no bars for. They are absent from ``per_symbol``; a universe
    # that quietly loses its delisted names is survivorship bias coming back (audit F15).
    skipped: list[str] = field(default_factory=list)
    legs_requested: int = 0

    @property
    def coverage(self) -> float | None:
        """Share of requested legs that actually ran (``None`` if unknown)."""
        if not self.legs_requested:
            return None
        return (self.legs_requested - len(self.skipped)) / self.legs_requested

    def summary_rows(self) -> list[dict]:
        """One headline row per symbol: trade count, win-rate, net P&L."""
        rows = []
        for sym, trades in self.per_symbol.items():
            if not trades:
                rows.append({"symbol": sym, "trades": 0, "win_%": None, "net_pnl": 0.0})
                continue
            wins = [t for t in trades if (t.net_pnl or 0) > 0]
            net = sum(t.net_pnl or 0 for t in trades)
            rows.append(
                {
                    "symbol": sym,
                    "trades": len(trades),
                    "win_%": round(len(wins) / len(trades) * 100, 1),
                    "net_pnl": round(net, 2),
                }
            )
        return rows


@dataclass(slots=True)
class PortfolioBacktest:
    """Run multiple :class:`Backtest` legs against a single shared capital pool.

    ``starting_cash`` is the total portfolio cash; ``legs[i].starting_cash`` is ignored.
    Every leg must share compatible timeframes (the same base or an integer-multiple
    hierarchy) and the same trading window (``start``/``end``).  Mixed timeframes across
    legs are supported — each leg advances on its own bar clock.

    Usage::

        bt_aapl = Backtest(strategy=MyStrat(), source=yf, symbol=Symbol("AAPL","yfinance"), ...)
        bt_msft = Backtest(strategy=MyStrat(), source=yf, symbol=Symbol("MSFT","yfinance"), ...)
        port = PortfolioBacktest(legs=[bt_aapl, bt_msft], starting_cash=20_000)
        pr = port.run()
        print(pr.result.metrics)
        print(pr.summary_rows())
    """

    legs: list[Backtest]
    starting_cash: float = 10_000.0
    unconstrained: bool = False  # skip capital check — orders never rejected for insufficient funds
    # Callable[[int, int, datetime], None] | None — called as (done, total, current_bar_time)
    progress_callback: object | None = None

    def run(self) -> PortfolioResult:
        if not self.legs:
            raise ValueError("PortfolioBacktest requires at least one leg.")

        account = Account(self.starting_cash)
        all_states = [self._wire(leg, account, self.unconstrained) for leg in self.legs]
        kept_legs: list = []
        leg_states: list[_LegState] = []
        skipped: list[str] = []
        for leg, ls in zip(self.legs, all_states):
            if not ls.bars:
                import warnings
                skipped.append(str(leg.symbol))
                warnings.warn(f"Skipping {leg.symbol}: no data found in cache.", stacklevel=2)
            else:
                kept_legs.append(leg)
                leg_states.append(ls)

        # Give each venue a cross-leg margin view so _can_afford rejects orders that
        # would exceed the shared capital pool.
        for i, ls in enumerate(leg_states):
            others = [lx.venue for j, lx in enumerate(leg_states) if j != i]
            ls.venue._external_margin = lambda vs=others: sum(
                v.used_margin() + v.pending_margin() for v in vs
            )
            # Other legs' open losses shrink the shared equity this leg can draw on.
            ls.venue._external_unrealised = lambda vs=others: sum(v.unrealised_pnl() for v in vs)

        # Unified sorted event stream: (timestamp, leg_index, bar).
        # Ties broken by leg order so deterministic.
        events: list[tuple[datetime, int, object]] = []
        for i, ls in enumerate(leg_states):
            for bar in ls.bars:
                events.append((bar.timestamp, i, bar))
        events.sort(key=lambda e: (e[0], e[1]))

        equity_curve: list[tuple[datetime, float]] = []
        prev_closed_counts = [0] * len(leg_states)

        _window_start = min(_as_utc(leg.start) for leg in self.legs)
        _total_events = sum(1 for ts, _i, _b in events if ts >= _window_start)
        _cb = self.progress_callback
        _cb_done = 0
        _cb_last_t = 0.0
        import time as _time
        for (ts, idx, bar) in events:
            if ts >= _window_start:
                if _cb:
                    _now = _time.monotonic()
                    if _now - _cb_last_t >= 1.0:
                        _cb(_cb_done, _total_events, ts)
                        _cb_last_t = _now
                _cb_done += 1
            ls = leg_states[idx]

            # Advance reference feeds for this leg up to now (no look-ahead).
            # Also update reference indicators for any newly closed bars.
            for i, feed in enumerate(ls.ref_feeds):
                rv, rb, ptr, lag = feed
                while ptr < len(rb) and rb[ptr].timestamp <= ts - lag:
                    rv.push(rb[ptr])
                    ptr += 1
                feed[2] = ptr
                if ls.trading:
                    rtf = ls.ref_tf_indicators[i]
                    rc = ls.ref_closed_counts[i]
                    for tf, inds in rtf.items():
                        new_count = len(rv[tf].closed())
                        if new_count > rc.get(tf, 0):
                            closed = rv[tf].closed()
                            for ind in inds:
                                ind.on_bar_closed(closed)
                            rc[tf] = new_count
                        elif rv[tf].forming is not None:
                            # Mirrors engine.py: `latest`-mode reference indicators
                            # also advance on the forming bar.
                            bfc = rv[tf].bars_for_compute()
                            for ind in inds:
                                if ind.mode == "latest":
                                    ind.on_forming_bar(bfc)

            prev_closed = prev_closed_counts[idx]
            if ls.trading:
                ls.strategy.on_bar_open(ts, bar.open)   # ADR-0022, as in engine.py
            ls.venue.on_base_bar(bar)
            ls.view.push(bar)

            if ls.trading:
                for tr in ls.venue.closed_trades[prev_closed:]:
                    ls.strategy.on_trade_closed(tr)
            prev_closed_counts[idx] = len(ls.venue.closed_trades)

            if ts < ls.start:
                continue
            if not _warm(ls.view, ls.warm_needed, ls.tf_to_indicators,
                         ls.ref_feeds, ls.ref_tf_indicators):
                continue

            if not ls.trading:
                ls.trading = True
                # Precompute all indicators from lead-in history, mirroring engine.py.
                for tf, inds in ls.tf_to_indicators.items():
                    closed = ls.view[tf].closed()
                    for ind in inds:
                        ind.precompute(closed)
                    ls.closed_counts[tf] = len(closed)
                # Precompute reference indicators, mirroring engine.py.
                for i, feed in enumerate(ls.ref_feeds):
                    rv, rb, ptr, _lag = feed
                    rtf = ls.ref_tf_indicators[i]
                    rc = ls.ref_closed_counts[i]
                    for tf, inds in rtf.items():
                        closed = rv[tf].closed()
                        for ind in inds:
                            ind.precompute(closed)
                        rc[tf] = len(closed)
                # ...then the Forming Bar, as every later step would (audit F18).
                _seed_forming(ls.view, ls.tf_to_indicators)
                for i, feed in enumerate(ls.ref_feeds):
                    _seed_forming(feed[0], ls.ref_tf_indicators[i])
                ls.strategy._current_bar = bar
                ls.strategy.on_start()
            else:
                # Incremental indicator updates, mirroring engine.py.
                for tf, inds in ls.tf_to_indicators.items():
                    series = ls.view[tf]
                    new_count = len(series.closed())
                    if new_count > ls.closed_counts[tf]:
                        closed = series.closed()
                        for ind in inds:
                            ind.on_bar_closed(closed)
                        ls.closed_counts[tf] = new_count
                    elif series.forming is not None:
                        bfc = series.bars_for_compute()
                        for ind in inds:
                            if ind.mode == "latest":
                                ind.on_forming_bar(bfc)

            ls.strategy._current_bar = bar
            ls.strategy.on_bar(bar)

            # Portfolio equity = shared cash + unrealised PnL across ALL venues.
            total_unrealised = sum(lx.venue.unrealised_pnl() for lx in leg_states)
            equity_curve.append((ts, account.cash + total_unrealised))

        if _cb:
            last_ts_cb = events[-1][0] if events else _window_start
            _cb(_total_events, _total_events, last_ts_cb)

        last_ts = events[-1][0] if events else _window_start
        for ls in leg_states:
            ls.strategy.on_stop()
            ls.venue.force_close_all(last_ts)
        # Append a final equity point after all force-closes so the curve ends
        # at realized-only P&L (unrealised is now 0).
        total_unrealised = sum(lx.venue.unrealised_pnl() for lx in leg_states)
        equity_curve.append((last_ts, account.cash + total_unrealised))

        # Gather trades per symbol and build the combined BacktestResult.
        per_symbol: dict[str, list] = {}
        for leg, ls in zip(kept_legs, leg_states):
            per_symbol[str(leg.symbol)] = ls.venue.closed_trades

        all_trades = [t for trades in per_symbol.values() for t in trades]
        all_vetoed = [o for ls in leg_states for o in ls.venue.vetoed_orders]
        num_params = max(
            (len(ls.strategy.declared_parameters()) for ls in leg_states),
            default=0,
        )
        # Legs sharing a bar time each append an entry, so collapse duplicate
        # timestamps before any per-period statistic is computed.
        curve = _dedupe_timestamps(equity_curve)
        # Annualise off the fastest leg -- it is what sets the curve's resolution.
        periods = [
            ls.venue.instrument.session.bars_per_year(min(ls.view.series))
            for ls in leg_states
        ]
        result = BacktestResult.compute(
            curve, all_trades, num_params=num_params,
            vetoed_signals=all_vetoed,
            periods_per_year=max(periods) if periods else None,
        )
        return PortfolioResult(result=result, per_symbol=per_symbol, skipped=skipped,
                               legs_requested=len(self.legs))

    # --- internal wiring -------------------------------------------------------

    def _wire(self, bt: Backtest, account: Account, unconstrained: bool = False) -> _LegState:
        start = _as_utc(bt.start)
        end = _as_utc(bt.end)
        instrument = bt.source.get_instrument(bt.symbol)

        strat = bt.strategy
        strat.instrument = instrument
        strat._params = dict(bt.params)
        strat.run_setup()
        strat._validate_params()

        subscribed = set(bt.timeframes) | {ind.timeframe for ind in strat.registered_indicators}
        if not subscribed:
            raise ValueError(
                f"Leg {bt.symbol}: no timeframes — set Backtest.timeframes or declare an Indicator."
            )
        base = min(subscribed)
        higher = sorted(subscribed - {base})
        view = MultiTimeframeView(instrument, base, higher)

        cost_model = bt.cost_model or CostModel.default_for(instrument)
        quote_rate = bt._quote_rate(instrument, account, base, start, end)
        venue = SimulatedVenue(instrument, account, cost_model, unconstrained=unconstrained,
                               quote_rate=quote_rate)

        strat.base_timeframe = base
        strat.venue = venue
        strat.advisor = bt.advisor
        strat.sizer = bt.sizer
        strat._view = view

        # Reference feeds (observe-only, not traded).
        # Resolve references first so their indicators contribute to the lead-in.
        ref_resolved = []  # (ref, ref_view, ref_inst, ref_source, ref_base)
        for ref in strat.references:
            ref_source = ref.source or bt.source
            ref_inst = ref_source.get_instrument(Symbol(ref.symbol, ref_source.name))
            ref_tfs = ref.timeframes or subscribed
            ref_base = min(ref_tfs)
            ref_view = MultiTimeframeView(ref_inst, ref_base, sorted(set(ref_tfs) - {ref_base}))
            ref._view = ref_view
            ref_resolved.append((ref, ref_view, ref_inst, ref_source, ref_base))

        ref_tf_indicators: list[dict] = []
        for ref, *_ in ref_resolved:
            rtf: dict = defaultdict(list)
            for ind in ref.indicators:
                rtf[ind.timeframe].append(ind)
            ref_tf_indicators.append(dict(rtf))

        warm_needed: dict[Timeframe, int] = {}
        for ind in strat.registered_indicators:
            warm_needed[ind.timeframe] = max(warm_needed.get(ind.timeframe, 0), ind.lookback)

        tf_to_indicators: dict[Timeframe, list[Indicator]] = defaultdict(list)
        for ind in strat.registered_indicators:
            tf_to_indicators[ind.timeframe].append(ind)

        # Include reference indicator groups so their lookback extends the lead-in.
        groups = [(strat.registered_indicators, base, instrument.session)]
        groups += [(r.indicators, rb, ri.session) for r, _v, ri, _s, rb in ref_resolved]
        lead_start = bt._lead_in_start(start, groups)
        bars = [b for b in bt.source.history(instrument, base, lead_start, end) if b.timestamp <= end]

        # Fetch reference bars from lead_start so indicators can warm up over the lead-in.
        ref_feeds = []
        for _ref, ref_view, ref_inst, ref_source, ref_base in ref_resolved:
            rb = [b for b in ref_source.history(ref_inst, ref_base, lead_start, end) if b.timestamp <= end]
            ref_feeds.append([ref_view, rb, 0, _ref_lag(base, ref_base)])

        return _LegState(
            strategy=strat, venue=venue, view=view,
            warm_needed=warm_needed,
            tf_to_indicators=dict(tf_to_indicators),
            closed_counts={tf: 0 for tf in tf_to_indicators},
            bars=bars, start=start,
            ref_feeds=ref_feeds,
            ref_tf_indicators=ref_tf_indicators,
            ref_closed_counts=[{} for _ in ref_resolved],
        )


def _dedupe_timestamps(
    curve: list[tuple[datetime, float]],
) -> list[tuple[datetime, float]]:
    """Collapse repeated timestamps in an equity curve (last value wins).

    PortfolioBacktest appends one equity entry per leg bar, so N legs sharing a bar
    time produce N identical-timestamp entries; left in, they are read as N
    zero-length periods and wreck every time-series metric.

    This deliberately keeps the curve at BAR resolution.  Collapsing to one point
    per calendar day (the previous behaviour) discarded intraday structure: a
    single-day intraday run reduced to one point and produced no metrics at all,
    the first point became end-of-day-1 rather than starting cash (so
    ``total_return`` was wrong), and intraday drawdown became invisible.
    """
    by_ts: dict = {}
    for ts, eq in curve:
        by_ts[ts] = eq
    return sorted(by_ts.items())


def _warm(
    view: MultiTimeframeView,
    warm_needed: dict,
    tf_to_indicators: dict | None = None,
    ref_feeds: list | None = None,
    ref_tf_indicators: list | None = None,
) -> bool:
    """True once every declared Indicator -- on the traded Instrument AND on each
    Reference feed -- has enough history.  Mirrors ``Backtest._warm``; omitting the
    reference check let a leg start trading while its reference indicators were
    still empty."""
    if tf_to_indicators is not None:
        for tf, inds in tf_to_indicators.items():
            series = view[tf]
            for ind in inds:
                check = series.closed() if ind.mode == "latest_confirmed" else series.bars_for_compute()
                if len(check) < ind.lookback:
                    return False
        for feed, rtf in zip(ref_feeds or [], ref_tf_indicators or []):
            ref_view = feed[0]
            for tf, inds in rtf.items():
                series = ref_view[tf]
                for ind in inds:
                    check = (
                        series.closed() if ind.mode == "latest_confirmed"
                        else series.bars_for_compute()
                    )
                    if len(check) < ind.lookback:
                        return False
        return True
    for tf, need in warm_needed.items():
        if len(view[tf].bars_for_compute()) < need:
            return False
    return True
