"""The inbox: how an agent hands an artifact to Hermes (docs/agent-changes-plan.md §10).

An agent writes JSON with the ``Write`` tool into ``research/ideas/<id>/inbox/`` and never to
the artifact's real path, so the store's lock, ownership and plan rules still apply when Hermes
commits it. One table says which (role, step) may write which file; the path gate and the commit
hook both read it. The hooks are guards against accidents, not a sandbox (ADR-0012)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any

INBOX = "inbox"


@dataclass(frozen=True)
class InboxSpec:
    file: str          # the one file the step writes, inside the idea's inbox
    artifact: str      # what Hermes commits it as


_TABLE: dict[tuple[str, str], InboxSpec] = {
    ("researcher", "write_spec"): InboxSpec("spec.json", "spec"),
    ("researcher", "reflect"): InboxSpec("lessons.json", "lessons"),
    ("quant", "write_plan"): InboxSpec("plan.json", "plan"),
    ("quant", "amend_plan"): InboxSpec("plan.json", "plan"),
    ("validator", "review_plan"): InboxSpec("plan_review.json", "plan_review"),
    ("validator", "review_spec"): InboxSpec("spec_review.json", "spec_review"),
    ("validator", "review_lessons"): InboxSpec("lessons_review.json", "lessons_review"),
    ("validator", "review_code"): InboxSpec("code_review.json", "code_review"),
    ("validator", "validate"): InboxSpec("validation.json", "validation"),
    ("quant", "reflect_iteration"): InboxSpec("proposal.json", "proposal"),
    ("validator", "review_iteration"): InboxSpec("iteration_review.json", "iteration_review"),
}
UNGATED_ROLES = ("developer",)       # works in its own worktree
ROLES = ("researcher", "quant", "validator", "developer", "mechanical")


def spec_for(role: str, step: str) -> InboxSpec | None:
    return _TABLE.get((role, step))


def inbox_dir(ideas_dir: Path | str, idea_id: str) -> Path:
    return Path(ideas_dir) / idea_id / INBOX


def clear(ideas_dir: Path | str, idea_id: str) -> None:
    """Empty the idea's inbox: a file left by an earlier session must not be committed as if
    this step had written it."""
    d = inbox_dir(ideas_dir, idea_id)
    if d.is_dir():
        for f in d.iterdir():
            if f.is_file():
                f.unlink()


def check_path(role: str, step: str, idea_id: str, file_path: Path | str, *,
               ideas_dir: Path | str, strategies_dir: Path | str = "strategies") -> str | None:
    """None if the role may write this path in this step, else the reason it may not."""
    if role in UNGATED_ROLES:
        return None
    if role not in ROLES:
        return f"unknown role {role!r}"
    path = Path(file_path).resolve()
    if role == "quant" and path.is_relative_to(Path(strategies_dir).resolve()):
        return None
    spec = spec_for(role, step)
    if spec is None:
        return (f"role {role!r} may not write {file_path} in step {step!r}"
                + (" (the Quant writes strategies/ only)" if role == "quant" else ""))
    allowed = inbox_dir(ideas_dir, idea_id) / spec.file
    if path == allowed.resolve():
        return None
    return (f"{file_path} is not yours to write in step {step!r}: write {allowed} "
            f"(the Write tool, JSON)")


def is_inbox_file(file_path: Path | str, idea_id: str, ideas_dir: Path | str) -> bool:
    return Path(file_path).resolve().parent == inbox_dir(ideas_dir, idea_id).resolve()


@dataclass
class Context:
    """What a commit needs besides the file: the store and the idea's surroundings."""

    store: Any
    book: Any
    ledger: Any
    strategies_dir: Path | str


def _spec(idea_id: str, data: dict, role: str, step: str, c: Context) -> list[str]:
    from .artifacts import artifact_from_dict, validate_spec

    art = artifact_from_dict("spec", data)
    return validate_spec(art) or _write(c, idea_id, "spec", art, role)


def _lessons(idea_id: str, data: dict, role: str, step: str, c: Context) -> list[str]:
    from .artifacts import artifact_from_dict, validate_lessons

    art = artifact_from_dict("lessons", data)
    problems = validate_lessons(
        art, idea_status=c.book.get(idea_id).status,
        has_runs=any(e.meta.idea == idea_id for e in c.ledger.entries()))
    return problems or _write(c, idea_id, "lessons", art, role)


