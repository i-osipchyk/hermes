"""The state machine, as a pure function of what is on disk.

``next_action(idea, store)`` says which role does what next, from the idea's status and
which artifacts exist. It reads, never writes, so calling it twice changes nothing and a
crashed run resumes by calling it again — the property phase 4's driver relies on.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .artifacts import validate_spec
from .children import read_children
from .code_review import find_strategy
from .data_fetch import fetched, read_data_report, report_current
from .dev_flow import read_extensions
from .ideas import lacks_source_link
from .instruments import REPORT as INSTRUMENTS_REPORT
from .instruments import is_current, read_report
from .ledger import strategy_hash
from .lessons_review import lessons_state
from .loop import loop_state
from .spec_review import spec_state
from .thesis import DEFAULT_THESIS_PATH, due
from .violations import ViolationLog


@dataclass(frozen=True)
class Action:
    role: str                      # researcher | quant | validator | developer | driver | owner
    step: str
    requires: tuple[str, ...] = ()
    produces: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {"role": self.role, "step": self.step, "requires": list(self.requires),
                "produces": list(self.produces)}


def _unlock_approved(approvals: Any, idea_id: str, candidate_run: str) -> bool:
    """The owner has approved spending the holdout look on exactly this candidate run (ADR-0024)."""
    return approvals is not None and any(
        a.kind == "holdout_unlock" and a.status == "approved"
        and (a.digest or {}).get("candidate_run") == candidate_run
        for a in approvals.all(idea=idea_id))


def _unlock_action(idea: Any, spec: Any, store: Any, approvals: Any) -> Action:
    """``ready_for_unlock``: the spec's other instruments are run, then the owner is asked, and
    only an approved ask spends the look. Nothing here unlocks on a role's word."""
    candidate = store.read(idea.id, "validation").candidate_run
    if len({i for i in spec.instruments if i.strip()}) > 1 and not is_current(
            read_report(store.root, idea.id), candidate, []):
        return Action("driver", "run_instruments", ("validation.json", "spec.json"),
                      (INSTRUMENTS_REPORT,))
    if _unlock_approved(approvals, idea.id, candidate):
        return Action("driver", "unlock_holdout", ("validation.json",), ("holdout.json",))
    return Action("driver", "request_holdout_unlock", ("validation.json",),
                  ("a holdout_unlock approval",))


def _loop_action(idea: Any, spec: Any, store: Any, strategies_dir: Path | str,
                 approvals: Any = None) -> Action | None:
    """The variant loop (``loop.py``): write, check for look-ahead, read, run and measure, reflect,
    rule. The status only follows along: ``quantified`` and ``coded`` become ``testing`` once the
    first variant has been checked and read."""
    def file_hash(name: str) -> str | None:
        path = find_strategy(strategies_dir, name)
        return strategy_hash(path) if path else None

    st = loop_state(idea, spec, store, file_hash=file_hash)
    phase = st.phase
    if phase == "write_variant":
        return Action("quant", "write_variant",
                      ("spec.json", "proposal.json") if st.iteration else ("spec.json",), ())
    if phase == "check_lookahead":      # run before it is read: a leak is not a matter of opinion
        return Action("driver", "check_lookahead", ("strategy", "data_report.json"),
                      ("reviews.jsonl",))
    if phase == "fix_variant":
        return Action("quant", "fix_variant", ("reviews.jsonl",), ())
    if phase == "review_code":
        return Action("validator", "review_code", ("spec.json", "strategy"), ("reviews.jsonl",))
    if idea.status == "quantified":
        return Action("quant", "mark_coded", (), ())
    if idea.status == "coded":
        return Action("quant", "mark_testing", (), ())
    if phase == "run_and_measure":
        if not fetched(store.root, idea.id):    # warm the data before a run waits on it
            return Action("driver", "fetch_data", ("spec.json",), ("data_report.json",))
        return Action("driver", "run_and_measure", ("strategy",), ("measurements.json",))
    if phase == "reflect_iteration":
        return Action("quant", "reflect_iteration", ("measurements.json",), ("proposal.json",))
    if phase == "review_iteration":
        return Action("validator", "review_iteration", ("measurements.json", "proposal.json"),
                      ("validation.json",))
    verdict = store.read(idea.id, "validation").verdict       # phase done
    if verdict == "reject":
        return Action("driver", "reject_idea", ("validation.json",), ())
    return _unlock_action(idea, spec, store, approvals)


