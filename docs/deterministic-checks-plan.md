# Deterministic checks: implementation plans

2026-11-19. Covers items 2, 3, 5, 6 and 9 of `docs/workflow-review.md`: the changes that are plain
code in the driver and library and do not change what an agent is asked to do. Nothing here is built.

Suggested order: **5, 3, 2, 6, 9**. Item 6 needs item 2 (the holdout must already be frozen when the
strategy is tested). Item 9 step 1 shares its strategy-file scan with item 6.

Where a step touches something an agent reads (a template, a prompt, a field name), it says so.
Those are the only agent-facing edges, and each is small.

---

## 5. `Validation.tier` becomes `evidence: sufficient | insufficient`

**Finding.** `tier` is `sample_quality.tier` from `backtest/validation.py`: `exploratory`,
`credible` or `deployable`. It grades how much evidence there is (trades, years of span, coverage,
whether a holdout was carved), not whether the result is good. So `deployable` beside
`verdict: reject` is correct data that reads as a contradiction. It is not a fill bug.

**Decided.** In `validation.json` the field is `evidence` with two values:
- `sufficient`: tier `credible` or `deployable`. This is exactly `PASSING_TIERS` in `unlock.py`,
  which the gate already treats as one class, so no behaviour changes.
- `insufficient`: tier `exploratory`, or no tier (the validation axis did not run).

`evidence_reason` carries the existing `tier_reason` (which of trades or span is short, or the
coverage / no-holdout cap), so "insufficient" always says why. The three-level tier stays in
`analysis.json` and `hermes analyze`, which are about the backtest, not the verdict, so the public
`TIER_*` constants are untouched.

**Change.**
1. `artifacts.py`: `Validation.tier` is replaced by `evidence` and `evidence_reason`.
2. Old files still load: a `Validation` loaded with `tier` and no `evidence` maps it (`credible` or
   `deployable` → `sufficient`, else `insufficient`). Sealed artifacts are not rewritten.
3. `validation_fill.py`: read `sample_quality.tier` and `tier_reason`, write the two new fields. The
   gate check keeps using the raw tier against `PASSING_TIERS` (its failure message names the tier).
