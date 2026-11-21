"""The spec review between ``write_spec`` and the fetch (then ``mark_quantified``).

A Validator reads the spec against the idea it came from. The approval is of the **rule fields**
of the spec (``RULE_FIELDS``), hashed here and not claimed by the reviewer, so an edit to a rule
is unreviewed again while an edit to ``strategy_path`` is not.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from typing import Any

from .reviews import add_review, latest_for_hash, objection_rounds

MAX_SPEC_ROUNDS = 2          # rounds of objections before an owner is asked

RULE_FIELDS = ("claim", "mechanism", "instruments", "timeframes", "sources", "entry", "exit", "sizing",
               "parameters", "invented_numbers", "window", "lookahead", "falsifier")


def spec_hash(spec: Any) -> str:
    d = asdict(spec) if not isinstance(spec, dict) else spec
    rules = {k: d.get(k) for k in RULE_FIELDS}
    return hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()[:16]


def _log(store: Any, idea_id: str) -> list[dict]:
    sr = store.read(idea_id, "spec_review")
    return sr.reviews if sr else []


def spec_state(spec: Any, store: Any, idea_id: str) -> str:
    """``pending`` (this exact rule set was not read), ``objected`` or ``approved``."""
    r = latest_for_hash(_log(store, idea_id), "spec_hash", spec_hash(spec))
    if r is None:
        return "pending"
    return "approved" if r.get("approved") else "objected"


def spec_rounds(store: Any, idea_id: str) -> int:
    return objection_rounds(_log(store, idea_id))


def open_spec_objections(spec: Any, store: Any, idea_id: str) -> list[str]:
    r = latest_for_hash(_log(store, idea_id), "spec_hash", spec_hash(spec))
    return list(r["objections"]) if r and not r.get("approved") else []


def record_spec_review(store: Any, idea_id: str, *, approved: bool, objections: list[str],
                       reviewer: str, role: str | None = None) -> Any:
    """Append the Validator's review of the spec as it is right now."""
    from .artifacts import SpecReview

    spec = store.read(idea_id, "spec")
    if spec is None:
        raise ValueError("there is no spec to review")
    sr = store.read(idea_id, "spec_review") or SpecReview()
    add_review(sr.reviews, "spec_hash", spec_hash(spec), approved=approved,
               objections=objections, reviewer=reviewer)
    return store.write(idea_id, "spec_review", sr, role=role)
