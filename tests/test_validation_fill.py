"""Phase 4 step 5 (acceptance 6): the Validator's mechanical half is computed, not asked of an LLM.

Seam: ``fill_validation`` over a real ledger, registry and ``analysis.json`` on disk."""

import json

import pytest

from hermes.research.analysis import ALL_AXES
from hermes.research.artifacts import ArtifactStore
from hermes.research.ideas import IdeaBook
from hermes.research.ledger import RunLedger
from hermes.research.reads import ReadsLog
from hermes.research.trials import TrialRegistry
from hermes.research.validation_fill import best_candidate, fill_loop, unmeasured_required
from tests.pipeline_helpers import save_run


def _m(total_return, trades=40):
    return {"total_return": total_return, "num_trades": trades}


COSTS = {"0.0": _m(0.10), "1.0": _m(-0.05), "2.0": _m(-0.20)}


class Env:
    def __init__(self, tmp_path):
        self.book = IdeaBook(tmp_path / "ideas.json", holdout_dir=tmp_path / "ideas")
        self.store = ArtifactStore(tmp_path / "ideas")
        self.ledger = RunLedger(tmp_path / "runs")
        self.reads = ReadsLog(tmp_path / "ideas")
        self.registry = TrialRegistry(self.ledger, self.book, self.reads)
        self.idea = self.book.add("x", source="discretionary").id

    def run(self, key, variant, seed):
        save_run(self.ledger, key, self.idea, variant, seed)

    def analysis(self, key, *, tier="credible", dsr=0.95, null_p=0.01, tier_reason="",
                 ran=("validation", "deflation", "null", "costs"), costs=None, deflation=None):
        axes = []
        if "validation" in ran:
            axes.append({"axis": "validation", "ran": True, "note": "n",
                         "data": {"sample_quality": {"tier": tier, "tier_reason": tier_reason}},
                         "error": None})
        if "deflation" in ran:
            axes.append({"axis": "deflation", "ran": True, "note": "n",
                         "data": {"dsr": dsr, **(deflation or {})},
                         "error": None})
        if "null" in ran:
            axes.append({"axis": "null", "ran": True, "note": "n", "data": {"p_value": null_p},
                         "error": None})
        if "costs" in ran:
            axes.append({"axis": "costs", "ran": True, "note": "n", "error": None,
                         "data": costs or COSTS})
        axes.append({"axis": "params", "ran": False, "note": "", "data": {}, "error": "not run"})
        d = self.ledger.path / key
        (d / "analysis.json").write_text(json.dumps({"run_key": key, "axes": axes}))

    def fill(self, key="k1"):
        """Both computed halves of a loop pass, as one record: ``fill_loop`` of the run ``key``."""
        from dataclasses import asdict
        from types import SimpleNamespace

        m, v = fill_loop(self.idea, iteration=0, variant="s", run_key=key, book=self.book,
                         store=self.store, ledger=self.ledger, registry=self.registry,
                         reads=self.reads)
        return SimpleNamespace(**{**asdict(v), **asdict(m)})


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def test_a_real_looking_idea_is_recommended_for_unlock(env):
    env.run("k1", "v1", 1)
    env.run("k2", "v2", 2)
    env.analysis("k1")
    v = env.fill()
    assert v.recommendation == "ready_for_unlock" and v.candidate_run in ("k1", "k2")
    assert (v.evidence, v.dsr, v.null_p) == ("sufficient", 0.95, 0.01)
    assert v.n_eff == 2 and v.holdout_state == "locked"


def test_unmeasured_axes_are_listed_with_the_command_that_measures_them(env):
    env.run("k1", "v1", 1)
    env.analysis("k1")
    v = env.fill()
    missing = {m["axis"]: m["command"] for m in v.not_measured}
    assert set(missing) == set(ALL_AXES) - {"validation", "deflation", "null", "costs"}
    assert missing["params"] == "hermes analyze k1 --axes params"    # analyze takes no --idea
    assert v.axes["params"]["ran"] is False and v.axes["params"]["error"] == "not run"


