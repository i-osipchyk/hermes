# The driver is a loop over `next_action`, with fresh sessions and verified outputs

Status: accepted (phase 4, 2026-11); the plan stage was superseded by ADR-0020 (the variant loop).
Builds on ADR-0014 (roles, state, approvals), ADR-0017
(guarded transitions) and ADR-0012 (the holdout is enforced).

## Problem

Phase 3 made the state machine a pure function (`next_action`) and the guards live in the
library. Something has to *run* it: launch an agent per step, notice when it did not do the job,
survive a crash or a token limit, and never decide for the owner.

## Decision

- **A loop around `next_action`, with no state of its own.** `Driver.run` asks what is next, does
  it, asks again. The only thing it writes is `research/ideas/<id>/run.jsonl`, an audit trail.
  Resume is "call it again": a finished step left its artifact, so it is not repeated, and an
  interrupted one is idempotent (artifacts are written atomically).
- **A fresh session per step; state on disk.** Each role runs as a new `claude -p` with the context
  pack in its prompt. It costs a re-read per step and buys crash-resume and a context that does not
  grow with the idea.
- **Outputs are verified, not exit codes.** After a role step the driver checks the files against
  the validators (`validate_spec`, `validate_plan`, the plan lock, the ran-variant set, …). A clean
  exit that wrote an invalid spec is retried twice with the problem list, then the idea parks on
  an `other` approval (`driver_stalled`). Review of a plan is refused *mechanically* first.
- **The driver does transitions; roles do judgement.** `mark_*`, `reject_idea`, `resume_from_infra`
  and `unlock_holdout` are library calls made as `HERMES_ROLE=driver` once their preconditions
  hold. `unlock_holdout` is automatic when the Validator's verdict is `ready_for_unlock` (one look
  per idea, recorded; parking it would stall every successful idea). The owner still decides
  `ready_to_forward_test`. **Superseded by ADR-0024 (2026-11-30):** the unlock now waits for the
  owner's `holdout_unlock` approval, because the look cannot be taken back.
- **The recommendation is computed and can only be tightened.** `validation_fill` applies the
  in-sample gate's thresholds to the stored analysis and writes a `recommendation`;
  `ArtifactStore` refuses a verdict more permissive than it and requires an `override_reason` for
  a different one. The agent cannot rewrite the computed fields.
- **Files are sealed.** After the Validator's step the driver makes `plan.json` and
  `validation.json` read-only; the store refuses to write a sealed file (an atomic replace would
  otherwise ignore the mode). A new round unseals through the sanctioned path (`amend_plan`,
  `write_mechanical`), and `amend_plan` archives the old verdict as `validation.round<N>.json`.
- **The numbers are measured before they are read.** `validate` first runs the `validation`,
  `deflation`, `null` and `costs` axes on the candidate cluster (`hermes analyze`, skipped when its stored
  analysis already has them), then fills `validation.json`. Without that the first fill says
  "not measured", the Validator says `continue`, and the Quant amends a plan that was fine. The null
  axis replays the backtest `null_n` times, so this is the costly part of the step.
- **The owner's forward-test decision is parked, not left for the owner to find.** For a
  validated idea with a reflection the driver parks a `forward_test` approval carrying a computed
  digest (tier, DSR, `N_eff`, holdout PSR against its bar and earlier looks, the Researcher's
  reading, and the correlation of the candidate with every other validated idea) and a
  rule-based recommendation (approve / review as redundant / do not approve: no holdout, or
  validated before one existed). A denial returns the idea to `validated` and is not asked again.
  Approval sets `ready_to_forward_test`, which is a suggestion: Hermes has no live venue.
