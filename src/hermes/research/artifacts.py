"""Per-idea artifacts — what an iteration needs to know about an idea lives in files.

``research/ideas/<id>/`` holds ``spec.json``, ``plan.json``, ``validation.json`` and
``lessons.json`` (``trials.json`` and ``holdout.json`` are written by the CLI, ``reads.jsonl``
by the reads log). They are committed like ``ideas.json``: work product, not cache.

Three rules make them more than a notebook:

* **Role permissions.** ``validation.json`` is the Validator's alone, so the agent that wants
  the verdict cannot write it. The role is ``HERMES_ROLE``. Honest limit (as ADR-0012): it is
  an env var, so a determined agent with a shell can bypass it; the driver launches each role
  with its own value and ``history`` makes a bypass visible, not impossible.
* **The plan lock.** Once the Validator approves ``plan.json``, its variants are frozen by hash;
  adding a variant is an *amendment* that needs review again. No variant runs unplanned.
* **Structural validators.** ``validate_spec`` / ``validate_plan`` check shape only — every
  number named, a falsifier present, no parameter nudge passed off as an axis. Whether the
  plan is *good* is the Validator's judgement.

Every file is strict JSON (``jsonsafe``) and written atomically (temp file, then rename).
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from collections.abc import Collection
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from .jsonsafe import decode_nonfinite, encode_nonfinite

DEFAULT_IDEAS_DIR = Path("research/ideas")
SCHEMA_VERSION = 1

# What a plan variant may change. A parameter nudge (fast 10 → 12) is deliberately not here:
# it is the search the plan exists to prevent.
PLAN_AXES = ("entry", "exit", "regime_filter", "instrument", "timeframe", "horizon")
BASELINE_AXIS = "baseline"       # the rule as specified, nothing changed: what the rest are read against
_NUDGE_AXES = ("param", "params", "parameter", "parameters", "threshold", "nudge", "tuning")
# Specs from schema 2 declare which axes later variants may change. The instrument is never one
# of them: another instrument is another idea, and the owner approves that.
SPEC_SCHEMA_VERSION = 2
OPEN_AXES = tuple(a for a in PLAN_AXES if a != "instrument")
MAX_EXTENSIONS = 3
MAX_PARAMETERS = 3
MAX_AXIS_USES = 2        # a spec axis may be used by at most this many approved variants

ROLES = ("researcher", "quant", "validator", "developer", "strategist")
# How cautious a verdict is: the Validator may move down this list from the recommendation,
# never up it. ("" is a validation.json that has been filled but not yet judged.)
VERDICT_ORDER = {"reject": 0, "continue": 1, "ready_for_unlock": 2}
_NO_ROLE = (None, "", "owner")           # the human: not restricted


class ArtifactPermission(PermissionError):
    """A role wrote an artifact it does not own."""


class PlanLocked(ValueError):
    """The variants of a reviewed plan changed without an amendment."""


class VerdictLoosened(ValueError):
    """A verdict was more permissive than the computed recommendation."""


# --- the artifacts ---------------------------------------------------------------


@dataclass
class Spec:
    """``spec.json`` — unambiguous rules, every invented number named."""

    claim: str = ""
    mechanism: str = ""
    instruments: list[str] = field(default_factory=list)
    timeframes: list[str] = field(default_factory=list)
    sources: dict = field(default_factory=dict)                   # instrument -> data source name
    window: dict = field(default_factory=dict)                    # {start, end} ISO dates
    data_needs: list[str] = field(default_factory=list)
    entry: str = ""
    exit: str = ""
    sizing: str = ""
    parameters: list[dict] = field(default_factory=list)          # declared Parameters
    extra_parameters_justification: str = ""
    invented_numbers: list[dict] = field(default_factory=list)    # {name, value, why}
    lookahead: str = ""
    expected_sign: str = ""
    expected_size: str = ""
    falsifier: str = ""
    infra_needs: list[str] = field(default_factory=list)
    strategy_path: str = ""
    axes: list[dict] = field(default_factory=list)       # open: {axis, reason, options?}
    fixed: list[dict] = field(default_factory=list)      # fixed by the hypothesis: {axis, why}
    schema_version: int = SPEC_SCHEMA_VERSION


@dataclass
class Proposal:
    """``proposal.json`` — the Quant's recommendation for the next variant (variant loop). It
    only recommends: the Validator's ``continue`` approves it, and Hermes records the approval in
    ``reviews.jsonl``. ``iteration`` is the variant it proposes (v1, v2, ...); v0 comes from the
    spec."""

    iteration: int = 0
    recommendation: str = ""        # propose | stop
    reading: str = ""               # what the last variant's numbers and trades say
    axis: str = ""                  # one open axis of the spec
    change: str = ""                # what differs from the last approved variant
    variant_name: str = ""          # the strategy file stem, ``<strategy>_v<iteration>``
    would_count_against: str = ""   # the result that would make this variant a failure
    schema_version: int = SCHEMA_VERSION


@dataclass
class Measurements:
    """``measurements.json`` — what Hermes measured for one variant, written by the
    deterministic ``run_and_measure`` step and readable by the Quant. The computed fields that
    hint at a verdict (``recommendation``, ``candidate_run``) stay in ``validation.json``."""

    iteration: int | None = None     # the variant these numbers are of; None = nothing measured
    variant: str = ""                # strategy file stem
    run_key: str = ""
    n_eff: float | None = None
    dsr: float | None = None
    null_p: float | None = None
    evidence: str = ""               # sufficient | insufficient
    evidence_reason: str = ""
    holdout_state: str = ""
    axes: dict = field(default_factory=dict)             # axis -> pointer into analysis.json
    not_measured: list[dict] = field(default_factory=list)   # {axis, command}
    costs_summary: dict = field(default_factory=dict)
    shares_cluster_with: list[str] = field(default_factory=list)   # earlier variants it duplicates
    schema_version: int = SCHEMA_VERSION


@dataclass
class Plan:
    """``plan.json`` — the pre-registered test plan."""

    variants: list[dict] = field(default_factory=list)   # {id, axis, change, tests, decision_rule}
    budget: dict = field(default_factory=lambda: {"max_clusters": 5,
                                                  "max_extensions": MAX_EXTENSIONS})
    review: dict = field(default_factory=dict)           # {approved, objections, reviewer}
    locked_hash: str | None = None
    amendments: list[dict] = field(default_factory=list)  # {at, replaced_hash, by}
    schema_version: int = SCHEMA_VERSION


@dataclass
class Validation:
    """``validation.json`` — the Validator's verdict. Nobody else writes it."""

    verdict: str = ""        # reject | continue | ready_for_unlock — the Validator's, never looser
                             # than ``recommendation``
    recommendation: str = ""             # computed by hermes (validation_fill); immutable to the agent
    recommendation_reason: str = ""
    candidate_run: str = ""              # the cluster representative the holdout would be spent on
    rationale: str = ""                  # the Validator's reading (judgement)
    override_reason: str = ""            # why the verdict is more cautious than the recommendation
    failure: dict | None = None          # {kind, assumption, detail}; required for ``reject``
    evidence: str = ""       # sufficient | insufficient — how much evidence there is, NOT how good
    evidence_reason: str = ""            # why it is insufficient (trades, span, coverage, holdout)
    n_eff: float | None = None
    dsr: float | None = None
    null_p: float | None = None
    holdout_state: str = ""
    axes: dict = field(default_factory=dict)             # axis -> pointer into analysis.json
    not_measured: list[dict] = field(default_factory=list)   # {axis, command}
    costs_summary: dict = field(default_factory=dict)    # gross/net/2x-cost return, computed
    objections: list[str] = field(default_factory=list)
    read_not_declared: list[str] = field(default_factory=list)   # ideas read but not declared
    plan_check: dict = field(default_factory=dict)       # planned_not_run, run_not_planned, shared
    schema_version: int = SCHEMA_VERSION