4. `forward_digest.py`: the digest key `tier` becomes `evidence_grade` (`evidence` was already the digest's list of files); the text reads "evidence sufficient".
5. Grep `tier` in `artifact_templates.py`, `roles/*.md`, `context.py`, `validate_validation`,
   `tests/` and `docs/` (the row in `phase-3-memory-and-state-plan.md`, `MANUAL.md`).
6. Agent-facing edge: the field name and values in the `validation.json` template and role prompt.

**Tests.** `credible`/`deployable` → `sufficient`, `exploratory` and missing → `insufficient`; an old
file with `tier` loads into `evidence`; the digest carries it; the gate result is unchanged.

---

## 3. Plan review history (`plan_review.json`)

**Today.** `plan.review` holds only the latest review. The Quant's rewrite goes through
`ArtifactStore.write` → `_guard_plan`, which resets the block, so earlier objections are gone.
`code_review.json` avoids this by being append-only.

**Change.** Mirror `CodeReview`, but append inside the store so no agent has to remember to.

1. `artifacts.py`: a `PlanReview` dataclass (`reviews: list[dict]`), registered in `_TYPES`.
   Entry: `{plan_hash, approved, objections, reviewer, at, amendments}` where `plan_hash` is
   `variants_hash(plan.variants)` of the version the Validator read and `amendments` is
   `len(plan.amendments)`, so a re-review after an amendment is distinguishable.
2. Append at the two places a review happens, in the store:
   - `approve_plan`: append an approval with the locked hash.
   - `write` of a plan by role `validator` with objections (the branch of `_guard_plan` that keeps
     them): append an objection entry before the block is reset.
3. Writers: the store appends through `_dump`, bypassing `_allow`. Register `plan_review` with no
   agent writer (`_WRITERS["plan_review"] = ()`; check how `_allow` treats an empty tuple), so an
   agent cannot edit the history. Do **not** add it to the CLI `write` choices.
4. Helper `plan_rounds(store, idea_id)` like `code_review.rounds`. Not wired into the driver now;
   it makes a later "plan review did not converge" stall possible.
5. `hermes pipeline context`/`history`: list the log (read side only).
6. Check how sealing and `archive` treat the new file, and add it to whatever copies `code_review`.

**Backfill.** `17ea76f4`: the five objections exist only in the Validator transcript. Write them
once by hand, marked `reviewer: "recovered from transcript"`. Owner decision.

**Tests.** Object, rewrite, object again, approve → 3 entries with distinct hashes, the approval's
hash equals `locked_hash`. An amendment then re-review appends with a higher `amendments`. A
Researcher/Quant write to `plan_review` raises `ArtifactPermission`. Missing file reads as empty.

---

## 2. Fetch the full history at the spec stage, and confirm the date range

**Status.** Done (step 4). Two differences from the text below: `too_short` uses the existing failure kind `data_limit` (not `data`), and `check_window` rejects the idea inside the driver step, so `next_action` has no separate branch for it. Tests: `tests/test_window_check.py`, the raw-idea ordering in `tests/test_pipeline_state.py`, and the driver cases in `tests/test_driver.py`. `tests/conftest.py` stubs the real fetch.

**Today.** In `raw`/`literature_done`: `write_spec` (which also records the source link) → `check_data` (a one-week
probe) → `mark_quantified`. The full fetch (`fetch_data`) runs only in `testing`, after the plan is
locked and the strategy coded. History depth, gaps and "can a holdout be carved" are first seen
there, which is the late surprise in the review (NAS100 5m: about 9 sessions cached).

**Target order.**
`write_spec` (which also records the source link) → `check_data` → **`fetch_data`** → **`check_window`** → `mark_quantified`.

### 2a. Spec carries its date range
- `Spec` gets `window: {start, end}` (ISO dates). `end` defaults to the holdout start. The
  Researcher already invents numbers, so this is one more named choice, not new judgement.
- `validate_spec` checks shape only: both parse, `start < end`. A spec without one is invalid.
- Agent-facing edge: `artifact_templates.py` and `roles/researcher.md` gain the field.

### 2b. Move the fetch
- `pipeline.next_action`, raw branch: after a data check with `verdict == "ok"`, if
  `not fetched(...)` return `Action("driver", "fetch_data", ...)`, then the window step.
- Remove the `fetch_data` action from the `testing` branch. Keep it as a fallback only for ideas
  that have no `data_fetch.json` (in flight before this change), so they do not stall.
- `_fetch_data` in the driver is unchanged (retries, narration, holdout freeze through
  `HoldoutSource`). `data_fetch.json` already records first bar, last bar, bar count and
  `holdout_start` per row. That is the "real coverage" the review asked for.

### 2c. New driver step `check_window` (deterministic)
Add to `_DRIVER_STEPS`; produces `data_window.json`. Per (instrument, timeframe) row from
`data_fetch.json`, against `spec.window`:

| Condition | Result |
|---|---|
| first bar later than `window.start` | `spec_mismatch`: data starts D, spec asks S |
| no holdout carved (`holdout_start` null) | `too_short`: history cannot support a holdout |
| in-sample span (`holdout_start` − max(first, `window.start`)) < `MIN_IN_SAMPLE` | `too_short` |
| `window.end` after `holdout_start` | `spec_mismatch`: the spec reaches into the holdout |
| bar count 0 | `too_short` |

Outcomes, worst wins:
- `ok`: continue to `mark_quantified`.
- `spec_mismatch`: back to the Researcher as a `_verify` problem list on `write_spec` (the existing
  retry loop and stall cap apply).
- `too_short`: end the idea before a Quant is spent, with `failure.kind = "data"` and the numbers.
  **Decided:** the idea goes to `rejected` (more infra does not make history longer), with the
  numbers in the reason. **Check** that `failure.kind` allows the value `data`.

### 2d. Stale results
`data_check.json` is not tied to the spec it checked: a rewritten spec with other instruments
keeps `verdict: ok`. Store `instruments` and `timeframes` in `data_check.json` and in
`data_fetch.json`, and treat either file as absent when they differ from the current spec.

**Consequences to accept.**
- The holdout is frozen earlier: at the spec stage, for an idea that may still die at review.
  The freeze depends on the instrument's whole history, not on the idea, and `holdouts.json` is
  shared per instrument, so nothing is lost.
- The fetch is spent before the idea has earned it. Free for cTrader. For paid sources (Tiingo,
  Polygon) the workspace rule is to ask before spending: **check what `fetch_data` does today**
  and park an approval for those rows if it does not.
- `review_spec` (review item 1) should run after `check_window`, so the reviewer sees real coverage.

**Tests (offline).** Ordering in `next_action`; `check_window` on fake `data_fetch.json` rows for
each table row plus the all-clear; a stale `data_check.json` after a spec change; `testing` no
longer fetches when `data_fetch.json` exists; driver test with the scripted runner and an injected
fetcher; `spec_mismatch` loops once and then passes after a corrected spec.

---

## 6. Deterministic look-ahead node (`check_lookahead`)

**Idea.** Run the strategy on data cut at time T and on the full window. Every decision made before
T must be identical. A past decision that changes when the future is added means the strategy used
the future.

### 6a. Where it sits
New driver step between `write_strategy` and `review_code`, inside `_code_action` (shared with the
mid-test edit path, so a strategy edited later is tested again).

- `CodeState` gains `unchecked` (no result for this file's hash) and `leaky` (a failing result for
  this hash). Order: `missing` → `unchecked` (driver `check_lookahead`) → `leaky` (Quant
  `fix_strategy`, with the differences listed) → `objected` → `pending` (Validator `review_code`).
- Result log `lookahead.json`, append-only like `code_review.json`:
  `{strategy, hash, status, cuts, first_difference, reason, at}`. `status` is `passed`, `failed` or
  `not_measured`. The hash is the same `strategy_hash` the review uses.
- `_verify` for `fix_strategy` also rejects "unchanged since the leak was found". Failures count
  toward `MAX_CODE_ROUNDS`.
- Depends on item 2: reading cached bars through `HoldoutSource` needs the holdout frozen.

### 6b. The test (`research/lookahead_check.py`)
Run in a subprocess like `check_strategy_isolated`: `HERMES_RESEARCH=1`, a timeout, the agent's
code never imported into the driver.

1. Take the idea's first instrument and base timeframe from the spec. Window F: the 12 months
   before `holdout_start` (or all in-sample if shorter).
2. Reference run: `build_backtest(start=F.start, end=F.end)`.
3. For each of three cut times T (about 40%, 60% and 80% of F, chosen by a fixed seed so the test
   is repeatable): build a fresh backtest, replace `bt.source` (and any reference sources) with a
   `CutSource` that returns only bars with timestamp ≤ T, set `bt.end = T`, run.
4. Compare decisions up to T: entries `(time, side, size, price)` with entry time < T − 1 bar,
   and exits that happened before T − 1 bar in both runs. A truncated run's forced close at the end of
   data is excluded. Same ticker/time/side must match exactly; prices within 1e-9.
5. Verdict: any mismatch is `failed`, naming the cut, the first differing decision and the kind
   (missing, extra, different price).
6. A pass needs at least one decision before T in the reference. If no cut has any, the result is
   `not_measured`, never `passed`. A universe strategy (`is_universe`) is `not_measured` with that
   reason, per the "never present an unmeasured axis as clean" rule.

**Check first at implementation:** how `Backtest.run` treats the last bar and open positions at
`end` (`engine.py` around the `history(...) ≤ end` filter), since step 4's exclusions depend on it.
Also the time budget: four runs over about 12 months of 5m bars; measure before fixing the timeout.

### 6-as-built: where it differs from the text above
- **The cut is applied to every `DataSource`, not to `bt.source`.** A `Strategy` has no handle on
  `bt.source` and the engine already filters bars to `end`; a leaking strategy file builds its own
  source and hands the same object to itself and to the Backtest, so replacing `bt.source` left its
  copy seeing everything (the first planted leak passed). For the length of each truncated run,
  `DataSource.history` (all subclasses) returns nothing after the cut. No `CutSource` class.
- **Only entries are compared**, not exits: an exit depends on the forced close at the end of the
  data, so entries before T minus one bar are the clean signal.
- **The scan does not ban `hermes.data`.** Real strategy files import source classes from it (about
  25 of 48), and a `DataSource` is covered by the truncation test. It bans `BarCache`,
  `hermes.data.cache` / `holdout` imports and the string `.hermes_cache` (docstrings exempt), plus
  `open`, `read_*` calls, `requests`/`urllib`/`socket`/`subprocess` and `os.environ`. Of 48 current
  strategies it flags 2 (`sp500_value`, which does read the cache and a file; the other was a
  docstring, now exempt).
- A scan hit is recorded as a `failed` result, so the Quant fixes it before any run.
- The window is the 12 months before `holdout_start` from `data_fetch.json` (the row of the
  strategy's own symbol, else the first); no holdout carved gives `not_measured`.

### 6c. The honest limit, and the cheap complement
The test only sees data that comes through the `Backtest` source. A strategy that opens a parquet or
CSV itself, or calls a source directly, reads the same future in both runs and **passes**.

So add **6c: a static scan of strategy files** (AST allow-list) before the test: refuse `open`,
`pathlib` reads, `pandas.read_*`, `requests`/`urllib`/`socket`, `subprocess`, `os.environ`, and
imports from `hermes.data` or the cache. It is a deterministic check and also item 9's step 1c. It
stops accidents, not a determined author, and the plan says so.

### 6d. Tests: planted leaks (offline, `InMemorySource`)
Fixture strategies: a clean moving-average cross (must pass); one that reads the next bar's close;
one that normalises by the whole-series mean at setup; one whose enricher is keyed on a later
`as_of`; one that opens a file (caught by the 6c scan, and a demonstration that 6b alone misses it);
one with no trades (`not_measured`). Driver tests for the new ordering and the `leaky` → Quant fix loop.

---

## 9. Guards and the holdout: what an agent can reach, and a staged plan

### What the problem is, in plain terms
The holdout is meant to be unreadable by research. Today that is enforced by *rules our own code
applies*, not by the data being out of reach:

- **The bars are all in one readable file.** `fetch_data` reads the whole history, parquet included,
  into `.hermes_cache/bars/<source>/<ticker>_<tf>.parquet`. The holdout is only a boundary applied at
  read time (`HoldoutSource`, and the `HERMES_RESEARCH=1` cache guard). Anything that reads the file
  directly sees held-out bars.
- **Guards are environment variables.** `HERMES_ROLE` and `HERMES_RESEARCH` are read by our code. A
  process that unsets them, or never calls our code, is not stopped.
- **Agent-written code runs inside our process.** The Quant's strategy file is imported and executed
  by `hermes run` (and by the driver's build check, in a subprocess). While it runs it can do
  anything the user account can: read any file, change the environment.
- **The Developer has full `Bash` and `Edit`.**

From the role allow-lists (not tested by trying): the Quant's shell is limited to `hermes ...`
commands, so the realistic routes are **a strategy file that reads the cache or the environment**
and **the Developer**. An accident of this kind is plausible. A determined agent is the hard case.

### Stages (each is useful alone)

**Step 1: make the data and the attempts visible (deterministic, small).**
- **1a. Split the storage.** Once a holdout is frozen, rewrite the cache so
  `bars/<source>/<ticker>_<tf>.parquet` holds only bars before `holdout_start`, and the held-out bars
  go to `.hermes_cache/holdout/...`, read only through the unlock path (`guard_suspended`). A direct
  read of the normal cache can then no longer see the holdout. The cache fetch must route new bars
  after `holdout_start` to the holdout file, and `checked.json`, `data_epoch` and the unlock read have
  to follow. This is the largest step here and the one that turns "guarded" into "not there".
  It needs the freeze to happen early, so it follows item 2.
- **1b. Record attempts.** A `HoldoutViolation` raised in the library appends a line to
  `research/ideas/<id>/violations.jsonl` (idea from `HERMES_IDEA`), `hermes pipeline status` shows the
  count, and the driver stops the idea with a parked approval instead of letting the agent retry. It
  records attempts that go through our code; it cannot see a direct file read.
- **1c. Static scan of strategy files** (the 6c scan). Blocks the common route before the file runs.
- **1d. Quant context.** Stripping the `validation` section from the Quant's context pack is agent-facing,
  so it belongs with the agent plans, not here.

**Step 2: contain agent-written code (decide later).**
Run the process that executes a strategy (`hermes run` and the check subprocesses) under an OS
sandbox profile: no network, read-only repo, only the in-sample cache and the idea's own folder
visible, `holdouts.json` and `.hermes_cache/holdout` not visible. On macOS that is `sandbox-exec`
(deprecated but working); elsewhere `bwrap` or a container. Run the Developer in its worktree with the
cache directory excluded. After 1a, the sandbox only needs the in-sample files.

**Step 3: a real boundary (only if ideas will run unattended).**
Each role as its own OS user or container with only the idea's files mounted. The cost is putting the
`claude` subscription login inside that boundary, which is awkward. I would not start here.

**As built (step 7):** 1a and 1b are in, see ADR-0019. The held-out file is
`.hermes_cache/holdout/...` (a sibling of `bars/`); migration of an already-filled cache runs on the
next cache read or write after the freeze; `missing_ranges` counts the held-out file as covered;
the driver parks on `holdout_violation: … n=<count>`.

### What each step covers

| Route | Today | After 1 | After 2 | After 3 |
|---|---|---|---|---|
| Strategy file reads the parquet | open | blocked by the scan (1c); the file holds no holdout (1a) | blocked | blocked |
| Strategy unsets `HERMES_RESEARCH` | open | no gain from it (1a) | blocked | blocked |
| Library read past the holdout | refused | refused, logged, idea stopped (1b) | same | same |
| Developer code reads the cache | open | no holdout in it (1a) | blocked | blocked |
| Agent edits `validation.json` by shell | `HERMES_ROLE` only | same | same | blocked |
| Reading the holdout *files* by path | open | needs the `holdout/` path | blocked | blocked |

**Decided:** step 1 only (a, b, c). Steps 2 and 3 are not planned; revisit them if a determined
agent becomes a concern or ideas run unattended.

---

## Docs to update with the code

Each PR updates the docs that describe the changed behaviour: `docs/pipeline-design.md` and
`docs/MANUAL.md` (order of steps, `check_window`, `check_lookahead`), `docs/phase-3-memory-and-state-plan.md`
(artifact table: `plan_review.json`, `lookahead.json`, `evidence_tier`), and the status lines in
`docs/workflow-review.md`. A new ADR is warranted for item 9 step 1a (the cache split changes ADR-0012's
enforcement).
