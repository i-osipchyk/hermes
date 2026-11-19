"""Item 6 of docs/workflow-review.md: a truncation test for generated strategies.

Seam: ``check_lookahead(build, start, end)`` — ``build(**overrides)`` is a strategy file's
``build_backtest``. Fixture strategies plant (or avoid) a leak; the check must tell them apart
from the decisions they make, never from reading their code.
"""

from datetime import UTC, datetime, timedelta

from hermes import Backtest, Strategy, Symbol, Timeframe
from hermes.core import Bar, CryptoPair
from hermes.data import InMemorySource
from hermes.research.lookahead_check import check_lookahead

H1 = Timeframe.parse("1h")
SYM = Symbol("BTCUSDT", "binance")
T0 = datetime(2023, 1, 2, tzinfo=UTC)
N = 200


def _close(i: int) -> float:
    """A deterministic wiggle with trend, so an MA cross trades several times."""
    return 100.0 + 5.0 * ((i * 7) % 11 - 5) / 5.0 + i * 0.05


def _bars() -> list[Bar]:
    out = []
    for i in range(N):
        c = _close(i)
        out.append(Bar(T0 + timedelta(hours=i), H1, c, c + 0.5, c - 0.5, c, 1.0))
    return out


def _builder(strategy_cls):
    def build(**overrides) -> Backtest:
        inst = CryptoPair(SYM, base_asset="BTC", quote_currency="USDT", tick_size=0.01)
        bars = _bars()
        kw = dict(strategy=strategy_cls(), source=InMemorySource(inst, {H1: bars}), symbol=SYM,
                  timeframes=[H1], start=bars[0].timestamp, end=bars[-1].timestamp)
        kw.update(overrides)
        return Backtest(**kw)
    return build


class CrossesPastCloses(Strategy):
    """Clean: buys when the last close is above the mean of the previous 5, exits when below."""

    def setup(self):
        self.trade = None

    def on_bar(self, bar):
        closed = self.data(H1).closed()
        if len(closed) < 6:
            return
        mean = sum(b.close for b in closed[-6:-1]) / 5
        if self.trade is None and closed[-1].close > mean:
            self.buy(1.0)
            self.trade = True
        elif self.trade and closed[-1].close < mean:
            for t in self.venue.open_trades():
                self.close(t)
            self.trade = None


def test_a_strategy_that_uses_only_the_past_passes():
    result = check_lookahead(_builder(CrossesPastCloses), start=T0, end=T0 + timedelta(hours=N - 1))
    assert result.status == "passed", result.reason


class PeeksTenBarsAhead(Strategy):
    """Leaky: it is handed the same source as the Backtest and, at each bar, asks it for the
    next ten hours. It buys whenever that future close is higher than now."""

    def __init__(self, source, instrument):
        self.source = source
        self.inst = instrument
        super().__init__()

    def setup(self):
        self.held = False

    def on_bar(self, bar):
        ahead = self.source.history(self.inst, H1, bar.timestamp, bar.timestamp + timedelta(hours=10))
        if not ahead:
            return
        if not self.held and ahead[-1].close > bar.close:
            self.buy(1.0)
            self.held = True
        elif self.held and ahead[-1].close < bar.close:
            for t in self.venue.open_trades():
                self.close(t)
            self.held = False


def _shared_source_builder():
    def build(**overrides) -> Backtest:
        inst = CryptoPair(SYM, base_asset="BTC", quote_currency="USDT", tick_size=0.01)
        bars = _bars()
        src = InMemorySource(inst, {H1: bars})
        kw = dict(strategy=PeeksTenBarsAhead(src, inst), source=src, symbol=SYM,
                  timeframes=[H1], start=bars[0].timestamp, end=bars[-1].timestamp)
        kw.update(overrides)
        return Backtest(**kw)
    return build


def test_a_strategy_that_asks_its_source_for_the_future_fails_and_names_the_difference():
    result = check_lookahead(_shared_source_builder(), start=T0, end=T0 + timedelta(hours=N - 11))
    assert result.status == "failed"
    assert result.first_difference