@dataclass
class Lessons:
    """``lessons.json`` — the Researcher's reflection. Its presence means 'reflected'."""

    tested: dict = field(default_factory=dict)           # cluster ids, run keys
    outcome: str = ""
    failure: dict | None = None
    would_change_my_mind: str = ""
    next_hypotheses: list[dict] = field(default_factory=list)  # {title, hypothesis, informed_by}
    infra_gaps: list[str] = field(default_factory=list)
    surprises: list[str] = field(default_factory=list)
    written_at: str = ""                                 # set by the store when written
    schema_version: int = SCHEMA_VERSION


@dataclass
class CodeReview:
    """``code_review.json`` — the Validator's reading of each strategy file against the spec.
    Append-only: ``{strategy, hash, approved, objections, reviewer, at}``. An approval is of one
    file's bytes (``hash``), so an edit afterwards is unreviewed again."""

    reviews: list[dict] = field(default_factory=list)
    schema_version: int = SCHEMA_VERSION


@dataclass
class PlanReview:
    """``plan_review.json`` — every review of the plan, append-only, kept by the store.
    ``{plan_hash, approved, objections, reviewer, at, amendments}``: ``plan_hash`` is the
    variants the Validator read, ``amendments`` how many amendments the plan had by then. The
    plan itself only carries the latest review (a rewrite resets it); this is the history."""

    reviews: list[dict] = field(default_factory=list)
    schema_version: int = SCHEMA_VERSION


