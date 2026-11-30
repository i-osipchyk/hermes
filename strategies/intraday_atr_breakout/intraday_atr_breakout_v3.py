# Parameters: 2  (atr_mult, atr_period)
#
# v3 (axis entry) of idea bc24e65d: v1 plus ONE change. v1 = v0 plus a low-prior-volatility filter
# (the previous completed session's TR/close at or below the median of that ratio over the 20
# sessions before it; hard-coded constants, known before the open). Entry confirmation is the
# change: instead of a stop order resting at open +/- atr_mult*ATR that fills on the first touch,
# enter on the first 5m bar whose CLOSE is beyond the trigger (close >= long trigger, close <=
# short trigger). The order is placed once that bar has closed, so it fills at the next bar's open
# (the engine's next-open rule, ADR-0004), the nearest executable price to the confirming close.
# The stop stays at the session open, so risk per trade is (confirming close - open) and size =
# 0.33% / that distance (RiskPercent is sized on the close, stop_loss = open). A confirming bar
# that itself reaches the open (long: low <= open; short: high >= open) is stopped first: that
# direction's single attempt is spent without a trade. Touches of the open before the confirming
# bar do not matter (no position yet). No new parameters. Everything else is as v1:
#
#   Session: fixed 09:30-16:00 America/New_York, 5m bars inside it.
#   ATR:     simple mean of the true range of the previous atr_period (5) completed sessions,
#            TR = max(session high, prev session close) - min(session low, prev session close).
#   Exit:    stop = the session open; otherwise flat on the last session bar (fills at 16:00).
#            No entry on the last session bar.
#   Size:    0.33% of equity risked per trade (RiskPercent).
#   Costs:   the spec's unverified round-trip spread guesses in bps (ADR-0023); 2x at analysis.

from __future__ import annotations

from collections import deque
from datetime import UTC, date, datetime
from statistics import median
from zoneinfo import ZoneInfo

from hermes import Backtest, Parameter, RiskPercent, Strategy, Symbol, Timeframe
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
OPEN_MIN = 9 * 60 + 30
CLOSE_MIN = 16 * 60
BAR_MIN = 5
RISK = 0.0033
VOL_LOOKBACK = 20
# spec round-trip spread, basis points of price
SPREAD_BP = {"US500": 1.0, "NAS100": 1.0, "US30": 1.0, "XAUUSD": 1.5, "US2000": 3.0,
             "SpotCrude": 3.0}


class IntradayAtrBreakoutV3(Strategy):
    base_tf = Timeframe.parse("5m")

    def setup(self) -> None:
        self.atr_mult = float(self.param(Parameter(
            "atr_mult", 0.4, description="Trigger distance from the open, in ATR multiples")))
        self.atr_period = int(self.param(Parameter(
            "atr_period", 5, description="Prior cash sessions averaged for the ATR")))
        self._trs: deque[float] = deque(maxlen=self.atr_period)
        self._ratios: deque[float] = deque(maxlen=VOL_LOOKBACK)
        self._prev_close: float | None = None
        self._day: date | None = None
        self._hi = self._lo = self._last = None
        self._open: float | None = None
        self._dist = 0.0
        self._long_open = self._short_open = False   # attempt still available today
        self.incomplete_sessions = 0

    def _finish_day(self) -> None:
        if self._hi is None:
            return
        if self._prev_close is not None:
            hi = max(self._hi, self._prev_close)
            lo = min(self._lo, self._prev_close)
            self._trs.append(hi - lo)
            if self._last:
                self._ratios.append((hi - lo) / self._last)
        self._prev_close = self._last
        self._hi = self._lo = self._last = None

    def _disarm(self) -> None:
        self._open = None
        self._long_open = self._short_open = False

    def _settle(self, ts: datetime) -> None:
        """First bar after a session whose 15:55 bar never came (early close, missing bar):
        close any open trade at this bar's open and finish the session with the range it did
        print. The ATR is kept."""
        minute = ts.hour * 60 + ts.minute
        if self._hi is not None and (ts.date() != self._day or minute >= CLOSE_MIN):
            self._disarm()
            for t in self.venue.open_trades():
                self.close(t)
            self._finish_day()
            self.incomplete_sessions += 1
        if ts.date() != self._day:
            self._disarm()
            self._day = ts.date()

    def on_bar_open(self, timestamp, open_price) -> None:
        # Only the open is known here (ADR-0022). Arms the day; orders come from on_bar.
        ts = timestamp.astimezone(NY)
        self._settle(ts)
        if ts.hour * 60 + ts.minute != OPEN_MIN or len(self._trs) < self.atr_period:
            return
        # regime filter: prior session's TR/close not above the median of the last 20
        if len(self._ratios) < VOL_LOOKBACK or self._ratios[-1] > median(self._ratios):
            return
        dist = self.atr_mult * sum(self._trs) / self.atr_period
        if dist <= 0:
            return
        self._open = open_price
        self._dist = dist
        self._long_open = self._short_open = True

    def on_bar(self, bar) -> None:
        ts = bar.timestamp.astimezone(NY)          # bar open time; called once the bar closed
        minute = ts.hour * 60 + ts.minute
        self._settle(ts)
        if not (OPEN_MIN <= minute < CLOSE_MIN):
            return

        # session statistics (completed bars only)
        self._hi = bar.high if self._hi is None else max(self._hi, bar.high)
        self._lo = bar.low if self._lo is None else min(self._lo, bar.low)
        self._last = bar.close

        # v3: confirmed entry. Stop-first: a bar reaching back to the open spends the attempt.
        if self._open is not None and minute + BAR_MIN < CLOSE_MIN:
            op = self._open
            if self._long_open and bar.close >= op + self._dist:
                self._long_open = False        # the one long attempt is spent either way
                if bar.low > op:               # confirming bar that reached the open: stopped
                    self.buy(RiskPercent(RISK), stop_loss=op, tag="atr_long")
            elif self._short_open and bar.close <= op - self._dist:
                self._short_open = False
                if bar.high < op:
                    self.sell(RiskPercent(RISK), stop_loss=op, tag="atr_short")

        if minute + BAR_MIN >= CLOSE_MIN:
            self._disarm()
            for t in self.venue.open_trades():
                self.close(t)
            self._finish_day()


def cost_model(ticker: str) -> CostModel:
    return CostModel(
        commission=PerLotCommission(per_lot=0.0),
        spread=SpreadModel(bps=SPREAD_BP.get(ticker, SPREAD_BP["US500"]),
                           schedule=SpreadSchedule.cfd_default()),
        slippage=SlippageModel(ticks=0.0),
        financing=FinancingModel(annual_rate=0.005),
    )


def build_backtest(**overrides) -> Backtest:
    symbol = overrides.pop("symbol", Symbol("US500", "pepperstone"))
    overrides.setdefault("cost_model", cost_model(symbol.ticker))
    strategy = overrides.pop("strategy", None) or IntradayAtrBreakoutV3()
    return Backtest(
        strategy=strategy,
        source=PepperstoneSource(),
        symbol=symbol,
        timeframes=[strategy.base_tf],
        # In-sample window per spec; later dates are holdout.
        start=overrides.pop("start", datetime(2018, 1, 2, tzinfo=UTC)),
        end=overrides.pop("end", datetime(2024, 1, 5, tzinfo=UTC)),
        starting_cash=overrides.pop("starting_cash", 100_000),
        **overrides,
    )


if __name__ == "__main__":
    build_backtest().run()
