# CROSS-MARKET DIAGNOSTIC copy of idea bc24e65d's V0: logic identical, session per ticker
# (SESSIONS), GER40/UK100 spreads invented (1.5 bp). Run with --diagnostic. Not a variant.
# Parameters: 2  (atr_mult, atr_period)
#
# Intraday ATR volatility breakout on liquid-ETF CFD proxies, v0 baseline (idea bc24e65d;
# CrackingMarkets "Day Trading Volatility Breakouts Systematically").
# Proxies: US500~SPY, NAS100~QQQ, US2000~IWM, US30~DIA, XAUUSD~GLD, SpotCrude~USO
# (one symbol per run: pass --symbol).
#
#   Session: fixed 09:30-16:00 America/New_York, 5m bars inside it; a day is a session if the
#            data has bars in it (no calendar, no early-close rule: the spec names none).
#   Open:    open of the 09:30 5m bar, known when that bar opens (on_bar_open, ADR-0022).
#   ATR:     simple mean of the true range of the previous atr_period (5) completed sessions,
#            TR = max(session high, prev session close) - min(session low, prev session close),
#            rebuilt from the 5m session bars; fixed before today's open (no look-ahead).
#   Entry:   long  = buy stop at open + atr_mult*ATR; short = sell stop at open - atr_mult*ATR,
#            both resting from the 09:30 bar itself. Each side at most once a day. A trigger
#            touched inside the 09:30 bar fills there and, the low/high reaching the open, is
#            stopped first (a -1R trade, as the spec says).
#   Exit:    stop = the session open (distance atr_mult*ATR); otherwise flat on the last session
#            bar (flatten issued on the last bar, fills at the 16:00 open).
#   Size:    0.33% of equity risked per trade (RiskPercent, stop distance = atr_mult*ATR).
#
# A session whose last bar (15:55) is missing (e.g. an early close) is closed at the first bar
# open after its last bar and finished with the range it printed, ATR kept (incomplete_sessions).
# Costs: the spec's UNVERIFIED round-trip spread guesses (1 bp US500/US30/NAS100, 1.5 bp XAUUSD,
# 3 bp US2000/SpotCrude) as SpreadModel(bps=...), proportional to price (ADR-0023). The 2x
# stress is applied at analysis time.

from __future__ import annotations

from collections import deque
from datetime import UTC, date, datetime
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

# ticker -> (timezone, open minute-of-day, close minute-of-day) of the cash session
SESSIONS = {
    "US500": ("America/New_York", 9 * 60 + 30, 16 * 60),
    "NAS100": ("America/New_York", 9 * 60 + 30, 16 * 60),
    "US30": ("America/New_York", 9 * 60 + 30, 16 * 60),
    "US2000": ("America/New_York", 9 * 60 + 30, 16 * 60),
    "GER40": ("Europe/Berlin", 9 * 60, 17 * 60 + 30),
    "UK100": ("Europe/London", 8 * 60, 16 * 60 + 30),
}
BAR_MIN = 5
RISK = 0.0033
# spec round-trip spread, basis points of price
SPREAD_BP = {"US500": 1.0, "NAS100": 1.0, "US30": 1.0, "US2000": 3.0, "GER40": 1.5,
             "UK100": 1.5}


class IntradayAtrBreakoutXmkt(Strategy):
    base_tf = Timeframe.parse("5m")

    def __init__(self, session: tuple[str, int, int] = SESSIONS["US500"]) -> None:
        super().__init__()
        tz, self.open_min, self.close_min = session
        self.tz = ZoneInfo(tz)

    def setup(self) -> None:
        self.atr_mult = float(self.param(Parameter(
            "atr_mult", 0.4, description="Trigger distance from the open, in ATR multiples")))
        self.atr_period = int(self.param(Parameter(
            "atr_period", 5, description="Prior cash sessions averaged for the ATR")))
        self._trs: deque[float] = deque(maxlen=self.atr_period)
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
        if self._hi is not None and (ts.date() != self._day or minute >= self.close_min):
            self._cancel_pending()
            for t in self.venue.open_trades():
                self.close(t)
            self._finish_day()
            self.incomplete_sessions += 1
        if ts.date() != self._day:
            self._cancel_pending()
            self._day = ts.date()

    def on_bar_open(self, timestamp, open_price) -> None:
        # Only the open is known here (ADR-0022). The ATR comes from completed prior sessions.
        ts = timestamp.astimezone(self.tz)
        self._settle(ts)
        if ts.hour * 60 + ts.minute != self.open_min or len(self._trs) < self.atr_period:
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
        ts = bar.timestamp.astimezone(self.tz)          # bar open time; called once the bar closed
        minute = ts.hour * 60 + ts.minute
        self._settle(ts)
        if not (self.open_min <= minute < self.close_min):
            return

        # session statistics (completed bars only)
        self._hi = bar.high if self._hi is None else max(self._hi, bar.high)
        self._lo = bar.low if self._lo is None else min(self._lo, bar.low)
        self._last = bar.close

        if minute + BAR_MIN >= self.close_min:
            self._cancel_pending()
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
    strategy = overrides.pop("strategy", None) or IntradayAtrBreakoutXmkt(
        SESSIONS[symbol.ticker])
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