def _forward_declined(approvals: Any, idea_id: str) -> bool:
    """The owner has already said no to a forward test of this idea: do not ask again."""
    return approvals is not None and any(
        a.kind == "forward_test" and a.status == "denied"
        for a in approvals.all(idea=idea_id))


def next_action(idea: Any, store: Any, *, strategies_dir: Path | str = "strategies",
                approvals: Any = None) -> Action | None:
    """The next step for ``idea``, or None when nothing is waiting on any role."""
    s = idea.status
    spec = store.read(idea.id, "spec")
    lessons = store.read(idea.id, "lessons")

    if s in ("raw", "literature_done"):
        if spec is None or validate_spec(spec):
            return Action("researcher", "write_spec", (), ("spec.json",))
        if lacks_source_link(idea):                # the same step: it records the source too
            return Action("researcher", "write_spec", ("spec.json",), ("a source link",))
        reviewed = spec_state(spec, store, idea.id)     # the sources are reviewed with the rules
        if reviewed == "objected":
            return Action("researcher", "write_spec", ("reviews.jsonl",), ("spec.json",))
        if reviewed == "pending":
            return Action("validator", "review_spec", ("spec.json",), ("reviews.jsonl",))
        report = read_data_report(store.root, idea.id)
        if (not report_current(report, spec)       # fetched again unless it ended well or is the
                or report["verdict"] in ("owner_action", "fetch_failed")):      # spec's to fix
            return Action("driver", "fetch_data", ("spec.json",), ("data_report.json",))
        if report["verdict"] == "spec_mismatch":
            return Action("researcher", "write_spec", ("data_report.json",), ("spec.json",))
        return Action("researcher", "mark_quantified", ("spec.json",), ())
    if s in ("quantified", "coded", "testing"):
        if spec is None:
            return Action("researcher", "write_spec", (), ("spec.json",))
        return _loop_action(idea, spec, store, strategies_dir, approvals)
    if s == "needs_infra":
        exts = read_extensions(store.root, idea.id)
        if exts and exts[-1]["status"] == "merged":
            return Action("driver", "resume_from_infra", ("extension.json",), ())
        return Action("developer", "build_infra", (), ("extension.json",))
    if s == "awaiting_approval":
        return Action("owner", "answer_approval", (), ())
    if s in ("validated", "rejected"):
        if lessons is None:
            return Action("researcher", "reflect", (), ("lessons.json",))
        reviewed = lessons_state(lessons, store, idea.id)    # read against the numbers first
        if reviewed == "objected":
            return Action("researcher", "reflect", ("lessons_review.json",), ("lessons.json",))
        if reviewed == "pending":
            return Action("validator", "review_lessons", ("lessons.json", "validation.json"),
                          ("lessons_review.json",))
        if read_children(store.root, idea.id) is None:       # what it proposed becomes backlog
            return Action("driver", "spawn_children", ("lessons.json",), ("children.json",))
        if s == "validated" and not _forward_declined(approvals, idea.id):
            return Action("driver", "request_forward_test", ("lessons.json",),
                          ("a forward_test approval",))
    return None


def status_report(book: Any, store: Any, approvals: Any, ledger: Any,
                  thesis_path: Path = DEFAULT_THESIS_PATH,
                  strategies_dir: Path | str = "strategies") -> dict:
    """The backlog by status, what waits on the owner, what needs reflecting, the thesis, and
    each open idea's next action."""
    ideas = book.all()
    decided = ("validated", "rejected", "ready_to_forward_test")
    open_rows = []
    for idea in sorted(ideas, key=lambda i: (i.priority is None, i.priority or 0,
                                             i.created_at or "", i.id)):
        if not idea.is_open and idea.status != "validated":
            continue
        act = next_action(idea, store, strategies_dir=strategies_dir, approvals=approvals)
        if act is not None:
            open_rows.append({"idea": idea.id, "title": idea.title, "status": idea.status,
                              "next_action": act.to_dict(),
                              "violations": ViolationLog(store.root).count(idea.id)})
    return {
        "by_status": book.pipeline(),
        "pending_approvals": [
            {"id": a.id, "idea": a.idea, "kind": a.kind, "question": a.question,
             "recommendation": a.recommendation}
            for a in approvals.all(pending_only=True)],
        "awaiting_reflection": [i.id for i in ideas if i.status in decided
                                and store.read(i.id, "lessons") is None],
        "thesis_due": due(book, store, thesis_path),
        "open": open_rows,
    }
