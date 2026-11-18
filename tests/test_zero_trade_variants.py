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


def test_the_run_step_names_the_variant_that_never_traded(proj):
    idea = proj.idea()

    def run_one_silent_variant(i, p):
        plan = proj.store.read(i, "plan")
        _save(proj, f"{i}-a", i, plan.variants[0]["id"])
        _save(proj, f"{i}-b", i, plan.variants[1]["id"], seed=9, trades=False)

    proj.runner.scripts[("quant", "run_variants")] = run_one_silent_variant

    summary = proj.driver.run(idea)

    assert summary.stopped == "stalled"
    assert "no trades" in summary.detail and "v1" in summary.detail


def test_changing_the_code_to_fix_it_is_progress_and_goes_to_review_first(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="run_variants")
    state = {"n": 0}

    def fix_then_stop(i, p):
        plan = proj.store.read(i, "plan")
        _save(proj, f"{i}-a", i, plan.variants[0]["id"])
        _save(proj, f"{i}-b", i, plan.variants[1]["id"], seed=9, trades=False)
        path = proj.tmp / "strategies" / "s1.py"
        path.write_text(path.read_text() + "# the filter was too tight\n")
        state["n"] += 1

    proj.runner.scripts[("quant", "run_variants")] = fix_then_stop

    summary = proj.driver.run(idea, max_steps=1)

    assert state["n"] == 1 and summary.steps[0]["outcome"] == "done"     # not a stall
    act = proj.driver.next(idea)
    assert (act.role, act.step) == ("validator", "review_code")         # read before it runs again


def test_the_plan_check_shows_what_ran_without_trading(proj):
    from hermes.research.reads import ReadsLog
    from hermes.research.trials import TrialRegistry
    from hermes.research.validation_fill import _plan_check

    idea = proj.idea()
    proj.driver.run(idea, until="run_variants")
    _save(proj, "a", idea, "v1")
    _save(proj, "b", idea, "v2", seed=9, trades=False)
    check = _plan_check(idea, proj.store.read(idea, "plan"), proj.ledger,
                        TrialRegistry(proj.ledger, proj.book, ReadsLog(proj.cfg.ideas_dir)))
    assert check["planned_not_run"] == ["v0", "v2"] and check["ran_without_trades"] == ["v2"]
