"""ADR-0012 enforcement by absence (item 9 step 1a): once an instrument's holdout is frozen,
the normal cache file holds no held-out bars. They live under ``holdout/`` and are readable
only inside ``guard_suspended()`` (carving, the one sanctioned unlock)."""

import json
from datetime import UTC, datetime, timedelta

import pandas as pd

from hermes import CryptoPair, Symbol, Timeframe
from hermes.core import Bar
from hermes.data import BarCache
from hermes.data.cache import guard_suspended

D1 = Timeframe.parse("1d")
SYM = Symbol("BTCUSDT", "binance")
DAY0 = datetime(2018, 1, 1, tzinfo=UTC)
HELD = datetime(2021, 12, 30, tzinfo=UTC)
N = 5 * 365


def _inst():
    return CryptoPair(SYM, base_asset="BTC", quote_currency="USDT", tick_size=0.01)


def _bars(days=N):
    return [Bar(DAY0 + timedelta(days=i), D1, 100, 101, 99, 100, 1.0) for i in range(days)]


def _freeze(tmp_path, start):
    (tmp_path / "holdouts.json").write_text(json.dumps({f"binance/BTCUSDT/{D1}": {
        "holdout_start": start.isoformat(), "frozen_at": "2026-01-01T00:00:00+00:00",
        "looks": []}}))


def _parquet_ts(tmp_path):
    return pd.read_parquet(tmp_path / "bars" / "binance" / f"BTCUSDT_{D1}.parquet")["ts"]


def test_write_after_freeze_keeps_held_out_bars_out_of_the_normal_file(tmp_path):
    _freeze(tmp_path, HELD)
    BarCache(tmp_path / "bars").write(_inst(), D1, _bars())
    ts = _parquet_ts(tmp_path)
    assert len(ts) > 0
    assert ts.max() < int(HELD.timestamp())


def test_only_the_sanctioned_path_reads_the_held_out_bars(tmp_path):
    _freeze(tmp_path, HELD)
    cache = BarCache(tmp_path / "bars")
    cache.write(_inst(), D1, _bars())
    end = DAY0 + timedelta(days=N)
    assert max(b.timestamp for b in cache.read(_inst(), D1, DAY0, end)) < HELD
    with guard_suspended():
        got = cache.read(_inst(), D1, DAY0, end)
    assert len(got) == N
    assert got[-1].timestamp == DAY0 + timedelta(days=N - 1)


def test_the_held_out_range_is_not_reported_missing(tmp_path):
    _freeze(tmp_path, HELD)
    cache = BarCache(tmp_path / "bars")
    cache.write(_inst(), D1, _bars())
    assert cache.missing_ranges(_inst(), D1, DAY0, DAY0 + timedelta(days=N - 1)) == []


def test_freezing_a_populated_cache_moves_the_held_out_bars_out(tmp_path):
    cache = BarCache(tmp_path / "bars")
    cache.write(_inst(), D1, _bars())                    # filled before any freeze
    _freeze(tmp_path, HELD)
    end = DAY0 + timedelta(days=N)
    assert max(b.timestamp for b in cache.read(_inst(), D1, DAY0, end)) < HELD
    assert _parquet_ts(tmp_path).max() < int(HELD.timestamp())
    with guard_suspended():
        assert len(cache.read(_inst(), D1, DAY0, end)) == N
