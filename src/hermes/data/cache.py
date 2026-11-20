"""Local fetch-once Parquet cache for normalized bars.

Bars are persisted per (Instrument, timeframe) so repeated backtests over the same
span read from disk and only missing date ranges hit the provider. The cache is
just files — easy to inspect, delete, or version.
"""

from __future__ import annotations

import contextlib
import contextvars
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..core import Bar, Instrument, Timeframe

DEFAULT_CACHE_DIR = Path(".hermes_cache/bars")
_COLUMNS = ["ts", "open", "high", "low", "close", "volume"]


_guard_suspended: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "hermes_cache_guard_suspended", default=False)


@contextlib.contextmanager
def guard_suspended():
    """Lift the research read guard for a block. In-process only (not an env var, so a shell
    cannot set it): the holdout's own carving and its one sanctioned unlock use it."""
    token = _guard_suspended.set(True)
    try:
        yield
    finally:
        _guard_suspended.reset(token)


def _check_research_read(instrument: Instrument, timeframe: Timeframe, end: datetime) -> None:
    """The backstop for ADR-0012. With ``HERMES_RESEARCH=1`` (set by the pipeline for every
    agent) a read may not reach held-out bars, nor touch an instrument whose holdout has not
    been frozen yet (the freeze happens at the first ``hermes run``). It stops a strategy file
    or a script that bypasses ``HoldoutSource``; a determined process can still read the
    parquet files directly — the honest limit of ADR-0012."""
    if os.environ.get("HERMES_RESEARCH") != "1" or _guard_suspended.get():
        return
    from ..research.holdout import HoldoutPolicy, holdout_violation  # lazy: research imports data

    sym = instrument.symbol
    frozen, held = HoldoutPolicy().frozen(sym.source, sym.ticker, timeframe)
    where = f"{sym.source}/{sym.ticker} {timeframe}"
    if not frozen:
        raise holdout_violation(
            f"{where}: the holdout is not frozen yet, so a direct cache read cannot be checked "
            "against it (HERMES_RESEARCH=1). Run `hermes run` on it first, which freezes it "
            "(ADR-0012)")
    if held is not None and end > held:
        raise holdout_violation(
            f"{where}: requested bars through {end:%Y-%m-%d} but the holdout starts "
            f"{held:%Y-%m-%d}; research may not read them, not even from the cache (ADR-0012)")


def complete_bars(
    bars: list[Bar], timeframe: Timeframe, now: datetime | None = None
) -> list[Bar]:
    """Drop a trailing bar whose interval has not finished yet.

    Providers return the *currently forming* bar alongside closed ones. Cached as
    if it were closed, its open/high/low/close are a partial snapshot that never
    gets corrected -- every later backtest then reads a bar that never existed.
    """
    if not bars:
        return bars
    now = now or datetime.now(UTC)
    cutoff = now - timedelta(seconds=timeframe.seconds)
    return [b for b in bars if b.timestamp <= cutoff]


def checked_through(
    bars: list[Bar], timeframe: Timeframe, gap_start: datetime, gap_end: datetime
) -> datetime:
    """How much of ``[gap_start, gap_end]`` a fetch may honestly mark as checked.

    ``mark_checked`` suppresses re-fetching forever, so marking the whole gap when
    the fetch only covered part of it burns a permanent hole in the cache. That is
    exactly what happened when a synthesised timeframe (cTrader rebuilding 4h from
    1h) discarded its still-forming trailing bucket, or when a provider withheld
    the in-progress final bar.

    An empty result legitimately means "nothing here" (a weekend, a holiday), so
    the full gap is marked in that case -- that is what ``mark_checked`` is for.
    """
    if not bars:
        return gap_end
    last_close = bars[-1].timestamp + timedelta(seconds=timeframe.seconds)
    return min(gap_end, max(gap_start, last_close))


