"""Phase 3 step 6: the context pack — everything one iteration needs to know about an idea,
in one deterministic, size-capped document. Seam: ``build_context`` / ``render_context`` and
``hermes pipeline context``."""

from __future__ import annotations

import json

import pytest

from hermes.cli import EXIT_OK, main
from hermes.research.approvals import ApprovalBook
from hermes.research.artifacts import ArtifactStore, Lessons, Validation
from hermes.research.context import build_context, render_context
from hermes.research.ideas import IdeaBook
from hermes.research.ledger import RunLedger
from hermes.research.reads import ReadsLog
from hermes.research.thesis import ensure_template
from hermes.research.trials import TrialRegistry
from tests.artifact_helpers import good_spec
from tests.test_trials import _returns, _save, _trades


@pytest.fixture
def lab(tmp_path):
    book = IdeaBook(tmp_path / "ideas.json", holdout_dir=tmp_path / "ideas")
    store = ArtifactStore(book.ideas_dir)
    ledger = RunLedger(tmp_path / "runs")
    reads = ReadsLog(book.ideas_dir)
    thesis = tmp_path / "thesis.md"
    ensure_template(thesis)
    thesis.write_text(thesis.read_text().replace(
        "## Survived\n", "## Survived\n- gold orb survived the holdout (gold)\n- bonds carry (rates)\n"))

    parent = book.add("parent idea", tags=["gold"])
    book.update(parent.id, status="rejected", verdict="no edge", failure={
        "kind": "no_edge", "assumption": "range breaks continue"})
    store.write(parent.id, "lessons", Lessons(outcome="rejected", would_change_my_mind="L2 data",
                                              surprises=["costs ate it"]), role="researcher")
    idea = book.add("child idea", tags=["gold"], parent=parent.id)
    store.write(idea.id, "spec", good_spec(), role="researcher")
    for n, variant in enumerate(("v1", None)):
        key = f"{idea.id}-{n}"
        _save(ledger, key, _returns(n + 1), _trades([n + 1, n + 20]), idea=idea.id, minute=n)
        if variant:
            ledger.attribute(key, idea.id, "trial", variant)
    store.write(idea.id, "validation", Validation(verdict="continue", evidence="insufficient"),
                role="validator")
    approvals = ApprovalBook(tmp_path / "approvals.json", book)
    return dict(book=book, store=store, ledger=ledger, reads=reads, thesis_path=thesis,
                approvals=approvals, registry=TrialRegistry(ledger, book, reads), idea=idea,
                parent=parent, tmp=tmp_path)


def _build(lab, idea=None):
    return build_context((idea or lab["idea"]).id, **{
        k: lab[k] for k in ("book", "store", "ledger", "registry", "approvals", "reads",
                            "thesis_path")})


def test_the_pack_has_every_section_the_iteration_needs(lab):
    ctx = _build(lab)
    assert list(ctx) == ["idea", "spec", "data", "axes", "spec_reviews",
                         "lessons_reviews", "code_review",
                         "code_state",
                         "lookahead",
                         "trials", "validation", "holdout", "lessons", "approvals", "thesis"]
    assert ctx["idea"]["title"] == "child idea" and ctx["idea"]["parent"] == lab["parent"].id
    assert ctx["spec"]["falsifier"]
    assert ctx["validation"]["verdict"] == "continue"
    assert ctx["holdout"] == {"state": "none"}


def test_the_pack_names_the_axes_a_spec_may_open_and_the_one_that_is_always_fixed(lab):
    axes = _build(lab)["axes"]
    assert "entry" in axes["choose_from"] and axes["always_fixed"] == ["instrument"]


def test_there_is_no_plan_in_the_pack(lab):
    ctx = _build(lab)
    assert "plan" not in ctx and "plan_reviews" not in ctx and "loop" not in ctx


def test_once_a_variant_is_measured_the_loop_is_in_the_pack_with_each_variants_runs(lab):
    from hermes.research.artifacts import Measurements
    lab["store"].write(lab["idea"].id, "measurements", Measurements(iteration=0, variant="s1"),
                       role="driver")
    lab["book"].update(lab["idea"].id, strategy="s1")
    ctx = _build(lab)
    assert ctx["measurements"]["variant"] == "s1"
    loop = ctx["loop"]
    assert loop["iteration"] == 0 and loop["capacity_left"] == 4
    assert loop["open_axes"] == ["entry", "regime_filter"] and loop["axes_used"] == {}
    (v0,) = loop["variants"]
    assert (v0["id"], v0["axis"], v0["strategy"]) == ("v0", "baseline", "s1")


def test_trial_clusters_come_with_their_counts_and_where_they_came_from(lab):
    trials = _build(lab)["trials"]
    assert trials["own"] == 2 and trials["n_eff"] >= 2
    assert trials["clusters"] and trials["clusters"][0]["representative"]
    assert trials["inherited_from"] == {}


def test_lessons_of_the_parent_and_of_informing_ideas_are_included(lab):
    other = lab["book"].add("other")
    lab["book"].update(other.id, status="rejected", verdict="v",
                       failure={"kind": "overfit", "assumption": "a"})
    lab["store"].write(other.id, "lessons", Lessons(outcome="overfit"), role="researcher")
    lab["book"].update(lab["idea"].id, informed_by=[other.id])

    lessons = {row["idea"]: row for row in _build(lab)["lessons"]}

    assert set(lessons) == {lab["parent"].id, other.id}
    assert lessons[lab["parent"].id]["would_change_my_mind"] == "L2 data"


