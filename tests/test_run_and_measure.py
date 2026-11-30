"""Stage C of the variant loop: ``run_and_measure``, the deterministic driver step that runs the
current variant, measures it, and writes ``measurements.json`` (readable by the Quant) and the
computed half of ``validation.json`` (not). A crash is a ``run_error`` entry, not a stall."""

from __future__ import annotations

import argparse

import pytest

from hermes.research.artifacts import Proposal, Validation
from hermes.research.ledger import strategy_hash
from hermes.research.loop import loop_state, record_proposal
from hermes.research.pipeline import Action
from hermes.research.reviews import ReviewLog
from tests.artifact_helpers import good_spec
from tests.pipeline_helpers import Project, save_run

STEP = Action("driver", "run_and_measure", ("strategy",), ("measurements.json",))


class Runner:
    """Stands for ``hermes run``: records what it was asked and saves a run like the CLI does."""

    def __init__(self, project: Project):
        self.p, self.calls, self.fail, self.trades, self.seed = project, [], None, 10, 1

    def __call__(self, idea_id, name, variant, note, approval):
        self.calls.append({"name": name, "variant": variant, "note": note, "approval": approval})
        if self.fail is not None:
            raise self.fail
        key = f"{idea_id}-{variant}"
        save_run(self.p.ledger, key, idea_id, variant, self.seed)
        return {"run_key": key, "num_trades": self.trades}


@pytest.fixture
def lab(tmp_path):
    p = Project(tmp_path, variant_runner=None)
    runner = Runner(p)
    p.driver.variant_runner = runner
    idea = p.idea()
    p.store.write(idea, "spec", good_spec(), role="researcher")
    p.book.update(idea, strategy="s1")
    (tmp_path / "strategies" / "s1.py").write_text("# s1\n")
    p.runner_ = runner
    return p, runner, idea


def state(p, idea):
    from hermes.research.code_review import find_strategy
    return loop_state(p.book.get(idea), p.store.read(idea, "spec"), p.store,
                      file_hash=lambda n: (strategy_hash(find_strategy(p.cfg.strategies_dir, n))
                                           if find_strategy(p.cfg.strategies_dir, n) else None))


def approve_file(p, idea, name="s1", iteration=0):
    from hermes.research.code_review import find_strategy
    h = strategy_hash(find_strategy(p.cfg.strategies_dir, name))
    log = ReviewLog(p.store.root, idea)
    log.append("lookahead", subject=h, approved=True, objections=[], reviewer="hermes",
               iteration=iteration)
    log.append("code", subject=h, approved=True, objections=[], reviewer="validator",
               iteration=iteration)


def test_the_step_runs_measures_and_writes_both_halves(lab):
    p, runner, idea = lab
    approve_file(p, idea)
    assert state(p, idea).phase == "run_and_measure"
    out = p.driver._perform(idea, STEP)
    assert out["outcome"] == "done"
    assert runner.calls == [{"name": "s1", "variant": "v0",
                             "note": "v0: the rule as specified", "approval": None}]
    assert p.analyzed == [(idea, f"{idea}-v0")]
    m = p.store.read(idea, "measurements")
    assert (m.iteration, m.variant, m.run_key) == (0, "s1", f"{idea}-v0")
    v = p.store.read(idea, "validation")
    assert v.candidate_run == f"{idea}-v0" and v.recommendation and not v.verdict
    assert state(p, idea).phase == "reflect_iteration"


def test_a_later_variant_is_run_with_the_note_of_its_approved_proposal(lab):
    p, runner, idea = lab
    (p.cfg.strategies_dir / "s1_v1.py").write_text("# s1 v1\n")
    record_proposal(p.store, idea, Proposal(
        iteration=1, recommendation="propose", axis="entry", change="break of the Tokyo range",
        variant_name="s1_v1", reading="r", would_count_against="w"), reviewer="validator")
    approve_file(p, idea, "s1_v1", 1)
    p.driver._perform(idea, STEP)
    assert runner.calls[0]["name"] == "s1_v1" and runner.calls[0]["variant"] == "v1"
    assert "break of the Tokyo range" in runner.calls[0]["note"]
    assert p.store.read(idea, "measurements").iteration == 1


