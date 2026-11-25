"""The code review between a strategy being written and any backtest of it.

The reviews are ``code`` entries of ``reviews.jsonl`` (the old ``code_review.json`` is carried
over on first read). The Validator reads the strategy against the spec and either approves it or
writes objections;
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


def strategy_names(idea: Any, plan: Any, requested: list[str] | tuple[str, ...] = (),
                   loop_variants: list[str] | tuple[str, ...] = ()) -> list[str]:
    """The strategy files an idea rests on: its own, any a plan variant names, the variants the
    loop approved, and any queued for review since."""
    names = [idea.strategy] if idea.strategy else []
    for v in (plan.variants if plan else []):
        n = str(v.get("strategy") or "").strip()
        if n and n not in names:
            names.append(n)
    for n in [*loop_variants, *requested]:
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


def read_reviews(ideas_dir: Path | str, idea_id: str) -> list[dict]:
    """Every code review, oldest first, as ``{strategy, hash, approved, objections, reviewer,
    at, iteration}``."""
    from .reviews import open_log

    return [{"strategy": e.get("strategy"), "hash": e["subject"], "approved": e["verdict"] == "approved",
             "objections": e["objections"], "reviewer": e["reviewer"], "at": e["at"],
             "iteration": e["iteration"]}
            for e in open_log(ideas_dir, idea_id).entries("code")]


def code_state(idea: Any, plan: Any, store: Any, strategies_dir: Path | str) -> CodeState:
    from .loop import loop_variants

    reviews = read_reviews(store.root, idea.id)
    checks = read_lookahead(store.root, idea.id)
    out = CodeState()
    for name in strategy_names(idea, plan, read_requests(store.root, idea.id),
                               loop_variants(store, idea.id)):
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


def record_review(store: Any, idea_id: str, name: str, strategies_dir: Path | str, *,
                  approved: bool, objections: list[str], reviewer: str,
                  role: str | None = None, iteration: int | None = None) -> dict:
    """Append the Validator's review of the file as it is right now to ``reviews.jsonl``, and
    return it as ``{strategy, hash, approved, objections, reviewer, at, iteration}``. The
    iteration is the loop's current one unless given."""
    from .reviews import open_log

    store.check_writer("code_review", role)
    path = find_strategy(strategies_dir, name)
    if path is None:
        raise ValueError(f"no strategy file {name}.py under {strategies_dir}")
    from .loop import current_iteration

    log = open_log(store.root, idea_id)
    e = log.append(
        "code", subject=strategy_hash(path), approved=approved, objections=list(objections),
        reviewer=reviewer, strategy=name,
        iteration=current_iteration(log) if iteration is None else iteration)
    return {"strategy": name, "hash": e["subject"], "approved": approved,
            "objections": e["objections"], "reviewer": reviewer, "at": e["at"],
            "iteration": e["iteration"]}


def rounds(store: Any, idea_id: str, name: str) -> int:
    """How many times this strategy has been sent back: Validator objections, failed look-ahead
    checks and crashes of its run."""
    from .reviews import open_log

    log = open_log(store.root, idea_id)
    return sum(1 for k in ("code", "lookahead", "run_error") for e in log.entries(k, strategy=name)
               if e["verdict"] == "objected")


def open_objections(store: Any, idea_id: str, name: str, strategies_dir: Path | str) -> list[str]:
    path = find_strategy(strategies_dir, name)
    if path is None:
        return []
    r = _latest(read_reviews(store.root, idea_id), name, strategy_hash(path))
    return list(r["objections"]) if r and not r.get("approved") else []


def variant_diff(strategies_dir: Path | str, name: str, base: str) -> str:
    """``name`` as a unified diff against ``base``, the last approved variant, so a later variant
    is read for what it changed. Empty when either file is missing."""
    import difflib

    new, old = find_strategy(strategies_dir, name), find_strategy(strategies_dir, base)
    if new is None or old is None:
        return ""
    return "".join(difflib.unified_diff(
        old.read_text().splitlines(keepends=True), new.read_text().splitlines(keepends=True),
        fromfile=old.name, tofile=new.name))
