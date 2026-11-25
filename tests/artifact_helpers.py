"""Fixtures for tests that walk an idea through the pipeline: a valid spec."""

from __future__ import annotations

from hermes.research.artifacts import ArtifactStore, Spec


def good_spec(**kw) -> Spec:
    base = dict(
        claim="Gold continues in the direction of the London break",
        mechanism="stop orders cluster beyond the session range",
        instruments=["XAUUSD"], timeframes=["1h"], sources={"XAUUSD": "pepperstone"},
        window={"start": "2012-01-01", "end": "2024-01-01"},
        entry="buy a close above the London high",
        exit="exit after 6 bars or at the stop",
        sizing="risk 1% of equity per trade",
        invented_numbers=[{"name": "hold", "value": 6, "why": "one session"},
                          {"name": "risk", "value": 1, "why": "house risk"}],
        parameters=[{"name": "hold", "value": 6}],
        lookahead="uses only closed bars; the range is final before the entry bar",
        expected_sign="long", expected_size="Sharpe 0.5",
        falsifier="no excess return after costs in 2012-2019",
        axes=[{"axis": "entry", "reason": "the range could be London or Tokyo"},
              {"axis": "regime_filter", "reason": "stop clustering may need volatility"}],
        fixed=[{"axis": "exit", "why": "the idea holds one session"},
               {"axis": "instrument", "why": "the claim is about gold"},
               {"axis": "timeframe", "why": "the range is built from hourly bars"},
               {"axis": "horizon", "why": "one session by definition"}],
    )
    base.update(kw)
    return Spec(**base)


def ready_for_testing(ideas_dir, idea_id: str) -> None:
    """Write the artifact that `quantified` and `testing` require: a valid spec."""
    ArtifactStore(ideas_dir).write(idea_id, "spec", good_spec(), role="researcher")
