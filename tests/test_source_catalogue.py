"""The spec names its data sources; the shape check and the preflight read this catalogue, so a
wrong or unusable choice is caught before any download."""

import pytest

from hermes.research.artifacts import validate_spec
from hermes.research.source_catalogue import catalogue, preflight, source_problems
from tests.artifact_helpers import good_spec

KNOWN = {"pepperstone": ("1h", "5m"), "yfinance": ("1d", "1h")}


def test_the_catalogue_says_what_each_source_is_for_and_what_it_serves():
    by_name = {s.name: s for s in catalogue()}
    assert {"pepperstone", "yfinance", "binance", "binance-futures"} <= set(by_name)
    pep = by_name["pepperstone"]
    assert "CTRADER_ACCOUNT_ID" in pep.credentials and "5m" in pep.timeframes
    assert all(s.use_when and s.timeframes for s in by_name.values())


def test_a_spec_must_name_a_known_source_serving_its_timeframes_for_every_instrument():
    assert source_problems(good_spec(), known=KNOWN) == []
    assert "no entry for XAUUSD" in source_problems(good_spec(sources={}), known=KNOWN)[0]
    assert "not a known source" in source_problems(
        good_spec(sources={"XAUUSD": "nowhere"}), known=KNOWN)[0]
    spec = good_spec(timeframes=["5m"], sources={"XAUUSD": "yfinance"})
    assert "does not serve 5m" in source_problems(spec, known=KNOWN)[0]
    spec = good_spec(sources={"XAUUSD": "pepperstone", "US500": "pepperstone"})
    assert "not one of the spec's instruments" in source_problems(spec, known=KNOWN)[0]


def test_validate_spec_refuses_a_bad_source_against_the_live_registry():
    assert validate_spec(good_spec()) == []
    assert any("no entry for XAUUSD" in p for p in validate_spec(good_spec(sources={})))
    assert any("pepperstone does not serve 2m" in p for p in validate_spec(
        good_spec(timeframes=["2m"], sources={"XAUUSD": "pepperstone"})))


@pytest.mark.parametrize("env, modules, expected", [
    ({"CTRADER_ACCOUNT_ID": "1"}, True, []),
    ({}, True, ["CTRADER_ACCOUNT_ID"]),
    ({"CTRADER_ACCOUNT_ID": "1"}, False, ["uv sync --extra pepperstone"]),
])
def test_preflight_names_missing_credentials_and_modules_without_any_network(
        env, modules, expected):
    errors = preflight(good_spec(), env=env, has_module=lambda m: modules)
    assert [e["kind"] for e in errors] == ["credentials"] * len(expected)
    for needle in expected:
        assert needle in errors[0]["detail"]
    assert all(e["source"] == "pepperstone" and e["instrument"] == "XAUUSD" for e in errors)


def test_a_source_with_no_credentials_passes_preflight():
    spec = good_spec(timeframes=["1d"], sources={"XAUUSD": "yfinance"})
    assert preflight(spec, env={}, has_module=lambda m: True) == []