class NeverTrades(Strategy):
    def setup(self):
        pass

    def on_bar(self, bar):
        pass


def test_a_strategy_with_no_decisions_is_not_measured_never_passed():
    result = check_lookahead(_builder(NeverTrades), start=T0, end=T0 + timedelta(hours=N - 1))
    assert result.status == "not_measured"
    assert result.reason


# --- 6c: the static scan --------------------------------------------------------------------

import pytest  # noqa: E402

from hermes.research.lookahead_check import scan_strategy  # noqa: E402


def _file(tmp_path, body):
    p = tmp_path / "s.py"
    p.write_text(body)
    return p


def test_a_strategy_that_only_uses_hermes_passes_the_scan(tmp_path):
    p = _file(tmp_path, "from hermes import Strategy, SMA\nimport math\n\nclass S(Strategy):\n"
                        "    def on_bar(self, bar):\n        pass\n")
    assert scan_strategy(p) == []


@pytest.mark.parametrize("body, needle", [
    ("def f():\n    return open('x.csv').read()\n", "open"),
    ("import pandas as pd\ndf = pd.read_csv('x.csv')\n", "read_csv"),
    ("import requests\n", "requests"),
    ("from urllib.request import urlopen\n", "urllib"),
    ("import subprocess\n", "subprocess"),
    ("import os\nk = os.environ['X']\n", "os.environ"),
    ("from hermes.data import BarCache\n", "BarCache"),
    ("p = '.hermes_cache/bars/x.parquet'\n", ".hermes_cache"),
    ("from pathlib import Path\nt = Path('a').read_text()\n", "read_text"),
])
def test_the_scan_refuses_reads_that_bypass_the_backtest_source(tmp_path, body, needle):
    problems = scan_strategy(_file(tmp_path, body))
    assert problems and any(needle in p for p in problems)
    assert all(p.startswith("line ") for p in problems)


def test_a_strategy_may_build_its_own_data_source_and_load_a_sibling_base(tmp_path):
    """Real strategy files do both; the truncation test covers a DataSource, so the scan must not
    refuse it."""
    p = _file(tmp_path, "import importlib.util\nfrom pathlib import Path\n"
                        "from hermes.data import YFinanceSource\n"
                        "_spec = importlib.util.spec_from_file_location("
                        "'b', Path(__file__).with_name('base.py'))\n")
    assert scan_strategy(p) == []


def test_a_docstring_that_mentions_the_cache_is_not_a_read(tmp_path):
    p = _file(tmp_path, '"""Reads bars from .hermes_cache in the notes only."""\nx = 1\n')
    assert scan_strategy(p) == []


# --- the isolated runner and the window ------------------------------------------------------

from hermes.research.lookahead_check import check_lookahead_isolated, lookahead_window  # noqa: E402

