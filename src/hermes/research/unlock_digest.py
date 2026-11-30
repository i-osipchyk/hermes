"""The holdout-unlock digest: what the owner reads before the one look is spent (ADR-0024).

The holdout can be read once per idea and the look cannot be taken back, so the driver does not
spend it on a role's say-so: it parks a ``holdout_unlock`` approval with this digest and waits.
Everything here is computed. It answers four questions an owner needs before saying yes: which run
the look is spent on, what the in-sample gate saw (and what it did not measure), how many things
were tried to find it, and whether it holds on the spec's other instruments, next to the spec's
own falsifier, which Hermes does not try to parse.
"""

from __future__ import annotations

import json
from typing import Any

from .instruments import losers, read_report, unmeasured
from .validation_fill import ALL_AXES, _summary, costs_summary


def _fmt(x: Any, nd: int = 2) -> str:
    return "n/a" if x is None else f"{x:.{nd}f}"


def _axes_ran(ledger: Any, run_key: str) -> tuple[list[str], list[str]]:
    path = ledger.path / run_key / "analysis.json"
    axes = ({a["axis"]: a for a in json.loads(path.read_text()).get("axes", [])}
            if path.exists() else {})
    ran = [a for a in ALL_AXES if axes.get(a, {}).get("ran")]
    return ran, [a for a in ALL_AXES if a not in ran]


def build_unlock_digest(idea_id: str, *, book: Any, store: Any, ledger: Any, registry: Any,
                        ideas_dir: Any) -> dict:
    idea = book.get(idea_id)
    v = store.read(idea.id, "validation")
    spec = store.read(idea.id, "spec")
    key = v.candidate_run if v else ""
    rec = ledger.load(key) if key else None
    mine = _summary(ledger, key)
    eff = registry.effective_trials(idea.id)
    clusters = registry.clusters(idea.id)
    variants = sum(len(c.keys) for c in clusters)
    ran, not_ran = _axes_ran(ledger, key) if key else ([], list(ALL_AXES))
    report = read_report(ideas_dir, idea.id)
    wanted = list(getattr(spec, "instruments", None) or [])
    covered = [r["ticker"] for r in (report or {}).get("rows", []) if not r.get("error")]
    bad = losers(report)
    gaps = unmeasured(report)

    ticker = rec.meta.ticker if rec else ""
    problems = []
    if bad:
        problems.append(f"the frozen rule loses on {', '.join(bad)}")
    if gaps:
        problems.append(f"it could not be run on {', '.join(gaps)}")
    if len(wanted) > 1 and report is None:
        problems.append(f"the spec names {len(wanted)} instruments and none but {ticker} was run")
    tier = mine.tier or (v.evidence if v else "")
    gate = (f"in-sample gate passes: evidence tier {tier or 'n/a'}, DSR {_fmt(mine.dsr)}, null p "
            f"{_fmt(mine.null_p, 3)}" if v else "no validation on file")
    if problems:
        rec_text = ("do not approve yet: " + "; ".join(problems) + ". The spec's falsifier says: "
                    + (getattr(spec, "falsifier", "") or "n/a")[:400])
    else:
        rec_text = (f"approve if you accept the unmeasured axes: {gate}"
                    + (f"; holds on all {len(covered)} instruments run" if covered else ""))
    return {
        "idea": idea.id, "title": idea.title, "strategy": rec.meta.strategy if rec else "",
        "candidate_run": key, "ticker": ticker,
        "window": {"start": rec.meta.start, "end": rec.meta.end} if rec else {},
        "gate": {"evidence": tier, "dsr": mine.dsr, "null_p": mine.null_p,
                 "n_eff": eff.n_eff, "n_variants": variants,
                 "dsr_all_variants": mine.dsr_all_variants,
                 "costs": costs_summary(mine.costs)},
        "axes_measured": ran, "axes_not_measured": not_ran,
        "instruments": {"spec": wanted, "covered": covered, "losers": bad, "failed": gaps,
                        "rows": (report or {}).get("rows", [])},
        "falsifier": getattr(spec, "falsifier", "") or "",
        "recommendation": rec_text,
        "evidence": [str(store.path(idea.id, n)) for n in ("validation", "measurements", "spec")
                     if store.path(idea.id, n).exists()],
    }


def unlock_question(digest: dict) -> str:
    g = digest["gate"]
    return (f"Spend the one holdout look of '{digest['title']}' on {digest['strategy']} "
            f"(run {digest['candidate_run'][:8]}, {digest['ticker']})? It cannot be taken back, "
            f"one look per idea. In-sample: evidence {g['evidence'] or 'n/a'}, DSR "
            f"{_fmt(g['dsr'])} (all {g['n_variants']} variants counted: {_fmt(g['dsr_all_variants'])}), "
            f"N_eff {_fmt(g['n_eff'], 1)}.")