def test_a_missing_gate_axis_means_continue_never_clean(env):
    env.run("k1", "v1", 1)
    env.analysis("k1", ran=("validation",))
    v = env.fill()
    assert v.recommendation == "continue" and "deflation" in v.recommendation_reason
    assert "hermes analyze" in v.recommendation_reason


def test_a_pass_never_tested_against_costs_is_not_recommended(env):
    env.run("k1", "v1", 1)
    env.analysis("k1", ran=("validation", "deflation", "null"))
    v = env.fill()
    assert v.recommendation == "continue"
    assert "costs" in v.recommendation_reason
    assert "hermes analyze k1 --axes costs" in v.recommendation_reason


def test_no_analysis_at_all_is_continue_with_every_axis_unmeasured(env):
    env.run("k1", "v1", 1)
    v = env.fill()
    assert v.recommendation == "continue" and len(v.not_measured) == len(ALL_AXES)


def test_a_failed_gate_with_budget_left_is_continue(env):
    env.run("k1", "v1", 1)
    env.analysis("k1", tier="exploratory", dsr=0.4, null_p=0.4)
    v = env.fill()
    assert v.recommendation == "continue"
    for part in ("tier", "DSR 0.4", "null p 0.4"):
        assert part in v.recommendation_reason


def test_no_positive_cluster_is_reject(env):
    env.run("k1", "v1", 1)
    rec = env.ledger.load("k1")
    env.ledger.save("k1", {**rec.result, "metrics": {"sharpe": -0.3}}, rec.meta)
    env.analysis("k1", dsr=0.3)
    v = env.fill()
    assert v.recommendation == "reject" and "positive Sharpe" in v.recommendation_reason


def test_an_undeclared_read_blocks_ready_for_unlock(env):
    other = env.book.add("other", source="discretionary").id
    env.run("k1", "v1", 1)
    env.analysis("k1")
    env.reads.record(env.idea, command="show", target="zzz", target_idea=other)
    v = env.fill()
    assert v.read_not_declared == [other] and v.recommendation == "continue"


def test_a_variant_that_collapsed_into_a_cluster_with_another_says_so(env):
    env.run("k0", "v0", 77)
    env.run("k1", "v1", 1)
    rec = env.ledger.load("k1")
    env.ledger.save("k2", rec.result, rec.meta.__class__(**{**rec.meta.__dict__, "variant": "v2"}))
    env.analysis("k1")
    assert env.fill("k1").shares_cluster_with == ["v2"]
    assert env.fill("k0").shares_cluster_with == []


def test_the_quants_half_carries_no_verdict_shaped_field(env):
    from hermes.research.artifacts import Measurements, Validation
    env.run("k1", "v1", 1)
    env.analysis("k1")
    hidden = {"recommendation", "recommendation_reason", "candidate_run"}
    assert not hidden & set(Measurements.__dataclass_fields__)
    assert hidden <= set(Validation.__dataclass_fields__)


def test_a_holdout_already_looked_at_is_recorded(env):
    env.run("k1", "v1", 1)
    env.analysis("k1")
    p = env.store.root / env.idea / "holdout.json"
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"state": "done", "passed": False}))
    v = env.fill()
    assert v.holdout_state == "unlocked:failed" and v.recommendation == "reject"


# --- the axes the recommendation needs are measured before it is computed ------------


def test_the_candidate_is_the_cluster_with_the_best_sharpe(env):
    env.run("k1", "v1", 1)
    env.run("k2", "v2", 2)
    key, sharpe = best_candidate(env.idea, ledger=env.ledger, registry=env.registry)
    assert key in ("k1", "k2") and sharpe is not None
    assert best_candidate("nobody", ledger=env.ledger, registry=env.registry) == ("", None)


def _set_sharpe(env, key, sharpe):
    path = env.ledger.path / key / "result.json"
    doc = json.loads(path.read_text())
    doc["metrics"]["sharpe"] = sharpe
    path.write_text(json.dumps(doc))


