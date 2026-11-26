# Variant loop — migration from the plan-based flow

Status: **implemented** (2026-11-25), stages A to F; decision record in ADR-0020. The sections below
are the plan it was built from; where the code differs, the ADR and the code win. A new session reads this, then `docs/pipeline-design.md` § Research
depth and the TO-BE diagram (https://claude.ai/artifact/Kw6xdRzAcNN96doWXodgk5, "TO-BE workflow",
same style as the as-is "Hermes Pipeline Flow").

## The change in one paragraph

Today the Quant writes a pre-registered **plan** (several variants), all variants are run, the
Validator validates, and `amend_plan` is the only way to add more. The new flow has **no plan
stage**. The spec declares which axes may change. The loop is: write variant 0 from the spec →
check look-ahead → review code → fix → run and measure → the Quant reflects and proposes the next
variant (one axis) → the Validator reads the numbers and rules on the proposal → repeat, until the
Validator says `reject` or `ready_for_unlock`.

## Decisions already made

- **Axes.** The spec carries `axes` (open: reason, and `options` for a timeframe) and `fixed`
  (a `why` citing the idea). Open axes: `entry`, `exit`, `regime_filter`, `timeframe`, `horizon`.
  The **instrument is always fixed** (another instrument is another idea: owner approval).
- **Cap: each axis is used at most twice**, enforced by the driver. There is no total cap and no
  `iteration_cap` in the spec: the total is (open axes × 2). A parameter nudge is never an axis.
  Every variant counts as a trial (deflation); the holdout stays closed until the single unlock.
- **Quant proposes, Validator verifies.** `reflect_iteration` (Quant) reads numbers and trades,
  may run free diagnostics (`hermes run --diagnostic`, sweeps), writes `proposal.json` (reading of
  the result, propose/stop recommendation, one-axis change, what would count against it). It only
  recommends. `review_iteration` (Validator) reads the numbers itself first, then the proposal, and
  gives the verdict: `reject` / `continue` (proposal approved) / `ready_for_unlock` (naming the
  candidate). `continue` is impossible when no open axis has capacity left, whatever the Quant said.
  The stop rule ("two iterations with no OOS gain and no new diagnosis") is the Validator's
  judgement; the driver enforces only what it can compute.
- **Skip rule (decided 2026-11-25).** `next_action` skips `reflect_iteration` and goes straight to
  `review_iteration` when the computed recommendation is `reject` (the Validator cannot be looser
  than it) or no open axis has capacity left. The Validator still writes the verdict and the
  failure reason.
- **One deterministic step per pass:** `run_and_measure` = `hermes run` (with `--idea` and `--note`
  from the approved proposal; advisor strategies go through the cost estimate and approval) →
  `hermes analyze` → trial-cluster comparison → fill the numbers half of `validation.json`. A crash
  appends a `run_error` entry and goes to `fix_variant`.
- **One review log, `research/ideas/<id>/reviews.jsonl`** (append-only, only Hermes writes it):
  `{kind, iteration, round, subject, verdict, objections, reviewer, at, ...extra}`. Kinds: `spec`
  (done), `lookahead`, `code`, `proposal`, `run_error`, later `lessons`. The current review of a
  (kind, iteration) is its latest entry, and it counts only while `subject` (a hash Hermes
  computes) matches the artifact as it stands. Round caps count per (kind, iteration) and start
  again each iteration. Axes used = approved `proposal` entries (carry the axis as an extra field).
  `ReviewLog` is in `src/hermes/research/reviews.py`.
- Later variants are reviewed as a **diff against the last approved file**.

## Done: the spec stage

- `Spec` schema 2: `axes`, `fixed`, `validate_spec` axis checks (`artifacts.py`), template, context
  pack `axes` section, `researcher.md` and `validator.md` (checks 7 and 8), docs.
- The spec review lives in `reviews.jsonl` (`spec_review.py` on `ReviewLog`; an old
  `spec_review.json` is carried over on first read and renamed `spec_review.migrated.json`).
