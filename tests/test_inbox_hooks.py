"""Item 10 of docs/workflow-review.md (docs/agent-changes-plan.md §10): agents hand artifacts
over with ``Write`` into ``research/ideas/<id>/inbox/``; two hooks check them.

Seams: ``inbox.spec_for`` (what a role/step may write) and ``hermes pipeline hook pre|post``
(payload on stdin, ``HERMES_ROLE``/``HERMES_IDEA``/``HERMES_STEP`` in the environment; exit 0 or
exit 2 with the reason on stderr). No agent runs here: payloads are made by hand."""

from __future__ import annotations

import io
import json
from dataclasses import asdict

import pytest

from hermes.cli import main
from hermes.research.artifacts import ArtifactStore, Lessons
from hermes.research.code_review import read_reviews
from hermes.research.ideas import IdeaBook
from tests.artifact_helpers import good_spec


@pytest.fixture
def lab(tmp_path, monkeypatch):
    for k in ("HERMES_ROLE", "HERMES_IDEA", "HERMES_STEP"):
        monkeypatch.delenv(k, raising=False)
    (tmp_path / "ideas").mkdir()
    book = IdeaBook(tmp_path / "ideas.json", holdout_dir=tmp_path / "ideas")
    return {"tmp": tmp_path, "ideas": tmp_path / "ideas", "book": book,
            "store": ArtifactStore(tmp_path / "ideas"), "id": book.add("x", source="discretionary").id}


def _hook(lab, capsys, monkeypatch, phase, path, *, role, step, idea="i1", tool="Write"):
    monkeypatch.setenv("HERMES_ROLE", role)
    monkeypatch.setenv("HERMES_IDEA", idea)
    monkeypatch.setenv("HERMES_STEP", step)
    payload = {"tool_name": tool, "tool_input": {"file_path": str(path)}, "cwd": str(lab["tmp"])}
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    code = main(["pipeline", "hook", phase, "--ideas-dir", str(lab["ideas"]),
                 "--ideas-file", str(lab["tmp"] / "ideas.json")])
    return code, capsys.readouterr().err


def _pre(lab, capsys, monkeypatch, rel, **kw):
    return _hook(lab, capsys, monkeypatch, "pre", lab["ideas"] / rel, **kw)


# --- the path gate -------------------------------------------------------------


def test_the_researcher_may_write_the_spec_into_its_inbox(lab, capsys, monkeypatch):
    code, err = _pre(lab, capsys, monkeypatch, "i1/inbox/spec.json",
                     role="researcher", step="write_spec")
    assert code == 0 and err == ""


@pytest.mark.parametrize("rel", ["i1/spec.json",                 # the artifact's real path
                                 "i2/inbox/spec.json",           # another idea's inbox
                                 "i1/inbox/plan.json",           # another artifact
                                 "i1/inbox/../spec.json"])       # a way round the folder
def test_the_gate_refuses_other_paths_and_names_the_one_it_allows(lab, capsys, monkeypatch, rel):
    code, err = _pre(lab, capsys, monkeypatch, rel, role="researcher", step="write_spec")
    assert code == 2
    assert "inbox/spec.json" in err and "write_spec" in err


def test_a_file_belongs_to_a_step_not_just_a_role(lab, capsys, monkeypatch):
    code, err = _pre(lab, capsys, monkeypatch, "i1/inbox/spec.json",
                     role="researcher", step="reflect")
    assert code == 2


def test_a_role_with_no_inbox_step_may_write_nothing(lab, capsys, monkeypatch):
    code, err = _pre(lab, capsys, monkeypatch, "i1/inbox/spec.json",
                     role="researcher", step="mark_quantified")
    assert code == 2 and "may not write" in err


@pytest.mark.parametrize("role,step,file", [
    ("researcher", "write_spec", "spec.json"),
    ("researcher", "reflect", "lessons.json"),
    ("quant", "reflect_iteration", "proposal.json"),
    ("validator", "review_spec", "spec_review.json"),
    ("validator", "review_code", "code_review.json"),
    ("validator", "review_iteration", "iteration_review.json"),
])
def test_each_step_may_write_its_own_inbox_file_and_no_other(lab, capsys, monkeypatch,
                                                              role, step, file):
    code, _ = _pre(lab, capsys, monkeypatch, f"i1/inbox/{file}", role=role, step=step)
    assert code == 0
    other = "lessons.json" if file != "lessons.json" else "spec.json"
    code, _ = _pre(lab, capsys, monkeypatch, f"i1/inbox/{other}", role=role, step=step)
    assert code == 2


def test_the_quant_may_also_write_strategy_files_and_nothing_else_in_the_repo(
        lab, capsys, monkeypatch):
    ok = lab["tmp"] / "strategies" / "fam" / "s.py"
    code, _ = _hook(lab, capsys, monkeypatch, "pre", ok, role="quant", step="write_variant")
    assert code == 0
    for bad in (lab["tmp"] / "src" / "hermes" / "x.py", lab["tmp"] / "strategies" / ".." / "x.py"):
        code, err = _hook(lab, capsys, monkeypatch, "pre", bad, role="quant",
                          step="write_variant")
        assert code == 2, bad


