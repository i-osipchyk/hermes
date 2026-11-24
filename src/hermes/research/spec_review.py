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

from .artifacts import ArtifactPermission, _role
from .reviews import ReviewLog

MAX_SPEC_ROUNDS = 2          # rounds of objections before an owner is asked

RULE_FIELDS = ("claim", "mechanism", "instruments", "timeframes", "sources", "entry", "exit", "sizing",
               "parameters", "invented_numbers", "window", "lookahead", "falsifier", "axes", "fixed")
KIND = "spec"


def spec_hash(spec: Any) -> str:
    d = asdict(spec) if not isinstance(spec, dict) else spec
    rules = {k: d.get(k) for k in RULE_FIELDS}
    return hashlib.sha256(json.dumps(rules, sort_keys=True).encode()).hexdigest()[:16]


def _log(store: Any, idea_id: str) -> ReviewLog:
    """The idea's review log, with a review written to the old ``spec_review.json`` carried over
    (once: the old file is renamed)."""
    log = ReviewLog(store.root, idea_id)
    legacy = store.root / idea_id / "spec_review.json"
    if legacy.exists():
        if not log.entries(KIND):
            for r in json.loads(legacy.read_text()).get("reviews", []):
                log.append(KIND, subject=r["spec_hash"], approved=bool(r.get("approved")),
                           objections=r.get("objections") or [],
                           reviewer=r.get("reviewer", "validator"))
        legacy.rename(legacy.with_name("spec_review.migrated.json"))
    return log


def spec_state(spec: Any, store: Any, idea_id: str) -> str:
    """``pending`` (this exact rule set was not the last thing read), ``objected`` or
    ``approved``."""
    return _log(store, idea_id).state(KIND, None, spec_hash(spec))


def spec_rounds(store: Any, idea_id: str) -> int:
    return _log(store, idea_id).objections_sent(KIND)


def spec_entries(store: Any, idea_id: str) -> list[dict]:
    return _log(store, idea_id).entries(KIND)


def open_spec_objections(spec: Any, store: Any, idea_id: str) -> list[str]:
    cur = _log(store, idea_id).current(KIND)
    if cur and cur["subject"] == spec_hash(spec) and cur["verdict"] == "objected":
        return list(cur["objections"])
    return []


def record_spec_review(store: Any, idea_id: str, *, approved: bool, objections: list[str],
                       reviewer: str, role: str | None = None) -> dict:
    """Append the Validator's review of the spec as it is right now."""
    r = _role(role)
    if r is not None and r != "validator":
        raise ArtifactPermission(f"role {r!r} may not write a spec review (writers: validator)")
    spec = store.read(idea_id, "spec")
    if spec is None:
        raise ValueError("there is no spec to review")
    return _log(store, idea_id).append(KIND, subject=spec_hash(spec), approved=approved,
                                       objections=objections, reviewer=reviewer)
