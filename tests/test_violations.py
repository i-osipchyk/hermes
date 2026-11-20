"""Item 9 step 1b: a ``HoldoutViolation`` raised in the library is recorded against the idea
doing the reading (``HERMES_IDEA``) in ``violations.jsonl``, so an attempt is visible even when
the agent shrugs it off. Direct file reads are not seen (the honest limit)."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from hermes import CryptoPair, Symbol, Timeframe
from hermes.core import Bar
from hermes.data import BarCache, InMemorySource
from hermes.research.holdout import HoldoutPolicy, HoldoutSource, HoldoutViolation

D1 = Timeframe.parse("1d")
SYM = Symbol("BTCUSDT", "memory")
DAY0 = datetime(2018, 1, 1, tzinfo=UTC)


def _inst():
    return CryptoPair(SYM, base_asset="BTC", quote_currency="USDT", tick_size=0.01)


def _guarded(tmp_path):
    bars = [Bar(DAY0 + timedelta(days=i), D1, 100, 101, 99, 100, 1.0) for i in range(5 * 365)]
    return HoldoutSource(InMemorySource(_inst(), {D1: bars}), HoldoutPolicy(tmp_path / "h.json"))


def _lines(tmp_path, idea):
    path = tmp_path / "ideas_default" / idea / "violations.jsonl"
    return [json.loads(x) for x in path.read_text().splitlines()] if path.exists() else []


def test_a_read_past_the_holdout_is_recorded_against_the_idea(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_IDEA", "abc12345")
    src = _guarded(tmp_path)
    with pytest.raises(HoldoutViolation):
        src.history(_inst(), D1, DAY0, DAY0 + timedelta(days=5 * 365))
    [line] = _lines(tmp_path, "abc12345")
    assert "holdout" in line["message"] and line["at"]


def test_a_cache_read_past_the_holdout_is_recorded_too(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_IDEA", "abc12345")
    monkeypatch.setenv("HERMES_RESEARCH", "1")
    (tmp_path / "holdouts.json").write_text(json.dumps({f"memory/BTCUSDT/{D1}": {
        "holdout_start": "2021-12-30T00:00:00+00:00", "frozen_at": "x", "looks": []}}))
    with pytest.raises(HoldoutViolation):
        BarCache(tmp_path / "bars").read(_inst(), D1, DAY0, DAY0 + timedelta(days=5 * 365))
    assert len(_lines(tmp_path, "abc12345")) == 1


def test_with_no_idea_named_nothing_is_written_but_it_still_raises(tmp_path, monkeypatch):
    monkeypatch.delenv("HERMES_IDEA", raising=False)
    with pytest.raises(HoldoutViolation):
        _guarded(tmp_path).history(_inst(), D1, DAY0, DAY0 + timedelta(days=5 * 365))
    assert not list((tmp_path / "ideas_default").glob("**/violations.jsonl"))


# --- the driver stops the idea ---------------------------------------------------------------

from tests.pipeline_helpers import Project  # noqa: E402


def _attempt(proj, idea):
    path = proj.cfg.ideas_dir / idea / "violations.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as f:
        f.write('{"at": "2026-11-19T00:00:00+00:00", "role": "quant", "message": "m"}\n')


def test_a_holdout_attempt_parks_the_idea_instead_of_letting_the_agent_retry(tmp_path):
    proj = Project(tmp_path)
    idea = proj.idea()
    _attempt(proj, idea)

    summary = proj.driver.run(idea)

    assert summary.stopped == "parked" and summary.approval
    a = proj.approvals.get(summary.approval)
    assert a.question.startswith("holdout_violation") and a.idea == idea
    assert not proj.runner.calls                      # no agent ran after the attempt


def test_an_answered_attempt_does_not_park_again_but_a_new_one_does(tmp_path):
    proj = Project(tmp_path)
    idea = proj.idea()
    _attempt(proj, idea)
    first = proj.driver.run(idea)
    proj.approvals.answer(first.approval, "approved", "an accident; carry on")

    assert proj.driver.run(idea, max_steps=1).stopped != "parked"

    _attempt(proj, idea)
    assert proj.driver.run(idea).stopped == "parked"