@dataclass
class LessonsReview:
    """``lessons_review.json`` — the Validator's reading of ``lessons.json`` against the numbers,
    append-only: ``{lessons_hash, approved, objections, children, reviewer, at}``. ``children`` is
    ``{title, decision: keep | drop, reason}`` per proposed hypothesis."""

    reviews: list[dict] = field(default_factory=list)
    schema_version: int = SCHEMA_VERSION


_TYPES: dict[str, type] = {"spec": Spec, "plan": Plan, "validation": Validation,
                           "proposal": Proposal, "measurements": Measurements,
                           "lessons": Lessons, "code_review": CodeReview,
                           "plan_review": PlanReview,
                           "lessons_review": LessonsReview}
_WRITERS: dict[str, tuple[str, ...]] = {
    "spec": ("researcher", "quant"),
    "plan": ("quant", "validator"),
    "validation": ("validator",),
    "proposal": ("quant",),
    "measurements": ("driver",),
    "lessons": ("researcher",),
    "code_review": ("validator",),
    "plan_review": (),       # appended by the store itself; no agent edits the history
    "lessons_review": ("validator",),
}


def _load_as(cls: type, d: dict) -> Any:
    known = {f.name for f in fields(cls)}
    if cls is Validation and "evidence" not in d and "tier" in d:
        # files sealed before ``tier`` became ``evidence``: same classes as unlock.PASSING_TIERS
        d = {**d, "evidence": "sufficient" if d["tier"] in ("credible", "deployable")
             else "insufficient"}
    return cls(**{k: v for k, v in decode_nonfinite(d).items() if k in known})


def artifact_from_dict(name: str, d: dict) -> Any:
    """A typed artifact from parsed JSON (unknown keys ignored, missing ones defaulted)."""
    return _load_as(ArtifactStore._cls(name), d)


def variants_hash(variants: list[dict]) -> str:
    return hashlib.sha256(json.dumps(variants, sort_keys=True).encode()).hexdigest()[:16]


def plan_rounds(store: ArtifactStore, idea_id: str) -> int:
    """How many times the Validator has sent this idea's plan back."""
    log = store.read(idea_id, "plan_review")
    return sum(1 for r in (log.reviews if log else []) if not r.get("approved"))


def _role(role: str | None) -> str | None:
    r = role if role is not None else os.environ.get("HERMES_ROLE")
    return None if r in _NO_ROLE else r


# --- the store -------------------------------------------------------------------