- Nothing in the driver consumes `axes` yet, and the plan stage still runs.

## Approach

Build the loop **next to** the plan (stages A to D, unwired), switch `next_action` for every idea at
stage E (no idea is in flight, decision 1), then delete the plan (F). Every stage leaves the suite
green and is its own commit.

| Stage | What | Notes |
|---|---|---|
| A | `Proposal` + `validate_proposal`; `loop.py` with a pure `loop_state(idea, store, ledger)` | not wired in. State comes from files (ledger and log), so a crash resumes |
| B | Move `lookahead` and `code` reviews into `reviews.jsonl` | independent of the loop; `strategy_names` stops reading plan variants |
| C | `run_and_measure` driver step | moves `run_variants` out of the agent into the driver |
| D | `reflect_iteration` + `review_iteration`, inbox handlers, role prompts | includes the guard on `continue` |
| E | Rewire `next_action` (the switch), variant ids `v0`, `v1`… in `meta.variant` | statuses stay `quantified → coded → testing` |
| F | Delete the plan path, ADR, docs, skills | the biggest test churn |

## Mapping: new step → what exists → edit → add

### Spec phase
`write_spec`, `review_spec`, `fetch_data`: **done**, nothing left.

### `write_variant`
- **Have:** the `write_strategy` step (Quant); `_verify` checks the file exists and builds
  (`_strategy_problems`); `mark_coded`.
- **Edit:** drop `plan.json` from the inputs (spec only); rename in `STEP_ROLE`, `next_action`,
  `quant.md`; `_verify` must check the file for iteration n is new.
- **Add:** variant file naming (`<strategy>_v<n>`, declared in `proposal.json`); a later-pass mode
  that applies the approved proposal.

### `check_lookahead`
- **Have:** `_run_lookahead`, `lookahead_check.py`, `record_lookahead` (writes `lookahead.json`).
- **Edit:** write the result as a `lookahead` entry (subject = file hash, with iteration);
  `code_state.unchecked` and `.leaky` read the log.
- **Add:** nothing.

### `review_code`
- **Have:** `code_review.py` (per-file hash, rounds, `record_review`), the inbox handler,
  `validator.md` § review_code.
- **Edit:** `code` entries in the log, rounds per (kind, iteration); `strategy_names` reads variant
  files from the loop state, not plan variants.
- **Add:** the diff against the last approved file (a helper; offer it in the context pack);
  a `validator.md` paragraph for the diff.

### `fix_variant`
- **Have:** `fix_strategy`, `MAX_CODE_ROUNDS` stall, `_verify` rule "unchanged since the objection".
- **Edit:** rename; triggered by leaky, objected, or run error; round cap per iteration.
- **Add:** the `run_error` trigger and a `_verify` rule "unchanged since the crash".

### `build_infra`
- **Have:** `dev_flow.py`, `needs_infra`, `extension.json`, `resume_from_infra`.
- **Edit:** resume to the right loop phase, taken from the loop state, not the fixed status.
- **Add:** nothing.

### `run_and_measure`
- **Have:** `run_variants` (an agent step today: the Quant runs `hermes run`); `ran_variants`,
  `variants_without_trades`; `_measure_candidate`, `_cli_analyze`, `_fill`; `validation_fill`;
  `TrialRegistry` clusters (`trials.py`); `advisor_estimate.py` and the approvals book; the pattern
  of calling `main([...])` in process.
- **Edit:** `meta.variant` becomes `v<n>`; drop `_plan_check` and the plan's `max_clusters` from
  `validation_fill`.
- **Add:** the driver step `_run_and_measure` (run, analyze, cluster flag, fill); a crash writes a
  `run_error` entry; the advisor approval path inside the step. Advisor approval is triggered
  by the Quant today (`quant.md`: estimate, then park); see decision 5.

