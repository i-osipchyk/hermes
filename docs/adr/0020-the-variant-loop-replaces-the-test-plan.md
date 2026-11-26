# The variant loop replaces the pre-registered test plan

Status: accepted (2026-11-25). Supersedes the plan stage of ADR-0018 (`write_plan`, `review_plan`,
`run_variants`, `amend_plan`, `validate`, the plan lock and the plan's cluster budget). The rest of
ADR-0018 (the driver is a loop over `next_action`, fresh sessions, verified outputs, a computed
recommendation that can only be tightened) stands. Builds on ADR-0012, ADR-0013 and ADR-0014.

## Problem

The Quant wrote a plan of several variants before any run, all of them were run, and the only way
to add one was an amendment. Ideas ended with a few near-identical variants because the plan was
written before there was anything to learn from, and trade-level evidence arrived only after the
plan was locked.

## Decision

- **No plan. The spec declares the axes.** `spec.axes` lists what later variants may change
  (`entry`, `exit`, `regime_filter`, `timeframe`, `horizon`, each with a reason); `spec.fixed`
  lists what the idea forbids changing, with a `why`. The instrument is always fixed: another
  instrument is another idea, which the owner approves. A parameter nudge is never an axis.
- **A loop of variants, `v0`, `v1`, ...** (`research/loop.py`, a pure `loop_state`). `v0` is the rule
  exactly as the spec writes it. Each variant is written, checked for look-ahead, read by the
  Validator (as a diff against the last approved file), fixed if either objects or its run crashes,
  then run and measured by the driver (`run_and_measure`), which writes `measurements.json`.
- **The Quant proposes, the Validator rules.** `reflect_iteration`: the Quant reads the numbers
  (`measurements.json`, never the verdict) and the trades, may run free diagnostics, and writes
  `proposal.json`: one open axis, the change, a variant name, what would count against it, or a
  recommendation to stop. `review_iteration`: the Validator reads the numbers first, then the
  proposal, and rules `reject`, `ready_for_unlock` or `continue`; `continue` approves the proposal.
  A proposal can be sent back: `revise` (with objections) records an objected `proposal` entry,
  the Quant writes a changed proposal and it is read again, at most twice per variant, after which
  the Validator approves or ends the idea (amended 2026-11-26; at first there was no send-back). A computed `reject`, or no capacity left, skips the Quant's
  step and the Validator rules alone.
- **Each axis is used at most twice**, enforced when the proposal is checked and again when
  `continue` is ruled. There is no total ceiling and no budget in the spec: the total is the number
  of open axes times two. Every variant is a trial (ADR-0013), and the holdout stays closed until
  the single unlock (ADR-0012). The stop rule (two iterations with no out-of-sample gain and no new
  diagnosis) is the Validator's judgement; the driver enforces only what it can compute.
- **Two files, so the Quant can read the numbers and not the verdict.** `measurements.json` is
  written only by the driver; it holds the numbers of the variant just run (N_eff, DSR, null p,
  evidence tier, costs, whether it duplicates an earlier variant's cluster). `validation.json` holds
  the Validator's ruling plus the computed `recommendation`, its reason and `candidate_run`, which
  the Quant must not aim at.
- **One review log.** `reviews.jsonl` carries every reading as `{kind, iteration, round, subject,
  verdict, objections, reviewer, at, ...}`: `spec`, `lookahead`, `code`, `run_error`, `proposal`.
  The current review of a (kind, iteration) counts only while its `subject` (a hash Hermes computes
  over the artifact) matches the file as it stands. The approved `proposal` entries are the record
  of axes used and variants approved, with the Validator's rationale; `validation.json` is the
  latest ruling only. The older `code_review.json`, `lookahead.json` and `spec_review.json` are
  carried over on first read.
- **A crash is not a stall.** A strategy that raises, or a variant that never trades, is a
  `run_error` entry keyed to the file's hash: the variant goes to `fix_variant` and the entry stops
  counting the moment the file changes.
- **An advisor variant gets its own approval.** The driver estimates from an advisor-off diagnostic
  run of that variant, includes what the idea has already spent (the gate compares cumulative
  spend), and parks an `advisor` approval for that one variant.

## Consequences

- `hermes run --idea <id> --variant v<n>` accepts only the variant the loop is on, from the strategy
  file the approved proposal named.
- `hermes pipeline validate <idea>` now only refills the numbers after an extra `hermes analyze`
  axis, while the ruling on a measured variant is open.
- The candidate for the holdout is still the best trial cluster by in-sample Sharpe over all
  variants; choosing it on out-of-sample evidence is not done.
- The driver does not turn an advisor off itself: an advisor variant needs an advisor-off
  diagnostic run to count its signals, and stalls with that instruction when there is none.
