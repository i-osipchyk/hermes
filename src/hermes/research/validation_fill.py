"""The Validator's mechanical half (phase 4 §3): everything in ``validation.json`` that can be
computed is computed here, so the Validator interprets and does not calculate.

Reads the stored ``analysis.json`` of the best trial cluster, the trial registry, the holdout
record and the reads audit. An axis that did not run is listed with the command that would
measure it — never presented as clean (CLAUDE.md). The **recommendation** is the in-sample gate
(``unlock.evaluate_gate``'s thresholds) applied to those numbers; the Validator may only be as
cautious as it or more (``ArtifactStore`` enforces that), so a thin model cannot talk itself
into ``ready_for_unlock`` against the numbers.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from .analysis import ALL_AXES
from .artifacts import Measurements, Validation
from .pipeline import ran_variants, variants_without_trades
from .reads import audit_informed_by
from .unlock import MAX_NULL_P, MIN_DSR, PASSING_TIERS

REQUIRED_AXES = ("validation", "deflation", "null", "costs")


def _holdout_state(store: Any, idea_id: str) -> str:
    path = store.root / idea_id / "holdout.json"
    if not path.exists():
        return "locked"
    rec = json.loads(path.read_text())
    if rec.get("state") == "done":
        return "unlocked:passed" if rec.get("passed") else "unlocked:failed"
    return "unlocked:started"


def _plan_check(idea_id: str, plan: Any, ledger: Any, registry: Any) -> dict:
    planned = [v["id"] for v in plan.variants] if plan else []
    ran = ran_variants(ledger, idea_id)
    variant_of = {e.key: e.meta.variant for e in ledger.entries() if e.meta.idea == idea_id}
    shared = []
    for c in registry.clusters(idea_id):
        vs = sorted({variant_of.get(k) for k in c.keys if variant_of.get(k)})
        if len(vs) > 1:
            shared.append(vs)
    return {"planned_not_run": [v for v in planned if v not in ran],
            "ran_without_trades": variants_without_trades(ledger, idea_id),
            "run_not_planned": sorted(ran - set(planned)),
            "variants_sharing_a_cluster": shared}


def best_candidate(idea_id: str, *, ledger: Any, registry: Any) -> tuple[str, float | None]:
    """The trial cluster representative with the best Sharpe: the run the verdict, and the
    holdout, would rest on. ``("", None)`` when the idea has no trials."""
    best_key, best_sharpe = "", None
    for c in registry.clusters(idea_id):
        rec = ledger.load(c.representative)
        sharpe = (rec.metrics.get("sharpe") if rec else None)
        if sharpe is not None and (best_sharpe is None or sharpe > best_sharpe):
            best_key, best_sharpe = c.representative, sharpe
    return best_key, best_sharpe


def unmeasured_required(ledger: Any, run_key: str) -> list[str]:
    """The axes the recommendation needs that the run's stored ``analysis.json`` does not
    carry as measured. The driver measures these before it fills, so a first pass does not
    answer "not measured" about things nobody had run."""
    path = ledger.path / run_key / "analysis.json"
    axes = ({a["axis"]: a for a in json.loads(path.read_text()).get("axes", [])}
            if path.exists() else {})
    return [a for a in REQUIRED_AXES if not axes.get(a, {}).get("ran")]


def costs_summary(costs: dict) -> dict:
    """Gross (x0), net (x1) and doubled-cost (x2) return from the ``costs`` axis data, with the
    same in bp per trade. ``{}`` when the axis did not run. Computed here, never by the model."""
    gross, net, heavy = (costs.get(m, {}) for m in ("0.0", "1.0", "2.0"))
    if net.get("total_return") is None or gross.get("total_return") is None:
        return {}
    trades = net.get("num_trades") or 0

    def bp(ret: float | None) -> float | None:
        return None if ret is None or not trades else round(ret * 1e4 / trades, 2)

    out = {"trades": trades, "gross_return": gross["total_return"],
           "net_return": net["total_return"], "double_cost_return": heavy.get("total_return"),
           "gross_bp_per_trade": bp(gross["total_return"]),
           "net_bp_per_trade": bp(net["total_return"]),
           "double_cost_bp_per_trade": bp(heavy.get("total_return"))}
    out["cost_drag_bp_per_trade"] = (None if not trades else
                                     round(out["gross_bp_per_trade"] - out["net_bp_per_trade"], 2))
    return out


@dataclass
class _Summary:
    """What one run's stored ``analysis.json`` says, ready to put in a verdict file."""

    axes: dict
    pointers: dict
    not_measured: list[dict]
    tier: str
    quality: dict
    dsr: float | None
    null_p: float | None
    costs: dict


def _summary(ledger: Any, key: str) -> _Summary:
    analysis: dict = {}
    if key:
        path = ledger.path / key / "analysis.json"
        if path.exists():
            analysis = json.loads(path.read_text())
    axes = {a["axis"]: a for a in analysis.get("axes", [])}
    pointers = {name: {"run": key, "ran": a.get("ran", False), "note": a.get("note", ""),
                       "error": a.get("error")} for name, a in axes.items()}
    not_measured = [{"axis": name, "command": f"hermes analyze {key or '<run-key>'} "
                                              f"--axes {name}"}
                    for name in ALL_AXES if not axes.get(name, {}).get("ran")]

    def data(name: str) -> dict:
        a = axes.get(name, {})
        return a.get("data", {}) if a.get("ran") else {}

    quality = data("validation").get("sample_quality", {})
    return _Summary(axes, pointers, not_measured, quality.get("tier", ""), quality,
                    data("deflation").get("dsr"), data("null").get("p_value"), data("costs"))