@dataclass
class ArtifactStore:
    root: Path = DEFAULT_IDEAS_DIR

    def __post_init__(self) -> None:
        self.root = Path(self.root)

    def path(self, idea_id: str, name: str) -> Path:
        return self.root / idea_id / f"{name}.json"

    def read(self, idea_id: str, name: str) -> Any:
        cls = self._cls(name)
        path = self.path(idea_id, name)
        if not path.exists():
            return None
        return _load_as(cls, json.loads(path.read_text()))

    def write(self, idea_id: str, name: str, artifact: Any, *, role: str | None = None) -> Any:
        self._cls(name)
        self._allow(name, role)
        if name == "plan":
            artifact = self._guard_plan(idea_id, artifact, _role(role))
        if name == "validation":
            artifact = self._guard_validation(idea_id, artifact)
        if name == "lessons":
            artifact.written_at = datetime.now(UTC).isoformat()
        self._dump(idea_id, name, artifact)
        return artifact

    def write_mechanical(self, idea_id: str, validation: Validation, *,
                         role: str | None = None) -> Validation:
        """Hermes's own fill of ``validation.json`` (``validation_fill``): the computed fields
        and the recommendation, with the verdict left for the Validator. Replaces any earlier
        round, so it unseals first. Only the validator role (or the owner) may call it."""
        self._allow("validation", role)
        self.unseal(idea_id, "validation")
        self._dump(idea_id, "validation", validation)
        return validation

    # --- sealing: a Validator's finished files are read-only on disk -------------------

    def seal(self, idea_id: str, name: str) -> None:
        path = self.path(idea_id, name)
        if path.exists():
            path.chmod(0o444)

    def unseal(self, idea_id: str, name: str) -> None:
        path = self.path(idea_id, name)
        if path.exists():
            path.chmod(0o644)

    def is_sealed(self, idea_id: str, name: str) -> bool:
        path = self.path(idea_id, name)
        return path.exists() and not os.access(path, os.W_OK)

    def archive(self, idea_id: str, name: str) -> Path | None:
        """Move an artifact aside as ``<name>.round<N>.json`` (the history of a rebuilt one)."""
        path = self.path(idea_id, name)
        if not path.exists():
            return None
        n = 1
        while (dest := path.with_name(f"{name}.round{n}.json")).exists():
            n += 1
        self.unseal(idea_id, name)
        os.replace(path, dest)
        return dest

    def check_validation(self, idea_id: str, new: Validation) -> list[str]:
        """The reasons a verdict would be refused (looser than the computed recommendation, an
        override with no reason), without writing it."""
        try:
            self._guard_validation(idea_id, new)
        except ValueError as e:
            return [str(e)]
        return []

    def _guard_validation(self, idea_id: str, new: Validation) -> Validation:
        """The computed fields are not the agent's to change, and the verdict may only be
        as cautious as the recommendation or more."""
        if new.verdict and new.verdict not in VERDICT_ORDER:
            raise ValueError(f"{idea_id}: verdict {new.verdict!r} is not one of "
                             f"{', '.join(VERDICT_ORDER)}")
        old = self.read(idea_id, "validation")
        if old is None or not old.recommendation:
            return new
        keep = ("recommendation", "recommendation_reason", "candidate_run", "evidence",
                "evidence_reason", "n_eff", "dsr", "null_p", "holdout_state", "axes", "not_measured",
                "read_not_declared", "plan_check")
        for k in keep:
            setattr(new, k, getattr(old, k))
        if new.verdict and VERDICT_ORDER[new.verdict] > VERDICT_ORDER[old.recommendation]:
            raise VerdictLoosened(
                f"{idea_id}: verdict {new.verdict!r} is more permissive than the computed "
                f"recommendation {old.recommendation!r} ({old.recommendation_reason}); "
                "a verdict can only be as cautious or more")
        if new.verdict and new.verdict != old.recommendation and not new.override_reason.strip():
            raise VerdictLoosened(
                f"{idea_id}: a verdict different from the recommendation {old.recommendation!r} "
                "needs an override_reason")
        return new

    # --- the plan: review, lock, amendment -----------------------------------------

    def approve_plan(self, idea_id: str, *, reviewer: str, role: str | None = None) -> Plan:
        """The Validator's approval: freeze the variants by hash. Refuses a structurally
        invalid plan."""
        if _role(role) not in (None, "validator"):
            raise ArtifactPermission(f"role {_role(role)!r} cannot approve a plan; "
                                     "only the validator can")
        plan = self.read(idea_id, "plan")
        if plan is None:
            raise ValueError(f"{idea_id}: no plan.json to approve")
        problems = validate_plan(plan)
        if problems:
            raise ValueError(f"{idea_id}: the plan is not valid: " + "; ".join(problems))
        plan.review = {"approved": True, "objections": [], "reviewer": reviewer}
        plan.locked_hash = variants_hash(plan.variants)
        self._log_plan_review(idea_id, plan, approved=True, objections=[], reviewer=reviewer)
        self._dump(idea_id, "plan", plan)
        return plan

    def amend_plan(self, idea_id: str, new: Plan, *, role: str | None = None) -> Plan:
        """Replace the variants of a (possibly locked) plan. The approval is withdrawn."""
        self._allow("plan", role)
        self.unseal(idea_id, "plan")
        old = self.read(idea_id, "plan")
        new.amendments = list(old.amendments if old else []) + [{
            "at": datetime.now(UTC).isoformat(),
            "replaced_hash": old.locked_hash if old else None,
            "by": _role(role) or "owner"}]
        new.locked_hash = None
        new.review = {"approved": False, "objections": [], "reviewer": ""}
        self._dump(idea_id, "plan", new)
        self.archive(idea_id, "validation")        # the verdict was about the old plan
        return new

    def _guard_plan(self, idea_id: str, plan: Plan, role: str | None) -> Plan:
        old = self.read(idea_id, "plan")
        if old is not None and old.locked_hash:
            if variants_hash(plan.variants) != old.locked_hash:
                raise PlanLocked(
                    f"{idea_id}: the plan is reviewed and locked; changing its variants is "
                    "an amendment (amend_plan) and needs review again")
            plan.locked_hash, plan.review, plan.amendments = old.locked_hash, old.review, old.amendments
            return plan
        plan.locked_hash = None                          # a writer cannot grant itself the lock
        objections = plan.review.get("objections", []) if role == "validator" else []
        if objections:
            self._log_plan_review(idea_id, plan, approved=False, objections=list(objections),
                                  reviewer=plan.review.get("reviewer", ""))
        plan.review = {"approved": False, "objections": objections,
                       "reviewer": plan.review.get("reviewer", "") if role == "validator" else ""}
        return plan

    def _log_plan_review(self, idea_id: str, plan: Plan, *, approved: bool,
                         objections: list[str], reviewer: str) -> None:
        log = self.read(idea_id, "plan_review") or PlanReview()
        log.reviews.append({
            "plan_hash": variants_hash(plan.variants), "approved": approved,
            "objections": objections, "reviewer": reviewer,
            "at": datetime.now(UTC).isoformat(), "amendments": len(plan.amendments)})
        self._dump(idea_id, "plan_review", log)

    # --- internals -----------------------------------------------------------------

    @staticmethod
    def _cls(name: str) -> type:
        if name not in _TYPES:
            raise ValueError(f"unknown artifact {name!r}. Known: {', '.join(_TYPES)}")
        return _TYPES[name]

    def check_writer(self, name: str, role: str | None) -> None:
        """Raise ``ArtifactPermission`` unless ``role`` may write ``name`` (for a record that
        lives in ``reviews.jsonl`` but keeps the permission of the file it replaced)."""
        self._allow(name, role)

    @staticmethod
    def _allow(name: str, role: str | None) -> None:
        r = _role(role)
        if r is not None and r not in _WRITERS[name]:
            raise ArtifactPermission(
                f"role {r!r} may not write {name}.json (writers: {', '.join(_WRITERS[name])})")

    def _dump(self, idea_id: str, name: str, artifact: Any) -> None:
        path = self.path(idea_id, name)
        if self.is_sealed(idea_id, name):
            raise ArtifactPermission(f"{path} is sealed (read-only): the Validator has finished "
                                     "with it")
        path.parent.mkdir(parents=True, exist_ok=True)
        text = json.dumps(encode_nonfinite(asdict(artifact)), indent=2, allow_nan=False) + "\n"
        fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w") as f:
                f.write(text)
            os.replace(tmp, path)
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise


