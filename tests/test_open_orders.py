"""ADR-0022: orders set at a bar's open, using only that open (``Strategy.on_bar_open``).

Seam: ``Backtest`` / ``PortfolioBacktest`` over an ``InMemorySource``. The hook fires before the
bar is processed and before any indicator or view sees it, so it carries the open and nothing
else; an order it places is tested against the same bar. Stop-first resolves a stop touched on
the entry bar."""

from datetime import UTC, datetime, timedelta

from hermes import Backtest, CryptoPair, PortfolioBacktest, Strategy, Symbol, Timeframe
from hermes.core import Bar
from hermes.data import InMemorySource
from hermes.execution import (
    CostModel,
    FinancingModel,
    PercentCommission,
    SlippageModel,
    SpreadModel,
)

H1 = Timeframe.parse("1h")
T0 = datetime(2023, 1, 2, tzinfo=UTC)


def _btc() -> CryptoPair:
    return CryptoPair(
        Symbol("BTCUSDT", "binance"), base_asset="BTC", quote_currency="USDT", tick_size=0.01
    )


def _costs() -> CostModel:
    return CostModel(PercentCommission(0.0), SpreadModel(0.0), SlippageModel(0.0, 0.0),
                     FinancingModel(0.0))


def _bar(i, o, h, l, c):
    return Bar(T0 + timedelta(hours=i), H1, o, h, l, c, 1.0)


class OpenBreakout(Strategy):
    """On the bar named by ``when``, rest a buy stop ``dist`` above that bar's open, stop at the
    open. Records what the hook was handed and what the strategy could see."""

    def setup(self) -> None:
        self.when = 1
        self.dist = 5.0
        self.calls: list[tuple[datetime, float]] = []
        self.seen_price: list[float] = []
        self.seen_bar_ts: list[datetime] = []

    def on_bar_open(self, timestamp, open_price) -> None:
        self.calls.append((timestamp, open_price))
        self.seen_price.append(self.price)
        self.seen_bar_ts.append(self._current_bar.timestamp)
        if len(self.calls) == self.when:
            self.buy(1, type=_stop(), stop=open_price + self.dist, stop_loss=open_price)

    def on_bar(self, bar) -> None:
        pass


def _stop():
    from hermes.execution import OrderType

    return OrderType.STOP


def _backtest(bars, strategy):
    src = InMemorySource(_btc(), {H1: bars})
    return Backtest(
        strategy=strategy,
        source=src,
        symbol=Symbol("BTCUSDT", "binance"),
        timeframes=[H1],
        start=bars[0].timestamp,
        end=bars[-1].timestamp,
        starting_cash=10_000,
        cost_model=_costs(),
    )


def test_a_trigger_touched_on_the_entry_bar_is_entered_then_stopped_at_the_open():
    bars = [
        _bar(0, 100, 100, 100, 100),
        _bar(1, 100, 106, 99, 104),      # trigger 105 touched; low 99 <= stop (the open, 100)
        _bar(2, 104, 104, 104, 104),
    ]
    strat = OpenBreakout()
    result = _backtest(bars, strat).run()
    [t] = result.trades
    assert t.entry_price == 105
    assert t.exit_reason == "stop_loss"
    assert t.exit_price == 100
    assert t.entry_time == t.exit_time == bars[1].timestamp   # the same-bar stop, flaggable


def test_a_trigger_touched_on_a_later_bar_is_not_stopped_on_its_entry_bar():
    bars = [
        _bar(0, 100, 100, 100, 100),
        _bar(1, 100, 104, 100, 103),     # trigger 105 not touched
        _bar(2, 103, 106, 101, 105),     # touched; low 101 > stop 100 -> still open
        _bar(3, 105, 105, 105, 105),
    ]
    result = _backtest(bars, OpenBreakout()).run()
    [t] = result.trades
    assert t.entry_price == 105
    assert t.entry_time == bars[2].timestamp
    assert t.exit_time != t.entry_time


def test_the_hook_gets_the_open_and_nothing_from_the_bar_being_opened():
    bars = [
        _bar(0, 100, 101, 99, 100.5),
        _bar(1, 100.2, 130, 70, 120),    # a wild range the hook must not be able to see
        _bar(2, 120, 121, 119, 120),
    ]
    strat = OpenBreakout()
    strat.when = 99                       # never trade; only record
    _backtest(bars, strat).run()
    assert strat.calls == [(bars[1].timestamp, 100.2), (bars[2].timestamp, 120)]
    assert strat.seen_bar_ts == [bars[0].timestamp, bars[1].timestamp]   # the PREVIOUS bar
    assert strat.seen_price == [100.5, 120]                              # previous closes


def test_the_hook_does_not_fire_before_the_run_is_trading():
    bars = [_bar(i, 100, 100, 100, 100) for i in range(4)]
    strat = OpenBreakout()
    strat.when = 99
    _backtest(bars, strat).run()
    assert [ts for ts, _ in strat.calls] == [b.timestamp for b in bars[1:]]


def test_a_strategy_without_the_hook_runs_as_before():
    class Plain(Strategy):
        def setup(self) -> None:
            pass

        def on_bar(self, bar) -> None:
            pass

    bars = [_bar(i, 100, 100, 100, 100) for i in range(3)]
    assert _backtest(bars, Plain()).run().trades == []


def test_a_portfolio_leg_gets_the_hook_too():
    bars = [
        _bar(0, 100, 100, 100, 100),
        _bar(1, 100, 106, 99, 104),
        _bar(2, 104, 104, 104, 104),
    ]
    strat = OpenBreakout()
    leg = _backtest(bars, strat)
    pr = PortfolioBacktest(legs=[leg], starting_cash=10_000).run()
    assert strat.calls and strat.calls[0] == (bars[1].timestamp, 100)
    [t] = pr.result.trades
    assert t.exit_reason == "stop_loss" and t.entry_time == t.exit_time
