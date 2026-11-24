"""The shared shape of a review log.

Spec and lessons reviews (and, in time, plan reviews) are the same thing: an append-only list of
``{<hash_key>, approved, objections, reviewer, at, ...}`` entries, where the hash is computed by
Hermes over what was reviewed. An edit to the reviewed content changes the hash, so it is
unreviewed again; the log itself is never rewritten.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .locking import file_lock

LOG_NAME = "reviews.jsonl"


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


class ReviewLog:
    """``research/ideas/<id>/reviews.jsonl``: every reading the Validator gives an idea, one JSON
    object per line, append-only.

    ``{kind, iteration, round, subject, verdict, objections, reviewer, at}``. ``kind`` is what was
    read (``spec`` today), ``iteration`` the variant pass it belongs to (``None`` for the spec and
    lessons), ``round`` how many times that (kind, iteration) has been read, ``subject`` the hash
    Hermes computed over the artifact, ``verdict`` ``approved`` or ``objected``.

    The **current** review of a (kind, iteration) is its latest entry, and it counts only while its
    ``subject`` is the hash of the artifact as it stands: an edit, or an older approval, is
    ``pending``. Only Hermes appends; no agent has a path to this file.
    """

    def __init__(self, root: Path | str, idea_id: str):
        self.path = Path(root) / idea_id / LOG_NAME

    def entries(self, kind: str | None = None, iteration: int | None = None, *,
                any_iteration: bool = True) -> list[dict]:
        """The log in order, narrowed to ``kind`` and, with ``any_iteration=False``, to one
        iteration (``None`` meaning the iteration-less kinds)."""
        if not self.path.exists():
            return []
        out = [json.loads(line) for line in self.path.read_text().splitlines() if line.strip()]
        if kind is not None:
            out = [e for e in out if e["kind"] == kind]
        if not any_iteration or iteration is not None:
            out = [e for e in out if e["iteration"] == iteration]
        return out

    def rounds(self, kind: str, iteration: int | None = None) -> int:
        return len(self.entries(kind, iteration, any_iteration=False))

    def objections_sent(self, kind: str, iteration: int | None = None) -> int:
        """How many times the content was sent back."""
        return sum(1 for e in self.entries(kind, iteration, any_iteration=False)
                   if e["verdict"] == "objected")

    def current(self, kind: str, iteration: int | None = None) -> dict | None:
        found = self.entries(kind, iteration, any_iteration=False)
        return found[-1] if found else None

    def state(self, kind: str, iteration: int | None, subject: str) -> str:
        """``pending`` (this exact subject was not the last thing read), ``objected`` or
        ``approved``."""
        cur = self.current(kind, iteration)
        if cur is None or cur["subject"] != subject:
            return "pending"
        return cur["verdict"]

    def append(self, kind: str, *, subject: str, approved: bool, objections: list[str],
               reviewer: str, iteration: int | None = None, **extra: Any) -> dict:
        if approved and objections:
            raise ValueError("an approval carries no objections; object or approve, not both")
        if not approved and not objections:
            raise ValueError("a review that does not approve needs at least one objection")
        with file_lock(self.path.with_name(LOG_NAME + ".lock")):
            entry = {"kind": kind, "iteration": iteration,
                     "round": self.rounds(kind, iteration) + 1, "subject": subject,
                     "verdict": "approved" if approved else "objected",
                     "objections": list(objections), "reviewer": reviewer,
                     "at": datetime.now(UTC).isoformat(), **extra}
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as f:
                f.write(json.dumps(entry, sort_keys=True) + "\n")
        return entry