- **`coded` means it builds, a variant that did not trade did not run, and a reflection says
  something.** `write_strategy`, `fix_strategy` and `mark_coded` run `check_strategy` in a
  subprocess (HERMES_RESEARCH=1; the file is the agent's code): it imports, `build_backtest()`
  returns a fresh `Strategy` each call, its base timeframe is one of the spec's, it declares no more
  parameters than the spec named. Running on bars is still the first `hermes run`. `ran_variants`
  counts only runs with trades; a silent variant is a failed step unless the code was edited (then it
  is read before it runs again). `lessons.json` has a shape (`validate_lessons`), and each
  `next_hypotheses` entry becomes a raw child idea (`children.py`: parent set, `informed_by`
  including the parent, source `data`, deduped, at most 3, recorded in `children.json`).
- **The workflow narrates itself.** Agent steps run `claude -p --output-format stream-json
  --verbose`, and the runner hands each event to the driver as it arrives; `Progress` prints a
  line per step, tool call and refused tool call to stderr and appends it to
  `research/ideas/<id>/pipeline.log`. A step used to be silent for minutes and then fail on a
  refusal (the shell guard turning a JSON heredoc down) that would have been visible at second ten.
- **A plan names its baseline, a run has a window, and an empty run is not a trial.** A plan
  needs exactly one `baseline` variant (the rule as specified, nothing changed; it does not count
  toward axis diversity), so the reference every other variant is read against is pre-registered and
  run as a planned variant rather than "outside the plan". `hermes run` refuses a window whose start
  is not before its end (the first live run took a strategy's default start of 2026-01-01 with
  `--end 2024-05-30`), and a run with no trades is not a trial cluster (it inflated N_eff from 3 to 4).
- **State and spend are protected from the process dying or running twice.** `ideas.json` and
  `approvals.json` are written atomically (temp file, fsync, rename) and every update holds an
  advisory `flock` (the OS drops it if the holder dies); a driver holds `<idea>/.driver.lock`, so a
  second driver on the same idea is refused instead of racing. A holdout look that was started and
  never finished is **resumed** by the same `hermes holdout unlock` call (same run, same frozen
  strategy, same window, no second look spent) rather than stranding the idea. Role sessions run on
  the subscription: API credentials (`ANTHROPIC_API_KEY` and friends) are removed from their
  environment unless `HERMES_ROLE_ALLOW_API=1`. Authentication failures pause the run (no retries, no
  parking); a network or service blip is waited out (30s, 2m, 5m, not counted as an attempt) before it
  pauses; a failed data fetch is retried twice. One idea is bounded to 150 steps and 20M tokens across
  every invocation, then asks for a budget (`idea_budget` approval; each one granted adds another
  base amount).
- **Code is read before it is trusted.** After the Quant writes a strategy the Validator reads it
  against the spec (`review_code`), approves or objects, the Quant fixes (`fix_strategy`), and it is
  read again until approved; five rounds of objections park the idea for the owner. An approval is
  of one file's bytes (`strategy_hash`, siblings included), recorded in `code_review.json` with a
  hash the CLI computes, so an edit after approval is unreviewed and a *trial* run of it is refused
  (`hermes run --idea`; diagnostics stay free). The same applies in `testing` (a mid-test bug fix,
  a variant's own file). It is a reading, not a proof: the Validator cannot run the code.
- **Spec and lessons are read too.** `review_spec` (before `fetch_data`, which now
  follows the review, then `mark_quantified`) and `review_lessons` (between `reflect` and `spawn_children`) are Validator
  steps through the inbox, logged in `spec_review.json` and `lessons_review.json`. Approval is of a
  hash computed by Hermes (the spec's rule fields; the lessons' content). Caps: more than 2 spec
  rewrites, or more than 1 lessons rewrite, stalls the driver and parks an approval. A dropped child
  is recorded under `skipped` in `children.json`.
- **Developer extensions are classified mechanically.** The diff, not the Developer, decides
  `dev_merge` or `engine_semantics` (any engine path: backtest, execution, core, indicators, the
  holdout/unlock/idea/artifact/approval guards). Merge happens on `hermes pipeline answer … approve`,
  from the CLI, after both gates are re-run on the branch; nothing in the flow pushes.
- **The advisor needs an approval that is a number.** A run with an advisor, for an idea or by a
  pipeline role, needs `--advisor-approval` of an approved advisor approval for that model whose
  estimated `high` is not yet spent; an unpriced model cannot be approved. Spending the estimate
  stops the next run and parks a new approval with the new figure.
- **Roles are files in the package** (`research/roles/<role>.md`), versioned with the code.

## Spikes (recorded, not designed around)

- **Headless invocation** (`claude` 2.1.326): `claude -p <prompt> --model … --output-format json
  --allowedTools … --disallowedTools … --append-system-prompt … --session-id <uuid>
  --permission-mode acceptEdits`, with the working directory and environment set on the process.
  `--output-format json` reports `result`, `is_error`, `session_id` and `usage`. **There is no
  per-run turn cap flag**, so the bounds are the driver's step and attempt limits and a process
  timeout (`HERMES_ROLE_TIMEOUT`, default 1800 s).
- **Token limit: observed, 2026-11-17.** The headless run ended with an error result reading
  `You've hit your 5-hour limit · resets 9:10pm (Europe/Paris)`. The patterns guessed beforehand did
  not match it, so the run retried three times and parked a stall; they now do (and the weekly and
  "usage limit reached" phrasings), and the run pauses (exit 3, `paused` in `run.jsonl`, nothing
  parked) with the reset time. Detection is still by message.
- **F13** (integer `Parameter` discretised to floats in walk-forward) reproduced and fixed: an
  integer parameter with integer bounds is searched over distinct integers.

## Consequences

- Nothing in the tests starts an agent: `RoleRunner` is the seam, `ScriptedRunner` writes through
  the real guards.
- The agent-side boundaries are the same honest ones as ADR-0012/0017: env vars and tool lists stop
  an honest agent, not a determined one with a shell; `history`, `reads.jsonl` and `run.jsonl`
  make a bypass visible.
- Not done: a live 5-call token sample for a never-used advisor model (the caller supplies tokens
  per call instead; the estimate says `source: given`); advisor spend is checked before a run, so
  one run can overshoot the estimate; one idea per invocation (the per-run cap is phase 6).