def _plan(idea_id: str, data: dict, role: str, step: str, c: Context) -> list[str]:
    from .artifacts import artifact_from_dict, validate_plan

    art = artifact_from_dict("plan", data)
    problems = validate_plan(art)
    if problems:
        return problems
    if step == "amend_plan":
        try:
            c.store.amend_plan(idea_id, art, role=role)
        except (ValueError, PermissionError) as e:
            return [str(e)]
        return []
    return _write(c, idea_id, "plan", art, role)


def _plan_review(idea_id: str, data: dict, role: str, step: str, c: Context) -> list[str]:
    """``{approved, objections, reviewer}``: approve (lock the variants) or send the plan back."""
    from dataclasses import replace

    approved, objections = data.get("approved"), data.get("objections") or []
    if not isinstance(approved, bool):
        return ["approved must be true or false"]
    if approved and objections:
        return ["an approval carries no objections: approve, or object, not both"]
    if not approved and not objections:
        return ["a review that does not approve needs at least one objection"]
    plan = c.store.read(idea_id, "plan")
    if plan is None:
        return ["there is no plan.json to review"]
    reviewer = str(data.get("reviewer") or role)
    try:
        if approved:
            c.store.approve_plan(idea_id, reviewer=reviewer, role=role)
        else:
            sent_back = replace(plan, review={"approved": False, "objections": list(objections),
                                              "reviewer": reviewer})
            c.store.write(idea_id, "plan", sent_back, role=role)
    except (ValueError, PermissionError) as e:
        return [str(e)]
    return []


def _spec_review(idea_id: str, data: dict, role: str, step: str, c: Context) -> list[str]:
    """``{approved, objections, reviewer}``: the spec as it is right now."""
    from .spec_review import record_spec_review

    approved = data.get("approved")
    if not isinstance(approved, bool):
        return ["approved must be true or false"]
    try:
        record_spec_review(c.store, idea_id, approved=approved,
                           objections=list(data.get("objections") or []),
                           reviewer=str(data.get("reviewer") or role), role=role)
    except (ValueError, PermissionError) as e:
        return [str(e)]
    return []


def _lessons_review(idea_id: str, data: dict, role: str, step: str, c: Context) -> list[str]:
    """``{approved, objections, children, reviewer}``: the lessons as they are right now."""
    from .lessons_review import record_lessons_review

    approved = data.get("approved")
    if not isinstance(approved, bool):
        return ["approved must be true or false"]
    try:
        record_lessons_review(c.store, idea_id, approved=approved,
                              objections=list(data.get("objections") or []),
                              children=list(data.get("children") or []),
                              reviewer=str(data.get("reviewer") or role), role=role)
    except (ValueError, PermissionError) as e:
        return [str(e)]
    return []


def _code_review(idea_id: str, data: dict, role: str, step: str, c: Context) -> list[str]:
    """``{strategy, approved, objections, reviewer}``: one file, as it is right now."""
    from .code_review import record_review
    from .loop import current_iteration, loop_variants
    from .reviews import ReviewLog

    iteration = current_iteration(ReviewLog(c.store.root, idea_id))
    variants = loop_variants(c.store, idea_id)       # the file the loop is on, if past v0
    name = str(data.get("strategy") or (variants[-1] if variants else c.book.get(idea_id).strategy)
               or "")
    if not name:
        return ["strategy is missing (the file stem; the idea names none)"]
    approved = data.get("approved")
    if not isinstance(approved, bool):
        return ["approved must be true or false"]
    try:
        record_review(c.store, idea_id, name, c.strategies_dir, approved=approved,
                      objections=list(data.get("objections") or []),
                      reviewer=str(data.get("reviewer") or role), role=role,
                      iteration=iteration)
    except (ValueError, PermissionError) as e:
        return [str(e)]
    return []


def _validation(idea_id: str, data: dict, role: str, step: str, c: Context) -> list[str]:
    from .artifacts import artifact_from_dict, validate_validation

    art = artifact_from_dict("validation", data)
    return validate_validation(art) or _write(c, idea_id, "validation", art, role)


