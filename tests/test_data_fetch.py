"""The data is fetched by the driver, after the spec review has approved the sources and before
the Quant starts. The first `hermes run` of an idea
freezes the holdout, and to place the cut it reads an instrument's whole history (12 years of 5m
bars for an index CFD is ~740k bars and many minutes). Done inside an agent step, the agent polled
for it with every turn costing tokens, against a 30-minute timeout, and a dead terminal lost the
session. Done here it is mechanical, narrated, resumable (the cache keeps what it has) and free."""

import json

import pytest

from hermes.research.artifacts import Spec
from hermes.research.data_fetch import cache_progress, sources_of, warm_rows
from tests.pipeline_helpers import Project


@pytest.fixture
def proj(tmp_path):
    return Project(tmp_path)


def _to_testing(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="run_and_measure")
    assert proj.book.get(idea).status == "testing"
    return idea


# --- when it runs ------------------------------------------------------------------------


def _report(proj, idea):
    return json.loads((proj.cfg.ideas_dir / idea / "data_report.json").read_text())


def test_the_fetch_runs_after_the_spec_review_and_writes_one_report(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="mark_quantified")
    assert proj.book.get(idea).status == "raw"
    act = proj.driver.next(idea)
    assert (act.role, act.step) == ("researcher", "mark_quantified")
    steps = [c["step"] for c in proj.runner.calls]
    assert steps.index("review_spec") < len(steps)              # the Validator read the sources
    assert proj.fetched == [("pepperstone", "XAUUSD", "1h")]    # the spec's source, nothing else
    saved = _report(proj, idea)
    assert saved["verdict"] == "ok" and saved["errors"] == []
    assert saved["rows"][0]["instrument"] == "XAUUSD" and saved["rows"][0]["holdout_start"]
    assert saved["rows"][0]["first"] and saved["instruments"] == ["XAUUSD"]
    assert saved["sources"] == {"XAUUSD": "pepperstone"} and saved["window"]
    assert not (proj.cfg.ideas_dir / idea / "data_check.json").exists()


def test_nothing_is_fetched_before_the_spec_review_approves(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="review_spec")
    assert proj.fetched == []
    assert not (proj.cfg.ideas_dir / idea / "data_report.json").exists()


def test_missing_credentials_are_caught_before_anything_is_downloaded(proj):
    proj.data_verdict = "owner_action"
    idea = proj.idea()
    summary = proj.driver.run(idea, until="mark_quantified")
    assert summary.stopped == "parked" and "CTRADER_ACCOUNT_ID" in summary.detail
    assert proj.fetched == []
    saved = _report(proj, idea)
    assert saved["verdict"] == "owner_action" and saved["rows"] == []
    assert saved["errors"][0]["kind"] == "credentials"
    proj.data_verdict = "ok"                      # the owner sets them, then approves a retry
    proj.approvals.answer(summary.approval, "approved", "credentials set")
    proj.driver.run(idea, until="mark_quantified")
    assert proj.fetched and _report(proj, idea)["verdict"] == "ok"


def test_a_history_too_short_to_hold_out_rejects_the_idea_with_the_report_as_evidence(proj):
    proj.fetch_row = {"holdout_start": None, "bars": 50, "first": "2025-01-01T00:00:00+00:00",
                      "last": "2025-02-01T00:00:00+00:00"}
    idea = proj.idea()
    proj.driver.run(idea, until="mark_quantified")
    assert proj.book.get(idea).status == "rejected"
    assert proj.book.get(idea).failure["kind"] == "data_limit"
    assert "too_short" in {e["kind"] for e in _report(proj, idea)["errors"]}


def test_data_that_starts_after_the_window_goes_back_to_the_researcher(proj):
    proj.fetch_row = {**proj.fetch_row, "first": "2020-01-01T00:00:00+00:00"}
    idea = proj.idea()
    summary = proj.driver.run(idea, until="mark_quantified")
    saved = _report(proj, idea)
    assert saved["verdict"] == "spec_mismatch"
    assert saved["errors"][0]["instrument"] == "XAUUSD"
    # the Researcher was sent back with the problem; the scripted one rewrites the same window,
    # which is refused, so the run stalls for the owner rather than looping
    writes = [c for c in proj.runner.calls if c["step"] == "write_spec"]
    assert len(writes) >= 2
    assert any("does not fit the spec's window" in w["prompt"] for w in writes[1:])
    assert summary.stopped == "stalled"


def test_testing_does_not_fetch_again_once_the_spec_stage_has(proj):
    idea = _to_testing(proj)
    n = len(proj.fetched)
    act = proj.driver.next(idea)
    assert (act.role, act.step) == ("driver", "run_and_measure")
    assert len(proj.fetched) == n


