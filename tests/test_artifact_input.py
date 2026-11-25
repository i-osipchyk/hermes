"""How an artifact reaches Hermes by hand: JSON, from a file or stdin (``hermes pipeline write``,
for the owner and tests). The agents no longer use this route: they ``Write`` JSON into the inbox
(``tests/test_inbox_hooks.py``), so TOML, which existed to get past the shell guard's refusal of
a JSON heredoc, is gone. ``hermes pipeline schema`` prints a JSON example."""

import io
import json
from dataclasses import asdict

import pytest

from hermes.cli import EXIT_ERR, EXIT_OK, main
from hermes.research.artifact_templates import TEMPLATES
from hermes.research.artifacts import (
    ArtifactStore,
    artifact_from_dict,
    validate_spec,
)
from hermes.research.ideas import IdeaBook
from tests.artifact_helpers import good_spec


@pytest.fixture
def lab(tmp_path):
    book = IdeaBook(tmp_path / "ideas.json", holdout_dir=tmp_path / "ideas")
    idea = book.add("x", source="discretionary").id
    common = ["--ideas-file", str(tmp_path / "ideas.json"), "--ideas-dir", str(tmp_path / "ideas"),
              "--approvals-file", str(tmp_path / "approvals.json")]
    return idea, common, ArtifactStore(tmp_path / "ideas")


def _write(lab, monkeypatch, artifact, text, extra=()):
    idea, common, _ = lab
    monkeypatch.setattr("sys.stdin", io.StringIO(text))
    return main(["pipeline", "write", idea, artifact, "--file", "-", *common, *extra])


def test_json_on_stdin_writes_the_artifact(lab, monkeypatch):
    assert _write(lab, monkeypatch, "spec", json.dumps(asdict(good_spec()))) == EXIT_OK
    assert lab[2].read(lab[0], "spec").claim == good_spec().claim


def test_toml_is_no_longer_accepted_and_the_error_says_so(lab, monkeypatch, capsys):
    assert _write(lab, monkeypatch, "spec", 'claim = "x"\ninstruments = ["US500"]\n') == EXIT_ERR
    err = capsys.readouterr().err
    assert "not valid JSON" in err and "pipeline schema" in err


def test_text_that_is_not_json_is_refused_with_a_pointer_to_the_schema(lab, monkeypatch, capsys):
    assert _write(lab, monkeypatch, "spec", "this is = = not valid") == EXIT_ERR
    assert "pipeline schema" in capsys.readouterr().err


def test_empty_stdin_still_says_how_to_fix_it(lab, monkeypatch, capsys):
    assert _write(lab, monkeypatch, "spec", "  \n") == EXIT_ERR
    assert "schema" in capsys.readouterr().err


# --- the schema command ---------------------------------------------------------------

AGENT_ARTIFACTS = ["spec", "lessons", "proposal", "iteration_review", "spec_review",
                   "lessons_review", "code_review"]


@pytest.mark.parametrize("artifact", AGENT_ARTIFACTS)
def test_every_schema_is_a_json_object(artifact):
    assert isinstance(json.loads(TEMPLATES[artifact]), dict)


@pytest.mark.parametrize("artifact", ["spec", "lessons", "proposal"])
def test_a_stored_artifacts_schema_loads_as_that_artifact(artifact):
    assert artifact_from_dict(artifact, json.loads(TEMPLATES[artifact])) is not None


def test_the_proposal_example_is_a_structurally_valid_proposal():
    from hermes.research.artifacts import validate_proposal
    from tests.artifact_helpers import good_spec
    p = artifact_from_dict("proposal", json.loads(TEMPLATES["proposal"]))
    p.axis, p.variant_name = "entry", "s_v1"
    assert validate_proposal(p, good_spec(), {}) == []


def test_the_spec_example_names_the_fields_a_spec_needs():
    spec = artifact_from_dict("spec", json.loads(TEMPLATES["spec"]))
    assert all(getattr(spec, f) for f in ("claim", "entry", "exit", "falsifier", "lookahead"))
    assert [p for p in validate_spec(spec) if "missing" in p] == []


def test_the_spec_example_declares_its_axes_correctly():
    spec = artifact_from_dict("spec", json.loads(TEMPLATES["spec"]))
    assert spec.schema_version == 2
    assert [p for p in validate_spec(spec) if "axes" in p or "axis" in p or "fixed" in p] == []


def test_the_review_schemas_show_the_fields_the_inbox_reads():
    assert {"approved", "objections", "reviewer"} <= set(json.loads(TEMPLATES["spec_review"]))
    assert {"verdict", "rationale", "failure"} <= set(json.loads(TEMPLATES["iteration_review"]))
    assert {"strategy", "approved", "objections", "reviewer"} <= set(
        json.loads(TEMPLATES["code_review"]))


@pytest.mark.parametrize("artifact", AGENT_ARTIFACTS)
def test_schema_prints_the_template(artifact, capsys):
    assert main(["pipeline", "schema", artifact]) == EXIT_OK
    assert capsys.readouterr().out == TEMPLATES[artifact]


# --- the runner: the repo's venv first on PATH ----------------------------------------


def test_the_runner_puts_this_repos_venv_first_so_hermes_resolves_whatever_env_launched_it(
        tmp_path, monkeypatch):
    from hermes.research.roles import ClaudeCodeRunner

    (tmp_path / ".venv" / "bin").mkdir(parents=True)
    monkeypatch.setenv("PATH", "/some/other/venv/bin:/usr/bin")
    env = ClaudeCodeRunner(repo=tmp_path).env("researcher", "abc")
    assert env["PATH"].split(":")[0] == str(tmp_path / ".venv" / "bin")
    assert env["VIRTUAL_ENV"] == str(tmp_path / ".venv")
    assert env["HERMES_ROLE"] == "researcher" and env["HERMES_RESEARCH"] == "1"


def test_without_a_venv_the_path_is_left_alone(tmp_path, monkeypatch):
    from hermes.research.roles import ClaudeCodeRunner

    monkeypatch.setenv("PATH", "/usr/bin")
    assert ClaudeCodeRunner(repo=tmp_path).env("quant", "abc")["PATH"] == "/usr/bin"
