"""What a reflection proposes becomes backlog.

A Researcher's ``next_hypotheses`` used to sit in ``lessons.json`` until some later Strategist
read them. Now the driver turns each into a **raw child idea**: ``parent`` set, ``informed_by``
including the parent (so deflation counts the parent's trials, ADR-0013) plus whatever else the
Researcher declared and that exists, source ``data`` (it came out of our own results, so it needs
no outside link). Deduped against everything already in the backlog and capped, so one verbose
reflection cannot flood it. Children are only *added*; nothing starts them — the queue (phase 6)
or the owner does.

``children.json`` records what was spawned and what was skipped and why. Its presence is what
tells ``next_action`` the step is done.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .ideas import SIMILAR_REFUSE

MAX_CHILDREN = 3


def children_path(ideas_dir: Path | str, idea_id: str) -> Path:
    return Path(ideas_dir) / idea_id / "children.json"


def read_children(ideas_dir: Path | str, idea_id: str) -> dict | None:
    path = children_path(ideas_dir, idea_id)
    return json.loads(path.read_text()) if path.exists() else None


def _validator_drops(store: Any, idea_id: str, lessons: Any) -> dict[str, str]:
    """Titles the approved review of these exact lessons dropped, with its reason. A title with
    no decision (or no review at all) is kept, so an old review cannot silently drop children."""
    from .lessons_review import approved_review

    review = approved_review(store, idea_id, lessons) if lessons else None
    return {str(c.get("title", "")).strip(): str(c.get("reason", "")).strip()
            for c in (review or {}).get("children", []) if c.get("decision") == "drop"}


def spawn_children(idea_id: str, *, book: Any, store: Any, cap: int = MAX_CHILDREN) -> dict:
    idea = book.get(idea_id)
    lessons = store.read(idea.id, "lessons")
    hypotheses = list(lessons.next_hypotheses) if lessons else []
    spawned: list[dict] = []
    skipped: list[dict] = []
    dropped_by_validator = _validator_drops(store, idea.id, lessons)
    for h in hypotheses:
        title, claim = str(h.get("title", "")).strip(), str(h.get("hypothesis", "")).strip()
        if title in dropped_by_validator:
            skipped.append({"title": title, "reason":
                            f"screened out by the Validator: {dropped_by_validator[title]}"})
            continue
        if len(spawned) >= cap:
            skipped.append({"title": title, "reason": f"over the cap of {cap} children per idea"})
            continue
        near = [(i, s) for i, s in book.similar(" ".join([title, claim]), exclude=idea.id)
                if s >= SIMILAR_REFUSE]
        if near:
            skipped.append({"title": title, "reason": f"restates {near[0][0].id} "
                            f"({near[0][0].title!r}, similarity {near[0][1]:.2f})"})
            continue
        informed, dropped = [idea.id], []
        for other in h.get("informed_by") or []:
            try:
                oid = book.get(other).id
            except (KeyError, LookupError):
                dropped.append(other)
                continue
            if oid not in informed:
                informed.append(oid)
        child = book.add(title, hypothesis=claim, source="data", tags=list(idea.tags),
                         parent=idea.id)
        book.update(child.id, informed_by=informed, reason=f"spawned from {idea.id}'s reflection")
        row = {"id": child.id, "title": title}
        if dropped:
            row["dropped_informed_by"] = dropped
        spawned.append(row)
    record = {"spawned": spawned, "skipped": skipped, "at": datetime.now(UTC).isoformat()}
    path = children_path(store.root, idea.id)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(record, indent=2, allow_nan=False) + "\n")
    return record