# --- structural validators ------------------------------------------------------

_NUMBER = re.compile(r"(?<![\w.])(\d+(?:\.\d+)?)(?![\w])")
# A time of day is one number: "15:30" is a choice of a minute, not of 15 and of 30.
_TIME = re.compile(r"(?<![\w.:])(\d{1,2}):([0-5]\d)(?![\w:])")
_TIME_VALUE = re.compile(r"\s*(\d{1,2}):([0-5]\d)\s*")


def _norm(x: object) -> str:
    try:
        return f"{float(x):g}"          # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(x)


def _window_problems(window: dict) -> list[str]:
    try:
        start = date.fromisoformat(str(window.get("start", "")))
        end = date.fromisoformat(str(window.get("end", "")))
    except ValueError:
        return ["window needs ISO dates: {\"start\": \"YYYY-MM-DD\", \"end\": \"YYYY-MM-DD\"}"]
    if start >= end:
        return [f"window start {start} must be before its end {end}"]
    return []


def validate_spec(spec: Spec) -> list[str]:
    """Problems with a spec's *shape* (empty = valid)."""
    out = []
    for name in ("claim", "entry", "exit", "falsifier"):
        if not getattr(spec, name).strip():
            out.append(f"{name} is missing")
    if not [i for i in spec.instruments if i.strip()]:
        out.append("instruments is empty (the tickers you would pass to `hermes run --symbol`)")
    if not [t for t in spec.timeframes if t.strip()]:
        out.append("timeframes is empty (for example 5m, 1h, 1d)")
    out.extend(_window_problems(spec.window))
    if [i for i in spec.instruments if i.strip()] and [t for t in spec.timeframes if t.strip()]:
        from .source_catalogue import source_problems
        out.extend(source_problems(spec))
    if not spec.lookahead.strip():
        out.append("look-ahead statement is missing (what information each decision uses)")
    values = [n.get("value") for n in spec.invented_numbers] + [
        p.get("value") for p in spec.parameters]
    named = {_norm(v) for v in values}
    named_times = {f"{int(m.group(1))}:{m.group(2)}" for v in values
                   if (m := _TIME_VALUE.fullmatch(str(v)))}
    for name in ("entry", "exit", "sizing"):
        text = getattr(spec, name)
        for hh, mm in _TIME.findall(text):
            # named as a time ("9:30" or "09:30"), or, as before, as its two parts
            if (f"{int(hh)}:{mm}" not in named_times
                    and not (_norm(hh) in named and _norm(mm) in named)):
                out.append(f"{name}: the number {hh}:{mm} is not named in invented_numbers "
                           "or parameters")
        for num in _NUMBER.findall(_TIME.sub(" ", text)):
            if _norm(num) not in named:
                out.append(f"{name}: the number {num} is not named in invented_numbers "
                           "or parameters")
    if len(spec.parameters) > MAX_PARAMETERS and not spec.extra_parameters_justification.strip():
        out.append(f"{len(spec.parameters)} parameters declared (target ≤ {MAX_PARAMETERS}): "
                   "justify them in extra_parameters_justification or drop some")
    if spec.schema_version >= 2:
        out.extend(_axis_problems(spec))
    return out