def test_the_thesis_excerpt_follows_the_ideas_tags(lab):
    excerpt = _build(lab)["thesis"]
    assert "gold orb" in excerpt and "bonds carry" not in excerpt


def test_open_approvals_for_the_idea_are_listed(lab):
    lab["book"].update(lab["idea"].id, status="coded") if False else None
    idea = lab["book"].add("waiting")
    a = lab["approvals"].park(idea.id, "other", "q?", "r")
    assert [x["id"] for x in _build(lab, idea)["approvals"]] == [a.id]


def test_the_render_is_deterministic_and_capped(lab):
    ctx = _build(lab)
    a, b = render_context(ctx, max_chars=100_000), render_context(_build(lab), max_chars=100_000)
    assert a == b and "child idea" in a
    small = render_context(ctx, max_chars=600)
    assert len(small) <= 600 and "truncated" in small
    assert "child idea" in small          # the most important sections survive the cap


# --- the CLI -------------------------------------------------------------------


def _argv(lab):
    t = lab["tmp"]
    return ["--ideas-file", str(t / "ideas.json"), "--runs-dir", str(t / "runs"),
            "--ideas-dir", str(t / "ideas"), "--approvals-file", str(t / "approvals.json"),
            "--thesis-file", str(lab["thesis_path"])]


def test_hermes_pipeline_context_prints_the_pack(lab, capsys, monkeypatch):
    monkeypatch.setenv("HERMES_IDEAS_DIR", str(lab["tmp"] / "ideas"))
    assert main(["pipeline", "context", lab["idea"].id, *_argv(lab), "--json"]) == EXIT_OK
    d = json.loads(capsys.readouterr().out)
    assert d["idea"]["title"] == "child idea" and "spec" in d


def test_reading_another_ideas_context_is_logged_as_a_read_of_that_idea(lab, capsys, monkeypatch):
    monkeypatch.setenv("HERMES_IDEAS_DIR", str(lab["tmp"] / "ideas"))
    monkeypatch.setenv("HERMES_IDEA", lab["parent"].id)
    main(["pipeline", "context", lab["idea"].id, *_argv(lab), "--json"])
    (read,) = lab["reads"].read(lab["parent"].id)
    assert (read["command"], read["target_idea"], read["kind"]) == (
        "pipeline context", lab["idea"].id, "targeted")


def test_max_chars_applies_to_the_text_output(lab, capsys):
    assert main(["pipeline", "context", lab["idea"].id, *_argv(lab), "--max-chars", "500"]) == EXIT_OK
    assert len(capsys.readouterr().out.rstrip("\n")) <= 500


def test_the_pack_carries_the_costs_summary_in_the_validation_section(lab):
    summary = {"gross_bp_per_trade": 25.0, "net_bp_per_trade": -12.5}
    lab["store"].write(lab["idea"].id, "validation",
                       Validation(verdict="continue", evidence="insufficient",
                                  costs_summary=summary), role="validator")
    assert _build(lab)["validation"]["costs_summary"] == summary


def test_a_later_variant_comes_with_its_diff_against_the_last_approved_one(lab):
    from hermes.research.artifacts import Proposal
    from hermes.research.loop import record_proposal
    sdir = lab["tmp"] / "strategies"
    sdir.mkdir()
    (sdir / "base.py").write_text("x = 1\n")
    (sdir / "base_v1.py").write_text("x = 1\ny = 2\n")
    lab["book"].update(lab["idea"].id, strategy="base")
    args = {k: lab[k] for k in ("book", "store", "ledger", "registry", "approvals", "reads",
                                "thesis_path")}
    assert "variant_diff" not in build_context(lab["idea"].id, strategies_dir=sdir, **args)
    record_proposal(lab["store"], lab["idea"].id,
                    Proposal(iteration=1, recommendation="propose", axis="entry", change="c",
                             variant_name="base_v1", reading="r", would_count_against="w"),
                    reviewer="validator")
    d = build_context(lab["idea"].id, strategies_dir=sdir, **args)["variant_diff"]
    assert (d["variant"], d["base"]) == ("base_v1", "base") and "+y = 2" in d["diff"]


def test_a_retracted_crash_is_not_listed_as_something_to_fix(lab):
    """A retraction is an approving entry with no objection: reading ``objections[0]`` of it
    crashed ``hermes pipeline context`` and stopped a live run."""
    from hermes.research.loop import retract_run_error
    from hermes.research.reviews import ReviewLog

    idea = lab["idea"]
    log = ReviewLog(lab["store"].root, idea.id)
    log.append("run_error", subject="h1", approved=False, objections=["KeyError: 'close'"],
               reviewer="hermes", iteration=0, strategy="s1")
    log.append("run_error", subject="h2", approved=False, objections=["driver bug"],
               reviewer="hermes", iteration=0, strategy="s2")
    retract_run_error(log, subject="h2", iteration=0, strategy="s2", reason="not the strategy")

    ctx = _build(lab)

    assert [e["error"] for e in ctx["run_errors"]] == ["KeyError: 'close'"]
