"""The violations log: attempts to read held-out data, per idea (item 9 step 1b).

When ``HERMES_IDEA`` names the idea doing the reading, a ``HoldoutViolation`` raised in the
library appends a line to ``research/ideas/<idea>/violations.jsonl``. The driver parks the idea
on an approval instead of letting the agent retry (ADR-0012, ADR-0019).

Honest limit: it records attempts that go through Hermes code. A direct file read is not seen;
that is what the cache split (the holdout is not in the normal file) is for.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from pathlib import Path

from .reads import default_ideas_dir


def record_violation(message: str, *, root: Path | None = None) -> None:
    """Append one attempt for ``HERMES_IDEA``. A no-op when no idea is named. Never raises:
    the log is an audit, and the violation itself is what must reach the caller."""
    idea = os.environ.get("HERMES_IDEA")
    if not idea:
        return
    line = {"at": datetime.now(UTC).isoformat(),
            "role": os.environ.get("HERMES_ROLE") or "owner", "message": message}
    try:
        path = ViolationLog(root).path(idea)
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a") as f:
            f.write(json.dumps(line) + "\n")
    except OSError:
        pass


class ViolationLog:
    def __init__(self, root: Path | None = None) -> None:
        self.root = Path(root) if root is not None else default_ideas_dir()

    def path(self, idea: str) -> Path:
        return self.root / idea / "violations.jsonl"

    def read(self, idea: str) -> list[dict]:
        path = self.path(idea)
        if not path.exists():
            return []
        return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]

    def count(self, idea: str) -> int:
        return len(self.read(idea))
