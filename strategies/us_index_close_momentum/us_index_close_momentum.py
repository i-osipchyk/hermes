# Parameters: 0
#
# US index intraday momentum, baseline (idea 17ea76f4; Gao, Han, Li & Zhou 2018 JFE;
# Baltussen, Da, Lammers & Martens 2021 JFE).
#
#   Signal:  morning return = close of the bar ending 10:00 NY / close of the bar ending 16:00 NY
#            on the previous FULL session (close at 16:00; early-close days never update it) - 1.
#   Entry:   > 0 long, < 0 short, == 0 or a bar missing: nothing. Decided on the close of the bar
#            ending 15:30 NY, fills at the open of the next bar (15:30, next-open fill).
#   Exit:    flatten decided on the close of the bar ending 16:00 NY, fills at the next open.
#            No stop, no target. One position per day, both directions.
#   Skipped: days when NYSE is shut or closes early (no 16:00 close), days with no 15:25 bar. The 15:30 bar's presence cannot be
#            checked at decision time; a trade whose entry did not fill at 15:30 NY is closed
#            at once (late fill). Such stub trades STAY in the trade list and in the metrics
#            (full round-trip spread, one bar of off-spec return); identify them by
#            entry_time != 15:30 NY and report their count per instrument with the first run.
#            The reference close must be the latest full session's 16:00 close, else no trade.
#   Size:    EquityFraction(1.0) - 1x equity, so per-trade P&L % = index return %.
#
# Invented numbers (all from the spec / papers): 09:55 bar = 10:00 close, 15:25 bar = 15:30
# decision, 15:55 bar = 16:00 close, signal threshold 0, leverage 1.0. Nothing is fitted.
#
# Costs: measured cTrader spread (research/us_index_orb/measure_open_spread.py): US500 0.4 pt,
# NAS100 1.0 pt; commission 0.
#
# Look-ahead: the signal uses two bars closed hours before the 15:25 decision bar; on_bar is
# called once a bar closed (ADR-0002), orders fill next open (ADR-0004).

from __future__ import annotations

from datetime import date
from zoneinfo import ZoneInfo

import exchange_calendars as xc

from hermes import Backtest, EquityFraction, Strategy, Symbol, Timeframe
from hermes.data import PepperstoneSource
from hermes.execution import (
    CostModel,
    FinancingModel,
    PerLotCommission,
    SlippageModel,
    SpreadModel,
    SpreadSchedule,
)

GENERATED_BY = "hermes-strategy"

NY = ZoneInfo("America/New_York")
SIGNAL_BAR_MIN = 9 * 60 + 55      # bar opening 09:55 closes at 10:00
DECISION_BAR_MIN = 15 * 60 + 25   # bar opening 15:25 closes at 15:30 -> fills 15:30
CLOSE_BAR_MIN = 15 * 60 + 55      # bar opening 15:55 closes at 16:00
FULL_CLOSE_MIN = 16 * 60
SPREAD = {"US500": 0.4, "NAS100": 1.0}

_XNYS = xc.get_calendar("XNYS")


def _session_close_min(d: date) -> int | None:
    """Minute-of-day (NY) the cash session closes on ``d``, or None if NYSE is shut."""
    key = d.isoformat()
    if not _XNYS.is_session(key):
        return None
    close = _XNYS.session_close(key).tz_convert(NY)
    return close.hour * 60 + close.minute


class UsIndexCloseMomentum(Strategy):
    base_tf = Timeframe.parse("5m")

    def setup(self) -> None:
        self._day: date | None = None
        self._full = False
        self._prev_close: float | None = None   # 16:00 close of the last full session
        self._prev_close_day: date | None = None
        self._morning_close: float | None = None

    @staticmethod
    def _last_full_session_before(d: date) -> date | None:
        """Latest full (16:00 close) XNYS session strictly before ``d``."""
        s = _XNYS.date_to_session(d.isoformat(), direction="next")
        for _ in range(15):
            s = _XNYS.previous_session(s)
            if _session_close_min(s.date()) == FULL_CLOSE_MIN:
                return s.date()
        return None

    def _flatten(self) -> None:
        for t in self.venue.open_trades():
            self.close(t)

    def _new_day(self, d: date) -> None:
        self._flatten()    # never carry a position overnight / through the daily break
        self._day = d
        self._full = _session_close_min(d) == FULL_CLOSE_MIN
        self._morning_close = None

    def on_bar(self, bar) -> None:
        ts = bar.timestamp.astimezone(NY)          # bar open time; called once the bar closed
        if ts.date() != self._day:
            self._new_day(ts.date())
        if not self._full:
            return
        minute = ts.hour * 60 + ts.minute

        # The entry must have filled at 15:30 NY. If the 15:30 bar was missing, the order
        # filled later: a different trade from the spec's. Close it at once (one bar after the
        # late entry). These stub trades are NOT removed from the trade list or the metrics;
        # they are identifiable by entry_time != 15:30 NY.
        for t in self.venue.open_trades():
            et = t.entry_time.astimezone(NY)
            if et.date() != ts.date() or et.hour * 60 + et.minute != DECISION_BAR_MIN + 5:
                self.close(t)

        if minute == SIGNAL_BAR_MIN:
            self._morning_close = bar.close
        elif minute == DECISION_BAR_MIN:
            # Reference close must be the latest full session's 16:00 close, else no trade.
            fresh = self._prev_close_day == self._last_full_session_before(ts.date())
            if fresh and self._prev_close and self._morning_close and not self.venue.open_trades():
                ret = self._morning_close / self._prev_close - 1.0
                if ret > 0:
                    self.buy(EquityFraction(1.0), tag="close_mom_long")
                elif ret < 0:
                    self.sell(EquityFraction(1.0), tag="close_mom_short")
        elif minute >= CLOSE_BAR_MIN:
            self._flatten()    # first bar at or after 15:55, not only exactly 15:55
            if minute == CLOSE_BAR_MIN:
                self._prev_close = bar.close
                self._prev_close_day = ts.date()


def cost_model(ticker: str) -> CostModel:
    return CostModel(
        commission=PerLotCommission(per_lot=0.0),
        spread=SpreadModel(points=SPREAD.get(ticker, SPREAD["US500"]),
                           schedule=SpreadSchedule.cfd_default()),
        slippage=SlippageModel(ticks=0.0),
        financing=FinancingModel(annual_rate=0.0),
    )


def build_backtest(**overrides) -> Backtest:
    symbol = overrides.pop("symbol", Symbol("US500", "pepperstone"))
    overrides.setdefault("cost_model", cost_model(symbol.ticker))
    strategy = overrides.pop("strategy", None) or UsIndexCloseMomentum()
    return Backtest(
        strategy=strategy,
        source=PepperstoneSource(),
        symbol=symbol,
        timeframes=[strategy.base_tf],
        starting_cash=overrides.pop("starting_cash", 100_000),
        **overrides,
    )


if __name__ == "__main__":
    build_backtest().run()