def test_a_crash_is_a_run_error_that_sends_the_variant_to_fix(lab):
    p, runner, idea = lab
    approve_file(p, idea)
    runner.fail = KeyError("close")
    out = p.driver._perform(idea, STEP)
    assert out["outcome"] == "done"
    (e,) = ReviewLog(p.store.root, idea).entries("run_error")
    assert e["iteration"] == 0 and e["subject"] == strategy_hash(p.cfg.strategies_dir / "s1.py")
    assert "KeyError" in e["objections"][0]
    assert p.store.read(idea, "measurements") is None
    assert state(p, idea).phase == "fix_variant"


def _driver_error():
    from hermes.research.driver import DriverError

    return DriverError("hermes run printed no JSON document")


@pytest.mark.parametrize("failure", [ConnectionError("no route"), TimeoutError("read timed out"),
                                     OSError(28, "No space left on device"), _driver_error()])
def test_a_failure_of_the_machine_is_a_stall_not_a_strategy_crash(lab, failure):
    p, runner, idea = lab
    approve_file(p, idea)
    runner.fail = failure
    out = p.driver._perform(idea, STEP)
    assert out["outcome"] == "stalled"
    assert ReviewLog(p.store.root, idea).entries("run_error") == []     # the Quant has nothing to fix
    assert state(p, idea).phase == "run_and_measure"


def test_a_strategy_that_reads_a_missing_file_is_still_a_crash_to_fix(lab):
    p, runner, idea = lab
    approve_file(p, idea)
    runner.fail = FileNotFoundError("levels.csv")
    p.driver._perform(idea, STEP)
    assert len(ReviewLog(p.store.root, idea).entries("run_error")) == 1


def test_a_variant_that_never_trades_is_a_run_error(lab):
    p, runner, idea = lab
    approve_file(p, idea)
    runner.trades = 0
    p.driver._perform(idea, STEP)
    (e,) = ReviewLog(p.store.root, idea).entries("run_error")
    assert "no trades" in e["objections"][0]
    assert state(p, idea).phase == "fix_variant"


def test_a_variant_in_a_cluster_with_an_earlier_one_says_so(lab):
    p, runner, idea = lab
    approve_file(p, idea)
    p.driver._perform(idea, STEP)
    (p.cfg.strategies_dir / "s1_v1.py").write_text("# s1 v1\n")
    record_proposal(p.store, idea, Proposal(
        iteration=1, recommendation="propose", axis="entry", change="c", variant_name="s1_v1",
        reading="r", would_count_against="w"), reviewer="validator")
    approve_file(p, idea, "s1_v1", 1)
    p.driver._perform(idea, STEP)                    # same seed: the same trades
    assert p.store.read(idea, "measurements").shares_cluster_with == ["v0"]


def test_an_advisor_variant_parks_a_per_variant_approval_with_an_estimate(lab):
    p, runner, idea = lab
    approve_file(p, idea)
    save_run(p.ledger, "diag", idea, "v0", 3, kind="diagnostic")      # the advisor-off run
    refusal = SystemExit("hermes: an advisor run needs --advisor-approval")
    refusal.advisor_model = "gpt-x"
    runner.fail = refusal
    out = p.driver._perform(idea, STEP)
    assert out["outcome"] == "parked"
    a = p.approvals.get(out["approval"])
    assert a.kind == "advisor" and a.estimate["variant"] == "v0"
    assert a.estimate["model"] == "gpt-x" and a.estimate["signals"] == 10


def test_an_approved_advisor_variant_runs_with_its_approval(lab):
    p, runner, idea = lab
    approve_file(p, idea)
    a = p.approvals.park(idea, "advisor", "run v0?", "yes",
                         estimate={"model": "gpt-x", "variant": "v0", "high": 5.0})
    p.approvals.answer(a.id, "approved")
    p.driver._perform(idea, STEP)
    assert runner.calls[0]["approval"] == a.id