def _proposal(idea_id: str, data: dict, role: str, step: str, c: Context) -> list[str]:
    """The Quant's recommendation for the next variant, checked against the spec and the axes
    already spent. ``iteration`` must be the next one."""
    from .artifacts import artifact_from_dict, validate_proposal
    from .loop import axes_used, current_iteration, loop_variants
    from .reviews import open_log

    art = artifact_from_dict("proposal", data)
    spec = c.store.read(idea_id, "spec")
    if spec is None:
        return ["there is no spec.json: the axes a variant may change are declared there"]
    log = open_log(c.store.root, idea_id)
    nxt = current_iteration(log) + 1
    if art.iteration != nxt:
        return [f"the next variant is v{nxt}: iteration must be {nxt}, not {art.iteration}"]
    taken = {c.book.get(idea_id).strategy, *loop_variants(c.store, idea_id)}
    return validate_proposal(art, spec, axes_used(log), used_names=taken) \
        or _write(c, idea_id, "proposal", art, role)


def _iteration_review(idea_id: str, data: dict, role: str, step: str, c: Context) -> list[str]:
    """``{verdict, rationale, override_reason, failure, objections}``: the Validator's ruling on
    the numbers of the last variant. ``continue`` is also the approval of the Quant's proposal,
    which Hermes records (axis and variant included) in the review log; it is refused when there
    is no proposal to approve, the Quant said stop, or no open axis has capacity left."""
    from dataclasses import replace

    from .artifacts import validate_proposal, validate_validation
    from .loop import axes_used, capacity_left, current_iteration, loop_variants, record_proposal
    from .reviews import open_log

    current = c.store.read(idea_id, "validation")
    if current is None:
        return ["there is no validation.json: run_and_measure fills the computed half first"]
    art = replace(current, verdict=str(data.get("verdict") or ""),
                  rationale=str(data.get("rationale") or ""),
                  override_reason=str(data.get("override_reason") or ""),
                  failure=data.get("failure") or None,
                  objections=list(data.get("objections") or []))
    problems = validate_validation(art) or c.store.check_validation(idea_id, art)
    if problems:
        return problems
    proposal = None
    if art.verdict == "continue":
        log, spec = open_log(c.store.root, idea_id), c.store.read(idea_id, "spec")
        used, nxt = axes_used(log), current_iteration(log) + 1
        if capacity_left(spec, used) == 0:
            return ["no open axis has capacity left, so there is no next variant to approve: "
                    "rule reject or ready_for_unlock"]
        proposal = c.store.read(idea_id, "proposal")
        if proposal is None or proposal.iteration != nxt:
            return [f"there is no proposal for v{nxt} to approve: continue means approving the "
                    "Quant's proposal"]
        if proposal.recommendation != "propose":
            return ["the Quant recommended stop, so there is no variant to approve: rule reject "
                    "or ready_for_unlock"]
        taken = {c.book.get(idea_id).strategy, *loop_variants(c.store, idea_id)}
        problems = validate_proposal(proposal, spec, used, used_names=taken)
        if problems:
            return [f"the proposal cannot be approved: {p}" for p in problems]
    problems = _write(c, idea_id, "validation", art, role)
    if problems or proposal is None:
        return problems
    record_proposal(c.store, idea_id, proposal, reviewer=str(data.get("reviewer") or role),
                    rationale=art.rationale)
    return []


def _write(c: Context, idea_id: str, name: str, art: Any, role: str) -> list[str]:
    """The store's own refusals (a locked plan, a looser verdict, a foreign artifact) are
    problems for the agent to fix, not crashes."""
    try:
        c.store.write(idea_id, name, art, role=role)
    except (ValueError, PermissionError) as e:
        return [str(e)]
    return []


_HANDLERS = {"spec": _spec, "plan": _plan, "plan_review": _plan_review,
             "spec_review": _spec_review, "lessons_review": _lessons_review,
             "code_review": _code_review, "lessons": _lessons,
             "validation": _validation, "proposal": _proposal,
             "iteration_review": _iteration_review}


def commit(role: str, step: str, idea_id: str, file_path: Path | str, *, ctx: Context) -> list[str]:
    """Check an inbox file and commit it through the store, then remove it. Returns the problems
    (empty: committed). A file with problems stays where it is, for the agent to fix."""
    path = Path(file_path)
    spec = spec_for(role, step)
    if spec is None or path.name != spec.file:
        mine = f"write {spec.file}" if spec else "write nothing"
        return [f"{path.name} is not an artifact of step {step!r} (it would {mine})"]
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        return [f"{path.name} is not valid JSON ({e}); rewrite the whole file"]
    if not isinstance(data, dict):
        return [f"{path.name} must be a JSON object, not {type(data).__name__}"]
    problems = _HANDLERS[spec.artifact](idea_id, data, role, step, ctx)
    if not problems:
        path.unlink()
    return problems
