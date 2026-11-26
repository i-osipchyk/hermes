# Parameters: 0
#
# VARIANT v2 (entry) of us_index_close_momentum (idea 17ea76f4) - DIAGNOSTIC ONLY, run with
# --diagnostic, never a candidate. The direction is the sign of the midday drift: close of the
# bar ending 15:30 NY / close of the bar ending 10:00 NY - 1, instead of the overnight-plus-
# first-half-hour return. Trade 15:30 -> 16:00 as in the baseline.
#
#   Entry:   decided on the close of the bar ending 15:30 NY (that close is already known then),
#            fills at the next open (15:30, next-open fill). > 0 long, < 0 short.
#   Exit:    flatten decided on the close of the bar ending 16:00 NY, fills at the next open.
#   Skipped: NYSE shut / early-close days, days with no 10:00 bar. Late entry fills are closed
#            at once and stay in the metrics (entry_time != 15:30 NY).
#   Size:    EquityFraction(1.0).
#
# Invented numbers: 09:55 bar = 10:00 close, 15:25 bar = 15:30 decision, 15:55 bar = 16:00
# close, threshold 0, leverage 1.0. Nothing is fitted.
# Costs: US500 0.4 pt, NAS100 1.0 pt spread; commission 0.
# Look-ahead: the signal uses the closed 10:00 and 15:30 bars; fills next open (ADR-0002/0004).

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
SIGNAL_BAR_MIN = 9 * 60 + 55
DECISION_BAR_MIN = 15 * 60 + 25
CLOSE_BAR_MIN = 15 * 60 + 55
FULL_CLOSE_MIN = 16 * 60
SPREAD = {"US500": 0.4, "NAS100": 1.0}

_XNYS = xc.get_calendar("XNYS")


def _session_close_min(d: date) -> int | None:
    key = d.isoformat()
    if not _XNYS.is_session(key):
        return None
    close = _XNYS.session_close(key).tz_convert(NY)
    return close.hour * 60 + close.minute


class UsIndexCloseMomentumV2(Strategy):
    base_tf = Timeframe.parse("5m")

    def setup(self) -> None:
        self._day: date | None = None
        self._full = False
        self._morning_close: float | None = None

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
            if self._morning_close and not self.venue.open_trades():
                ret = bar.close / self._morning_close - 1.0   # midday drift 10:00 -> 15:30
                if ret > 0:
                    self.buy(EquityFraction(1.0), tag="midday_long")
                elif ret < 0:
                    self.sell(EquityFraction(1.0), tag="midday_short")
        elif minute >= CLOSE_BAR_MIN:
            self._flatten()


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
    strategy = overrides.pop("strategy", None) or UsIndexCloseMomentumV2()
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
