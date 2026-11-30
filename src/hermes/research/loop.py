"""The variant loop's state (ADR to come; docs/variant-loop-migration.md).

``loop_state`` says where an idea is in the loop — which variant, which phase — as a pure
function of the idea's files and ``reviews.jsonl``. It reads, never writes, so a crash resumes by
asking again. The iteration is the number of the last approved proposal: ``v0`` comes from the
spec, ``v<n>`` from the n-th approved ``proposal`` entry, which carries the axis it spent and the
variant file it named.

Per iteration the phases run in this order: ``write_variant``, ``check_lookahead``,
``review_code`` (either may send the file to ``fix_variant``, as may a crash of the run),
``run_and_measure``, ``reflect_iteration`` (skipped when the computed recommendation is
``reject`` or no axis has capacity left), ``review_iteration``, then ``done`` on a ``reject`` or
``ready_for_unlock`` verdict. A ``continue`` verdict is the approval of the next proposal, which
starts the next iteration. A ``revise`` ruling sends the proposal back instead: an objected
``proposal`` entry, after which ``reflect_iteration`` runs again until the proposal changes (at most
``MAX_PROPOSAL_ROUNDS`` times per variant; then the Validator approves it or ends the idea).
"""

from __future__ import annotations

import hashlib
import json
from collections import Counter
from collections.abc import Callable
from dataclasses import asdict, dataclass
from typing import Any

from .artifacts import MAX_AXIS_USES, Proposal
from .reviews import ReviewLog

PROPOSAL = "proposal"
LOOKAHEAD = "lookahead"
CODE = "code"
RUN_ERROR = "run_error"
TERMINAL = ("reject", "ready_for_unlock")
MAX_PROPOSAL_ROUNDS = 2          # times the Validator may send one variant's proposal back


@dataclass(frozen=True)
class LoopState:
    iteration: int                  # the variant being worked on: 0 is the spec's own
    variant: str                    # its strategy file stem ("" before v0 is named)
    phase: str
    axes_used: dict[str, int]       # axis -> approved variants that used it
    capacity_left: int              # variants the open axes can still take
    skip_reflect: bool              # the Validator rules without a proposal from the Quant

    @property
    def variant_id(self) -> str:
        return f"v{self.iteration}"


def proposal_hash(p: Proposal) -> str:
    d = asdict(p)
    d.pop("schema_version", None)
    return hashlib.sha256(json.dumps(d, sort_keys=True).encode()).hexdigest()[:16]


def record_proposal(store: Any, idea_id: str, p: Proposal, *, reviewer: str,
                    **extra: Any) -> dict:
    """The Validator's approval of a proposal, in ``reviews.jsonl``: the iteration it starts, and
    the axis it spends and the variant it names as extras. A ``stop`` has no variant to approve."""
    if p.recommendation != "propose":
        raise ValueError("a stop recommendation is not a variant: there is nothing to approve")
    return ReviewLog(store.root, idea_id).append(
        PROPOSAL, subject=proposal_hash(p), approved=True, objections=[], reviewer=reviewer,
        iteration=p.iteration, axis=p.axis, variant_name=p.variant_name, change=p.change,
        **extra)


def record_proposal_objection(store: Any, idea_id: str, p: Proposal, objections: list[str], *,
                              reviewer: str, **extra: Any) -> dict:
    """The Validator sends the proposal back: it is read again only once it has changed."""
    return ReviewLog(store.root, idea_id).append(
        PROPOSAL, subject=proposal_hash(p), approved=False, objections=objections,
        reviewer=reviewer, iteration=p.iteration, axis=p.axis, variant_name=p.variant_name,
        change=p.change, **extra)


def proposal_objections(log: ReviewLog, iteration: int) -> list[dict]:
    """The times the proposal for variant ``iteration`` was sent back, oldest first."""
    return [e for e in log.entries(PROPOSAL, iteration, any_iteration=False)
            if e["verdict"] == "objected"]


def approved_proposals(log: ReviewLog) -> list[dict]:
    return [e for e in log.entries(PROPOSAL) if e["verdict"] == "approved"]


def current_iteration(log: ReviewLog) -> int:
    """The variant being worked on: the number of the last approved proposal (0 before any)."""
    return max((e["iteration"] for e in approved_proposals(log)), default=0)


def axes_used(log: ReviewLog) -> dict[str, int]:
    return dict(Counter(e["axis"] for e in approved_proposals(log)))


def loop_variants(store: Any, idea_id: str) -> list[str]:
    """The variant files the loop approved (v1, v2, ...), oldest first: files the idea rests on
    besides its own."""
    return [e["variant_name"] for e in approved_proposals(ReviewLog(store.root, idea_id))]


def retract_run_error(log: ReviewLog, *, subject: str, iteration: int, strategy: str,
                      reason: str) -> dict:
    """Withdraw a crash that was not the strategy's: the driver recorded it, so the driver (or
    the owner) clears it. An approving entry for the same subject supersedes the objecting one
    (the log is append-only and keeps both); a later real crash objects again."""
    return log.append(RUN_ERROR, subject=subject, approved=True, objections=[],
                      reviewer="hermes", iteration=iteration, strategy=strategy, retracted=reason)


def capacity_left(spec: Any, used: dict[str, int]) -> int:
    return sum(max(0, MAX_AXIS_USES - used.get(str(a.get("axis", "")), 0)) for a in spec.axes)


def loop_state(idea: Any, spec: Any, store: Any, *,
               file_hash: Callable[[str], str | None]) -> LoopState:
    """Where ``idea`` is. ``file_hash(name)`` is the hash of the variant's strategy file as it
    stands, or None when there is no such file (the caller owns where files live)."""
    log = ReviewLog(store.root, idea.id)
    approved = approved_proposals(log)
    n = current_iteration(log)
    used = axes_used(log)
    left = capacity_left(spec, used)
    name = (idea.strategy or "") if n == 0 else next(
        e["variant_name"] for e in reversed(approved) if e["iteration"] == n)

    def state(phase: str, skip: bool = False) -> LoopState:
        return LoopState(n, name, phase, used, left, skip)

    h = file_hash(name) if name else None
    if h is None:
        return state("write_variant")
    err = log.current(RUN_ERROR, n)
    if err is not None and err["subject"] == h and err["verdict"] == "objected":
        return state("fix_variant")
    for kind, step in ((LOOKAHEAD, "check_lookahead"), (CODE, "review_code")):
        verdict = log.state(kind, n, h)
        if verdict == "objected":
            return state("fix_variant")
        if verdict == "pending":
            return state(step)

    measurements = store.read(idea.id, "measurements")
    if measurements is None or measurements.iteration != n:
        return state("run_and_measure")
    validation = store.read(idea.id, "validation")
    if validation is not None and validation.verdict in TERMINAL:
        return state("done")
    skip = left == 0 or (validation is not None and validation.recommendation == "reject")
    if skip:
        return state("review_iteration", skip=True)
    proposal = store.read(idea.id, "proposal")
    if proposal is None or proposal.iteration != n + 1:
        return state("reflect_iteration")
    sent_back = log.current(PROPOSAL, n + 1)
    if sent_back is not None and sent_back["verdict"] == "objected" \
            and sent_back["subject"] == proposal_hash(proposal):
        return state("reflect_iteration")        # sent back and not yet changed
    return state("review_iteration")
