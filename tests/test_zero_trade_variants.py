"""A variant that ran but never traded is not a variant that ran: there is nothing to judge, and
a pipeline that counts it moves on with a hole in its plan. Hermes counts only runs with
trades; the step is retried, and an edit that fixes it goes through review before it runs."""

import pytest

from hermes.research.pipeline import ran_variants, variants_without_trades
from tests.pipeline_helpers import Project, save_run


@pytest.fixture
def proj(tmp_path):
    return Project(tmp_path)


def _save(proj, key, idea, variant, seed=1, *, trades=True):
    save_run(proj.ledger, key, idea, variant, seed)
    if not trades:
        path = proj.ledger.path / key / "result.json"
        import json
        data = json.loads(path.read_text()) if path.exists() else None
        assert data is not None, "ledger layout changed"
        data["trades"] = []
        path.write_text(json.dumps(data))


def test_a_variant_that_never_traded_is_not_counted_as_run(proj):
    idea = proj.idea()
    _save(proj, "a", idea, "v1")
    _save(proj, "b", idea, "v2", trades=False)
    assert ran_variants(proj.ledger, idea) == {"v1"}
    assert variants_without_trades(proj.ledger, idea) == ["v2"]


def test_a_second_run_of_the_variant_that_does_trade_counts_it(proj):
    idea = proj.idea()
    _save(proj, "b", idea, "v2", trades=False)
    _save(proj, "c", idea, "v2", seed=5)
    assert ran_variants(proj.ledger, idea) == {"v2"} and variants_without_trades(
        proj.ledger, idea) == []


def test_a_variant_that_never_traded_goes_to_the_quant_with_the_reason_then_runs_again(proj):
    idea = proj.idea()
    real = proj.driver.variant_runner
    calls = []

    def silent_once(i, name, variant, note, approval):
        calls.append(variant)
        if len(calls) == 1:
            return {"run_key": f"{i}-{variant}", "num_trades": 0}
        return real(i, name, variant, note, approval)

    proj.driver.variant_runner = silent_once
    seen = {}
    fix = proj.runner.scripts[("quant", "fix_variant")]

    def fix_it(i, p):
        seen["prompt"] = p
        fix(i, p)               # the filter was too tight: the file changes

    proj.runner.scripts[("quant", "fix_variant")] = fix_it

    summary = proj.driver.run(idea)

    assert summary.stopped == "parked"                           # it got through, not a stall
    assert "no trades" in seen["prompt"] and calls == ["v0", "v0"]
    steps = [r["step"] for r in proj.run_log(idea) if r["role"] != "driver"]
    assert steps.count("fix_variant") == 1 and steps.count("review_code") == 2
