"""The data is fetched by the driver, before the Quant starts. The first `hermes run` of an idea
freezes the holdout, and to place the cut it reads an instrument's whole history (12 years of 5m
bars for an index CFD is ~740k bars and many minutes). Done inside an agent step, the agent polled
for it with every turn costing tokens, against a 30-minute timeout, and a dead terminal lost the
session. Done here it is mechanical, narrated, resumable (the cache keeps what it has) and free."""

import json

import pytest

from hermes.research.data_fetch import cache_progress, warm_rows
from tests.pipeline_helpers import Project


@pytest.fixture
def proj(tmp_path):
    return Project(tmp_path)


def _to_testing(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="run_variants")
    assert proj.book.get(idea).status == "testing"
    return idea


# --- when it runs ------------------------------------------------------------------------


def test_the_fetch_runs_at_the_spec_stage_after_the_data_check(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="mark_quantified")
    assert proj.book.get(idea).status == "raw"
    act = proj.driver.next(idea)
    assert (act.role, act.step) == ("researcher", "mark_quantified")
    saved = json.loads((proj.cfg.ideas_dir / idea / "data_fetch.json").read_text())
    assert saved["rows"][0]["instrument"] == "XAUUSD" and saved["rows"][0]["holdout_start"]
    assert saved["rows"][0]["first"] and saved["instruments"] == ["XAUUSD"]


def test_testing_does_not_fetch_again_once_the_spec_stage_has(proj):
    idea = _to_testing(proj)
    n = len(proj.fetched)
    act = proj.driver.next(idea)
    assert (act.role, act.step) == ("quant", "run_variants")
    assert len(proj.fetched) == n


def test_an_idea_in_testing_with_no_fetch_on_record_still_fetches_first(proj):
    """In flight before the fetch moved to the spec stage: it must not stall."""
    idea = _to_testing(proj)
    (proj.cfg.ideas_dir / idea / "data_fetch.json").unlink()
    act = proj.driver.next(idea)
    assert (act.role, act.step) == ("driver", "fetch_data")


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


def test_a_fetch_that_fails_stalls_and_a_rerun_after_the_approval_tries_again(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="fetch_data")
    proj.fetch_error = RuntimeError("connection reset")

    summary = proj.driver.run(idea, max_steps=1)

    assert summary.stopped == "stalled" and "connection reset" in summary.detail
    assert not (proj.cfg.ideas_dir / idea / "data_fetch.json").exists()
    proj.fetch_error = None
    proj.approvals.answer(summary.approval, "approved", "network is back")
    proj.driver.run(idea, max_steps=1)
    assert (proj.cfg.ideas_dir / idea / "data_fetch.json").exists()


def test_an_idea_with_no_known_source_is_not_blocked(tmp_path):
    """Legacy and manual ideas have no data_check rows with a source: nothing to warm."""
    from hermes.research.artifacts import ArtifactStore
    from hermes.research.ideas import IdeaBook

    book = IdeaBook(tmp_path / "ideas.json", holdout_dir=tmp_path / "ideas")
    idea = book.add("x", source="discretionary")
    (tmp_path / "ideas" / idea.id).mkdir(parents=True)
    (tmp_path / "ideas" / idea.id / "data_check.json").write_text(
        json.dumps({"verdict": "ok", "rows": [{"instrument": "A", "timeframe": "1d",
                                               "state": "unprobed", "source": ""}]}))
    assert warm_rows(tmp_path / "ideas", idea.id, warm=lambda *a: pytest.fail("fetched")) == []
    assert ArtifactStore(tmp_path / "ideas") is not None


# --- the pieces --------------------------------------------------------------------------


def test_each_source_instrument_and_timeframe_is_warmed_once(tmp_path):
    ideas = tmp_path / "ideas"
    (ideas / "i1").mkdir(parents=True)
    rows = [{"instrument": "US500", "timeframe": "5m", "state": "probed", "source": "pepperstone"},
            {"instrument": "US500", "timeframe": "5m", "state": "probed", "source": "pepperstone"},
            {"instrument": "NAS100", "timeframe": "5m", "state": "cached", "source": "pepperstone"}]
    (ideas / "i1" / "data_check.json").write_text(json.dumps({"verdict": "ok", "rows": rows}))
    seen = []

    def warm(source, ticker, tf):
        seen.append((source, ticker, tf))
        return {"holdout_start": "2025-01-01T00:00:00+00:00", "bars": 10}

    out = warm_rows(ideas, "i1", warm=warm)

    assert seen == [("pepperstone", "US500", "5m"), ("pepperstone", "NAS100", "5m")]
    assert [r["instrument"] for r in out] == ["US500", "NAS100"]
    assert all("seconds" in r for r in out)


def test_cache_progress_reads_how_far_a_fetch_has_got(tmp_path):
    d = tmp_path / "pepperstone"
    d.mkdir()
    (d / "US500_5m.checked.json").write_text(json.dumps([[0, 1_520_000_000], [1_520_000_000,
                                                                              1_740_000_000]]))
    assert cache_progress(tmp_path, "pepperstone", "US500", "5m") == "2025-02-19"
    assert cache_progress(tmp_path, "pepperstone", "NOPE", "5m") is None
