"""ADR-0024: the holdout look is spent only on the owner's word, on the run they were shown, after
the spec's other instruments were run.

Seam: ``Driver`` over a scripted project; the approval book and the unlock digest are real."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from hermes.research.approvals import ApprovalPermission
from hermes.research.instruments import (
    build_report,
    is_current,
    losers,
    other_instruments,
    read_report,
    run_stats,
)
from hermes.research.pipeline import Action
from tests.artifact_helpers import good_spec
from tests.pipeline_helpers import Project

T0 = datetime(2020, 1, 2, tzinfo=UTC)


@pytest.fixture
def proj(tmp_path):
    p = Project(tmp_path)
    p.recommendation = "ready_for_unlock"
    return p


def _multi(p, idea, tickers=("T", "A", "B")):
    """The spec asks about several instruments; the candidate ran on the first."""
    p.store.write(idea, "spec", good_spec(instruments=list(tickers),
                                          sources={t: "pepperstone" for t in tickers}),
                  role="researcher")


def _step(p, idea, until="request_holdout_unlock"):
    return p.driver.run(idea, until=until)


# --- the gate ---------------------------------------------------------------------------


def test_the_run_parks_on_a_holdout_unlock_approval_and_spends_nothing(proj):
    idea = proj.idea()
    s = proj.driver.run(idea)
    a = proj.approvals.get(s.approval)
    assert s.stopped == "parked" and a.kind == "holdout_unlock" and a.status == "pending"
    assert proj.unlocked == []
    assert a.digest["candidate_run"] == f"{idea}-v0"
    assert "cannot be taken back" in a.question
    assert proj.book.get(idea).status == "awaiting_approval"


def test_approving_resumes_the_idea_and_the_next_run_unlocks_that_run(proj):
    idea = proj.idea()
    s = proj.driver.run(idea)
    proj.approvals.answer(s.approval, "approved", "go")
    assert proj.book.get(idea).status == "testing" and proj.unlocked == []
    proj.driver.run(idea)
    assert proj.unlocked == [f"{idea}-v0"] and proj.book.get(idea).status in ("validated",
                                                                              "awaiting_approval")


def test_denying_parks_the_idea_and_nothing_is_ever_unlocked(proj):
    idea = proj.idea()
    s = proj.driver.run(idea)
    proj.approvals.answer(s.approval, "denied", "not convinced")
    assert proj.book.get(idea).status == "parked" and proj.unlocked == []
    assert proj.driver.next(idea) is None


def test_denying_with_reject_rejects_the_idea(proj):
    idea = proj.idea()
    s = proj.driver.run(idea)
    proj.approvals.answer(s.approval, "denied", "dead on the other markets", deny_to="rejected")
    assert proj.book.get(idea).status == "rejected" and proj.unlocked == []


def test_an_agent_role_cannot_answer_it(proj, monkeypatch):
    idea = proj.idea()
    s = proj.driver.run(idea)
    monkeypatch.setenv("HERMES_ROLE", "validator")
    with pytest.raises(ApprovalPermission):
        proj.approvals.answer(s.approval, "approved")
    assert proj.unlocked == []


def test_an_approval_authorises_the_run_the_owner_was_shown_and_no_other(proj):
    from hermes.research.pipeline import _unlock_approved

    idea = proj.idea()
    s = proj.driver.run(idea)
    shown = proj.approvals.get(s.approval).digest["candidate_run"]
    assert not _unlock_approved(proj.approvals, idea, shown)           # still pending
    proj.approvals.answer(s.approval, "approved")
    assert _unlock_approved(proj.approvals, idea, shown)
    assert not _unlock_approved(proj.approvals, idea, "some-other-run")


def test_the_unlock_step_refuses_without_an_approval_even_if_asked_directly(proj):
    idea = proj.idea()
    proj.driver.run(idea, until="request_holdout_unlock")
    out = proj.driver._perform(idea, Action("driver", "unlock_holdout"))
    assert out["outcome"] == "stalled" and "not approved" in json.dumps(out)
    assert proj.unlocked == []


def test_the_dry_run_names_the_ask_not_the_unlock(proj):
    idea = proj.idea()
    steps = [s["step"] for s in proj.driver.run(idea, dry_run=True).steps]
    assert "unlock_holdout" not in steps


# --- the spec's other instruments --------------------------------------------------------


def test_the_other_spec_instruments_are_run_before_the_owner_is_asked(proj):
    idea = proj.idea()
    _multi(proj, idea)
    s = proj.driver.run(idea)
    assert proj.instrument_runs == [("s1", "A"), ("s1", "B")]
    report = read_report(proj.cfg.ideas_dir, idea)
    assert [r["ticker"] for r in report["rows"]] == ["T", "A", "B"]
    assert [r["role"] for r in report["rows"]] == ["candidate", "diagnostic", "diagnostic"]
    d = proj.approvals.get(s.approval).digest
    assert d["instruments"]["spec"] == ["T", "A", "B"] and d["instruments"]["covered"] == [
        "T", "A", "B"]


def test_the_instrument_runs_are_diagnostics_not_trials(proj):
    idea = proj.idea()
    _multi(proj, idea)
    proj.driver.run(idea)
    kinds = {e.key: e.meta.kind for e in proj.ledger.entries() if e.meta.idea == idea}
    assert kinds[f"{idea}-A"] == kinds[f"{idea}-B"] == "diagnostic"


def test_a_one_instrument_spec_runs_no_instrument_step(proj):
    idea = proj.idea()
    proj.driver.run(idea)
    assert proj.instrument_runs == [] and read_report(proj.cfg.ideas_dir, idea) is None


def test_the_instruments_are_not_run_twice(proj):
    idea = proj.idea()
    _multi(proj, idea)
    s = proj.driver.run(idea)
    proj.approvals.answer(s.approval, "approved")
    proj.driver.run(idea)
    assert len(proj.instrument_runs) == 2


def test_an_instrument_that_cannot_be_run_is_a_row_with_its_reason_not_a_stall(proj):
    idea = proj.idea()
    _multi(proj, idea)

    def runner(i, name, ticker, note):
        if ticker == "A":
            raise SystemExit("hermes: no data for A")
        return proj.run_instrument(i, name, ticker, note)
    proj.driver.instrument_runner = runner
    s = proj.driver.run(idea)
    assert s.stopped == "parked"
    d = proj.approvals.get(s.approval).digest
    assert d["instruments"]["failed"] == ["A"] and d["instruments"]["covered"] == ["T", "B"]
    assert "could not be run on A" in d["recommendation"]
    assert d["recommendation"].startswith("do not approve yet")


def test_a_network_failure_on_an_instrument_stalls_the_step(proj):
    idea = proj.idea()
    _multi(proj, idea)

    def runner(i, name, ticker, note):
        raise ConnectionError("no route")
    proj.driver.instrument_runner = runner
    s = proj.driver.run(idea)
    assert s.stopped == "stalled" and read_report(proj.cfg.ideas_dir, idea) is None


# --- the digest -------------------------------------------------------------------------


def test_the_digest_says_what_the_gate_saw_and_what_it_did_not_measure(proj):
    idea = proj.idea()
    d = proj.approvals.get(proj.driver.run(idea).approval).digest
    assert d["gate"]["evidence"] == "sufficient" and d["strategy"] == "s1"
    assert "walkforward" in d["axes_not_measured"] and "params" in d["axes_not_measured"]
    assert d["falsifier"] == good_spec().falsifier
    json.dumps(d, allow_nan=False)


def test_a_clean_candidate_is_recommended_with_the_unmeasured_axes_named(proj):
    idea = proj.idea()
    d = proj.approvals.get(proj.driver.run(idea).approval).digest
    assert d["recommendation"].startswith("approve") and "unmeasured axes" in d["recommendation"]


def test_a_losing_instrument_makes_the_recommendation_a_no_with_the_falsifier(proj):
    idea = proj.idea()
    _multi(proj, idea)
    real = proj.run_instrument

    def runner(i, name, ticker, note):
        out = real(i, name, ticker, note)
        if ticker == "B":
            rec = proj.ledger.load(out["run_key"])
            rec.result["trades"] = [dict(t, stop_loss=99.0, size=1.0, entry_price=100.0,
                                         net_pnl=-1.0, exit_time=f"2021-0{1 + j % 9}-01")
                                    for j, t in enumerate(rec.result["trades"])]
            proj.ledger.save(out["run_key"], rec.result, rec.meta)
        return out
    proj.driver.instrument_runner = runner
    d = proj.approvals.get(proj.driver.run(idea).approval).digest
    assert d["instruments"]["losers"] == ["B"]
    assert d["recommendation"].startswith("do not approve yet")
    assert "loses on B" in d["recommendation"] and good_spec().falsifier[:20] in d["recommendation"]


def test_the_digest_counts_every_variant_not_only_the_clusters(proj):
    idea = proj.idea()
    proj.book.update(idea, strategy="s1")
    d = proj.approvals.get(proj.driver.run(idea).approval).digest
    assert d["gate"]["n_variants"] >= 1 and "dsr_all_variants" in d["gate"]


def test_the_cli_lists_a_pending_unlock_with_its_digest(proj, capsys, monkeypatch):
    from hermes.cli import main
    idea = proj.idea()
    _multi(proj, idea)
    proj.driver.run(idea)
    monkeypatch.chdir(proj.tmp)
    code = main(["pipeline", "approvals", "--pending", "--approvals-file",
                 str(proj.cfg.approvals_file), "--ideas-file", str(proj.cfg.ideas_file),
                 "--ideas-dir", str(proj.cfg.ideas_dir)])
    out = capsys.readouterr().out
    assert code == 0 and "holdout_unlock" in out and "not measured:" in out
    assert "T (candidate)" in out and "A (diagnostic)" in out and "falsifier" in out


# --- the report's numbers ---------------------------------------------------------------


def _record(proj, key, ticker, pnls, *, years=None, stop=99.0):
    from hermes.research.ledger import RunMeta
    trades = [{"side": "buy", "size": 2.0, "entry_price": 100.0, "stop_loss": stop,
               "net_pnl": p, "entry_time": (T0 + timedelta(days=j)).isoformat(),
               "exit_time": f"{(years or [2020] * len(pnls))[j]}-03-01T00:00:00+00:00"}
              for j, p in enumerate(pnls)]
    meta = RunMeta(strategy="s1", strategy_hash="h", source="memory", ticker=ticker,
                   universe=None, start=T0.isoformat(), end=(T0 + timedelta(days=99)).isoformat(),
                   params={}, sizer="", unconstrained=False, created_at=T0.isoformat(),
                   idea="i", kind="diagnostic", variant=None)
    proj.ledger.save(key, {"trades": trades, "equity_curve": [],
                           "metrics": {"sharpe": 0.4, "total_return": 0.02}}, meta)
    return proj.ledger.load(key)


def test_mean_r_is_net_profit_over_the_initial_risk(proj):
    rec = _record(proj, "r1", "X", [4.0, -2.0, 2.0])      # risk = 2 units * 1 point = 2
    s = run_stats(rec)
    assert s["trades"] == 3 and s["net_mean_r"] == pytest.approx((2.0 - 1.0 + 1.0) / 3)


def test_mean_r_is_split_by_exit_year(proj):
    rec = _record(proj, "r2", "X", [2.0, 2.0, -2.0], years=[2020, 2021, 2021])
    by = run_stats(rec)["mean_r_by_year"]
    assert by["2020"] == {"trades": 1, "mean_r": 1.0} and by["2021"]["mean_r"] == 0.0


def test_a_trade_with_no_stop_has_no_r(proj):
    rec = _record(proj, "r3", "X", [1.0], stop=None)
    assert run_stats(rec)["net_mean_r"] is None


def test_other_instruments_keep_the_specs_order_and_drop_the_candidates():
    spec = good_spec(instruments=["US500", "NAS100", "US500", "GLD"])
    assert other_instruments(spec, "US500") == ["NAS100", "GLD"]


def test_a_losing_or_flat_instrument_is_a_loser_and_an_unrun_one_is_not(proj):
    a = _record(proj, "a", "A", [1.0, 1.0])
    b = _record(proj, "b", "B", [-1.0, -1.0])
    report = build_report("a", "s1", a, [("B", b)], {"C": "no data"})
    assert losers(report) == ["B"]


def test_a_report_is_current_for_its_candidate_only(proj):
    a = _record(proj, "a", "A", [1.0])
    report = build_report("a", "s1", a, [], {})
    assert is_current(report, "a", []) and not is_current(report, "other", [])
    assert not is_current(None, "a", [])
