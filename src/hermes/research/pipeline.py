"""The state machine, as a pure function of what is on disk.

``next_action(idea, store)`` says which role does what next, from the idea's status and
which artifacts exist. It reads, never writes, so calling it twice changes nothing and a
crashed run resumes by calling it again — the property phase 4's driver relies on.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .artifacts import validate_spec, variants_hash
from .children import read_children
from .code_review import code_state
from .data_check import matches_spec, read_data_check
from .data_fetch import fetched, read_data_fetch
from .dev_flow import read_extensions
from .ideas import lacks_source_link
from .lessons_review import lessons_state
from .spec_review import spec_state
from .thesis import DEFAULT_THESIS_PATH, due
from .violations import ViolationLog
from .window_check import read_data_window, window_current


@dataclass(frozen=True)
class Action:
    role: str                      # researcher | quant | validator | developer | driver | owner
    step: str
    requires: tuple[str, ...] = ()
    produces: tuple[str, ...] = ()

    def to_dict(self) -> dict:
        return {"role": self.role, "step": self.step, "requires": list(self.requires),
                "produces": list(self.produces)}


def _locked(plan: Any) -> bool:
    return bool(plan and plan.review.get("approved") is True
                and plan.locked_hash == variants_hash(plan.variants))


def _sent_back(plan: Any) -> bool:
    """The Validator wrote objections instead of approving: the Quant revises."""
    return bool(plan and not _locked(plan) and plan.review.get("objections"))


def _code_action(idea: Any, plan: Any, store: Any, strategies_dir: Path | str) -> Action | None:
    """What the code needs before the idea may move on: a file, a fix, or a reading."""
    st = code_state(idea, plan, store, strategies_dir)
    if st.missing:
        return Action("quant", "write_strategy", ("spec.json", "plan.json"), ())
    if st.unchecked:                    # run before it is read: a leak is not a matter of opinion
        return Action("driver", "check_lookahead", ("strategy", "data_fetch.json"),
                      ("lookahead.json",))
    if st.leaky:
        return Action("quant", "fix_strategy", ("lookahead.json",), ())
    if st.objected:
        return Action("quant", "fix_strategy", ("code_review.json",), ())
    if st.pending:
        return Action("validator", "review_code", ("spec.json", "strategy"),
                      ("code_review.json",))
    return None


def _forward_declined(approvals: Any, idea_id: str) -> bool:
    """The owner has already said no to a forward test of this idea: do not ask again."""
    return approvals is not None and any(
        a.kind == "forward_test" and a.status == "denied"
        for a in approvals.all(idea=idea_id))


def next_action(idea: Any, store: Any, *, ran_variants: set[str] | None = None,
                strategies_dir: Path | str = "strategies",
                approvals: Any = None) -> Action | None:
    """The next step for ``idea``, or None when nothing is waiting on any role."""
    s = idea.status
    spec = store.read(idea.id, "spec")
    plan = store.read(idea.id, "plan")
    lessons = store.read(idea.id, "lessons")
    validation = store.read(idea.id, "validation")

    if s in ("raw", "literature_done"):
        if spec is None or validate_spec(spec):
            return Action("researcher", "write_spec", (), ("spec.json",))
        if lacks_source_link(idea):                # the same step: it records the source too
            return Action("researcher", "write_spec", ("spec.json",), ("a source link",))
        check = read_data_check(store.root, idea.id)
        if (check is None or check.get("verdict") != "ok"      # re-checked until it is ok
                or not matches_spec(check, spec)):
            return Action("driver", "check_data", ("spec.json",), ("data_check.json",))
        if not matches_spec(read_data_fetch(store.root, idea.id), spec):
            return Action("driver", "fetch_data", ("data_check.json",), ("data_fetch.json",))
        window = read_data_window(store.root, idea.id)
        if not window_current(window, spec):
            return Action("driver", "check_window", ("spec.json", "data_fetch.json"),
                          ("data_window.json",))
        if window and window["verdict"] == "spec_mismatch":
            return Action("researcher", "write_spec", ("data_window.json",), ("spec.json",))
        reviewed = spec_state(spec, store, idea.id)
        if reviewed == "objected":
            return Action("researcher", "write_spec", ("spec_review.json",), ("spec.json",))
        if reviewed == "pending":
            return Action("validator", "review_spec", ("spec.json", "data_window.json"),
                          ("spec_review.json",))
        return Action("researcher", "mark_quantified", ("spec.json",), ())
    if s in ("quantified", "coded"):
        if plan is None or _sent_back(plan):
            return Action("quant", "write_plan", ("spec.json",), ("plan.json",))
        if not _locked(plan):
            return Action("validator", "review_plan", ("plan.json",), ("plan.json",))
        if s == "quantified" and not idea.strategy:
            return Action("quant", "write_strategy", ("spec.json", "plan.json"), ())
        review = _code_action(idea, plan, store, strategies_dir)
        if review is not None:                           # code is read before it is trusted
            return review
        if s == "quantified":
            return Action("quant", "mark_coded", (), ())
        return Action("quant", "mark_testing", ("plan.json",), ())
    if s == "needs_infra":
        exts = read_extensions(store.root, idea.id)
        if exts and exts[-1]["status"] == "merged":
            return Action("driver", "resume_from_infra", ("extension.json",), ())
        return Action("developer", "build_infra", (), ("extension.json",))
    if s == "testing":
        if plan is not None and _sent_back(plan):
            return Action("quant", "write_plan", ("spec.json",), ("plan.json",))
        if plan is not None and not _locked(plan):      # amended: reviewed again before any run
            return Action("validator", "review_plan", ("plan.json",), ("plan.json",))
        planned = [v.get("id") for v in plan.variants] if plan else []
        unrun = [v for v in planned if v not in (ran_variants or set())]
        verdict = validation.verdict if validation else ""
        if verdict == "reject":
            return Action("driver", "reject_idea", ("validation.json",), ())
        if verdict == "ready_for_unlock":
            return Action("driver", "unlock_holdout", ("validation.json",), ("holdout.json",))
        review = _code_action(idea, plan, store, strategies_dir)
        if review is not None and review.step != "write_strategy":   # edited or new since review
            return review
        if unrun and not fetched(store.root, idea.id):      # warm the data before an agent waits on it
            return Action("driver", "fetch_data", ("data_check.json",), ("data_fetch.json",))
        if unrun:
            return Action("quant", "run_variants", ("plan.json",), ("trials.json",))
        if verdict == "continue":
            return Action("quant", "amend_plan", ("validation.json",), ("plan.json",))
        return Action("validator", "validate", ("trials.json",), ("validation.json",))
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


def _trades(ledger: Any, key: str) -> int:
    rec = ledger.load(key)
    return len(rec.trades) if rec else 0


def ran_variants(ledger: Any, idea_id: str) -> set[str]:
    """The planned variants that have a run **with trades**. A variant that ran and never traded
    is not a variant that ran: there is nothing to judge."""
    return {e.meta.variant for e in ledger.entries()
            if e.meta.idea == idea_id and e.meta.variant and _trades(ledger, e.key) > 0}


def variants_without_trades(ledger: Any, idea_id: str) -> list[str]:
    """Variants that were run but never traded (a filter that never fires, a window with no
    data, a bug) — the ones ``ran_variants`` does not count."""
    seen = {e.meta.variant for e in ledger.entries()
            if e.meta.idea == idea_id and e.meta.variant}
    return sorted(seen - ran_variants(ledger, idea_id))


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
        act = next_action(idea, store, ran_variants=ran_variants(ledger, idea.id),
                          strategies_dir=strategies_dir, approvals=approvals)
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
