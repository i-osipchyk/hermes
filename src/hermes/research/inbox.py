"""The inbox: how an agent hands an artifact to Hermes (docs/agent-changes-plan.md §10).

An agent writes JSON with the ``Write`` tool into ``research/ideas/<id>/inbox/`` and never to
the artifact's real path, so the store's lock and ownership rules still apply when Hermes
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
    ("validator", "review_spec"): InboxSpec("spec_review.json", "spec_review"),
    ("validator", "review_lessons"): InboxSpec("lessons_review.json", "lessons_review"),
    ("validator", "review_code"): InboxSpec("code_review.json", "code_review"),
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
    is no proposal to approve, the Quant said stop, or no open axis has capacity left.
    ``revise`` sends the proposal back to the Quant with objections (at most twice per variant)."""
    from dataclasses import replace

    from .artifacts import validate_validation
    from .loop import record_proposal

    current = c.store.read(idea_id, "validation")
    if current is None:
        return ["there is no validation.json: run_and_measure fills the computed half first"]
    if str(data.get("verdict") or "") == "revise":
        return _revise(idea_id, data, role, c, current)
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
        proposal, problems = _proposal_to_rule_on(idea_id, c, "approve")
        if problems:
            return problems
    problems = _write(c, idea_id, "validation", art, role)
    if problems or proposal is None:
        return problems
    record_proposal(c.store, idea_id, proposal, reviewer=str(data.get("reviewer") or role),
                    rationale=art.rationale)
    return []


def _proposal_to_rule_on(idea_id: str, c: Context, what: str) -> tuple[Any, list[str]]:
    """The Quant's proposal for the next variant, if there is one the Validator can ``what``
    (approve or send back): else the reasons it cannot."""
    from .artifacts import validate_proposal
    from .loop import axes_used, capacity_left, current_iteration, loop_variants
    from .reviews import open_log

    log, spec = open_log(c.store.root, idea_id), c.store.read(idea_id, "spec")
    used, nxt = axes_used(log), current_iteration(log) + 1
    if capacity_left(spec, used) == 0:
        return None, ["no open axis has capacity left, so there is no next variant to "
                      f"{what}: rule reject or ready_for_unlock"]
    proposal = c.store.read(idea_id, "proposal")
    if proposal is None or proposal.iteration != nxt:
        return None, [f"there is no proposal for v{nxt} to {what}: ruling on a variant means "
                      "ruling on the Quant's proposal"]
    if proposal.recommendation != "propose":
        return None, [f"the Quant recommended stop, so there is no variant to {what}: rule "
                      "reject or ready_for_unlock"]
    taken = {c.book.get(idea_id).strategy, *loop_variants(c.store, idea_id)}
    problems = validate_proposal(proposal, spec, used, used_names=taken)
    return proposal, [f"the proposal cannot be {what}d: {p}" for p in problems]


def _revise(idea_id: str, data: dict, role: str, c: Context, current: Any) -> list[str]:
    """Send the proposal back: an objected ``proposal`` entry, and no verdict spent. Looseness is
    judged as for ``continue`` (the next step is a new variant), and only a proposal that can
    still be approved can be sent back."""
    from dataclasses import replace

    from .loop import MAX_PROPOSAL_ROUNDS, proposal_objections, record_proposal_objection
    from .reviews import open_log

    objections = [str(o).strip() for o in data.get("objections") or [] if str(o).strip()]
    if not objections:
        return ["a revise needs objections: what the Quant should change in the proposal"]
    as_continue = replace(current, verdict="continue",
                          override_reason=str(data.get("override_reason") or ""))
    problems = c.store.check_validation(idea_id, as_continue)
    if problems:
        return problems
    proposal, problems = _proposal_to_rule_on(idea_id, c, "send back")
    if problems:
        return problems
    sent = len(proposal_objections(open_log(c.store.root, idea_id), proposal.iteration))
    if sent >= MAX_PROPOSAL_ROUNDS:
        return [f"the proposal for v{proposal.iteration} was sent back {sent} times already: "
                "approve it or end the idea (continue, or reject / ready_for_unlock)"]
    record_proposal_objection(c.store, idea_id, proposal, objections,
                              reviewer=str(data.get("reviewer") or role))
    return []


def _write(c: Context, idea_id: str, name: str, art: Any, role: str) -> list[str]:
    """The store's own refusals (a locked plan, a looser verdict, a foreign artifact) are
    problems for the agent to fix, not crashes."""
    try:
        c.store.write(idea_id, name, art, role=role)
    except (ValueError, PermissionError) as e:
        return [str(e)]
    return []


_HANDLERS = {"spec": _spec, "spec_review": _spec_review, "lessons_review": _lessons_review,
             "code_review": _code_review, "lessons": _lessons, "proposal": _proposal,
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
