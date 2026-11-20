# Workflow review

2026-11-19

Ten weaknesses in the research pipeline, found while walking through the first live run of idea `17ea76f4` (rejected, no edge; about 10.0M tokens, 4.7M of them in failed attempts). Each entry gives what happens now, why it matters, and a proposed fix. They run roughly from the earliest pipeline step to the last.

## Implementation order

Detailed plans: `docs/deterministic-checks-plan.md` (items 2, 3, 5, 6, 9) and
`docs/agent-changes-plan.md` (items 1, 4, 7, 10). Item 8 is on hold. Each step is its own PR, with
the docs it changes updated in the same PR, and `pytest` and `ruff` green before the next starts.

| Step | Item | Kind | Needs (steps) | Why here |
|---|---|---|---|---|
| 1 | 5. `evidence` field in `validation.json` | deterministic | none | Small. Done before step 3 so the new `validation.json` template is final. |
| 2 | 3. Plan review log, and the shared `reviews.py` helper | deterministic | none | Spec and lessons reviews (steps 8 and 9) reuse the helper. |
| 3 | 10. `Write` into the inbox, with path-gate and commit hooks; TOML removed | agent | 1, 2 | The biggest observed loss (about 1.9M tokens) and the most uncertain, so learn early. Run its five live checks first. Ships with the existing artifacts plus `plan_review` and `code_review`; the spec and lessons handlers are added in steps 8 and 9. |
| 4 | 2. Full fetch at the spec stage, `check_window`, the spec `window` field | deterministic | none | The holdout must be frozen early for steps 5 to 7. |
| 5 | 7. `costs` always measured and required, `costs_summary`, Validator rule | agent | none | Step 9 quotes `costs_summary`. |
| 6 | 6. `check_lookahead` node, and the strategy-file scan | deterministic | 4 | Reads cached bars, so the holdout must already be frozen. |
| 7 | 9. Step 1 only: split cache storage, record holdout violations | deterministic | 4, 6 | The strategy-file scan is built in step 6 and reused here. |
| 8 | 1. `review_spec` | agent | 2, 3, 4, 5 | Reviews against real coverage from step 4; writes through the inbox. |
| 9 | 4. `review_lessons` | agent | 2, 3, 5 | Checks lessons against `costs_summary`; writes through the inbox. |
| on hold | 8. Lean session flags | agent | none | Revisit after step 9: steps 8 and 9 add at least two sessions per idea, which raises its value. It needs one measured session first, and its flags must be checked against step 3's per-role `--settings` file. |

Steps 1, 2, 4 and 5 depend on no other step, so they can be built in parallel or reordered; the order above is the one to follow when building one at a time.

## 1. No spec review

The spec is the only artifact in the chain that no independent agent reads. A Researcher session writes it, and the driver then runs `validate_spec` (`artifacts.py:376`), a plain-Python shape check: claim, entry, exit and falsifier present, instruments and timeframes listed, a look-ahead statement, no more than 3 parameters, every number named in `invented_numbers`.

**Why it matters.** Nothing checks the spec against the original idea or its sources. A misread claim, or a rule the idea never contained, passes the check and becomes the reference for everything after it: the Validator reviews the plan against the spec, then the code against the spec.

**Status.** Built (step 8): `spec_review.py` and `reviews.py` (the shared append / latest-for-hash / rounds helper, used by the spec and lessons reviews; `plan_review` is not migrated to it). `review_spec` runs after `check_window` and before `mark_quantified`; the approval is of the rule fields' hash, so an edit to `strategy_path` is not unreviewed; an objection goes to the Researcher's `write_spec`, and after more than `MAX_SPEC_ROUNDS` (2) rewrites the driver stalls and parks an approval. Roles prompt: `roles/validator.md`.

**Proposed fix.** A `review_spec` step between `check_data` and `mark_quantified`. One short Opus Validator session reads the spec against the idea text and its sources, and either approves or sends it back to the Researcher with objections. A smaller version would cover only the claim, entry and exit.

## 2. Shallow data check

`check_data` (`data_check.py`) answers whether the data can be had, not whether it is enough. For each instrument and timeframe it looks for cached bars, then for a source that offers the timeframe with its credentials and Python modules in place, then fetches a one-week probe (2023-01-02 to 2023-01-09).

**What it does not check.** History depth, gaps, bar quality, and whether a holdout can be carved. Those only surface at the later `fetch_data` step, which reads the whole history.

**Evidence from the run.** The plan review objected that NAS100 5m had about 9 sessions cached and US500 about 3 weeks, because the check had only proved a one-week probe. The Validator had to ask for the real window to be confirmed.

