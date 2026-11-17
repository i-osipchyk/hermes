"""`.env` is read by the CLI without python-dotenv. The package is a dev extra, and `uv sync --extra X`
is exact — it silently removes the extras you did not name — so a venv without it is ordinary.
Before this, the account id in `.env` was ignored and a data check reported it missing."""

import os
import sys

import pytest

from hermes.cli import _load_env


@pytest.fixture
def no_dotenv(monkeypatch):
    monkeypatch.setitem(sys.modules, "dotenv", None)          # `import dotenv` -> ImportError


def _env(tmp_path, text):
    (tmp_path / ".env").write_text(text)


def test_values_are_read_from_the_env_file_in_the_working_directory(tmp_path, monkeypatch,
                                                                    no_dotenv):
    _env(tmp_path, "CTRADER_ACCOUNT_ID=12345\nTIINGO_API_KEY='abc def'\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("CTRADER_ACCOUNT_ID", raising=False)
    monkeypatch.delenv("TIINGO_API_KEY", raising=False)

    _load_env()

    assert os.environ["CTRADER_ACCOUNT_ID"] == "12345"
    assert os.environ["TIINGO_API_KEY"] == "abc def"


def test_a_real_environment_variable_wins_over_the_file(tmp_path, monkeypatch, no_dotenv):
    _env(tmp_path, "CTRADER_ACCOUNT_ID=from_file\n")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("CTRADER_ACCOUNT_ID", "from_shell")
    _load_env()
    assert os.environ["CTRADER_ACCOUNT_ID"] == "from_shell"


def test_comments_blanks_export_and_quotes_are_handled(tmp_path, monkeypatch, no_dotenv):
    _env(tmp_path, '# a comment\n\nexport A_KEY="quoted"\nB_KEY=plain # trailing\nnot a line\n')
    monkeypatch.chdir(tmp_path)
    for k in ("A_KEY", "B_KEY"):
        monkeypatch.delenv(k, raising=False)
    _load_env()
    assert os.environ["A_KEY"] == "quoted"
    assert os.environ["B_KEY"] == "plain"


def test_the_file_is_found_from_a_subdirectory(tmp_path, monkeypatch, no_dotenv):
    _env(tmp_path, "FROM_PARENT=yes\n")
    sub = tmp_path / "a" / "b"
    sub.mkdir(parents=True)
    monkeypatch.chdir(sub)
    monkeypatch.delenv("FROM_PARENT", raising=False)
    _load_env()
    assert os.environ["FROM_PARENT"] == "yes"


def test_no_file_is_not_an_error(tmp_path, monkeypatch, no_dotenv):
    monkeypatch.chdir(tmp_path)
    _load_env()