def test_an_idea_in_testing_with_no_fetch_on_record_still_fetches_first(proj):
    """In flight before the fetch moved to the spec stage: it must not stall."""
    idea = _to_testing(proj)
    (proj.cfg.ideas_dir / idea / "data_report.json").unlink()
    act = proj.driver.next(idea)
    assert (act.role, act.step) == ("driver", "fetch_data")


def test_an_idea_that_fetched_under_the_old_files_is_not_fetched_again(proj):
    """Ideas in flight before the report existed have data_fetch.json and no data_report.json."""
    idea = _to_testing(proj)
    d = proj.cfg.ideas_dir / idea
    (d / "data_fetch.json").write_text(json.dumps({"rows": _report(proj, idea)["rows"]}))
    (d / "data_report.json").unlink()
    act = proj.driver.next(idea)
    assert (act.role, act.step) == ("driver", "run_and_measure")


def test_the_fetch_is_not_repeated_on_a_resume(proj):
    idea = _to_testing(proj)
    n = len(proj.fetched)
    proj.driver.run(idea, max_steps=1)
    assert len(proj.fetched) == n


def test_the_step_is_narrated_with_what_it_did(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="mark_quantified")
    log = (proj.cfg.ideas_dir / idea / "pipeline.log").read_text()
    assert "fetch_data" in log and "XAUUSD" in log and "holdout starts" in log


def test_a_fetch_that_fails_is_recorded_stalls_and_a_rerun_after_the_approval_tries_again(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="fetch_data")
    proj.fetch_error = RuntimeError("connection reset")

    summary = proj.driver.run(idea, max_steps=1)

    assert summary.stopped == "stalled" and "connection reset" in summary.detail
    saved = _report(proj, idea)                       # the failure is on file, not just in the log
    assert saved["verdict"] == "fetch_failed" and saved["errors"][0]["kind"] == "fetch_failed"
    assert "connection reset" in saved["errors"][0]["detail"]
    assert proj.book.get(idea).status == "awaiting_approval"
    proj.fetch_error = None
    proj.approvals.answer(summary.approval, "approved", "network is back")
    proj.driver.run(idea, max_steps=1)
    assert _report(proj, idea)["verdict"] == "ok"


def test_an_older_spec_with_no_sources_gets_them_from_the_old_data_check(tmp_path):
    ideas = tmp_path / "ideas"
    (ideas / "i1").mkdir(parents=True)
    (ideas / "i1" / "data_check.json").write_text(json.dumps({"verdict": "ok", "rows": [
        {"instrument": "A", "timeframe": "1d", "state": "unprobed", "source": ""},
        {"instrument": "B", "timeframe": "1d", "state": "cached", "source": "yfinance"}]}))
    assert sources_of(Spec(instruments=["A", "B"]), ideas, "i1") == {"B": "yfinance"}
    assert sources_of(Spec(instruments=["A"], sources={"A": "binance"}), ideas, "i1") == {
        "A": "binance"}


# --- the pieces --------------------------------------------------------------------------


def test_each_source_instrument_and_timeframe_is_warmed_once_from_the_specs_source():
    spec = Spec(instruments=["US500", "NAS100", "US500"], timeframes=["5m", "5m"])
    seen = []

    def warm(source, ticker, tf):
        seen.append((source, ticker, tf))
        return {"holdout_start": "2025-01-01T00:00:00+00:00", "bars": 10}

    out = warm_rows(spec, {"US500": "pepperstone", "NAS100": "pepperstone"}, warm=warm)

    assert seen == [("pepperstone", "US500", "5m"), ("pepperstone", "NAS100", "5m")]
    assert [r["instrument"] for r in out] == ["US500", "NAS100"]
    assert all("seconds" in r for r in out)


def test_an_instrument_with_no_source_is_not_warmed():
    spec = Spec(instruments=["A"], timeframes=["1d"])
    assert warm_rows(spec, {}, warm=lambda *a: pytest.fail("fetched")) == []


def test_cache_progress_reads_how_far_a_fetch_has_got(tmp_path):
    d = tmp_path / "pepperstone"
    d.mkdir()
    (d / "US500_5m.checked.json").write_text(json.dumps([[0, 1_520_000_000], [1_520_000_000,
                                                                              1_740_000_000]]))
    assert cache_progress(tmp_path, "pepperstone", "US500", "5m") == "2025-02-19"
    assert cache_progress(tmp_path, "pepperstone", "NOPE", "5m") is None