def _axis_problems(spec: Spec) -> list[str]:
    """Every axis is open (with a reason) or fixed (with a why), once; the instrument is fixed;
    an open timeframe axis names timeframes the spec already fetches."""
    out: list[str] = []
    opened = {str(a.get("axis", "")): a for a in spec.axes}
    fixed = {str(a.get("axis", "")): a for a in spec.fixed}
    for name in [*opened, *fixed]:
        if name not in PLAN_AXES:
            kind = "a parameter nudge, not an axis" if name in _NUDGE_AXES else "not an axis"
            out.append(f"axis {name!r} is {kind} — the axes are {', '.join(PLAN_AXES)}")
    for name in PLAN_AXES:
        if name in opened and name in fixed:
            out.append(f"axis {name} is in both axes and fixed: pick one")
        elif name not in opened and name not in fixed:
            out.append(f"axis {name} is in neither axes nor fixed: say whether later variants "
                       "may change it")
    if "instrument" in opened:
        out.append("instrument must be fixed: another instrument is another idea, which the "
                   "owner approves")
    for name, a in opened.items():
        if name in PLAN_AXES and not str(a.get("reason", "")).strip():
            out.append(f"axes[{name}]: the reason is missing")
    for name, a in fixed.items():
        if name in PLAN_AXES and not str(a.get("why", "")).strip():
            out.append(f"fixed[{name}]: the why is missing (cite the idea)")
    if "timeframe" in opened:
        options = [str(o) for o in opened["timeframe"].get("options") or []]
        if not options:
            out.append("axes[timeframe]: options is empty (the timeframes a variant may use)")
        out.extend(f"axes[timeframe]: option {o} is not in timeframes, so it would not be "
                   "fetched" for o in options if o not in spec.timeframes)
    return out