def test_an_advisor_variant_with_no_advisor_off_run_stalls_with_the_fix(lab):
    p, runner, idea = lab
    approve_file(p, idea)
    refusal = SystemExit("hermes: an advisor run needs --advisor-approval")
    refusal.advisor_model = "gpt-x"
    runner.fail = refusal
    out = p.driver._perform(idea, STEP)
    assert out["outcome"] == "stalled" and "advisor-off" in out["detail"]


def test_a_trial_must_be_the_variant_the_loop_is_on(lab, monkeypatch):
    from hermes.cli import _check_variant
    p, runner, idea = lab
    monkeypatch.setenv("HERMES_IDEAS_DIR", str(p.cfg.ideas_dir))
    approve_file(p, idea)
    args = argparse.Namespace(idea=idea, variant="v0", diagnostic=False, strategy="s1",
                              runs_dir=str(p.cfg.runs_dir), dir=str(p.cfg.strategies_dir),
                              ideas_file=str(p.cfg.ideas_file))
    _check_variant(args)                                       # no plan: the loop decides
    args.variant = "v3"
    with pytest.raises(SystemExit, match="v0"):
        _check_variant(args)
    args.variant, args.strategy = "v0", "other"
    with pytest.raises(SystemExit, match="s1"):
        _check_variant(args)
    args.diagnostic = True
    _check_variant(args)                                       # a diagnostic is free


def test_the_computed_half_is_in_validation_and_the_numbers_in_measurements(lab):
    p, runner, idea = lab
    approve_file(p, idea)
    p.driver._perform(idea, STEP)
    v, m = p.store.read(idea, "validation"), p.store.read(idea, "measurements")
    assert isinstance(v, Validation) and v.recommendation_reason
    assert not hasattr(m, "recommendation") and not hasattr(m, "candidate_run")
    assert m.holdout_state == "locked"


def test_the_real_runner_lets_a_refusal_and_its_reason_through(lab):
    p, runner, idea = lab
    p.driver.variant_runner = p.driver._cli_run
    with pytest.raises(SystemExit) as e:
        p.driver._cli_run(idea, "s1", "v0", "n", None)         # s1.py is not a strategy
    assert isinstance(e.value.code, str) and "s1" in e.value.code


# --- the run's JSON document, read from whatever stdout holds -------------------------------
# The first real (unscripted) run failed with a JSONDecodeError at char 0: the CLI prints its
# --json document indented over many lines and the driver parsed only the last one, "}".


def test_the_runs_json_is_read_whether_it_is_indented_or_one_line():
    from hermes.research.driver import _json_document

    doc = {"run_key": "abc", "metrics": {"num_trades": 7}}
    import json

    assert _json_document(json.dumps(doc, indent=2) + "\n") == doc
    assert _json_document(json.dumps(doc) + "\n") == doc


def test_noise_printed_before_the_document_is_ignored():
    from hermes.research.driver import _json_document

    text = 'a strategy printed this\n{"not": "it", \nlooks like json but is not\n{\n  "run_key": "k"\n}\n'
    assert _json_document(text) == {"run_key": "k"}


def test_no_document_at_all_is_an_error_that_says_what_was_printed():
    import pytest

    from hermes.research.driver import DriverError, _json_document

    with pytest.raises(DriverError, match="no JSON document"):
        _json_document("nothing parseable here\n")


def test_an_unchanged_file_with_a_retracted_crash_does_not_blame_the_retraction(lab):
    from hermes.research.loop import retract_run_error

    p, runner, idea = lab
    approve_file(p, idea)
    runner.fail = KeyError("close")
    p.driver._perform(idea, STEP)
    h = strategy_hash(p.cfg.strategies_dir / "s1.py")
    log = ReviewLog(p.store.root, idea)
    retract_run_error(log, subject=h, iteration=0, strategy="s1", reason="driver bug")

    why = p.driver._why_unfixed(idea, state(p, idea), h)       # used to raise IndexError

    assert "crashed" not in why