### `reflect_iteration`
- **Have:** nothing equivalent (nearest: the Quant's `amend_plan`).
- **Edit:** the inbox table, `STEP_ROLE`, `quant.md`; the context pack gets each variant's results
  and the axes used; the Quant's `Read(research/ideas/*/validation*.json)` deny rule must change:
  the numbers half of `validation.json` must be readable, the verdict half not.
- **Add:** `Proposal` dataclass and `validate_proposal` (one open axis, at most 2 per axis, required
  fields); the schema template and inbox handler; the `quant.md` section.

### `review_iteration`
- **Have:** the `validate` step and `validator.md` § validate; `validate_validation`; the
  verdict-not-looser-than-recommendation guard in `_guard_validation`; the computed recommendation
  in `validation_fill`.
- **Edit:** `validate` becomes `review_iteration`; the handler writes the verdict to
  `validation.json` and appends a `proposal` entry (with the axis) to the log.
- **Add:** the guard refusing `continue` when no open axis has capacity left; the inbox schema for
  the combined verdict and proposal decision.

### `reject_idea`, `unlock_holdout`
- **Have:** both in `_transition`, using `validation.candidate_run` and `best_candidate`.
- **Edit:** the candidate is chosen across all variants on OOS evidence (today: across planned
  variants).
- **Add:** nothing.

### Reflect phase (`reflect`, `review_lessons`, `spawn_children`, `request_forward_test`, `answer_approval`)
- **Have:** all of them.
- **Edit:** `reflect` reads every iteration (a "tried" list in the context); `lessons.tested` lists
  the iterations' cluster ids.
- **Add:** nothing. `lessons_review.json` stays out of the log for now.

### Cross-cutting
- **`loop.py`** (new): `loop_state` derives the iteration number, the phase and the axes used.
- **`next_action`:** remove `write_plan`, `review_plan`, `amend_plan`, `run_variants`; add the loop
  branch and the skip rule; `mark_testing` stops requiring `plan.json`.
- **Store and CLI:** remove `plan.json`, `_guard_plan`, `approve_plan`; remove the `approve-plan` and
  `amend-plan` commands.
- **`driver._over_budget`** reads the plan's `max_clusters`: change it to the axis cap.
- **Tests:** `ready_for_testing` and `good_plan` (`tests/artifact_helpers.py`) are used widely;
  stage F touches many tests.
- **Docs and skills:** the `hermes-pipeline` skill, `MANUAL.md`, `pipeline-design.md`, and the ADR
  superseding the plan-stage part of ADR-0018 (write it when the plan actually goes, stage F).

## Stage plan

Every stage is TDD (red, green), offline, uses the scripted `RoleRunner`, ends with pytest and
`ruff check src tests` green, and is one commit. "Done when" is the check before moving on.
Public names go in `__all__` and `src/hermes/__init__.py` in the same commit.

### Stage A: `Proposal` and `loop_state` (not wired in)
1. `Proposal` dataclass in `artifacts.py`: `iteration`, `axis`, `change`, `variant_name`, `reading`,
   `recommendation` (`propose` / `stop`), `would_count_against`, `schema_version`; template in
   `artifact_templates.py`; Quant-only write permission in `ArtifactStore`.
2. `validate_proposal(proposal, spec, axes_used)`: axis is open in the spec; not the instrument or a
   nudge (same messages as `_axis_problems`); fewer than 2 approved uses; required fields; `stop`
   needs no axis; `variant_name` unique.
3. `loop.py`: `loop_state(idea_id, spec, store, ledger, log)` returns a frozen dataclass
   (`iteration`, `phase`, `axes_used`, `capacity_left`, `skip_reflect`). Pure: derived from
   `proposal.json`, variant files, `reviews.jsonl` and ledger trials tagged `meta.variant=v<n>`.
   Phases: `write_variant`, `check_lookahead`, `review_code`, `fix_variant`, `run_and_measure`,
   `reflect`, `review_iteration`, `done`.
4. A helper to append an approved `proposal` entry to `ReviewLog` (axis as the extra field, subject =
   hash of the proposal). Tests: round cap restarts each iteration; axes used counts approvals only.

Done when: every phase is reachable in a `loop_state` test table, including crash points.

### Stage B: lookahead and code reviews into `reviews.jsonl`
1. `record_lookahead` appends a `lookahead` entry (subject = file hash, iteration); `code_state`
   reads `unchecked` and `leaky` from the log. `lookahead.json` is migrated on first read, like
   `spec_review.json` (renamed `.migrated.json`).
2. `code_review.py`: `code` entries, rounds per (kind, iteration); `MAX_CODE_ROUNDS` counts per
   iteration. `strategy_names` reads variant files from the loop state when there is no plan.
3. Helper `variant_diff(idea, iteration)`: unified diff against the last approved file, offered in
   the context pack; a `validator.md` paragraph on reading a diff.

Done when: old plan-path ideas still pass their existing tests unchanged.

### Stage C: the `run_and_measure` driver step
1. `Driver._run_and_measure(idea_id)`: `hermes run` in process (`main([...])`) with `--idea` and
   `--note` from the approved proposal, then `analyze`, the trial-cluster comparison, and `_fill` for
   the numbers half of `validation.json`.
2. A crash appends a `run_error` entry (traceback tail as the objection) and returns the step as
   failed so the next action is `fix_variant`.
3. Advisor strategies: before the run, `estimate_advisor` and an `advisor` approval via
   `ApprovalBook.park` (today the Quant does this by hand, `quant.md` line 50); the run passes
   `--advisor-approval`. See decision 5.
4. `meta.variant` becomes `v<n>`; `validation_fill` drops `_plan_check` and the plan's
   `max_clusters`; the cap comes from `loop_state`.

Done when: a scripted run produces a ledger row, `analysis.json` and the filled numbers with no agent
involved; a raising strategy leaves a `run_error` entry and no partial numbers.

### Stage D: `reflect_iteration` and `review_iteration`
1. Inbox handlers (`inbox.py`) for `proposal.json` (Quant) and the combined verdict plus proposal
   decision (Validator); `STEP_ROLE` entries; `Action` rows.
2. `_guard_validation`: refuse `continue` when `capacity_left == 0`, and keep "not looser than the
   computed recommendation".
3. Context pack: each variant's results, axes used, the diff, the Quant's free diagnostics.
4. Permissions: `fill_validation` writes `measurements.json` (Quant-readable) and keeps the verdict half in `validation.json` (decision 6).
5. Role prompts: `quant.md` (reflect, propose one axis, what would count against it) and
   `validator.md` (read the numbers before the proposal; the stop rule; `continue` / `reject` /
   `ready_for_unlock`, and from 2026-11-26 `revise` to send a proposal back, decision 4).
6. The skip rule lives in `loop_state` and is tested there.

Done when: a scripted loop of two iterations ends in each of `reject`, `ready_for_unlock` and
"capacity exhausted".

### Stage E: switch `next_action`
1. Loop branch for `quantified`/`coded`/`testing`, for every idea (decision 1). Remove `write_plan`, `review_plan`,
   `amend_plan`, `run_variants` from `next_action`.
2. `mark_testing` stops requiring `plan.json` (`ideas.py` line ~458 for the loop path).
3. `resume_from_infra` resumes at the phase from `loop_state`.
4. `reject_idea` and `unlock_holdout` pick the candidate across variants on OOS evidence.
5. `driver._over_budget` uses the axis cap, not the plan's `max_clusters`.
6. `reflect` reads every iteration; `lessons.tested` lists each iteration's cluster ids.

Done when: an end-to-end scripted idea goes spec to reject, and spec to unlock, on the loop path.

### Stage F: delete the plan path
1. Remove `Plan`, `PlanReview`, `validate_plan`, `plan.json`, `_guard_plan`, `approve_plan`, the
   `approve-plan` and `amend-plan` CLI commands, `plan_check`, the plan role prompts.
2. Replace `ready_for_testing` and `good_plan` in `tests/artifact_helpers.py`; port or delete the
   plan tests.
3. ADR superseding the plan-stage part of ADR-0018; update `pipeline-design.md`, `MANUAL.md`,
   `CLAUDE.md` pipeline paragraph and the `hermes-pipeline` skill.
4. Delete or archive the old `plan.json` of finished ideas only if a reader needs it gone (see
   decision 7); otherwise leave them.

Done when: `grep -ri "plan.json\|amend_plan\|approve_plan" src tests docs` finds only the ADR.

## Decisions made while planning (2026-11-25)

1. **Land stage by stage, commit per stage; the switch is big-bang at stage E.** No idea is in
   flight (only `17ea76f4` has artifacts, finished), and no new idea starts before the edits are
   done, so no gate is built. A to D land unwired, E switches `next_action`, F deletes the plan.
2. **Per-axis cap only.** No driver-level total ceiling; the existing `max_idea_steps` and
   `max_idea_tokens` budget still parks a runaway idea for approval.
3. **Variant files:** `<family>/<idea_strategy>_v<n>.py`, declared in `proposal.json`. `v0` is the
   file the spec names (`strategy_path`).
4. **The Validator can send a proposal back (changed 2026-11-26; first it could not).** `revise`,
   with objections, records an objected `proposal` entry and spends no verdict or axis; the Quant
   writes a changed proposal, at most `MAX_PROPOSAL_ROUNDS` (2) times per variant, then the
   Validator approves it or ends the idea. `revise` is judged as permissive as `continue`.
5. **Advisor approval is per variant, made by the driver.** The approval is the existing `advisor`
   kind in `ApprovalBook` (idea + model + a dollar ceiling, checked by `_check_advisor_gate`).
   Today the Quant estimates and parks it. In the loop `run_and_measure` does an advisor-off run
   to count signals, estimates, parks an approval for that one variant and stops; after the owner
   approves it runs with `--advisor-approval`. The gate compares cumulative idea spend with
   `estimate.high`, so each per-variant estimate must include what is already spent
   (`reestimate` does this).
6. **Two files.** `fill_validation` splits its output:
   - `measurements.json`: written only by the deterministic `run_and_measure` step; readable by the
     Quant and the Validator. It holds `n_eff`, `dsr`, `null_p`, `evidence` and `evidence_reason`,
     `axes` pointers, `not_measured`, `costs_summary`, `holdout_state`.
   - `validation.json`: the Validator's verdict (`verdict`, `rationale`, `override_reason`,
     `failure`, `objections`) plus the three computed fields the Quant must not aim at
     (`recommendation`, `recommendation_reason`, `candidate_run`), which Hermes still fills
     mechanically. The Quant's existing deny rule on `validation*.json` keeps working unchanged,
     and `_guard_validation` still compares the verdict with `recommendation` in one file.
7. **Verdict history lives in `reviews.jsonl`.** Each iteration's `proposal` entry carries the
   verdict and rationale; `validation.json` is the latest only. `17ea76f4` keeps its plan-era
   files untouched.
8. **Reflect phase on rejection:** no `lessons.json` schema change. The context pack lists the
   iterations tried.

## Open decisions

None blocking stage A.

## Risks

- Dropping the driver's idempotence markers (`trials.json` as the "a run happened" signal,
  `children.json`, `extension.json`) touches driver logic; leave them for a separate change.
- The stop rule cannot be computed; with 5 open axes the loop can reach 10 variants, each a trial.
- Test churn in stage F.

## Gates for every stage

`.venv/bin/python -m pytest` and `.venv/bin/python -m ruff check src tests` green (a repo-wide
`ruff check .` currently fails on the untracked `strategies/us_index_close_momentum/`, not ours).
Use TDD (red, green) per the project's `tdd` skill; keep the tests offline and use the scripted
`RoleRunner`, never a real agent.
