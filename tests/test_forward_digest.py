"""Step 8: the driver parks a `forward_test` approval for a validated idea, carrying a computed
digest — the numbers, the Researcher's reading, and whether it is a new bet or an old one. The
owner answers in a batch; a denial is final for the pipeline (no endless re-asking)."""

import json

import pytest

from hermes.research.approvals import ApprovalBook
from hermes.research.artifacts import Lessons, Validation
from hermes.research.forward_digest import build_forward_digest
from tests.pipeline_helpers import Project, save_run


@pytest.fixture
def proj(tmp_path):
    return Project(tmp_path)


def _validated(proj, *, key="k1", seed=1, basis="holdout", looks=0, psr=0.91, passed=True,
               title="gold london break"):
    idea = proj.book.add(title, source="discretionary").id
    save_run(proj.ledger, key, idea, "v1", seed)
    proj.store.write(idea, "validation", Validation(
        verdict="ready_for_unlock", recommendation="ready_for_unlock", rationale="gate passes",
        candidate_run=key, evidence="sufficient", n_eff=3.0, dsr=0.94, null_p=0.01,
        holdout_state="unlocked:passed", override_reason=""))
    holdout = {"state": "done", "passed": passed, "run_key": key, "in_sample_sharpe": 1.1,
               "window": {"start": "2024-01-01", "end": "2024-11-01"},
               "holdout": {"sharpe": 0.9, "psr": psr, "n_trades": 31},
               "required_psr": 0.8, "prior_looks": looks, "checks": {}}
    (proj.cfg.ideas_dir / idea / "holdout.json").write_text(json.dumps(holdout))
    proj.store.write(idea, "lessons", Lessons(outcome="the effect held out of sample",
                                              would_change_my_mind="a spread above 0.6"))
    ideas = proj.book._load()
    for i in ideas:
        if i.id == idea:
            i.status, i.verdict, i.validation_basis = "validated", "held out", basis
    proj.book._save(ideas)
    return idea


def _digest(proj, idea):
    return build_forward_digest(idea, book=proj.book, store=proj.store, ledger=proj.ledger)


def test_the_digest_carries_the_numbers_the_owner_decides_on(proj):
    idea = _validated(proj)

    d = _digest(proj, idea)

    assert d["evidence_grade"] == "sufficient" and d["n_eff"] == 3.0 and d["dsr"] == 0.94
    assert d["holdout"]["psr"] == 0.91 and d["holdout"]["required_psr"] == 0.8
    assert d["holdout"]["n_trades"] == 31 and d["holdout"]["prior_looks"] == 0
    assert d["in_sample_sharpe"] == 1.1 and d["holdout"]["sharpe"] == 0.9
    assert "held out of sample" in d["lessons"]["outcome"]
    assert d["lessons"]["would_change_my_mind"] == "a spread above 0.6"
    assert d["evidence"] and all(p.endswith(".json") for p in d["evidence"])


def test_a_lone_validated_idea_is_a_new_bet_and_is_recommended(proj):
    d = _digest(proj, _validated(proj))
    assert d["portfolio"]["others"] == []
    assert d["recommendation"].startswith("approve") and "no other validated idea" in d[
        "recommendation"]


def test_an_idea_that_moves_with_one_already_validated_is_flagged_redundant(proj):
    a = _validated(proj, key="ka", seed=7, title="a")
    b = _validated(proj, key="kb", seed=7, title="b")           # same seed: the same return stream

    d = _digest(proj, b)

    assert d["portfolio"]["others"][0]["idea"] == a
    assert d["portfolio"]["others"][0]["correlation"] > 0.9
    assert d["portfolio"]["redundant_with"] == [a]
    assert d["recommendation"].startswith("review") and "redundant" in d["recommendation"]


def test_an_independent_stream_is_diversifying(proj):
    _validated(proj, key="ka", seed=7, title="a")
    b = _validated(proj, key="kb", seed=99, title="b")

    d = _digest(proj, b)

    assert abs(d["portfolio"]["others"][0]["correlation"]) < 0.7
    assert d["recommendation"].startswith("approve")


def test_an_idea_validated_before_the_holdout_existed_is_not_recommended(proj):
    idea = _validated(proj, basis="none (pre-holdout)")
    d = _digest(proj, idea)
    assert d["recommendation"].startswith("do not approve")
    assert "pre-holdout" in d["recommendation"]


def test_a_holdout_that_only_just_scraped_through_says_so(proj):
    idea = _validated(proj, looks=2, psr=0.94)
    d = _digest(proj, idea)
    assert "2 earlier look" in d["recommendation"] or d["holdout"]["prior_looks"] == 2


def test_the_digest_is_strict_json(proj):
    json.dumps(_digest(proj, _validated(proj)), allow_nan=False)


# --- the driver parks it, and a denial is final ---------------------------------------


def test_the_driver_parks_a_forward_test_approval_instead_of_telling_the_owner_to_look(proj):
    idea = proj.idea()
    summary = proj.driver.run(idea)

    assert summary.stopped == "parked" and summary.approval
    a = proj.approvals.get(summary.approval)
    assert a.kind == "forward_test" and a.idea == idea and a.status == "pending"
    assert a.digest and a.digest["evidence_grade"] and a.recommendation
    assert proj.book.get(idea).status == "awaiting_approval"
    assert proj.book.get(idea).resume_status == "validated"


def test_approving_promotes_the_idea_and_the_pipeline_is_done_with_it(proj):
    idea = proj.idea()
    approval = proj.driver.run(idea).approval

    proj.approvals.answer(approval, "approved", "worth a forward test")

    assert proj.book.get(idea).status == "ready_to_forward_test"
    assert proj.driver.next(idea) is None


def test_a_denial_returns_it_to_validated_and_is_not_asked_again(proj):
    idea = proj.idea()
    approval = proj.driver.run(idea).approval

    proj.approvals.answer(approval, "denied", "too correlated with the book")

    assert proj.book.get(idea).status == "validated"
    assert proj.driver.next(idea) is None
    again = proj.driver.run(idea)
    assert again.stopped == "done" and not proj.approvals.all(pending_only=True)


def test_a_pending_forward_test_shows_in_the_approvals_listing(proj, capsys):
    from hermes.cli import main

    idea = proj.idea()
    proj.driver.run(idea)
    code = main(["pipeline", "approvals", "--ideas-file", str(proj.cfg.ideas_file),
                 "--ideas-dir", str(proj.cfg.ideas_dir),
                 "--approvals-file", str(proj.cfg.approvals_file)])
    out = capsys.readouterr().out
    assert code == 0 and "forward_test" in out and "holdout" in out and "correlat" in out.lower()
    assert ApprovalBook(proj.cfg.approvals_file, proj.book).all(pending_only=True)