**Status.** Done (step 4): the spec carries `window {start, end}`; the driver runs `fetch_data` right after `check_data` (in `raw`/`literature_done`), then `check_window` (`window_check.py`, writes `data_window.json`). `spec_mismatch` sends the Researcher back to `write_spec` with the problems; `too_short` rejects the idea with `failure.kind = data_limit`. `data_check.json`, `data_fetch.json` and `data_window.json` are ignored when the spec's instruments or timeframes change. The fetch in `testing` stays only as a fallback for ideas that have no `data_fetch.json`.

**Proposed fix.** Report the real first and last bar and bar count per row at `check_data` (a cheap metadata read once the history is cached), and compare them with what the plan will need. A history too short for a holdout should end the idea before a Quant is spent on it.

## 3. Plan review history is lost

When the Validator rejects a plan, its objections are written into `plan.json` under `review`. The Quant then fixes the plan with `hermes pipeline write <idea> plan`, which replaces the whole file, and the new write carries a fresh `review` block. The objections are gone.

**Evidence from the run.** The first `review_plan` session returned five objections (sample-size floor of 30 trades, thin data coverage, an unnamed lookback in `v1`, a metric that grows with volatility, and a `v2` rule with no tolerance). The final `plan.json` shows `objections: []`. They survive only in the Validator's session transcript, which is where they had to be recovered from.

**Why it matters.** There is no record of what was objected to, whether the rewrite answered it, or how often plans are sent back. The code review does not have this problem: `code_review.json` is append-only, with one entry per review.

**Status.** Done (step 2): `plan_review.json`, appended by `ArtifactStore` (`approve_plan` and a Validator write carrying objections); no agent role may write it; listed in `hermes pipeline context` as `plan_reviews`; `plan_rounds()` counts the objections. The `17ea76f4` backfill is still an owner decision.

**Proposed fix.** Keep plan reviews in an append-only log (a `plan_review.json`, or a `reviews` list in the plan outside the part that is rewritten), each entry with the plan hash it read, the verdict and the objections.

## 4. `lessons.json` is unchecked and unused

After a verdict the Researcher writes `lessons.json`, and the driver turns its `next_hypotheses` into child ideas (`spawn_children`, at most 3, deduplicated). The only check on it is `validate_lessons`, which tests shape: outcome and `would_change_my_mind` present, a failure kind for a rejection, each hypothesis with a title and `informed_by`.

**Nothing tests the reading.** The `lessons.json` for `17ea76f4` says the spread is too small to explain the loss. It is about half the loss. That wrong claim is still in the record.

**Children are seeded unscreened.** The two children, `1d0b1ea2` (last-half-hour reversal) and `8452010f` (negative dealer gamma), come from the Researcher's reading alone. `1d0b1ea2` has a gross return about equal to the spread, so it will probably die at the first gate, and `8452010f` needs a GEX data source and is already `needs_infra`.

**Nothing else consumes the lessons.** Later sessions get them in the context pack, but no step cross-checks them against the numbers.

**Status.** Built (step 9): `lessons_review.py`. `review_lessons` runs between `reflect` and `spawn_children`; objections go to `reflect` (one rewrite, `MAX_LESSON_ROUNDS = 1`, then the driver stalls and parks an approval); `spawn_children` skips a title the approved review dropped, recording `screened out by the Validator: <reason>`, and keeps an undecided one. A reflection written before this change has no review, so it is reviewed once. No backfill of `17ea76f4` (decided). Not built: the owner's "approve the lessons as written" at the cap (today the parked approval is a plain stall), and the pre-check that reads data availability.

**Proposed fix.** A Validator read of `lessons.json` against `validation.json` before children are queued, plus a cheap pre-check on each child (is the gross edge above the cost it would pay; does its data exist). Correct the spread claim in the existing record with a note.

## 5. `validation.json` says tier `deployable` on a rejected idea

`validation.json` for `17ea76f4` has `verdict: reject`, DSR 0.035 and null p 0.68, yet its `tier` field reads `deployable`.

**Status.** Done (step 1). The field is the evidence grade from the `validation` axis (trade count, span, coverage, holdout carved), so the value is correct and only reads as a contradiction. Decided: replace it with `evidence: sufficient | insufficient` plus `evidence_reason`. See `docs/deterministic-checks-plan.md`.

**Why it matters.** The word is the one the project says never to use before a forward test ("ready to forward test, never deployable"), and it sits beside a reject. Anyone skimming the file, or a later agent reading it, can take the wrong meaning from it.

