"""The code review between a strategy being written and any backtest of it.

The Validator reads the strategy against the spec and either approves it or writes objections;
the Quant fixes and it is read again, until it is approved. An approval is **of one file's
bytes** (``strategy_hash``, which also covers a base the file loads as a sibling), so any edit
after approval — to fix a bug mid-test, or a new variant file — is unreviewed again and a
trial run of it is refused (``hermes run --idea``). The hash is computed here, not claimed by
the reviewer.

What is reviewed: the idea's strategy and any file a plan variant names in its optional
``strategy`` field. Hermes cannot decide that code is *correct*; this is the second pair of
eyes ADR-0014 asks for, with a record of what it looked at.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from .ledger import strategy_hash
from .lookahead_check import latest_lookahead, read_lookahead

MAX_CODE_ROUNDS = 5          # rounds of objections before the loop is declared not converging


def find_strategy(strategies_dir: Path | str, name: str) -> Path | None:
    hits = sorted(p for p in Path(strategies_dir).rglob(f"{name}.py")
                  if not p.name.startswith("_"))
    return hits[0] if hits else None


def requests_path(ideas_dir: Path | str, idea_id: str) -> Path:
    return Path(ideas_dir) / idea_id / "code_requests.json"


def read_requests(ideas_dir: Path | str, idea_id: str) -> list[str]:
    """Strategy files queued for review after the plan was locked."""
    path = requests_path(ideas_dir, idea_id)
    return list(json.loads(path.read_text())) if path.exists() else []


def request_review(ideas_dir: Path | str, idea_id: str, name: str) -> list[str]:
    """Queue a strategy file for the Validator. A variant that needs its own code is written
    after the plan is locked (the plan cannot name it), so the file has to announce itself: a
    refused trial does it, or the Quant says so with ``hermes pipeline submit-code``."""
    names = read_requests(ideas_dir, idea_id)
    if name not in names:
        names.append(name)
        path = requests_path(ideas_dir, idea_id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(names) + "\n")
    return names


def strategy_names(idea: Any, plan: Any, requested: list[str] | tuple[str, ...] = ()) -> list[str]:
    """The strategy files an idea rests on: its own, any a plan variant names, and any queued
    for review since."""
    names = [idea.strategy] if idea.strategy else []
    for v in (plan.variants if plan else []):
        n = str(v.get("strategy") or "").strip()
        if n and n not in names:
            names.append(n)
    for n in requested:
        if n and n not in names:
            names.append(n)
    return names


@dataclass
class CodeState:
    missing: list[str] = field(default_factory=list)     # named, but there is no file
    pending: list[str] = field(default_factory=list)     # this exact file has not been reviewed
    objected: list[str] = field(default_factory=list)    # reviewed, with objections open
    approved: list[str] = field(default_factory=list)
    # The look-ahead check (item 6) runs on a file before the Validator reads it. A file can be
    # unchecked or leaky *and* pending: these lists say what is still owed, not which one is next.
    unchecked: list[str] = field(default_factory=list)   # no look-ahead result for this exact file
    leaky: list[str] = field(default_factory=list)       # its look-ahead check failed

    @property
    def ready(self) -> bool:
        return not (self.missing or self.pending or self.objected or self.unchecked
                    or self.leaky) and bool(self.approved)


def _latest(reviews: list[dict], name: str, h: str) -> dict | None:
    for r in reversed(reviews):
        if r.get("strategy") == name and r.get("hash") == h:
            return r
    return None


def code_state(idea: Any, plan: Any, store: Any, strategies_dir: Path | str) -> CodeState:
    reviews = (store.read(idea.id, "code_review") or _Empty()).reviews
    checks = read_lookahead(store.root, idea.id)
    out = CodeState()
    for name in strategy_names(idea, plan, read_requests(store.root, idea.id)):
        path = find_strategy(strategies_dir, name)
        if path is None:
            out.missing.append(name)
            continue
        h = strategy_hash(path)
        look = latest_lookahead(checks, name, h)
        if look is None:
            out.unchecked.append(name)
        elif look["status"] == "failed":
            out.leaky.append(name)
        r = _latest(reviews, name, h)
        if r is None:
            out.pending.append(name)
        elif r.get("approved"):
            out.approved.append(name)
        else:
            out.objected.append(name)
    return out


class _Empty:
    reviews: list[dict] = []


def record_review(store: Any, idea_id: str, name: str, strategies_dir: Path | str, *,
                  approved: bool, objections: list[str], reviewer: str,
                  role: str | None = None) -> Any:
    """Append the Validator's review of the file as it is right now."""
    from .artifacts import CodeReview

    path = find_strategy(strategies_dir, name)
    if path is None:
        raise ValueError(f"no strategy file {name}.py under {strategies_dir}")
    if approved and objections:
        raise ValueError("an approval carries no objections; object or approve, not both")
    if not approved and not objections:
        raise ValueError("a review that does not approve needs at least one objection")
    cr = store.read(idea_id, "code_review") or CodeReview()
    cr.reviews.append({"strategy": name, "hash": strategy_hash(path), "approved": approved,
                       "objections": list(objections), "reviewer": reviewer,
                       "at": datetime.now(UTC).isoformat()})
    return store.write(idea_id, "code_review", cr, role=role)


def rounds(store: Any, idea_id: str, name: str) -> int:
    """How many times this strategy has been sent back: Validator objections and failed
    look-ahead checks."""
    cr = store.read(idea_id, "code_review")
    objections = sum(1 for r in (cr.reviews if cr else [])
                     if r.get("strategy") == name and not r.get("approved"))
    leaks = sum(1 for r in read_lookahead(store.root, idea_id)
                if r.get("strategy") == name and r.get("status") == "failed")
    return objections + leaks


def open_objections(store: Any, idea_id: str, name: str, strategies_dir: Path | str) -> list[str]:
    cr = store.read(idea_id, "code_review")
    path = find_strategy(strategies_dir, name)
    if cr is None or path is None:
        return []
    r = _latest(cr.reviews, name, strategy_hash(path))
    return list(r["objections"]) if r and not r.get("approved") else []
