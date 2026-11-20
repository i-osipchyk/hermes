# The holdout is not in the normal cache, and attempts are recorded

Status: accepted (2026-11, item 9 step 1 of `docs/workflow-review.md`). Refines ADR-0012's
enforcement; the policy (carved by rule, frozen at first touch, one unlock) is unchanged.

## Problem

ADR-0012 enforced the holdout as a boundary applied at read time (`HoldoutSource`, and the
`HERMES_RESEARCH=1` guard in `BarCache.read`). The bars themselves sat in the same parquet file as
the in-sample ones, so any process that opened the file, or unset the env var, saw them. A
rejected attempt through Hermes code also left no trace, so an agent could retry another route.

## Decision

- **Split storage.** Once an instrument's holdout is frozen, `bars/<source>/<ticker>_<tf>.parquet`
  holds only bars before `holdout_start`. Bars at or after it live in
  `.hermes_cache/holdout/<source>/<ticker>_<tf>.parquet` (a sibling of `bars/`). `BarCache.write`
  routes new bars by the frozen start; a cache filled before the freeze is migrated the next time
  it is read or written (not at the instant of the freeze).
- **Only the sanctioned path reads it.** `BarCache.read` returns held-out bars only inside
  `guard_suspended()` (carving, the unlock). `missing_ranges` counts the held-out file as covered,
  so a fetch never re-requests it. The `.checked.json` and `.nodata` files stay beside the
  in-sample file; they hold coverage, not bars.
- **Record attempts.** A `HoldoutViolation` raised in the library (`holdout_violation()`) appends a
  line to `research/ideas/<HERMES_IDEA>/violations.jsonl`. `hermes pipeline status` shows the
  count, and the driver parks the idea on an `other` approval (`holdout_violation: … n=<count>`);
  an answered approval covers the attempts logged so far, and a later one parks it again.

## Consequences

- Opening the normal parquet directly no longer shows the holdout. Opening `holdout/` by path
  still does; closing that needs an OS boundary (steps 2 and 3 of the plan, not decided).
- The log sees attempts that pass through Hermes code, not a direct file read.
- Until the first cache access after a freeze, the old file still holds held-out bars.