**Proposed fix.** Find where `tier` is filled (`validation_fill`), confirm what it measures, and either rename it (for example `evidence_tier`) or add the result next to it so the two cannot be read apart.

## 6. No automated look-ahead test

Look-ahead is the cardinal sin in this codebase, and the only defence for a generated strategy is the Validator reading the file (`review_code`). The Validator cannot run it, so a leak that only shows up at run time is not caught.

**Evidence from the run.** The code review caught real defects by reading: hard-coded dates that would have tripped the holdout check, and a stale previous close that would have traded on an older session after a data gap. None of those was a look-ahead leak, and that is the point: nothing would have flagged one that was.

**Status.** Built (step 6). `lookahead_check.py`: `check_lookahead` (truncation test), `scan_strategy` (AST scan), `lookahead.json` (append-only, keyed by `strategy_hash`). The driver runs `check_lookahead` between `write_strategy` and `review_code` (and after any later edit); `CodeState` gains `unchecked` and `leaky`; a failure goes to the Quant's `fix_strategy` with the differences in its context (`lookahead`), and counts toward `MAX_CODE_ROUNDS`. Deviations from the plan, and why, are in `docs/deterministic-checks-plan.md` § 6. Not yet measured: the time budget on real 5m data (the subprocess timeout is 900s, a guess).

**Proposed fix.** A truncation test run by the driver on each strategy file before review. Run the strategy on data cut at time T, and again on data that continues past T, and require the decisions made up to T to be identical. A strategy whose past decisions change when the future is added is peeking. It needs no judgement, so it fits the "Hermes computes" rule, and it turns the review's biggest assumption into a check.

## 7. Costs are invisible in run output

The spread is applied inside the fill prices, so the `costs` field in a run holds only commission and financing, and it is `0.0` on a spread-only instrument. That is correct, but it looks like costs were left out.

**Evidence.** During this review I called the zero a bug, then had to verify that the 0.4-point spread was in the fills and retract it. The Validator made a related error in its rationale: it said the spread was too small to explain the loss without running the `costs` axis, and the spread is about half the loss.

**Why it matters.** If the person or agent reading a run cannot see the cost it paid, they misjudge net against gross, and that is exactly the call a spread-limited intraday idea turns on.

**Status.** Done (step 5). `costs` joins `REQUIRED_AXES` (the driver measures it before `validate`; a pass never tested against costs is `continue`); `validation.json` carries `costs_summary` (gross, net and doubled-cost return, and bp per trade, from the axis data); `hermes show` labels the commission-and-financing figure and prints a gross/net/cost-drag line, or says the axis is not measured; the context pack carries `costs_summary` in `validation`; `roles/validator.md` has the quote-the-number rule. Verified: `CostModel.scaled` scales the spread, so the x0 run removes it. The same rule for `review_spec` is in `roles/validator.md` (item 6 of its checks).

**Proposed fix.** Show a visible cost line in `hermes show` and in the context pack: gross return, spread paid, commission and financing, and net, in bp per trade. Add a Validator rule to run the `costs` axis whenever a falsifier or rationale discusses gross against net.

## 8. Agent sessions are heavy

The code reviews and strategy writes each used roughly 0.3M to 0.5M tokens per session (for example `review_code` at 491k, 498k and 494k, and `write_strategy` at 461k), for a few minutes of work. Most of that is fixed per-turn context, not the task: each fresh `claude -p` session loads the project's tools, skills, MCP servers and settings.

**Why it matters.** The cap on this pipeline is the subscription's token limit, not money. The first run used about 10.0M tokens and hit the 5-hour limit once, so cost translates directly into how many ideas can run per day.

**Proposed fix.** Launch role sessions with lean flags: `--strict-mcp-config --mcp-config <empty>`, `--setting-sources project` and `--disable-slash-commands`. That should roughly halve per-turn context. It needs one real session to measure before relying on the estimate.

**Status.** On hold. Revisit after the new Validator steps (items 1 and 4) land; see the implementation order above.

## 9. Guards are not a sandbox

The boundaries between roles are tool allow and deny lists, environment variables (`HERMES_ROLE`, `HERMES_RESEARCH`) and checks in the CLI and the bar cache. They stop an agent doing the wrong thing by accident, not one that tries.

**What is and is not covered.**

- An agent with a shell can step around an environment-variable guard, for example by unsetting it or calling the library directly.
- Only the Developer may run arbitrary Python, and the Developer works in a worktree, but nothing contains what that code does once it runs.
- The Quant can still read the `validation` section of the context pack through `hermes pipeline context`.
- The code review is a reading of the file, not a run.