_FILE_HEAD = '''
from datetime import datetime, timedelta, timezone
from hermes import Backtest, Strategy, Symbol, Timeframe
from hermes.core import Bar, CryptoPair
from hermes.data import InMemorySource

H1 = Timeframe.parse("1h")
SYM = Symbol("BTCUSDT", "binance")
T0 = datetime(2023, 1, 2, tzinfo=timezone.utc)
N = 200


def _close(i):
    return 100.0 + 5.0 * ((i * 7) % 11 - 5) / 5.0 + i * 0.05


def _bars():
    return [Bar(T0 + timedelta(hours=i), H1, _close(i), _close(i) + .5, _close(i) - .5,
                _close(i), 1.0) for i in range(N)]
'''
_CLEAN_FILE = _FILE_HEAD + '''

class S(Strategy):
    def setup(self):
        self.held = False

    def on_bar(self, bar):
        closed = self.data(H1).closed()
        if len(closed) < 6:
            return
        mean = sum(b.close for b in closed[-6:-1]) / 5
        if not self.held and closed[-1].close > mean:
            self.buy(1.0)
            self.held = True
        elif self.held and closed[-1].close < mean:
            for t in self.venue.open_trades():
                self.close(t)
            self.held = False


def build_backtest(**overrides):
    inst = CryptoPair(SYM, base_asset="BTC", quote_currency="USDT", tick_size=0.01)
    bars = _bars()
    kw = dict(strategy=S(), source=InMemorySource(inst, {H1: bars}), symbol=SYM,
              timeframes=[H1], start=bars[0].timestamp, end=bars[-1].timestamp)
    kw.update(overrides)
    return Backtest(**kw)
'''
_LEAKY_FILE = _FILE_HEAD + '''

class S(Strategy):
    def __init__(self, source, inst):
        self.source, self.inst = source, inst
        super().__init__()

    def setup(self):
        self.held = False

    def on_bar(self, bar):
        ahead = self.source.history(self.inst, H1, bar.timestamp, bar.timestamp + timedelta(hours=10))
        if not ahead:
            return
        if not self.held and ahead[-1].close > bar.close:
            self.buy(1.0)
            self.held = True
        elif self.held and ahead[-1].close < bar.close:
            for t in self.venue.open_trades():
                self.close(t)
            self.held = False


def build_backtest(**overrides):
    inst = CryptoPair(SYM, base_asset="BTC", quote_currency="USDT", tick_size=0.01)
    bars = _bars()
    src = InMemorySource(inst, {H1: bars})
    kw = dict(strategy=S(src, inst), source=src, symbol=SYM,
              timeframes=[H1], start=bars[0].timestamp, end=bars[-1].timestamp)
    kw.update(overrides)
    return Backtest(**kw)
'''
_WIN = {"start": T0.isoformat(), "end": (T0 + timedelta(hours=N - 11)).isoformat()}


@pytest.fixture
def sdir(tmp_path):
    d = tmp_path / "strategies"
    d.mkdir()
    (d / "clean.py").write_text(_CLEAN_FILE)
    (d / "leaky.py").write_text(_LEAKY_FILE)
    return d


def test_the_isolated_check_passes_a_clean_file_and_fails_a_leaky_one(sdir):
    assert check_lookahead_isolated(sdir, "clean", _WIN).status == "passed"
    leaky = check_lookahead_isolated(sdir, "leaky", _WIN)
    assert leaky.status == "failed" and leaky.first_difference


def test_a_file_that_cannot_be_run_is_not_measured_with_the_reason(sdir):
    (sdir / "broken.py").write_text("def build_backtest(:\n")
    r = check_lookahead_isolated(sdir, "broken", _WIN)
    assert r.status == "not_measured" and "broken" in r.reason


def test_a_universe_strategy_is_not_measured_never_passed(sdir):
    (sdir / "uni.py").write_text("def build_universe_backtest(**kw):\n    raise RuntimeError\n")
    r = check_lookahead_isolated(sdir, "uni", _WIN)
    assert r.status == "not_measured" and "universe" in r.reason


def _row(ticker="BTCUSDT", first="2015-01-01", holdout="2024-06-01"):
    return {"instrument": ticker, "timeframe": "1h", "bars": 1000, "first": first,
            "holdout_start": holdout}


def test_the_window_is_the_twelve_months_before_the_holdout():
    w = lookahead_window([_row()], "BTCUSDT")
    assert w == {"start": "2023-06-02", "end": "2024-06-01"}


def test_the_window_is_all_the_in_sample_history_when_that_is_shorter_than_a_year():
    assert lookahead_window([_row(first="2024-02-01")], "BTCUSDT") == {
        "start": "2024-02-01", "end": "2024-06-01"}


def test_the_window_takes_the_strategys_instrument_else_the_first_row():
    rows = [_row("AAA", holdout="2020-01-01"), _row("BTCUSDT", holdout="2024-06-01")]
    assert lookahead_window(rows, "BTCUSDT")["end"] == "2024-06-01"
    assert lookahead_window(rows, "ZZZ")["end"] == "2020-01-01"


def test_there_is_no_window_without_a_holdout():
    assert lookahead_window([{**_row(), "holdout_start": None}], "BTCUSDT") is None
