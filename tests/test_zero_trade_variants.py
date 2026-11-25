"""A variant that ran but never traded is not a variant that ran: there is nothing to judge, and
a pipeline that counts it moves on with a hole in its plan. Hermes counts only runs with
trades; the step is retried, and an edit that fixes it goes through review before it runs."""

import pytest

from tests.pipeline_helpers import Project


@pytest.fixture
def proj(tmp_path):
    return Project(tmp_path)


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