def test_the_researcher_gets_no_strategy_folder(lab, capsys, monkeypatch):
    code, _ = _hook(lab, capsys, monkeypatch, "pre", lab["tmp"] / "strategies" / "s.py",
                    role="researcher", step="write_spec")
    assert code == 2


def test_the_developer_works_in_its_own_worktree_and_is_not_gated(lab, capsys, monkeypatch):
    code, _ = _hook(lab, capsys, monkeypatch, "pre", lab["tmp"] / "src" / "hermes" / "x.py",
                    role="developer", step="build_infra")
    assert code == 0


def test_an_unknown_role_is_refused(lab, capsys, monkeypatch):
    code, _ = _pre(lab, capsys, monkeypatch, "i1/inbox/spec.json", role="intern", step="x")
    assert code == 2


# --- the commit hook -----------------------------------------------------------


def _post(lab, capsys, monkeypatch, artifact, *, role, step, name=None, text=None):
    """Write ``artifact`` (a dataclass) to the inbox as the agent's Write tool would, then fire
    the post hook for it."""
    idea = lab["id"]
    path = lab["ideas"] / idea / "inbox" / (name or f"{artifact_name(artifact)}.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text is not None else json.dumps(asdict(artifact)))
    code, err = _hook(lab, capsys, monkeypatch, "post", path, role=role, step=step, idea=idea)
    return code, err, path


def artifact_name(a):
    return {"Spec": "spec", "Lessons": "lessons", "Proposal": "proposal"}[type(a).__name__]


def test_a_valid_spec_is_committed_and_leaves_the_inbox(lab, capsys, monkeypatch):
    code, err, path = _post(lab, capsys, monkeypatch, good_spec(),
                            role="researcher", step="write_spec")
    assert code == 0 and err == ""
    assert lab["store"].read(lab["id"], "spec") == good_spec()
    assert not path.exists()


def test_an_invalid_spec_is_refused_with_the_problems_and_stays_for_a_fix(lab, capsys, monkeypatch):
    code, err, path = _post(lab, capsys, monkeypatch, good_spec(falsifier="", lookahead=""),
                            role="researcher", step="write_spec")
    assert code == 2 and "falsifier" in err and "look-ahead" in err
    assert path.exists() and lab["store"].read(lab["id"], "spec") is None


@pytest.mark.parametrize("text", ["{not json", "[1, 2]", ""])
def test_a_file_that_is_not_a_json_object_is_refused_not_a_crash(lab, capsys, monkeypatch, text):
    code, err, path = _post(lab, capsys, monkeypatch, None, role="researcher",
                            step="write_spec", name="spec.json", text=text)
    assert code == 2 and "JSON" in err and path.exists()


def test_a_file_for_another_step_is_refused(lab, capsys, monkeypatch):
    code, err, path = _post(lab, capsys, monkeypatch, Lessons(outcome="o"), role="researcher",
                            step="write_spec")
    assert code == 2 and "write_spec" in err and path.exists()
    assert lab["store"].read(lab["id"], "lessons") is None


def test_a_file_outside_the_inbox_is_not_the_post_hooks_business(lab, capsys, monkeypatch):
    other = lab["tmp"] / "strategies" / "s.py"
    other.parent.mkdir()
    other.write_text("x = 1\n")
    code, err = _hook(lab, capsys, monkeypatch, "post", other, role="quant", step="write_variant")
    assert code == 0 and err == ""


def test_valid_lessons_are_committed(lab, capsys, monkeypatch):
    lessons = Lessons(outcome="no edge after costs", would_change_my_mind="a spread under 0.2")
    code, err, path = _post(lab, capsys, monkeypatch, lessons, role="researcher", step="reflect")
    assert code == 0 and not path.exists()
    assert lab["store"].read(lab["id"], "lessons").outcome == "no edge after costs"


def test_lessons_for_a_rejected_idea_need_the_failure_and_are_refused_without_it(
        lab, capsys, monkeypatch):
    lab["book"].update(lab["id"], status="rejected", verdict="no edge",
                       failure={"kind": "no_edge", "assumption": "breaks continue"})
    lessons = Lessons(outcome="o", would_change_my_mind="m")           # no failure block
    code, err, path = _post(lab, capsys, monkeypatch, lessons, role="researcher", step="reflect")
    assert code == 2 and "failure" in err and path.exists()


def test_a_valid_proposal_is_committed_by_the_quant_through_the_inbox(lab, capsys, monkeypatch):
    from hermes.research.artifacts import Proposal
    lab["store"].write(lab["id"], "spec", good_spec(), role="researcher")
    p = Proposal(iteration=1, recommendation="propose", reading="r", axis="entry", change="c",
                 variant_name="s_v1", would_count_against="w")
    code, err, path = _post(lab, capsys, monkeypatch, p, role="quant", step="reflect_iteration")
    assert code == 0 and not path.exists()
    assert lab["store"].read(lab["id"], "proposal").variant_name == "s_v1"


def test_an_invalid_proposal_is_refused_with_the_problems_and_stays_for_a_fix(
        lab, capsys, monkeypatch):
    from hermes.research.artifacts import Proposal
    lab["store"].write(lab["id"], "spec", good_spec(), role="researcher")
    p = Proposal(iteration=1, recommendation="propose", reading="r", axis="instrument",
                 change="c", variant_name="s_v1", would_count_against="w")
    code, err, path = _post(lab, capsys, monkeypatch, p, role="quant", step="reflect_iteration")
    assert code == 2 and "instrument" in err and path.exists()
    assert lab["store"].read(lab["id"], "proposal") is None


def _review_code(lab, capsys, monkeypatch, body, *, with_file=True):
    if with_file:
        strat = lab["tmp"] / "strategies" / "fam" / "orb.py"
        strat.parent.mkdir(parents=True, exist_ok=True)
        strat.write_text("x = 1\n")
    path = lab["ideas"] / lab["id"] / "inbox" / "code_review.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(body))
    code, err = _hook(lab, capsys, monkeypatch, "post", path, role="validator",
                      step="review_code", idea=lab["id"])
    return code, err, path


def test_a_code_review_is_recorded_against_the_files_hash(lab, capsys, monkeypatch):
    code, err, path = _review_code(lab, capsys, monkeypatch, {
        "strategy": "orb", "approved": False, "objections": ["reads the next bar"],
        "reviewer": "v1"})
    review = read_reviews(lab["store"].root, lab["id"])[0]
    assert code == 0 and not path.exists()
    assert review["strategy"] == "orb" and review["objections"] == ["reads the next bar"]
    assert len(review["hash"]) > 8 and review["reviewer"] == "v1"


def test_the_idea_strategy_is_the_default_target_of_a_code_review(lab, capsys, monkeypatch):
    lab["book"].update(lab["id"], strategy="orb")
    code, err, _ = _review_code(lab, capsys, monkeypatch, {"approved": True, "objections": []})
    assert code == 0
    assert read_reviews(lab["store"].root, lab["id"])[0]["approved"] is True


@pytest.mark.parametrize("body,needle", [
    ({"strategy": "orb", "approved": True, "objections": ["x"]}, "not both"),
    ({"strategy": "orb", "approved": False, "objections": []}, "objection"),
    ({"strategy": "ghost", "approved": True, "objections": []}, "ghost"),
    ({"approved": True, "objections": []}, "strategy"),
])
def test_a_bad_code_review_is_refused_and_records_nothing(lab, capsys, monkeypatch, body, needle):
    code, err, path = _review_code(lab, capsys, monkeypatch, body)
    assert code == 2 and needle in err and path.exists()
    assert read_reviews(lab["store"].root, lab["id"]) == []


def test_a_spec_review_is_recorded_against_the_specs_rule_hash(lab, capsys, monkeypatch):
    from tests.artifact_helpers import good_spec
    lab["store"].write(lab["id"], "spec", good_spec(), role="researcher")
    path = lab["ideas"] / lab["id"] / "inbox" / "spec_review.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"approved": False, "objections": ["exit is not in the idea"]}))
    code, _ = _hook(lab, capsys, monkeypatch, "post", path, role="validator",
                    step="review_spec", idea=lab["id"])
    from hermes.research.reviews import ReviewLog
    review = ReviewLog(lab["ideas"], lab["id"]).entries("spec")[0]
    assert code == 0 and not path.exists()
    assert review["objections"] == ["exit is not in the idea"] and len(review["subject"]) == 16
    assert review["verdict"] == "objected" and review["iteration"] is None


def test_the_hook_is_given_absolute_paths_so_an_agents_cd_cannot_move_them(tmp_path):
    """The agent's shell keeps its directory between calls. Relative ``--ideas-dir``/``--dir``
    arguments were resolved from wherever it had ``cd``'d to (the idea folder), so a correct
    write was refused as a doubled path. Four live steps hit it."""
    import shlex
    from pathlib import Path

    from hermes.research.roles import ClaudeCodeRunner

    runner = ClaudeCodeRunner(repo=tmp_path)           # the default relative directories
    cmd = runner.hook_settings("quant")["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
    argv = shlex.split(cmd)

    for flag in ("--ideas-dir", "--ideas-file", "--dir"):
        assert Path(argv[argv.index(flag) + 1]).is_absolute(), flag
    assert argv[argv.index("--ideas-dir") + 1] == str(tmp_path / "research" / "ideas")
    assert argv[argv.index("--dir") + 1] == str(tmp_path / "strategies")