def validate_proposal(p: Proposal, spec: Spec, axes_used: dict[str, int], *,
                      used_names: Collection[str] = ()) -> list[str]:
    """Problems with a proposal's *shape* (empty = valid). ``axes_used`` is how many approved
    variants each axis already has; ``used_names`` the variant names taken."""
    out: list[str] = []
    if p.recommendation not in ("propose", "stop"):
        out.append(f"recommendation {p.recommendation!r} is not propose or stop")
    if p.iteration < 1:
        out.append("iteration starts at 1 (v0 comes from the spec)")
    if not p.reading.strip():
        out.append("reading is missing: what the last variant's numbers and trades say")
    if p.recommendation != "propose":
        return out
    opened = {str(a.get("axis", "")) for a in spec.axes}
    if p.axis in _NUDGE_AXES:
        out.append(f"axis {p.axis!r} is a parameter nudge, not an axis — "
                   f"vary one of: {', '.join(sorted(opened))}")
    elif p.axis == "instrument":
        out.append("instrument is never an axis: another instrument is another idea, which the "
                   "owner approves")
    elif p.axis not in PLAN_AXES:
        out.append(f"axis {p.axis!r} is not one of {', '.join(PLAN_AXES)}")
    elif p.axis not in opened:
        out.append(f"axis {p.axis} is not open in the spec (open: "
                   f"{', '.join(sorted(opened)) or 'none'}); the spec fixed it")
    elif axes_used.get(p.axis, 0) >= MAX_AXIS_USES:
        out.append(f"axis {p.axis} is used up: {axes_used[p.axis]} approved variants, "
                   f"at most {MAX_AXIS_USES}")
    for name in ("change", "would_count_against"):
        if not str(getattr(p, name)).strip():
            out.append(f"{name} is missing")
    if p.iteration >= 1 and not p.variant_name.endswith(f"_v{p.iteration}"):
        out.append(f"variant_name {p.variant_name!r} must end in _v{p.iteration}")
    if p.variant_name in used_names:
        out.append(f"variant_name {p.variant_name!r} is already taken")
    return out


