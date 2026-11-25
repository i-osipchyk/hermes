"""A run names the variant of the idea's loop it executes (``hermes run --idea <id> --variant v<n>``):
the variant the loop is on, from the strategy file the approved proposal named. The variant is
intent, outside the cache key. Seam: ``hermes run``."""

from __future__ import annotations

import pytest

from hermes.cli import EXIT_ERR, EXIT_OK, main
from hermes.research.artifacts import ArtifactStore, Proposal
from hermes.research.ideas import IdeaBook
from hermes.research.ledger import RunLedger
from hermes.research.loop import record_proposal
from tests.artifact_helpers import good_spec
from tests.test_cli import STRATEGY


@pytest.fixture
def lab(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_IDEAS_DIR", str(tmp_path / "ideas"))
    sdir = tmp_path / "strategies"
    sdir.mkdir()
    (sdir / "buyhold.py").write_text(STRATEGY)
    book = IdeaBook(tmp_path / "ideas.json", holdout_dir=tmp_path / "ideas")
    idea = book.add("buy and hold", source="discretionary")
    book.update(idea.id, strategy="buyhold")
    store = ArtifactStore(tmp_path / "ideas")
    store.write(idea.id, "spec", good_spec(), role="researcher")
    return {"common": ["--dir", str(sdir), "--runs-dir", str(tmp_path / "runs"),
                       "--ideas-file", str(tmp_path / "ideas.json")],
            "tmp": tmp_path, "idea": idea.id, "store": store, "sdir": sdir}


def _run(lab, *extra):
    return main(["run", "buyhold", *lab["common"], "--idea", lab["idea"], "--json", "--note", "t",
                 *extra])


def test_a_run_records_the_variant_it_executes(lab, capsys):
    assert _run(lab, "--variant", "v0") == EXIT_OK
    (entry,) = RunLedger(lab["tmp"] / "runs").entries()
    assert entry.meta.variant == "v0"


def test_a_variant_the_loop_is_not_on_is_refused(lab, capsys):
    assert _run(lab, "--variant", "v9") == EXIT_ERR
    err = capsys.readouterr().err
    assert "v9" in err and "v0" in err
    assert RunLedger(lab["tmp"] / "runs").entries() == []


def test_a_variant_needs_an_idea(lab, capsys):
    code = main(["run", "buyhold", *lab["common"], "--variant", "v0", "--json", "--note", "t"])
    assert code == EXIT_ERR and "--idea" in capsys.readouterr().err


def test_a_variant_of_an_idea_with_no_spec_is_refused(lab, capsys):
    code = main(["run", "buyhold", *lab["common"], "--idea", "nospec", "--variant", "v0",
                 "--json", "--note", "t"])
    assert code == EXIT_ERR and "spec" in capsys.readouterr().err


def test_a_later_variant_runs_from_its_own_file_and_the_old_one_is_refused(lab, capsys):
    (lab["sdir"] / "buyhold_v1.py").write_text(STRATEGY)
    record_proposal(lab["store"], lab["idea"], Proposal(
        iteration=1, recommendation="propose", axis="entry", change="c",
        variant_name="buyhold_v1", reading="r", would_count_against="w"), reviewer="v")
    assert _run(lab, "--variant", "v0") == EXIT_ERR                      # the loop moved on
    assert "v1" in capsys.readouterr().err
    code = main(["run", "buyhold_v1", *lab["common"], "--idea", lab["idea"], "--variant", "v1",
                 "--json", "--note", "t"])
    assert code == EXIT_OK
    wrong = main(["run", "buyhold", *lab["common"], "--idea", lab["idea"], "--variant", "v1",
                  "--json", "--note", "t"])
    assert wrong == EXIT_ERR and "buyhold_v1" in capsys.readouterr().err


def test_a_cached_run_gains_the_variant_it_is_now_claimed_for(lab, capsys):
    _run(lab)
    capsys.readouterr()
    _run(lab, "--variant", "v0")
    (entry,) = RunLedger(lab["tmp"] / "runs").entries()
    assert (entry.meta.idea, entry.meta.variant) == (lab["idea"], "v0")


def test_a_diagnostic_may_name_any_variant(lab, capsys):
    assert _run(lab, "--variant", "v7", "--diagnostic") == EXIT_OK
