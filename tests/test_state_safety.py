"""State the pipeline cannot afford to lose or corrupt. Found by reading the code, not by a
failure: `ideas.json` (the one artifact that is neither code nor cache) was written with a plain
write_text, so a kill mid-write could erase the backlog; every update was an unlocked
read-modify-write, so two processes lost each other's changes; and nothing stopped two drivers
running one idea."""

import json
import multiprocessing as mp
import os

import pytest

from hermes.research.approvals import ApprovalBook
from hermes.research.ideas import IdeaBook
from hermes.research.locking import LockHeld, atomic_write_text, file_lock
from tests.pipeline_helpers import Project

# --- atomic writes -------------------------------------------------------------------------


def test_a_write_that_dies_before_the_rename_leaves_the_old_file_intact(tmp_path, monkeypatch):
    path = tmp_path / "ideas.json"
    path.write_text('["the whole backlog"]')

    def die(src, dst):
        raise OSError("killed between the write and the rename")

    monkeypatch.setattr(os, "replace", die)
    with pytest.raises(OSError):
        atomic_write_text(path, '["half of a new one')

    assert path.read_text() == '["the whole backlog"]'
    assert not [p for p in tmp_path.iterdir() if p.name != "ideas.json"], "temp file left behind"


def test_the_backlog_is_saved_through_the_atomic_path(tmp_path, monkeypatch):
    book = IdeaBook(tmp_path / "ideas.json", holdout_dir=tmp_path / "ideas")
    book.add("first", source="discretionary")
    monkeypatch.setattr(os, "replace", lambda s, d: (_ for _ in ()).throw(OSError("killed")))
    with pytest.raises(OSError):
        book.add("second", source="discretionary")
    monkeypatch.undo()
    assert [i.title for i in IdeaBook(tmp_path / "ideas.json").all()] == ["first"]


# --- locks ---------------------------------------------------------------------------------


def test_a_second_non_blocking_lock_is_refused_and_says_who_holds_it(tmp_path):
    path = tmp_path / "x.lock"
    with file_lock(path, note="pid 4242"):
        with pytest.raises(LockHeld) as e:
            with file_lock(path, blocking=False):
                pass
        assert "pid 4242" in str(e.value)
    with file_lock(path, blocking=False):          # released: free again
        pass


def _adder(args):
    path, tag, n = args
    book = IdeaBook(path, holdout_dir=path.parent / "ideas")
    for i in range(n):
        book.add(f"{tag}-{i}", source="discretionary")


def test_concurrent_processes_adding_ideas_do_not_lose_each_others_writes(tmp_path):
    path = tmp_path / "ideas.json"
    jobs = [(path, f"p{k}", 12) for k in range(4)]
    with mp.get_context("spawn").Pool(4) as pool:
        pool.map(_adder, jobs)
    titles = {i.title for i in IdeaBook(path).all()}
    assert len(titles) == 48, f"lost {48 - len(titles)} ideas to a race"


def _parker(args):
    path, ideas_path, idea = args
    book = IdeaBook(ideas_path, holdout_dir=ideas_path.parent / "ideas")
    ApprovalBook(path, book).park(idea, "other", "q", "r")


def test_concurrent_approvals_are_all_kept(tmp_path):
    ideas_path = tmp_path / "ideas.json"
    book = IdeaBook(ideas_path, holdout_dir=tmp_path / "ideas")
    ids = [book.add(f"i{k}", source="discretionary").id for k in range(6)]
    with mp.get_context("spawn").Pool(3) as pool:
        pool.map(_parker, [(tmp_path / "approvals.json", ideas_path, i) for i in ids])
    assert len(ApprovalBook(tmp_path / "approvals.json", book).all()) == 6
    assert all(i.status == "awaiting_approval" for i in IdeaBook(ideas_path).all())


# --- one driver per idea -------------------------------------------------------------------


def test_a_second_driver_on_the_same_idea_is_refused_not_raced(tmp_path):
    proj = Project(tmp_path)
    idea = proj.idea()
    with file_lock(proj.cfg.ideas_dir / idea / ".driver.lock", note="pid 99"):
        summary = proj.driver.run(idea)
    assert summary.stopped == "locked" and summary.exit_code == 2
    assert "pid 99" in summary.detail and proj.runner.calls == []
    assert proj.driver.run(idea, max_steps=1).stopped != "locked"        # free again


def test_a_dry_run_does_not_need_the_lock(tmp_path):
    proj = Project(tmp_path)
    idea = proj.idea()
    with file_lock(proj.cfg.ideas_dir / idea / ".driver.lock"):
        assert proj.driver.run(idea, dry_run=True).stopped == "dry_run"


def test_the_driver_releases_its_lock_when_a_step_raises(tmp_path):
    proj = Project(tmp_path)
    idea = proj.idea()
    proj.runner.scripts[("researcher", "write_spec")] = lambda i, p: (_ for _ in ()).throw(
        KeyboardInterrupt())
    with pytest.raises(KeyboardInterrupt):
        proj.driver.run(idea)
    with file_lock(proj.cfg.ideas_dir / idea / ".driver.lock", blocking=False):
        pass


def test_the_state_files_are_still_strict_json(tmp_path):
    proj = Project(tmp_path)
    idea = proj.idea()
    proj.driver.run(idea, max_steps=3)
    json.loads((tmp_path / "ideas.json").read_text())