class BarCache:
    def __init__(self, root: Path = DEFAULT_CACHE_DIR) -> None:
        self.root = Path(root)

    def _path(self, instrument: Instrument, timeframe: Timeframe) -> Path:
        sym = instrument.symbol
        return self.root / sym.source / f"{sym.ticker}_{timeframe}.parquet"

    def _holdout_path(self, instrument: Instrument, timeframe: Timeframe) -> Path:
        """Held-out bars live beside the cache, not in it (ADR-0012 enforcement by absence)."""
        sym = instrument.symbol
        return self.root.parent / "holdout" / sym.source / f"{sym.ticker}_{timeframe}.parquet"

    def _holdout_start(self, instrument: Instrument, timeframe: Timeframe) -> datetime | None:
        from ..research.holdout import HoldoutPolicy  # lazy: research imports data

        sym = instrument.symbol
        return HoldoutPolicy().frozen(sym.source, sym.ticker, timeframe)[1]

    def _nodata_path(self, instrument: Instrument, timeframe: Timeframe) -> Path:
        sym = instrument.symbol
        return self.root / sym.source / f"{sym.ticker}_{timeframe}.nodata"

    def mark_nodata(self, instrument: Instrument, timeframe: Timeframe) -> None:
        path = self._nodata_path(instrument, timeframe)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()

    def is_nodata(self, instrument: Instrument, timeframe: Timeframe) -> bool:
        return self._nodata_path(instrument, timeframe).exists()

    def _checked_path(self, instrument: Instrument, timeframe: Timeframe) -> Path:
        sym = instrument.symbol
        return self.root / sym.source / f"{sym.ticker}_{timeframe}.checked.json"

    def _load_checked(self, instrument: Instrument, timeframe: Timeframe) -> list[tuple[int, int]]:
        import json

        path = self._checked_path(instrument, timeframe)
        if not path.exists():
            return []
        return [(int(a), int(b)) for a, b in json.loads(path.read_text())]

    def mark_checked(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> None:
        """Record [start, end] as fetched-and-confirmed, even if it held no bars.

        A gap can be legitimately empty (a weekend, a market holiday) and will
        always come back empty from the provider. Without this, ``missing_ranges``
        -- which otherwise only knows about actual bar rows -- re-flags that same
        empty span as "missing" on every subsequent call and re-fetches it.
        """
        import json

        path = self._checked_path(instrument, timeframe)
        path.parent.mkdir(parents=True, exist_ok=True)
        lock_path = path.with_suffix(".lock")
        with _exclusive_lock(lock_path):
            intervals = self._load_checked(instrument, timeframe)
            intervals.append((_epoch(start), _epoch(end)))
            merged = _merge_intervals(intervals)
            tmp = path.with_suffix(".json.tmp")
            tmp.write_text(json.dumps(merged))
            tmp.rename(path)

    def _migrate_held_out(self, instrument: Instrument, timeframe: Timeframe) -> None:
        """A holdout frozen after the cache was filled: move its bars out of the normal file."""
        import pandas as pd

        held = self._holdout_start(instrument, timeframe)
        path = self._path(instrument, timeframe)
        if held is None or not path.exists():
            return
        cut = _epoch(held)
        with _exclusive_lock(path.with_suffix(".lock")):
            df = pd.read_parquet(path)
            moving = df[df["ts"] >= cut]
            if moving.empty:
                return
            self._merge_write_locked(self._holdout_path(instrument, timeframe), moving)
            tmp = path.with_suffix(".parquet.tmp")
            df[df["ts"] < cut].to_parquet(tmp, index=False)
            tmp.rename(path)

    def _load(self, instrument: Instrument, timeframe: Timeframe, *, with_held_out: bool = False):
        import pandas as pd

        self._migrate_held_out(instrument, timeframe)
        paths = [self._path(instrument, timeframe)]
        if with_held_out:
            paths.append(self._holdout_path(instrument, timeframe))
        frames = [pd.read_parquet(p) for p in paths if p.exists()]
        frames = [f for f in frames if not f.empty]
        if not frames:
            return pd.DataFrame(columns=_COLUMNS)
        return pd.concat(frames, ignore_index=True) if len(frames) > 1 else frames[0]

    def read(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[Bar]:
        _check_research_read(instrument, timeframe, end)
        df = self._load(instrument, timeframe, with_held_out=_guard_suspended.get())
        if df.empty:
            return []
        s, e = _epoch(start), _epoch(end)
        rows = df[(df["ts"] >= s) & (df["ts"] <= e)].sort_values("ts")
        return [
            Bar(
                datetime.fromtimestamp(r.ts, tz=UTC),
                timeframe,
                r.open,
                r.high,
                r.low,
                r.close,
                r.volume,
            )
            for r in rows.itertuples()
        ]

    def missing_ranges(
        self, instrument: Instrument, timeframe: Timeframe, start: datetime, end: datetime
    ) -> list[tuple[datetime, datetime]]:
        """Gaps in [start, end] not covered by cached bars.

        Scans the cached timestamps that actually fall inside [start, end], not
        just the cache's global min/max. Two disjoint fetches (e.g. a recent
        window fetched first, an older window fetched later) otherwise leave a
        hole in the middle that looked "covered" purely because *some* row
        existed before it and *some* row existed after it -- ``read()`` then
        silently returned a sparse slice instead of the full requested range,
        with no error or warning.
        """
        # coverage only, no bars returned: the held-out file counts so it is never refetched
        df = self._load(instrument, timeframe, with_held_out=True)
        tf_seconds = timeframe.seconds if hasattr(timeframe, "seconds") else 86_400
        if df.empty:
            gaps = [(start, end)]
            checked = self._load_checked(instrument, timeframe)
            return _subtract_checked(gaps, checked) if checked else gaps
        s, e = _epoch(start), _epoch(end)
        in_range = df.loc[(df["ts"] >= s) & (df["ts"] <= e), "ts"]
        ts_in_range = sorted(in_range.tolist())

        gaps: list[tuple[datetime, datetime]] = []
        cursor = s
        for t in ts_in_range:
            # Skip gaps narrower than the timeframe's bar width: no new bar can
            # fit inside them, so fetching would always return empty.
            if t - cursor > tf_seconds:
                gaps.append((datetime.fromtimestamp(cursor, tz=UTC), datetime.fromtimestamp(t, tz=UTC)))
            cursor = max(cursor, t)
        if e - cursor > tf_seconds:
            gaps.append((datetime.fromtimestamp(cursor, tz=UTC) if cursor != s else start, end))
        checked = self._load_checked(instrument, timeframe)
        return _subtract_checked(gaps, checked) if checked else gaps

    def write(self, instrument: Instrument, timeframe: Timeframe, bars: list[Bar]) -> None:
        if not bars:
            return
        import pandas as pd

        new = pd.DataFrame(
            {
                "ts": [_epoch(b.timestamp) for b in bars],
                "open": [b.open for b in bars],
                "high": [b.high for b in bars],
                "low": [b.low for b in bars],
                "close": [b.close for b in bars],
                "volume": [b.volume for b in bars],
            }
        )
        held = self._holdout_start(instrument, timeframe)
        if held is not None:
            cut = _epoch(held)
            self._merge_write(self._holdout_path(instrument, timeframe), new[new["ts"] >= cut])
            new = new[new["ts"] < cut]
        self._merge_write(self._path(instrument, timeframe), new)

    @staticmethod
    def _merge_write(path: Path, new) -> None:
        if new.empty:
            return
        path.parent.mkdir(parents=True, exist_ok=True)
        # Exclusive lock prevents concurrent processes from interleaving their
        # read-modify-write cycles.  Atomic rename ensures readers never see a
        # partially-written file.
        with _exclusive_lock(path.with_suffix(".lock")):
            BarCache._merge_write_locked(path, new)

    @staticmethod
    def _merge_write_locked(path: Path, new) -> None:
        import pandas as pd

        path.parent.mkdir(parents=True, exist_ok=True)
        existing = pd.read_parquet(path) if path.exists() else pd.DataFrame(columns=_COLUMNS)
        # Concatenating an all-empty frame is deprecated in pandas and changes
        # the result dtypes; skip it when there is nothing on disk yet.
        frames = [f for f in (existing, new) if not f.empty]
        merged = pd.concat(frames, ignore_index=True) if len(frames) > 1 else frames[0]
        merged = merged.drop_duplicates(subset="ts", keep="last").sort_values("ts")
        tmp = path.with_suffix(".parquet.tmp")
        merged.to_parquet(tmp, index=False)
        tmp.rename(path)


@contextlib.contextmanager
def _exclusive_lock(lock_path: Path):
    """Cross-process exclusive lock around a cache read-modify-write.

    ``fcntl`` is POSIX-only. On a platform without it the critical section still
    runs -- single-process use (the normal case) is unaffected; only concurrent
    multi-process writes lose their guard.
    """
    try:
        import fcntl
    except ImportError:  # pragma: no cover - non-POSIX
        fcntl = None
    with open(lock_path, "w") as handle:
        if fcntl is not None:
            fcntl.flock(handle, fcntl.LOCK_EX)
        yield handle


def _epoch(dt: datetime) -> int:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return int(dt.timestamp())


def _merge_intervals(intervals: list[tuple[int, int]]) -> list[tuple[int, int]]:
    if not intervals:
        return []
    ordered = sorted(intervals)
    merged = [ordered[0]]
    for s, e in ordered[1:]:
        ls, le = merged[-1]
        if s <= le:
            merged[-1] = (ls, max(le, e))
        else:
            merged.append((s, e))
    return merged


def _subtract_checked(
    gaps: list[tuple[datetime, datetime]], checked: list[tuple[int, int]]
) -> list[tuple[datetime, datetime]]:
    """Trim already-checked (fetched-and-confirmed, possibly empty) spans out of gaps."""
    result: list[tuple[datetime, datetime]] = []
    for gap_start, gap_end in gaps:
        cursor, e = _epoch(gap_start), _epoch(gap_end)
        for cs, ce in checked:
            if ce <= cursor:
                continue
            if cs >= e:
                break
            if cs > cursor:
                result.append((
                    datetime.fromtimestamp(cursor, tz=UTC),
                    datetime.fromtimestamp(min(cs, e), tz=UTC),
                ))
            cursor = max(cursor, ce)
            if cursor >= e:
                break
        if cursor < e:
            result.append((datetime.fromtimestamp(cursor, tz=UTC), datetime.fromtimestamp(e, tz=UTC)))
    return result