**Why it matters.** The holdout is the pipeline's most protected asset, and its enforcement ends where the agent's shell begins. The risk today is an agent finding a shortcut, not malice, but the same gap covers both.

**Status.** Step 1a and 1b built (step 7; ADR-0019): the held-out bars are stored outside the normal cache file, and a `HoldoutViolation` is logged to `violations.jsonl`, shown in `pipeline status`, and parks the idea. 1c (the strategy scan) came with step 6. Not done: moving the bars at the moment of the freeze (it happens on the next cache access), steps 2 and 3, and 1d.

**Proposed fix.** Decide how far to go. Cheap steps: strip the `validation` section from the Quant's context, and log every read of the holdout window to `reads.jsonl` with an alarm. A real boundary needs the roles run as separate OS users or in containers with only the idea's files mounted. That is a larger change and is worth taking only if ideas will run unattended.

## 10. Agents write artifacts through a shell heredoc

The Researcher and Validator have no `Write` tool, and the Quant's is limited to `strategies/**`. To hand over `spec.json`, `plan.json`, `validation.json` or `lessons.json` they run `hermes pipeline write <idea> <artifact> --file -` with TOML on stdin. That route exists because Claude Code's shell guard refuses any heredoc containing `{"`, so JSON cannot be piped. The first live run lost about 1.9M tokens to three failed attempts before it was switched to TOML.

**Why it is a weakness.** The agent has to produce a second format (TOML) next to the JSON it reads, learn the template through `hermes pipeline schema`, and write it inside a shell command whose quoting can fail. A rejected artifact is only found after the session ends: the driver's `_verify` runs `validate_*`, then starts a fresh session with the problems listed, and each retry costs a full session (0.1M to 0.5M tokens).

**Proposed change.** Give the agents the `Write` tool for their outputs and check each file with a hook as it is written.

- **Transport.** The agent writes JSON with `Write`. The content is a tool parameter, not a shell command, so the heredoc guard never sees it.
- **Staging, not the real path.** `Write` is allowed only under `research/ideas/<id>/inbox/`, per role (`Write(research/ideas/*/inbox/spec.json)` for the Researcher, and so on). A direct write to `spec.json` would skip the library's file lock, atomic write, ownership check (only the Validator writes `validation.json`), plan lock and amendment record, and any status change that `pipeline write` makes.
- **The hook.** A `PostToolUse` hook on `Write|Edit|MultiEdit` runs one script, for example `hermes pipeline check-write`. It reads the file path from the hook input and the role from `HERMES_ROLE`, and picks the checker for that role and artifact (`validate_spec`, `validate_plan`, `validate_lessons`, `validate_validation`). If the file is valid it commits it through the same library call `pipeline write` uses and deletes the staged file. If not, it exits with code 2 and prints the problems, which are fed back to the agent so it fixes the file in the same session.
- **Different checks per agent.** The role decides which artifacts are allowed and which validators run: the Researcher gets `spec` and `lessons`, the Quant `plan` (and amendments), the Validator `validation`. Anything else is refused.
- **Keep the driver's check.** `_verify` stays as the final authority, because a hook is a convenience layer and an agent can still end a session without writing.

**Status.** Built (step 3). Passed live: `Write` to an allowed path under a role's tool list, a `PostToolUse` exit 2 reaching the agent in print mode, the hook seeing `HERMES_ROLE`, `HERMES_IDEA` and `HERMES_STEP`, a `PreToolUse` exit 2 blocking under `acceptEdits`, `--settings` hooks running in `claude -p`, and `Edit` re-triggering the hook. Still open, for item 8: how the per-role `--settings` file combines with the lean `--setting-sources project` flag.

**Expected gain.** No TOML or heredoc failures, and a bad artifact is corrected inside the session that wrote it instead of costing a new one.

### Implementation plan for item 10

The plan is in `docs/agent-changes-plan.md` (item 10): the hook script and its offline tests first,
then five live checks, then the runner, role files and TOML removal. Decided: the hook checks the path (name and extension) and the shape of the file,
and the driver's `_verify` stays. Built (step 3), live checks and one real Researcher and Validator step included; see `docs/agent-changes-plan.md` §10f.

**Open risk found while planning.** The runner uses `--permission-mode acceptEdits`, which auto-approves
file edits inside the working directory. The Quant's `Write(strategies/**)` allow rule may therefore
not restrict it to `strategies/`. I haven't tested this. If it holds, the Quant can already write other
files in the repo today, and the hook's path check becomes the only real restriction. The first live
check in the plan tests it.
