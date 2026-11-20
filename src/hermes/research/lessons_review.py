"""The lessons review between ``reflect`` and ``spawn_children``.

A Validator reads ``lessons.json`` against the numbers (``validation.json``, its
``costs_summary``, the analysis it points to) and either approves it or sends it back, and
screens each proposed child: ``keep`` or ``drop`` with a reason. The approval is of the lessons'
content, hashed here (``written_at`` and the schema version are not content), so a rewrite is read
again.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict
from typing import Any

from .reviews import add_review, latest_for_hash, objection_rounds

MAX_LESSON_ROUNDS = 1        # one round of objections, one rewrite; a second objection parks

DECISIONS = ("keep", "drop")


def lessons_hash(lessons: Any) -> str:
    d = {k: v for k, v in asdict(lessons).items() if k not in ("written_at", "schema_version")}
    return hashlib.sha256(json.dumps(d, sort_keys=True, default=str).encode()).hexdigest()[:16]


def _log(store: Any, idea_id: str) -> list[dict]:
    lr = store.read(idea_id, "lessons_review")
    return lr.reviews if lr else []


def lessons_state(lessons: Any, store: Any, idea_id: str) -> str:
    """``pending`` (these exact lessons were not read), ``objected`` or ``approved``."""
    r = latest_for_hash(_log(store, idea_id), "lessons_hash", lessons_hash(lessons))
    if r is None:
        return "pending"
    return "approved" if r.get("approved") else "objected"


def lessons_rounds(store: Any, idea_id: str) -> int:
    return objection_rounds(_log(store, idea_id))


def approved_review(store: Any, idea_id: str, lessons: Any) -> dict | None:
    r = latest_for_hash(_log(store, idea_id), "lessons_hash", lessons_hash(lessons))
    return r if r and r.get("approved") else None


def record_lessons_review(store: Any, idea_id: str, *, approved: bool, objections: list[str],
                          reviewer: str, children: list[dict] | None = None,
                          role: str | None = None) -> Any:
    """Append the Validator's review of the lessons as they are right now."""
    from .artifacts import LessonsReview

    lessons = store.read(idea_id, "lessons")
    if lessons is None:
        raise ValueError("there are no lessons to review")
    for c in children or []:
        if c.get("decision") not in DECISIONS or not str(c.get("title", "")).strip():
            raise ValueError("each children entry needs a title and decision keep or drop")
        if c["decision"] == "drop" and not str(c.get("reason", "")).strip():
            raise ValueError(f"dropping {c['title']!r} needs a reason")
    lr = store.read(idea_id, "lessons_review") or LessonsReview()
    add_review(lr.reviews, "lessons_hash", lessons_hash(lessons), approved=approved,
               objections=objections, reviewer=reviewer, children=list(children or []))
    return store.write(idea_id, "lessons_review", lr, role=role)