def fill_validation(idea_id: str, *, book: Any, store: Any, ledger: Any, registry: Any,
                    reads: Any) -> Validation:
    idea = book.get(idea_id)
    plan = store.read(idea.id, "plan")
    eff = registry.effective_trials(idea.id)
    clusters = registry.clusters(idea.id)
    audit = audit_informed_by(book, reads, idea.id)

    best_key, best_sharpe = best_candidate(idea.id, ledger=ledger, registry=registry)
    sm = _summary(ledger, best_key)
    tier, dsr, null_p = sm.tier, sm.dsr, sm.null_p
    holdout = _holdout_state(store, idea.id)

    rec_, why = _recommend(clusters, best_sharpe, sm.axes, tier, dsr, null_p, audit,
                           (plan.budget.get("max_clusters", 5) if plan else 5), idea.id,
                           best_key, holdout)
    return Validation(
        recommendation=rec_, recommendation_reason=why, candidate_run=best_key,
        evidence="sufficient" if tier in PASSING_TIERS else "insufficient",
        evidence_reason=("" if tier in PASSING_TIERS else sm.quality.get("tier_reason")
                         or "the validation axis was not measured"),
        n_eff=float(eff.n_eff), dsr=dsr, null_p=null_p, holdout_state=holdout, axes=sm.pointers,
        not_measured=sm.not_measured, costs_summary=costs_summary(sm.costs),
        read_not_declared=list(audit["read_not_declared"]),
        plan_check=_plan_check(idea.id, plan, ledger, registry))


def fill_loop(idea_id: str, *, iteration: int, variant: str, run_key: str, book: Any,
              store: Any, ledger: Any, registry: Any, reads: Any) -> tuple[Measurements, Validation]:
    """The two computed halves of a variant loop pass.

    ``Measurements`` is what was measured of **this variant's run** (the Quant reads it).
    ``Validation`` carries only what the Quant must not aim at: the computed ``recommendation``
    and the ``candidate_run``, both over the best trial cluster of the whole idea. The cluster
    budget is the loop's axis cap, so it is not a reason to reject here."""
    idea = book.get(idea_id)
    eff = registry.effective_trials(idea.id)
    clusters = registry.clusters(idea.id)
    audit = audit_informed_by(book, reads, idea.id)
    holdout = _holdout_state(store, idea.id)

    mine = _summary(ledger, run_key)
    variant_of = {e.key: e.meta.variant for e in ledger.entries() if e.meta.idea == idea.id}
    sharing = sorted({variant_of[k] for c in clusters if run_key in c.keys for k in c.keys
                      if k != run_key and variant_of.get(k)} - {variant_of.get(run_key)})
    measurements = Measurements(
        iteration=iteration, variant=variant, run_key=run_key, n_eff=float(eff.n_eff),
        dsr=mine.dsr, null_p=mine.null_p,
        evidence="sufficient" if mine.tier in PASSING_TIERS else "insufficient",
        evidence_reason=("" if mine.tier in PASSING_TIERS else mine.quality.get("tier_reason")
                         or "the validation axis was not measured"),
        holdout_state=holdout, axes=mine.pointers, not_measured=mine.not_measured,
        costs_summary=costs_summary(mine.costs), shares_cluster_with=sharing)

    best_key, best_sharpe = best_candidate(idea.id, ledger=ledger, registry=registry)
    cand = _summary(ledger, best_key)
    rec_, why = _recommend(clusters, best_sharpe, cand.axes, cand.tier, cand.dsr, cand.null_p,
                           audit, None, idea.id, best_key, holdout)
    validation = Validation(recommendation=rec_, recommendation_reason=why,
                            candidate_run=best_key,
                            read_not_declared=list(audit["read_not_declared"]))
    return measurements, validation


def _recommend(clusters: list, best_sharpe: float | None, axes: dict, tier: str,
               dsr: float | None, null_p: float | None, audit: dict, max_clusters: int | None,
               idea_id: str, key: str, holdout: str) -> tuple[str, str]:
    if holdout != "locked":
        return "reject" if holdout == "unlocked:failed" else "continue", \
            f"the holdout is already {holdout}"
    if not clusters or best_sharpe is None:
        return "continue", "no trials have been recorded for this idea"
    missing = [a for a in REQUIRED_AXES if not axes.get(a, {}).get("ran")]
    if missing:
        cmds = "; ".join(f"hermes analyze {key} --axes {a}" for a in missing)
        return "continue", f"not measured: {', '.join(missing)} ({cmds})"
    failed = []
    if tier not in PASSING_TIERS:
        failed.append(f"tier {tier!r} (need one of {PASSING_TIERS})")
    if dsr is None or dsr < MIN_DSR:
        failed.append(f"DSR {dsr} (need >= {MIN_DSR})")
    if null_p is None or null_p >= MAX_NULL_P:
        failed.append(f"null p {null_p} (need < {MAX_NULL_P})")
    if not failed:
        if audit["read_not_declared"]:
            return "continue", ("passes the gate, but the idea read results it did not declare "
                                f"informed_by: {', '.join(audit['read_not_declared'])}")
        return "ready_for_unlock", "the in-sample gate passes"
    if best_sharpe <= 0:
        return "reject", f"no cluster has a positive Sharpe (best {best_sharpe:.2f}); " + \
            "; ".join(failed)
    if max_clusters is not None and len(clusters) >= max_clusters:
        return "reject", f"the cluster budget ({max_clusters}) is spent; " + "; ".join(failed)
    return "continue", "the gate fails: " + "; ".join(failed)
