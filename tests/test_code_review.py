"""The code review loop: the Validator reads a strategy against the spec, the Quant fixes, it is
read again — until the file as it now is has been approved. Approvals are of one file's bytes,
so a later edit is unreviewed and a trial of it is refused."""

import json

import pytest

from hermes.cli import EXIT_ERR, EXIT_OK, main
from hermes.research.artifacts import ArtifactPermission, ArtifactStore
from hermes.research.code_review import (
    MAX_CODE_ROUNDS,
    code_state,
    open_objections,
    record_review,
    rounds,
    strategy_names,
)
from hermes.research.ideas import IdeaBook
from tests.pipeline_helpers import Project


@pytest.fixture
def lab(tmp_path):
    book = IdeaBook(tmp_path / "ideas.json", holdout_dir=tmp_path / "ideas")
    idea = book.add("x", source="discretionary")
    book.update(idea.id, strategy="s1")
    sdir = tmp_path / "strategies" / "fam"
    sdir.mkdir(parents=True)
    (sdir / "s1.py").write_text("# v1\n")
    return book, ArtifactStore(book.ideas_dir), idea.id, tmp_path / "strategies"


def _state(lab):
    book, store, iid, sdir = lab
    return code_state(book.get(iid), store, sdir)


def _review(lab, name="s1", *, approved=True, objections=(), role="validator"):
    book, store, iid, sdir = lab
    return record_review(store, iid, name, sdir, approved=approved,
                         objections=list(objections), reviewer="v", role=role)


def test_a_file_nobody_has_read_is_pending_and_a_missing_one_is_missing(lab):
    assert _state(lab).pending == ["s1"] and not _state(lab).ready
    book, store, iid, sdir = lab
    book.update(iid, strategy="ghost")
    assert _state(lab).missing == ["ghost"]


def test_approval_is_of_the_bytes_so_an_edit_is_unreviewed_again(lab):
    _checked(lab)
    _review(lab)
    assert _state(lab).approved == ["s1"] and _state(lab).ready
    (lab[3] / "fam" / "s1.py").write_text("# v2, edited after approval\n")
    assert _state(lab).pending == ["s1"] and not _state(lab).ready


def test_objections_are_open_until_the_file_changes(lab):
    _review(lab, approved=False, objections=["exit uses the high of the current bar"])
    assert _state(lab).objected == ["s1"]
    assert open_objections(lab[1], lab[2], "s1", lab[3]) == ["exit uses the high of the current bar"]
    (lab[3] / "fam" / "s1.py").write_text("# v2 fixed\n")
    assert _state(lab).pending == ["s1"]                       # needs reading again
    assert rounds(lab[1], lab[2], "s1") == 1


def test_a_review_is_all_or_nothing_in_its_shape(lab):
    with pytest.raises(ValueError, match="objection"):
        _review(lab, approved=False, objections=[])
    with pytest.raises(ValueError, match="not both"):
        _review(lab, approved=True, objections=["x"])


def test_only_the_validator_writes_a_review(lab):
    with pytest.raises(ArtifactPermission):
        _review(lab, role="quant")


def test_a_variant_the_loop_approved_is_a_file_the_idea_rests_on_and_is_reviewed_too(lab):
    from hermes.research.artifacts import Proposal
    from hermes.research.loop import record_proposal

    book, store, iid, sdir = lab
    (sdir / "fam" / "s1_v1.py").write_text("# the regime-filtered variant\n")
    assert strategy_names(book.get(iid)) == ["s1"]
    record_proposal(store, iid, Proposal(
        iteration=1, recommendation="propose", axis="entry", change="c", variant_name="s1_v1",
        reading="r", would_count_against="w"), reviewer="v")
    _review(lab)
    assert _state(lab).pending == ["s1_v1"] and not _state(lab).ready


# --- the CLI ------------------------------------------------------------------------


