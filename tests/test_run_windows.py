"""A run window the first complete run showed to be wrong.

`hermes run --end 2024-05-30` with no `--start` took the strategy's default start (2026-01-01),
a window that ends before it begins; it ran, traded nothing, and counted as its own trial
cluster, so N_eff went from 3 to 4 and the deflation was off. A run whose start is not before
its end is refused, and a run with no trades is not a trial (nothing to select)."""

import json

import pytest

from hermes.cli import EXIT_ERR, main
from hermes.research.reads import ReadsLog
from hermes.research.trials import TrialRegistry
from tests.pipeline_helpers import Project, save_run

# --- run windows -------------------------------------------------------------------------

_STRATEGY = '''
from datetime import datetime, timedelta, timezone
from hermes import Backtest, Strategy, Symbol, Timeframe
from hermes.core import Bar, CryptoPair
from hermes.data import InMemorySource

D1 = Timeframe.parse("1d")
SYM = Symbol("BTCUSDT", "binance")


class S(Strategy):
    def setup(self):
        pass

    def on_bar(self, bar):
        pass


def build_backtest(**overrides):
    inst = CryptoPair(SYM, base_asset="BTC", quote_currency="USDT", tick_size=0.01)
    t0 = datetime(2016, 1, 1, tzinfo=timezone.utc)
    bars = [Bar(t0 + timedelta(days=i), D1, 100, 101, 99, 100, 1.0) for i in range(400)]
    kw = dict(strategy=S(), source=InMemorySource(inst, {D1: bars}), symbol=SYM, timeframes=[D1],
              start=bars[0].timestamp, end=bars[-1].timestamp)
    kw.update(overrides)
    return Backtest(**kw)
'''


@pytest.fixture
def lab(tmp_path):
    sdir = tmp_path / "strategies"
    sdir.mkdir()
    (sdir / "flat.py").write_text(_STRATEGY)
    return ["--dir", str(sdir), "--runs-dir", str(tmp_path / "runs"), "--json"]


def test_a_run_whose_start_is_not_before_its_end_is_refused(lab, capsys):
    code = main(["run", "flat", *lab, "--end", "2015-06-01"])      # the strategy starts 2016-01-01
    err = capsys.readouterr().err
    assert code == EXIT_ERR
    assert "start" in err and "end" in err and "--start" in err


def test_the_message_names_both_dates(lab, capsys):
    main(["run", "flat", *lab, "--start", "2017-03-01", "--end", "2017-03-01"])
    err = capsys.readouterr().err
    assert "2017-03-01" in err


def test_a_sane_window_still_runs(lab, capsys):
    assert main(["run", "flat", *lab, "--start", "2016-02-01", "--end", "2016-06-01"]) in (0, 2)
    assert "Traceback" not in capsys.readouterr().err


# --- zero-trade runs are not trials ----------------------------------------------------


def _silent(proj, key, idea, variant):
    save_run(proj.ledger, key, idea, variant, 3)
    path = proj.ledger.path / key / "result.json"
    data = json.loads(path.read_text())
    data["trades"] = []
    path.write_text(json.dumps(data))


def test_a_run_with_no_trades_is_not_a_trial_cluster(tmp_path):
    proj = Project(tmp_path)
    idea = proj.idea()
    save_run(proj.ledger, "a", idea, "v1", 1)
    save_run(proj.ledger, "b", idea, "v2", 50)
    _silent(proj, "c", idea, "v3")
    registry = TrialRegistry(proj.ledger, proj.book, ReadsLog(proj.cfg.ideas_dir))

    assert registry.effective_trials(idea).own == len(registry.clusters(idea)) == 2
    assert all("c" not in c.keys for c in registry.clusters(idea))
