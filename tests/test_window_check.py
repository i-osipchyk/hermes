"""check_window: is the fetched history enough for the window the spec asks for?
Pure over ``data_fetch.json`` rows and ``spec.window``; no data, no network."""

from hermes.research.window_check import check_window

WINDOW = {"start": "2015-01-01", "end": "2022-01-01"}


def _row(**kw):
    base = {"instrument": "XAUUSD", "timeframe": "1h", "source": "pepperstone",
            "first": "2012-03-01T00:00:00+00:00", "last": "2026-11-01T00:00:00+00:00",
            "bars": 90_000, "holdout_start": "2023-06-01T00:00:00+00:00"}
    base.update(kw)
    return base


def test_history_that_covers_the_window_with_a_holdout_is_ok():
    got = check_window(WINDOW, [_row()])
    assert got.verdict == "ok" and got.problems == []


def test_data_that_starts_after_the_window_is_a_spec_mismatch_that_names_both_dates():
    got = check_window(WINDOW, [_row(first="2019-05-01T00:00:00+00:00")])
    assert got.verdict == "spec_mismatch"
    assert "2019-05-01" in got.problems[0] and "2015-01-01" in got.problems[0]


def test_a_window_reaching_into_the_holdout_is_a_spec_mismatch():
    got = check_window({"start": "2015-01-01", "end": "2024-01-01"}, [_row()])
    assert got.verdict == "spec_mismatch"
    assert "holdout" in got.problems[0] and "2023-06-01" in got.problems[0]


def test_no_holdout_carved_is_too_short():
    got = check_window(WINDOW, [_row(holdout_start=None)])
    assert got.verdict == "too_short" and "holdout" in got.problems[0]


def test_an_in_sample_span_under_a_year_is_too_short():
    # data from 2022-01-01, holdout from 2022-09-01: eight months in sample
    got = check_window({"start": "2021-01-01", "end": "2022-06-01"},
                       [_row(first="2022-01-01T00:00:00+00:00",
                             holdout_start="2022-09-01T00:00:00+00:00")])
    assert got.verdict == "too_short" and any("in-sample" in p for p in got.problems)


def test_no_bars_is_too_short():
    assert check_window(WINDOW, [_row(bars=0)]).verdict == "too_short"


def test_too_short_outranks_a_spec_mismatch():
    got = check_window(WINDOW, [_row(first="2019-05-01T00:00:00+00:00"),
                                _row(instrument="NAS100", holdout_start=None)])
    assert got.verdict == "too_short" and len(got.problems) == 2
