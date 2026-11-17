"""How a role hands an artifact over. It has no file tool, only `hermes`, so it pipes text on stdin as
a heredoc — and Claude Code's shell guard refuses a heredoc holding a JSON object. So the artifact
is TOML (stdlib, no braces), JSON still works, and `hermes pipeline schema` prints the template
so the agent need not read the source to learn the fields. (A first live run burned three
sessions on exactly this.)"""

import io
import json
import tomllib
from dataclasses import asdict

import pytest

from hermes.cli import EXIT_ERR, EXIT_OK, main
from hermes.research.artifact_templates import TEMPLATES
from hermes.research.artifacts import (
    ArtifactStore,
    artifact_from_dict,
    validate_plan,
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


_SPEC_TOML = '''
claim = "On US500 the sign of the 10:00 return predicts the last half hour"
mechanism = "dealer hedging concentrates into the close"
instruments = ["US500", "NAS100"]
timeframes = ["5m"]
entry = "buy at 15:30 ET when the 10:00 return is positive"
exit = "sell at 16:00 ET"
sizing = "risk 1 percent of equity per trade"
lookahead = "the 10:00 price is final before the 15:30 decision"
expected_sign = "long"
expected_size = "gross edge above the spread"
falsifier = "no excess return after the 0.4 point spread"

[[invented_numbers]]
name = "entry time"
value = "15:30"
why = "30 minutes before the close"

[[invented_numbers]]
name = "exit time"
value = "16:00"
why = "the close"

[[invented_numbers]]
name = "signal time"
value = "10:00"
why = "after the first half hour"

[[invented_numbers]]
name = "risk"
value = 1
why = "house risk"

[[invented_numbers]]
name = "spread"
value = 0.4
why = "typical CFD spread in points"
'''


def test_toml_on_stdin_writes_a_valid_spec_with_no_braces_in_the_command(lab, monkeypatch):
    assert "{" not in _SPEC_TOML          # the point: nothing the shell guard objects to
    assert _write(lab, monkeypatch, "spec", _SPEC_TOML) == EXIT_OK
    spec = lab[2].read(lab[0], "spec")
    assert spec.instruments == ["US500", "NAS100"] and spec.invented_numbers[0]["value"] == "15:30"
    assert validate_spec(spec) == []


def test_json_on_stdin_still_works(lab, monkeypatch):
    assert _write(lab, monkeypatch, "spec", json.dumps(asdict(good_spec()))) == EXIT_OK
    assert lab[2].read(lab[0], "spec").claim == good_spec().claim


def test_a_toml_document_that_starts_with_a_table_is_not_mistaken_for_json(lab, monkeypatch):
    text = '[budget]\nmax_clusters = 3\n\n[[variants]]\nid = "v1"\naxis = "entry"\nchange = "c"\n' \
           'tests = "t"\ndecision_rule = "r"\n'
    assert _write(lab, monkeypatch, "plan", text) == EXIT_OK
    plan = lab[2].read(lab[0], "plan")
    assert plan.budget["max_clusters"] == 3 and plan.variants[0]["id"] == "v1"


def test_unquoted_toml_dates_and_times_become_strings_so_the_artifact_stays_strict_json(
        lab, monkeypatch):
    text = 'outcome = "x"\nwould_change_my_mind = "y"\nsurprises = []\n[tested]\nat = 2024-01-02\n'
    assert _write(lab, monkeypatch, "lessons", text) == EXIT_OK
    path = lab[2].path(lab[0], "lessons")
    assert json.loads(path.read_text(), parse_constant=lambda c: pytest.fail(c))["tested"][
        "at"] == "2024-01-02"


def test_text_that_is_neither_is_refused_with_a_pointer_to_the_schema(lab, monkeypatch, capsys):
    assert _write(lab, monkeypatch, "spec", "this is = = not valid") == EXIT_ERR
    err = capsys.readouterr().err
    assert "neither JSON nor TOML" in err and "pipeline schema" in err


def test_empty_stdin_still_says_how_to_fix_it(lab, monkeypatch, capsys):
    assert _write(lab, monkeypatch, "spec", "  \n") == EXIT_ERR
    assert "schema" in capsys.readouterr().err


# --- the schema command ---------------------------------------------------------------


@pytest.mark.parametrize("artifact", ["spec", "plan", "validation", "lessons"])
def test_every_template_is_valid_toml_with_no_braces_and_loads_as_its_artifact(artifact):
    text = TEMPLATES[artifact]
    assert "{" not in text and "}" not in text
    obj = artifact_from_dict(artifact, tomllib.loads(text))
    assert obj is not None


def test_the_plan_template_is_a_structurally_valid_plan():
    plan = artifact_from_dict("plan", tomllib.loads(TEMPLATES["plan"]))
    assert validate_plan(plan) == []


def test_schema_prints_the_template(capsys):
    assert main(["pipeline", "schema", "spec"]) == EXIT_OK
    assert capsys.readouterr().out == TEMPLATES["spec"]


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