def validate_plan(plan: Plan) -> list[str]:
    """Problems with a plan's *shape* (empty = valid)."""
    out = []
    if not plan.variants:
        out.append("the plan has no variants")
    seen: set[str] = set()
    for v in plan.variants:
        vid = v.get("id", "")
        if not vid:
            out.append("a variant has no id")
        elif vid in seen:
            out.append(f"duplicate variant id {vid!r}")
        seen.add(vid)
        axis = v.get("axis", "")
        if axis == BASELINE_AXIS:
            if not str(v.get("decision_rule", "")).strip():
                out.append(f"variant {vid}: decision_rule is missing")
            continue
        if axis in _NUDGE_AXES:
            out.append(f"variant {vid}: {axis!r} is a parameter nudge, not an axis — "
                       f"vary one of: {', '.join(PLAN_AXES)}")
        elif axis not in PLAN_AXES:
            out.append(f"variant {vid}: axis {axis!r} is not one of {', '.join(PLAN_AXES)}")
        if not str(v.get("decision_rule", "")).strip():
            out.append(f"variant {vid}: decision_rule is missing")
    baselines = [v for v in plan.variants if v.get("axis") == BASELINE_AXIS]
    if plan.variants and len(baselines) != 1:
        out.append("a plan needs exactly one baseline variant "
                   f"(axis = \"{BASELINE_AXIS}\": the rule as specified, nothing changed), "
                   f"found {len(baselines)}: every other variant is read against it, and it is "
                   "run as a planned variant rather than outside the plan")
    axes = [v.get("axis") for v in plan.variants if v.get("axis") != BASELINE_AXIS]
    if len(axes) >= 2:
        top = max(set(axes), key=axes.count)
        if axes.count(top) * 2 > len(axes):
            out.append(f"{axes.count(top)} of {len(axes)} variants vary the same axis ({top!r}): "
                       "a plan that explores one axis is a parameter search in disguise — spread "
                       "the variants across axes")
    if plan.budget.get("max_extensions", 0) > MAX_EXTENSIONS:
        out.append(f"budget: max_extensions {plan.budget['max_extensions']} exceeds "
                   f"{MAX_EXTENSIONS}")
    return out


def validate_lessons(lessons: Lessons, *, idea_status: str, has_runs: bool) -> list[str]:
    """Problems with a reflection's *shape* (empty = valid). Whether the reading is wise is
    not for Hermes to say; that it says something, and says it in a form the next iteration can
    use, is."""
    from .ideas import FAILURE_KINDS

    out = []
    if not lessons.outcome.strip():
        out.append("outcome is missing (what happened, in a sentence the next iteration can use)")
    if not lessons.would_change_my_mind.strip():
        out.append("would_change_my_mind is missing (what evidence would reverse the conclusion)")
    if has_runs and not lessons.tested:
        out.append("tested is empty (the cluster ids and run keys this reading rests on)")
    if idea_status == "rejected":
        f = lessons.failure or {}
        if not f.get("assumption"):
            out.append("a rejected idea needs failure.assumption (which assumption broke)")
        if f.get("kind") not in FAILURE_KINDS:
            out.append(f"failure.kind must be one of {', '.join(FAILURE_KINDS)}")
    for n, h in enumerate(lessons.next_hypotheses, 1):
        if not str(h.get("title", "")).strip() or not str(h.get("hypothesis", "")).strip():
            out.append(f"next_hypotheses[{n}] needs a title and a hypothesis")
        if not isinstance(h.get("informed_by"), list):
            out.append(f"next_hypotheses[{n}] needs informed_by (a list of idea ids; [] if none)")
    return out


def validate_validation(v: Validation) -> list[str]:
    """Problems with a *finished* verdict's shape (empty = valid)."""
    out = []
    if v.verdict not in VERDICT_ORDER:
        out.append(f"verdict must be one of {', '.join(VERDICT_ORDER)}")
    if not v.rationale.strip():
        out.append("rationale is missing")
    if v.verdict == "reject":
        f = v.failure or {}
        if not f.get("kind") or not f.get("assumption"):
            out.append("a reject needs failure {kind, assumption}")
    if v.verdict == "ready_for_unlock" and not v.candidate_run:
        out.append("ready_for_unlock needs a candidate_run")
    return out
