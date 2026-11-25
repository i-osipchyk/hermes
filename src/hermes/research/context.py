"""The context pack — what one iteration needs, in one command.

A fresh session starts from this instead of reading every idea record: the idea, its spec,
the plan joined to the runs that executed it, the trial clusters and where each count came
from, the validator's view and the holdout state, the lessons of its parent and of the ideas
that informed it, the part of the thesis that concerns its tags, and its open approvals.
Deterministic (no clock, sorted keys) and size-capped (``render_context``).
"""

from __future__ import annotations

import json
from dataclasses import asdict
from pathlib import Path
from typing import Any

from .artifacts import PLAN_AXES
from .data_fetch import read_data_report
from .lookahead_check import read_lookahead
from .source_catalogue import catalogue_doc
from .spec_review import spec_entries
from .thesis import DEFAULT_THESIS_PATH, read_thesis

HISTORY_TAIL = 5
_METRICS = ("sharpe", "num_trades", "total_return", "max_drawdown", "win_rate")


def build_context(idea_id: str, *, book: Any, store: Any, ledger: Any, registry: Any,
                  approvals: Any, reads: Any,
                  thesis_path: Path = DEFAULT_THESIS_PATH,
                  strategies_dir: Path | str | None = None) -> dict:
    idea = book.get(idea_id)
    record = idea.to_dict()
    record["history"] = record["history"][-HISTORY_TAIL:]
    spec = store.read(idea.id, "spec")
    plan = store.read(idea.id, "plan")
    validation = store.read(idea.id, "validation")
    from .code_review import read_reviews
    code_reviews = read_reviews(store.root, idea.id)
    plan_review = store.read(idea.id, "plan_review")
    lessons_review = store.read(idea.id, "lessons_review")
    code_state_section = None
    if strategies_dir is not None and idea.strategy:
        from .code_review import code_state
        cs = code_state(idea, plan, store, strategies_dir)
        code_state_section = {"approved": cs.approved, "pending": cs.pending,
                              "objected": cs.objected, "missing": cs.missing,
                              "unchecked": cs.unchecked, "leaky": cs.leaky}

    diff_section = None
    if strategies_dir is not None and idea.strategy:
        from .code_review import variant_diff
        from .loop import loop_variants
        names = [idea.strategy, *loop_variants(store, idea.id)]
        if len(names) > 1:           # a later variant is read as a diff against the one before
            diff_section = {"variant": names[-1], "base": names[-2],
                            "diff": variant_diff(strategies_dir, names[-1], names[-2])}

    lookahead_section = read_lookahead(store.root, idea.id)[-HISTORY_TAIL:]

    runs = [e for e in ledger.entries() if e.meta.idea == idea.id]
    plan_section = None
    if plan is not None:
        variants = []
        for v in plan.variants:
            keys = sorted(e.key for e in runs if e.meta.variant == v.get("id"))
            variants.append({**v, "ran": bool(keys),
                             "runs": [{"key": k, "note": next(
                                 e.meta.note for e in runs if e.key == k)} for k in keys]})
        plan_section = {"variants": variants, "budget": plan.budget, "review": plan.review,
                        "locked": bool(plan.locked_hash)}

    eff = registry.effective_trials(idea.id)
    clusters = []
    for c in registry.clusters(idea.id):
        rec = ledger.load(c.representative)
        metrics = {k: rec.metrics.get(k) for k in _METRICS if rec and k in rec.metrics}
        clusters.append({"representative": c.representative, "keys": c.keys,
                         "metrics": metrics})
    declared = set(book.get(idea.id).informed_by)
    trials = {
        "own": eff.own, "inherited": dict(eff.inherited), "batch_floor": eff.batch_floor,
        "n_eff": eff.n_eff, "clusters": clusters,
        "inherited_from": {i: ("declared" if i in declared else "read")
                           for i in eff.inherited},
    }

    holdout_path = store.root / idea.id / "holdout.json"
    holdout: dict = {"state": "none"}
    if holdout_path.exists():
        h = json.loads(holdout_path.read_text())
        holdout = {k: h.get(k) for k in ("state", "passed", "window", "required_psr")
                   if k in h}

    sources = [idea.parent] if idea.parent else []
    sources += [i for i in registry.informing(idea.id) if i not in sources]
    lessons = []
    for other in sources:
        les = store.read(other, "lessons")
        if les is not None:
            title = book.get(other).title
            lessons.append({"idea": other, "title": title, **{
                k: getattr(les, k) for k in ("outcome", "failure", "would_change_my_mind",
                                             "next_hypotheses", "surprises", "infra_gaps")}})

    ctx = {
        "idea": record,
        "spec": asdict(spec) if spec else None,
        "data": {"report": read_data_report(store.root, idea.id),
                 "sources": catalogue_doc()},          # what spec.sources may name, and when
        "axes": {"choose_from": list(PLAN_AXES), "always_fixed": ["instrument"]},
        "plan": plan_section,
        "plan_reviews": plan_review.reviews if plan_review else [],
        "spec_reviews": spec_entries(store, idea.id),
        "lessons_reviews": lessons_review.reviews if lessons_review else [],
        "code_review": {"reviews": code_reviews} if code_reviews else None,
        "code_state": code_state_section,
        "lookahead": lookahead_section,
        "trials": trials,
        "validation": asdict(validation) if validation else None,
        "holdout": holdout,
        "lessons": lessons,
        "approvals": [asdict(a) for a in approvals.all(pending_only=True, idea=idea.id)],
        "thesis": read_thesis(thesis_path).excerpt(idea.tags),
    }
    if diff_section is not None:
        ctx["variant_diff"] = diff_section
    from .reviews import ReviewLog
    crashes = ReviewLog(store.root, idea.id).entries("run_error")[-HISTORY_TAIL:]
    if crashes:         # what the Quant fixes when a variant would not run, or never traded
        ctx["run_errors"] = [{"strategy": e.get("strategy"), "iteration": e["iteration"],
                              "error": e["objections"][0], "at": e["at"]} for e in crashes]
    measurements = store.read(idea.id, "measurements")
    if measurements is not None:
        ctx["measurements"] = asdict(measurements)
        ctx["loop"] = _loop_section(idea, spec, store, runs)
        proposal = store.read(idea.id, "proposal")
        if proposal is not None and proposal.iteration == ctx["loop"]["iteration"] + 1:
            ctx["proposal"] = asdict(proposal)
    return ctx


