# Parameters: 2  (atr_mult, atr_period)
#
# v2 (axis exit) of idea bc24e65d: v1 plus ONE change. Open positions are flattened at the end of
# the 5m bar that ends 15:00 America/New_York (fills at the 15:00 open) instead of at the 16:00
# close; resting orders are cancelled then too, so nothing enters after the exit time. The
# session range and ATR still use the full 09:30-16:00 session, as in v1. EXIT_MIN is a
# hard-coded constant, not a parameter. v1 = v0 plus a low-prior-volatility filter (the previous
# completed session's TR/close at or below the median of that ratio over the 20 sessions before
# it; known before the open). Everything else is as v0 (intraday_atr_breakout.py):
#
#   Session: fixed 09:30-16:00 America/New_York, 5m bars inside it.
#   ATR:     simple mean of the true range of the previous atr_period (5) completed sessions,
#            TR = max(session high, prev session close) - min(session low, prev session close).
#   Entry:   buy stop at open + atr_mult*ATR, sell stop at open - atr_mult*ATR, resting from
#            the 09:30 bar (ADR-0022); each side at most once a day.
#   Exit:    stop = the session open; otherwise flat at the 15:00 bar end (v2).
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
    OrderStatus,
    OrderType,
    PerLotCommission,
    SlippageModel,
    SpreadModel,
    SpreadSchedule,
)

GENERATED_BY = "hermes-strategy"

NY = ZoneInfo("America/New_York")
OPEN_MIN = 9 * 60 + 30
EXIT_MIN = 15 * 60
CLOSE_MIN = 16 * 60
BAR_MIN = 5
RISK = 0.0033
VOL_LOOKBACK = 20
# spec round-trip spread, basis points of price
SPREAD_BP = {"US500": 1.0, "NAS100": 1.0, "US30": 1.0, "XAUUSD": 1.5, "US2000": 3.0,
             "SpotCrude": 3.0}


class IntradayAtrBreakoutV2(Strategy):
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
        self._pending: list = []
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

    def _cancel_pending(self) -> None:
        for o in self._pending:
            if o.status is not OrderStatus.FILLED:
                self.venue.cancel(o)
        self._pending = []

    def _settle(self, ts: datetime) -> None:
        """First bar after a session whose 15:55 bar never came (early close, missing bar):
        cancel resting orders, close any open trade at this bar's open and finish the
        session with the range it did print. The ATR is kept."""
        minute = ts.hour * 60 + ts.minute
        if self._hi is not None and (ts.date() != self._day or minute >= CLOSE_MIN):
            self._cancel_pending()
            for t in self.venue.open_trades():
                self.close(t)
            self._finish_day()
            self.incomplete_sessions += 1
        if ts.date() != self._day:
            self._cancel_pending()
            self._day = ts.date()

    def on_bar_open(self, timestamp, open_price) -> None:
        # Only the open is known here (ADR-0022). ATR and the volatility ratios come from
        # completed prior sessions.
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
        self._pending.append(self.buy(RiskPercent(RISK), type=OrderType.STOP,
                                      stop=open_price + dist, stop_loss=open_price,
                                      tag="atr_long"))
        self._pending.append(self.sell(RiskPercent(RISK), type=OrderType.STOP,
                                       stop=open_price - dist, stop_loss=open_price,
                                       tag="atr_short"))

    def on_bar(self, bar) -> None:
        ts = bar.timestamp.astimezone(NY)          # bar open time; called once the bar closed
        minute = ts.hour * 60 + ts.minute
        self._settle(ts)
        if not (OPEN_MIN <= minute < CLOSE_MIN):
            return

        # session statistics (completed bars only), over the full session
        self._hi = bar.high if self._hi is None else max(self._hi, bar.high)
        self._lo = bar.low if self._lo is None else min(self._lo, bar.low)
        self._last = bar.close

        # v2: time exit at the end of the bar ending 15:00 (fills at the 15:00 open)
        if minute + BAR_MIN == EXIT_MIN:
            self._cancel_pending()
            for t in self.venue.open_trades():
                self.close(t)
        if minute + BAR_MIN >= CLOSE_MIN:
            self._cancel_pending()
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
    strategy = overrides.pop("strategy", None) or IntradayAtrBreakoutV2()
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
