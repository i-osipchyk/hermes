"""The forward-test digest: everything the owner needs to decide on a validated idea, computed.

Step 8 of the pipeline is the owner's, and a decision needs more than a status: the numbers
that earned it (evidence, deflated Sharpe, holdout), the Researcher's reading, and whether it is a
*new bet* or the same one already in the book (ADR-0011 step 4, ``hermes correlate``). Hermes
computes it; the recommendation is a rule, not an opinion, and "forward test" stays a
suggestion — Hermes has no live venue.
"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from ..backtest.correlation import REDUNDANT_ABOVE, correlate_curves

_BOOK = ("validated", "ready_to_forward_test")


def _curve(rec: Any) -> list[tuple[datetime, float]]:
    return [(datetime.fromisoformat(ts), float(eq))
            for ts, eq in rec.result.get("equity_curve", [])]


def _portfolio(idea: Any, validation: Any, *, book: Any, store: Any, ledger: Any) -> dict:
    """How the candidate's returns relate to every other idea already validated."""
    mine = ledger.load(validation.candidate_run) if validation and validation.candidate_run else None
    curves = {idea.id: _curve(mine)} if mine else {}
    for other in book.all():
        if other.id == idea.id or other.status not in _BOOK:
            continue
        ov = store.read(other.id, "validation")
        rec = ledger.load(ov.candidate_run) if ov and ov.candidate_run else None
        if rec:
            curves[other.id] = _curve(rec)
    titles = {i.id: i.title for i in book.all()}
    out: dict = {"others": [], "redundant_with": [], "measured": False, "note": ""}
    if idea.id not in curves:
        out["note"] = "the candidate run has no stored equity curve"
        return out
    if len(curves) < 2:
        out["note"] = "no other validated idea to compare with"
        return out
    try:
        m = correlate_curves(curves, frequency="D")
    except (ValueError, KeyError) as e:
        out["note"] = f"correlation not measurable: {e}"
        return out
    out["measured"] = True
    for oid in curves:
        if oid == idea.id:
            continue
        c = m.pair(idea.id, oid)
        out["others"].append({"idea": oid, "title": titles.get(oid, ""), "correlation": c})
        if c is not None and abs(c) >= REDUNDANT_ABOVE:
            out["redundant_with"].append(oid)
    out["diversification_ratio"] = m.diversification_ratio
    return out


def _fmt(x: Any, nd: int = 2) -> str:
    return "n/a" if x is None else f"{x:.{nd}f}"


def build_forward_digest(idea_id: str, *, book: Any, store: Any, ledger: Any) -> dict:
    idea = book.get(idea_id)
    v = store.read(idea.id, "validation")
    lessons = store.read(idea.id, "lessons")
    hpath = store.root / idea.id / "holdout.json"
    h = json.loads(hpath.read_text()) if hpath.exists() else {}
    hold = {"passed": h.get("passed"), "window": h.get("window"),
            "required_psr": h.get("required_psr"), "prior_looks": h.get("prior_looks"),
            **(h.get("holdout") or {})}
    portfolio = _portfolio(idea, v, book=book, store=store, ledger=ledger)

    prior = hold.get("prior_looks") or 0
    if (idea.validation_basis or "").startswith("none"):
        rec = ("do not approve: it was validated before the holdout existed "
               f"({idea.validation_basis}); re-run it under the current engine first")
    elif hold.get("passed") is not True:
        rec = "do not approve: there is no passed holdout on record"
    else:
        earned = (f"passed the holdout (PSR {_fmt(hold.get('psr'))}, need "
                  f"{_fmt(hold.get('required_psr'))}; {prior} earlier look(s) at this instrument), "
                  f"evidence {(v.evidence if v else '') or 'n/a'}, DSR {_fmt(v.dsr if v else None)}")
        if portfolio["redundant_with"]:
            names = ", ".join(portfolio["redundant_with"])
            rec = (f"review: {earned}; but it is redundant with {names} (correlation at or above "
                   f"{REDUNDANT_ABOVE:.0%}) — a replacement for it, not an addition")
        elif portfolio["measured"]:
            top = max(abs(o["correlation"] or 0) for o in portfolio["others"])
            rec = (f"approve: {earned}; correlation with the {len(portfolio['others'])} other "
                   f"validated idea(s) is at most {top:.2f}")
        else:
            rec = f"approve: {earned}; {portfolio['note']}, so it is a new bet by default"

    evidence = [str(store.path(idea.id, n)) for n in ("validation", "measurements", "lessons", "spec")
                if store.path(idea.id, n).exists()]
    if hpath.exists():
        evidence.insert(1, str(hpath))
    return {
        "idea": idea.id, "title": idea.title, "strategy": idea.strategy, "verdict": idea.verdict,
        "validation_basis": idea.validation_basis,
        "candidate_run": v.candidate_run if v else "", "evidence_grade": v.evidence if v else "",
        "n_eff": v.n_eff if v else None, "dsr": v.dsr if v else None,
        "null_p": v.null_p if v else None,
        "in_sample_sharpe": h.get("in_sample_sharpe"), "holdout": hold,
        "lessons": {"outcome": lessons.outcome if lessons else "",
                    "would_change_my_mind": lessons.would_change_my_mind if lessons else ""},
        "portfolio": portfolio, "evidence": evidence, "recommendation": rec,
    }


def forward_question(digest: dict) -> str:
    h = digest["holdout"]
    return (f"Suggest '{digest['title']}' for a forward test (in a separate repo; Hermes cannot "
            f"forward test)? Holdout PSR {_fmt(h.get('psr'))} over {h.get('n_trades', 'n/a')} "
            f"trades, evidence {digest['evidence_grade'] or 'n/a'}, DSR {_fmt(digest['dsr'])}, "
            f"N_eff {_fmt(digest['n_eff'], 1)}.")
