"""The shared shape of a review log.

Spec and lessons reviews (and, in time, plan reviews) are the same thing: an append-only list of
``{<hash_key>, approved, objections, reviewer, at, ...}`` entries, where the hash is computed by
Hermes over what was reviewed. An edit to the reviewed content changes the hash, so it is
unreviewed again; the log itself is never rewritten.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any


def latest_for_hash(log: list[dict], hash_key: str, value: str) -> dict | None:
    """The most recent review of exactly this content, or None if it was never read."""
    for r in reversed(log):
        if r.get(hash_key) == value:
            return r
    return None


def add_review(log: list[dict], hash_key: str, value: str, *, approved: bool,
               objections: list[str], reviewer: str, **extra: Any) -> dict:
    """Append a review to ``log`` (in place) and return the entry."""
    if approved and objections:
        raise ValueError("an approval carries no objections; object or approve, not both")
    if not approved and not objections:
        raise ValueError("a review that does not approve needs at least one objection")
    entry = {hash_key: value, "approved": approved, "objections": list(objections),
             "reviewer": reviewer, "at": datetime.now(UTC).isoformat(), **extra}
    log.append(entry)
    return entry


def objection_rounds(log: list[dict]) -> int:
    """How many times the content was sent back."""
    return sum(1 for r in log if not r.get("approved"))
