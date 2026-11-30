# A spread in basis points: `SpreadModel(bps=...)`

Status: accepted (2026-11-27). Builds on ADR-0015 (the pessimistic fill model); no change to who
pays the spread.

## Problem

`SpreadModel` took only `points`, a fixed price distance. A cost quoted as a fraction of price (the
volatility-breakout idea `bc24e65d` states 1 bp on the US indices, 1.5 bp on gold, 3 bp on US2000
and crude) could only be run as `bp × a reference price`, which is the stated bp at that one price
level and drifts everywhere else: 0.3 points on XAUUSD is 2.3 bp at 1300 and 1.5 bp at 2000. Over a
2018 to 2024 window that mis-states the cost by a factor of two in either direction, and the
Validator rightly refused it. Faking the proportionality with yearly price levels in the strategy
file would invent data.

## Decision

- `SpreadModel` gains `bps`, the full spread as basis points of the price it is read at. It adds to
  `points`; both default to zero. The schedule multiplier scales the sum.
- The price is the fill's raw price in `adjust_fill`, and the bar's open in the per-bar
  `quote_offsets` the venue uses to decide whether a trigger was reached. A `bps` spread read
  without a price raises: a free fill would be the worse failure.
- `CostModel.scaled` scales `bps` with `points`, so the cost-stress axis (2x) doubles a
  proportional spread too.
- Who pays is unchanged (ADR-0015): a bid-basis bar's buy lifts the ask by the whole spread, a sell
  hits the bid.

## Consequences

- A strategy states a spread as the idea's author did. `SpreadModel(bps=1.0)` is the one thing to
  write; the strategy file no longer carries a price level.
- The engine fingerprint changes, so cached runs are recomputed (see ADR-0022).
- Nothing existing changes: a model with `bps=0` reads exactly as before.
