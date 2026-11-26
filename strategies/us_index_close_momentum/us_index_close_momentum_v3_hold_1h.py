# Parameters: 0
#
# VARIANT v3 (horizon) of us_index_close_momentum (idea 17ea76f4): same morning-return sign
# signal, but enter at 15:00 NY (decision on the close of the bar ending 15:00, next-open fill)
# and exit at 16:00 NY: a one-hour hold instead of 30 minutes. Everything else is the baseline.
#
#   Signal:  sign(close of bar ending 10:00 / previous FULL session's 16:00 close - 1).
#   Entry:   decided on the close of the bar ending 15:00 NY, fills at the next open (15:00).
#   Exit:    flatten decided on the close of the bar ending 16:00 NY, fills at the next open.
#   Skipped: NYSE shut / early-close days, days with no decision bar, stale reference close.
#            A late entry fill (not at 15:00 NY) is closed at once; such stub trades stay in the
#            metrics and are identifiable by entry_time != 15:00 NY.
#   Size:    EquityFraction(1.0).
#
# Invented numbers (spec / plan): 09:55 bar = 10:00 close, 14:55 bar = 15:00 decision,
# 15:55 bar = 16:00 close, threshold 0, leverage 1.0. Nothing is fitted.
# Costs: US500 0.4 pt, NAS100 1.0 pt spread; commission 0.
# Look-ahead: signal bars closed hours before the 14:55 decision bar; next-open fills (ADR-0004).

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
DECISION_BAR_MIN = 14 * 60 + 55   # bar opening 14:55 closes 15:00 -> fills 15:00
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


class UsIndexCloseMomentumV3(Strategy):
    base_tf = Timeframe.parse("5m")

    def setup(self) -> None:
        self._day: date | None = None
        self._full = False
        self._prev_close: float | None = None
        self._prev_close_day: date | None = None
        self._morning_close: float | None = None

    @staticmethod
    def _last_full_session_before(d: date) -> date | None:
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
        self._flatten()
        self._day = d
        self._full = _session_close_min(d) == FULL_CLOSE_MIN
        self._morning_close = None

    def on_bar(self, bar) -> None:
        ts = bar.timestamp.astimezone(NY)
        if ts.date() != self._day:
            self._new_day(ts.date())
        if not self._full:
            return
        minute = ts.hour * 60 + ts.minute

        for t in self.venue.open_trades():
            et = t.entry_time.astimezone(NY)
            if et.date() != ts.date() or et.hour * 60 + et.minute != DECISION_BAR_MIN + 5:
                self.close(t)

        if minute == SIGNAL_BAR_MIN:
            self._morning_close = bar.close
        elif minute == DECISION_BAR_MIN:
            fresh = self._prev_close_day == self._last_full_session_before(ts.date())
            if fresh and self._prev_close and self._morning_close and not self.venue.open_trades():
                ret = self._morning_close / self._prev_close - 1.0
                if ret > 0:
                    self.buy(EquityFraction(1.0), tag="close_mom_long_1h")
                elif ret < 0:
                    self.sell(EquityFraction(1.0), tag="close_mom_short_1h")
        elif minute >= CLOSE_BAR_MIN:
            self._flatten()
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
    strategy = overrides.pop("strategy", None) or UsIndexCloseMomentumV3()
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
