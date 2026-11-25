"""The shared shape of a review log.

Spec and lessons reviews (and, in time, plan reviews) are the same thing: an append-only list of
``{<hash_key>, approved, objections, reviewer, at, ...}`` entries, where the hash is computed by
Hermes over what was reviewed. An edit to the reviewed content changes the hash, so it is
unreviewed again; the log itself is never rewritten.
"""

from __future__ import annotations

import json
from collections.abc import Callable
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


def _scope(extra: dict) -> dict:
    """What a round is counted within, beyond kind and iteration: one strategy file."""
    return {"strategy": extra["strategy"]} if "strategy" in extra else {}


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
                any_iteration: bool = True, **match: Any) -> list[dict]:
        """The log in order, narrowed to ``kind`` and, with ``any_iteration=False``, to one
        iteration (``None`` meaning the iteration-less kinds). ``match`` narrows further to
        entries whose extra fields equal it (``strategy="orb"``: one file's reviews)."""
        if not self.path.exists():
            return []
        out = [json.loads(line) for line in self.path.read_text().splitlines() if line.strip()]
        if kind is not None:
            out = [e for e in out if e["kind"] == kind]
        if not any_iteration or iteration is not None:
            out = [e for e in out if e["iteration"] == iteration]
        return [e for e in out if all(e.get(k) == v for k, v in match.items())]

    def rounds(self, kind: str, iteration: int | None = None, **match: Any) -> int:
        return len(self.entries(kind, iteration, any_iteration=False, **match))

    def objections_sent(self, kind: str, iteration: int | None = None, **match: Any) -> int:
        """How many times the content was sent back."""
        return sum(1 for e in self.entries(kind, iteration, any_iteration=False, **match)
                   if e["verdict"] == "objected")

    def current(self, kind: str, iteration: int | None = None, **match: Any) -> dict | None:
        found = self.entries(kind, iteration, any_iteration=False, **match)
        return found[-1] if found else None

    def latest(self, kind: str, subject: str, **match: Any) -> dict | None:
        """The most recent entry of this kind about exactly this subject, in any iteration."""
        for e in reversed(self.entries(kind, **match)):
            if e["subject"] == subject:
                return e
        return None

    def state(self, kind: str, iteration: int | None, subject: str, **match: Any) -> str:
        """``pending`` (this exact subject was not the last thing read), ``objected`` or
        ``approved``."""
        cur = self.current(kind, iteration, **match)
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
                     "round": self.rounds(kind, iteration, **_scope(extra)) + 1,
                     "subject": subject,
                     "verdict": "approved" if approved else "objected",
                     "objections": list(objections), "reviewer": reviewer,
                     "at": datetime.now(UTC).isoformat(), **extra}
            if entry["at"] is None:
                entry["at"] = datetime.now(UTC).isoformat()
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a") as f:
                f.write(json.dumps(entry, sort_keys=True) + "\n")
        return entry


# --- the files this log replaced -------------------------------------------------------------


def _carry_over(log: ReviewLog, kind: str, legacy: Path, rows: list[dict],
                entry: Callable[[dict], tuple]) -> None:
    """Append ``rows`` of an old file to the log (unless the log already holds that kind), then
    rename the file so it is not read twice."""
    if not log.entries(kind):
        for r in rows:
            approved, objections, subject, extra = entry(r)
            log.append(kind, subject=subject, approved=approved, objections=objections,
                       reviewer=r.get("reviewer", "validator"), at=r.get("at"), **extra)
    legacy.rename(legacy.with_name(legacy.stem + ".migrated.json"))


def _spec_row(r: dict) -> tuple:
    return bool(r.get("approved")), r.get("objections") or [], r["spec_hash"], {}


def _code_row(r: dict) -> tuple:
    return (bool(r.get("approved")), r.get("objections") or [], r["hash"],
            {"strategy": r["strategy"]})


def _lookahead_row(r: dict) -> tuple:
    failed = r.get("status") == "failed"
    objections = [r.get("first_difference") or r.get("reason") or "failed"] if failed else []
    return (not failed, objections, r["hash"],
            {"strategy": r["strategy"], "status": r.get("status"), "cuts": r.get("cuts", []),
             "first_difference": r.get("first_difference"), "reason": r.get("reason", "")})


def open_log(root: Path | str, idea_id: str) -> ReviewLog:
    """The idea's review log, with anything written to the files it replaced (``spec_review.json``,
    ``code_review.json``, ``lookahead.json``) carried over first, once: each old file is renamed
    ``<name>.migrated.json``."""
    log = ReviewLog(root, idea_id)
    d = Path(root) / idea_id
    for name, key, row in (("spec_review", "reviews", _spec_row),
                           ("code_review", "reviews", _code_row),
                           ("lookahead", "results", _lookahead_row)):
        legacy = d / f"{name}.json"
        if legacy.exists():
            kind = "spec" if name == "spec_review" else name.removesuffix("_review")
            _carry_over(log, kind, legacy, json.loads(legacy.read_text()).get(key, []), row)
    return log