@pytest.fixture
def cli(lab, tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_IDEAS_DIR", str(tmp_path / "ideas"))
    book, store, iid, sdir = lab
    common = ["--ideas-file", str(tmp_path / "ideas.json"), "--ideas-dir", str(tmp_path / "ideas"),
              "--dir", str(sdir), "--approvals-file", str(tmp_path / "approvals.json")]
    return iid, common


def test_review_code_records_the_hash_of_the_file_as_it_is(lab, cli, capsys, monkeypatch):
    iid, common = cli
    _checked(lab)
    monkeypatch.setenv("HERMES_ROLE", "validator")
    assert main(["pipeline", "review-code", iid, "--approve", *common, "--json"]) == EXIT_OK
    out = json.loads(capsys.readouterr().out)
    assert out["approved"] and len(out["hash"]) == 16
    assert _state(lab).ready


def test_review_code_needs_exactly_one_of_approve_or_object(lab, cli, capsys, monkeypatch):
    iid, common = cli
    monkeypatch.setenv("HERMES_ROLE", "validator")
    for extra in ([], ["--approve", "--object", "x"]):
        assert main(["pipeline", "review-code", iid, *extra, *common]) == EXIT_ERR
        assert "exactly one" in capsys.readouterr().err


def test_a_quant_cannot_review_its_own_code(lab, cli, capsys, monkeypatch):
    iid, common = cli
    monkeypatch.setenv("HERMES_ROLE", "quant")
    assert main(["pipeline", "review-code", iid, "--approve", *common]) == EXIT_ERR
    assert "validator" in capsys.readouterr().err


# --- a trial of unreviewed code is refused -------------------------------------------


def _run_args(iid, strategies, *extra):
    return ["run", "s1", "--idea", iid, "--dir", str(strategies), *extra]


def test_a_trial_of_code_changed_since_review_is_refused_but_a_diagnostic_is_not(
        lab, cli, capsys, monkeypatch):
    from hermes.cli import _check_code_approved

    iid, _ = cli
    sdir = lab[3]
    _review(lab)

    class Args:
        idea, diagnostic = iid, False

    class Entry:
        name, path = "s1", sdir / "fam" / "s1.py"

    _check_code_approved(Args, Entry)                              # approved as it is: fine
    Entry.path.write_text("# v2 edited\n")
    with pytest.raises(SystemExit, match="changed since the last review"):
        _check_code_approved(Args, Entry)
    Args.diagnostic = True
    _check_code_approved(Args, Entry)                              # a diagnostic stays free


def test_an_idea_with_no_code_review_is_unchanged(lab, cli):
    from hermes.cli import _check_code_approved

    iid, _ = cli

    class Args:
        idea, diagnostic = iid, False

    class Entry:
        name, path = "s1", lab[3] / "fam" / "s1.py"

    _check_code_approved(Args, Entry)                              # legacy / manual: no review file


# --- the loop in the driver ---------------------------------------------------------


def _loop_project(tmp_path, objections_before_approval):
    proj = Project(tmp_path)
    state = {"reviews": 0, "fixes": 0, "until": objections_before_approval}

    def review(idea, prompt):
        state["reviews"] += 1
        strategy = proj.book.get(idea).strategy
        if state["reviews"] <= state["until"]:
            record_review(proj.store, idea, strategy, proj.tmp / "strategies", approved=False,
                          objections=[f"round {state['reviews']}: the exit peeks at the next bar"],
                          reviewer="v")
        else:
            record_review(proj.store, idea, strategy, proj.tmp / "strategies", approved=True,
                          objections=[], reviewer="v")

    def fix(idea, prompt):
        state["fixes"] += 1
        state["prompt"] = prompt
        path = proj.tmp / "strategies" / "s1.py"
        path.write_text(path.read_text() + f"# fix {state['fixes']}\n")

    proj.runner.scripts[("validator", "review_code")] = review
    proj.runner.scripts[("quant", "fix_variant")] = fix
    return proj, state


def test_code_goes_round_the_loop_until_it_is_approved_then_testing_starts(tmp_path):
    proj, state = _loop_project(tmp_path, objections_before_approval=2)
    idea = proj.idea()

    summary = proj.driver.run(idea, until="run_and_measure")

    assert summary.stopped == "until"
    assert (state["reviews"], state["fixes"]) == (3, 2)
    assert proj.book.get(idea).status == "testing"
    steps = [r["step"] for r in proj.run_log(idea) if r["role"] != "driver"]
    assert steps[steps.index("write_variant"):] == [
        "write_variant", "review_code", "fix_variant", "review_code", "fix_variant",
        "review_code"]
    assert "the exit peeks at the next bar" in state["prompt"]      # the Quant is told what to fix


def test_a_fix_that_changes_nothing_is_not_accepted(tmp_path):
    proj, state = _loop_project(tmp_path, objections_before_approval=1)
    proj.runner.scripts[("quant", "fix_variant")] = lambda i, p: None
    idea = proj.idea()

    summary = proj.driver.run(idea)

    assert summary.stopped == "stalled" and "unchanged" in summary.detail


def test_a_loop_that_never_converges_parks_for_the_owner(tmp_path):
    proj, state = _loop_project(tmp_path, objections_before_approval=99)
    idea = proj.idea()

    summary = proj.driver.run(idea, max_steps=60)

    assert summary.stopped == "stalled" and "did not converge" in summary.detail
    assert state["reviews"] == MAX_CODE_ROUNDS and proj.book.get(idea).status != "testing"
    assert proj.approvals.all(pending_only=True)


def test_rounds_count_only_the_objections_after_the_owner_resumed(lab):
    book, store, iid, sdir = lab
    for i in range(3):
        _review(lab, approved=False, objections=[f"o{i}"])
        (sdir / "fam" / "s1.py").write_text(f"# v{i + 2}\n")
    assert rounds(store, iid, "s1") == 3
    assert rounds(store, iid, "s1", since="9999-01-01T00:00:00+00:00") == 0
    assert rounds(store, iid, "s1", since="2000-01-01T00:00:00+00:00") == 3


def test_the_owner_approving_a_stall_gives_the_loop_a_fresh_cap(tmp_path):
    proj, state = _loop_project(tmp_path, objections_before_approval=99)
    idea = proj.idea()
    first = proj.driver.run(idea, max_steps=60)
    assert first.stopped == "stalled" and state["reviews"] == MAX_CODE_ROUNDS

    state["until"] = state["reviews"]            # whatever the owner changed, the next read passes
    proj.approvals.answer(first.approval, "approved", "the engine now supports this")
    second = proj.driver.run(idea, until="run_and_measure", max_steps=60)

    assert second.stopped == "until" and proj.book.get(idea).status == "testing"


def test_a_stall_the_owner_has_not_answered_still_stops_the_loop(tmp_path):
    proj, state = _loop_project(tmp_path, objections_before_approval=99)
    idea = proj.idea()
    proj.driver.run(idea, max_steps=60)

    again = proj.driver.run(idea, max_steps=60)

    assert again.stopped != "until" and proj.book.get(idea).status != "testing"


def test_an_edit_during_testing_is_read_again_before_the_next_run(tmp_path):
    proj, state = _loop_project(tmp_path, objections_before_approval=0)
    idea = proj.idea()
    proj.driver.run(idea, until="run_and_measure")
    path = proj.tmp / "strategies" / "s1.py"
    path.write_text(path.read_text() + "# a bug fix mid-test\n")

    act = proj.driver.next(idea)

    assert (act.role, act.step) == ("driver", "check_lookahead")   # tested, then read


# --- files the Quant adds after the plan was locked ----------------------------------------
# The first live run: the plan's variants needed different code, the Quant wrote a sibling file per
# variant, the guard refused a trial of each ("not reviewed"), and nothing could get them reviewed
# (the plan was locked without a `strategy` field and the Quant may not review). It stalled. A
# refused trial now queues the file for the Validator, and the Quant can queue one explicitly.


def test_a_refused_trial_queues_the_file_for_review_and_says_so(lab, cli, monkeypatch):
    from hermes.cli import _check_code_approved
    from hermes.research.code_review import read_requests

    iid, _ = cli
    sdir = lab[3]
    _review(lab)                                          # a review file exists: pipeline-managed
    (sdir / "fam" / "s1_v1.py").write_text("# the regime-filtered variant\n")

    class Args:
        idea, diagnostic = iid, False

    class Entry:
        name, path = "s1_v1", sdir / "fam" / "s1_v1.py"

    with pytest.raises(SystemExit, match="queued for the Validator"):
        _check_code_approved(Args, Entry)
    assert read_requests(lab[1].root, iid) == ["s1_v1"]
    with pytest.raises(SystemExit):                       # asking twice does not duplicate it
        _check_code_approved(Args, Entry)
    assert read_requests(lab[1].root, iid) == ["s1_v1"]


def test_a_queued_file_is_pending_review_like_any_other(lab):
    from hermes.research.code_review import request_review

    book, store, iid, sdir = lab
    (sdir / "fam" / "s1_v1.py").write_text("# variant\n")
    _checked(lab)
    _review(lab)
    assert _state(lab).ready
    request_review(store.root, iid, "s1_v1")
    assert _state(lab).pending == ["s1_v1"] and not _state(lab).ready
    _checked(lab, name="s1_v1")
    _review(lab, name="s1_v1")
    assert _state(lab).ready


def test_a_queued_name_with_no_file_is_ignored_not_fatal(lab):
    from hermes.research.code_review import request_review

    request_review(lab[1].root, lab[2], "ghost")
    assert _state(lab).missing == ["ghost"]


def test_the_quant_can_queue_a_file_itself(lab, cli, monkeypatch, capsys):
    iid, common = cli
    (lab[3] / "fam" / "s1_v1.py").write_text("# variant\n")
    monkeypatch.setenv("HERMES_ROLE", "quant")
    assert main(["pipeline", "submit-code", iid, "--strategy", "s1_v1", *common, "--json"]) == EXIT_OK
    assert json.loads(capsys.readouterr().out)["queued"] == "s1_v1"
    assert _state(lab).pending == ["s1", "s1_v1"] or "s1_v1" in _state(lab).pending


def test_the_validator_is_told_which_files_wait_for_it(tmp_path):
    from tests.pipeline_helpers import Project

    proj = Project(tmp_path)
    idea = proj.idea()
    proj.driver.run(idea, until="run_and_measure")
    (proj.tmp / "strategies" / "s1_v1.py").write_text("# variant\n")
    from hermes.research.code_review import request_review
    request_review(proj.store.root, idea, "s1_v1")

    ctx = proj.driver.context(idea)

    assert ctx["code_state"]["pending"] == ["s1_v1"] and "s1" in ctx["code_state"]["approved"]


# --- item 6: the look-ahead check sits before the Validator reads the file ----------------------

from hermes.research.lookahead_check import LookaheadResult, record_lookahead  # noqa: E402


def _checked(lab, status="passed", name="s1", **kw):
    book, store, iid, sdir = lab
    from hermes.research.code_review import find_strategy
    record_lookahead(store.root, iid, name, find_strategy(sdir, name),
                     LookaheadResult(status, **kw))


def test_a_file_with_no_lookahead_result_is_unchecked_and_not_ready(lab):
    assert _state(lab).unchecked == ["s1"]
    _review(lab)
    assert not _state(lab).ready                       # approved, but nothing ran it


def test_a_passed_or_not_measured_result_clears_the_file_for_the_validator(lab):
    _checked(lab, "not_measured", reason="no trades")
    assert _state(lab).unchecked == [] and _state(lab).pending == ["s1"]
    _review(lab)
    assert _state(lab).ready


def test_a_failed_result_is_leaky_until_the_file_changes(lab):
    _checked(lab, "failed", first_difference="cut 2023-01-04: missing entry",
             reason="decisions changed")
    assert _state(lab).leaky == ["s1"] and _state(lab).unchecked == []
    (lab[3] / "fam" / "s1.py").write_text("# v2, fixed\n")
    assert _state(lab).unchecked == ["s1"] and _state(lab).leaky == []   # checked again


def test_each_failed_lookahead_counts_as_a_round(lab):
    _checked(lab, "failed", reason="x", first_difference="d")
    (lab[3] / "fam" / "s1.py").write_text("# v2\n")
    _checked(lab, "failed", reason="x", first_difference="d")
    assert rounds(lab[1], lab[2], "s1") == 2


def test_a_leaky_file_goes_to_the_quant_with_the_differences_before_the_validator_reads_it(tmp_path):
    proj, state = _loop_project(tmp_path, objections_before_approval=0)
    proj.lookahead_script.append(LookaheadResult(
        "failed", first_difference="cut 2023-03-01 10:00: full run entered X, truncated did not",
        reason="decisions before 2023-03-01 10:00 changed when the future was removed"))
    idea = proj.idea()

    summary = proj.driver.run(idea, until="run_and_measure")

    assert summary.stopped == "until" and proj.book.get(idea).status == "testing"
    steps = [r["step"] for r in proj.run_log(idea)]
    start = steps.index("write_variant")
    assert steps[start:start + 5] == ["write_variant", "check_lookahead", "fix_variant",
                                      "check_lookahead", "review_code"]
    assert "truncated did not" in state["prompt"]          # the Quant is told what changed
    assert len(proj.lookahead_calls) == 2


def test_a_fix_that_leaves_the_leaky_file_unchanged_is_not_accepted(tmp_path):
    proj, state = _loop_project(tmp_path, objections_before_approval=0)
    proj.lookahead_script.append(LookaheadResult("failed", first_difference="d", reason="r"))
    proj.runner.scripts[("quant", "fix_variant")] = lambda i, p: None
    idea = proj.idea()

    summary = proj.driver.run(idea)

    assert summary.stopped == "stalled" and "unchanged" in summary.detail


def test_a_file_the_scan_refuses_is_sent_back_without_running_the_check(tmp_path):
    proj, state = _loop_project(tmp_path, objections_before_approval=0)

    def write(idea, prompt):
        (proj.tmp / "strategies" / "s1.py").write_text("df = open('future.csv').read()\n")
        proj.book.update(idea, strategy="s1")

    def fix(idea, prompt):
        state["prompt"] = prompt
        (proj.tmp / "strategies" / "s1.py").write_text("x = 1\n")

    proj.runner.scripts[("quant", "write_variant")] = write
    proj.runner.scripts[("quant", "fix_variant")] = fix
    idea = proj.idea()

    proj.driver.run(idea, until="run_and_measure")

    assert "open()" in state["prompt"] and len(proj.lookahead_calls) == 1   # only the fixed file