def _loop_section(idea: Any, spec: Any, store: Any, runs: list) -> dict:
    """The variant loop so far: each variant, the axis it spent and what its runs showed, and what
    the open axes can still take."""
    from .loop import approved_proposals, axes_used, capacity_left, current_iteration
    from .reviews import ReviewLog

    log = ReviewLog(store.root, idea.id)
    used = axes_used(log)
    rows = [{"id": "v0", "strategy": idea.strategy, "axis": "baseline",
             "change": "the rule as specified"}]
    rows += [{"id": f"v{e['iteration']}", "strategy": e["variant_name"], "axis": e["axis"],
              "change": e.get("change", "")} for e in approved_proposals(log)]
    for row in rows:
        row["runs"] = [{"key": e.key, "kind": e.meta.kind, "note": e.meta.note}
                       for e in runs if e.meta.variant == row["id"]]
    open_axes = [str(a.get("axis")) for a in (spec.axes if spec else [])]
    return {"iteration": current_iteration(log), "variants": rows, "axes_used": used,
            "open_axes": open_axes, "capacity_left": capacity_left(spec, used) if spec else 0}


def render_context(ctx: dict, max_chars: int = 12_000) -> str:
    """Sections in priority order; the lowest-priority ones are clipped first."""
    parts: list[str] = []
    for name, body in ctx.items():
        text = body if isinstance(body, str) else json.dumps(body, indent=2, sort_keys=True,
                                                            default=str)
        parts.append(f"## {name}\n{text if text and text != 'null' else '(none)'}\n")
    out = ""
    marker = "\n[…truncated]"
    for part in parts:
        if len(out) + len(part) <= max_chars:
            out += part + "\n"
            continue
        room = max_chars - len(out) - len(marker)
        if room > 40:
            out += part[:room] + marker
        elif out:
            out = out[:max_chars - len(marker)] + marker
        break
    return out.rstrip("\n")[:max_chars]