def test_the_candidate_is_the_best_member_of_a_cluster_not_its_first(env):
    # seeds 1 and 51 enter on the same days and sides: one cluster, one bet for deflation
    env.run("k1", "v1", 1)
    env.run("k2", "v3", 51)
    _set_sharpe(env, "k2", 1.4)
    (c,) = env.registry.clusters(env.idea)
    assert c.keys == ["k1", "k2"] and c.representative == "k1"
    key, sharpe = best_candidate(env.idea, ledger=env.ledger, registry=env.registry)
    assert (key, sharpe) == ("k2", 1.4)
    assert env.fill("k2").candidate_run == "k2"


def test_an_earlier_cluster_member_stays_the_candidate_when_it_is_better_or_tied(env):
    env.run("k1", "v1", 1)
    env.run("k2", "v3", 51)
    _set_sharpe(env, "k2", 0.8)                              # tied with k1: the earlier wins
    assert best_candidate(env.idea, ledger=env.ledger, registry=env.registry)[0] == "k1"
    _set_sharpe(env, "k2", 0.3)
    assert best_candidate(env.idea, ledger=env.ledger, registry=env.registry)[0] == "k1"


def test_the_number_of_effective_trials_is_unchanged_by_who_the_candidate_is(env):
    env.run("k1", "v1", 1)
    env.run("k2", "v3", 51)
    before = env.registry.effective_trials(env.idea).n_eff
    _set_sharpe(env, "k2", 1.4)
    assert env.registry.effective_trials(env.idea).n_eff == before


def test_the_measurements_carry_the_dsr_over_every_variant(env):
    env.run("k1", "v1", 1)
    env.analysis("k1", dsr=0.95, deflation={"n_variants": 5, "dsr_all_variants": 0.71})
    m = env.fill("k1")
    assert (m.dsr, m.n_variants, m.dsr_all_variants) == (0.95, 5, 0.71)
    env.analysis("k1")                              # an analysis from before ADR-0024
    assert env.fill("k1").dsr_all_variants is None


def test_unmeasured_required_lists_only_what_a_stored_analysis_lacks(env):
    env.run("k1", "v1", 1)
    assert unmeasured_required(env.ledger, "k1") == ["validation", "deflation", "null", "costs"]
    env.analysis("k1", ran=("validation",))
    assert unmeasured_required(env.ledger, "k1") == ["deflation", "null", "costs"]
    env.analysis("k1")
    assert unmeasured_required(env.ledger, "k1") == []


@pytest.mark.parametrize("tier", ["credible", "deployable"])
def test_a_passing_tier_is_sufficient_evidence(env, tier):
    env.run("k1", "v1", 1)
    env.analysis("k1", tier=tier)
    assert env.fill().evidence == "sufficient"


def test_an_exploratory_tier_is_insufficient_and_says_why(env):
    env.run("k1", "v1", 1)
    env.analysis("k1", tier="exploratory", tier_reason="only 12 trades (need 30)")
    v = env.fill()
    assert v.evidence == "insufficient"
    assert v.evidence_reason == "only 12 trades (need 30)"


def test_no_validation_axis_is_insufficient_evidence(env):
    env.run("k1", "v1", 1)
    env.analysis("k1", ran=("deflation", "null"))
    v = env.fill()
    assert v.evidence == "insufficient"
    assert "not measured" in v.evidence_reason


def test_the_gate_still_names_the_raw_tier_when_it_fails(env):
    env.run("k1", "v1", 1)
    env.analysis("k1", tier="exploratory")
    assert "tier 'exploratory'" in env.fill().recommendation_reason


# --- costs_summary: gross against net, computed from the costs axis ------------------


def test_costs_summary_gives_gross_net_and_doubled_cost_per_trade(env):
    env.run("k1", "v1", 1)
    env.analysis("k1")          # x0 +10%, x1 -5%, x2 -20% over 40 trades
    assert env.fill().costs_summary == {
        "trades": 40,
        "gross_return": 0.10, "net_return": -0.05, "double_cost_return": -0.20,
        "gross_bp_per_trade": 25.0, "net_bp_per_trade": -12.5, "double_cost_bp_per_trade": -50.0,
        "cost_drag_bp_per_trade": 37.5,
    }


def test_costs_summary_is_empty_when_the_costs_axis_was_not_measured(env):
    env.run("k1", "v1", 1)
    env.analysis("k1", ran=("validation", "deflation", "null"))
    assert env.fill().costs_summary == {}
