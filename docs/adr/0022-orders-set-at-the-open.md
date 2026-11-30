# Orders set at a bar's open: `Strategy.on_bar_open`

Status: accepted (2026-11-27). Amends ADR-0004 (fills) and builds on ADR-0002 (what a strategy may
see).

## Problem

`on_bar(bar)` fires after a bar has closed, so an order placed there is first tested against the
*next* bar. A rule anchored to the open ("buy a stop at open + 0.4 ATR, stop at the open", the
volatility-breakout idea `bc24e65d`) needs its order resting during the bar whose own open sets
the trigger. With only `on_bar`, a trigger touched inside that bar was either lost or, worse, left
an already-in-the-money stop that gap-filled at the next open (ADR-0015), so the realised risk was
larger than the stop distance and the position size was wrong. The strategy could only skip those
days, which silently drops losing trades and flatters the result. Five rounds of code review ended
on exactly this.

## Decision

- A strategy may implement `on_bar_open(timestamp, open_price)`. The engine calls it as a Base bar
  opens, **before** the venue processes the bar, before the view is pushed and before any
  indicator updates. It is handed the bar's timestamp and open, nothing else. `self.price` is still
  the previous bar's close, and `self._current_bar` is the previous bar.
- An order placed there is tested against **the same bar** by the existing fill logic: a stop entry
  fills at its trigger when the bar's range reaches it, and the stop-loss is evaluated on the fill
  bar. When that bar also touches the stop-loss, the trade is stopped, **stop-first**, whether or
  not the touch came earlier (ADR-0004's rule, unchanged). A trade that opens and closes on one bar
  has `entry_time == exit_time`; that is the flag for how often it happens.
- `Backtest` and `PortfolioBacktest` both call it. It does not fire on the bar that starts trading
  (nothing is warm yet), and a strategy that does not define it behaves exactly as before.

## Look-ahead

The open is known when a bar starts, in a backtest and live, so a decision from the open and
earlier history is not look-ahead. The risk is in the plumbing: had the hook been given the bar, or
run after the indicators saw it, a strategy could peek at the high, low or close. It is not: the
hook argument is the open only, and the call precedes `venue.on_base_bar` and `view.push`. The
tests pin both (`tests/test_open_orders.py`: the hook sees the previous bar, not the wild range of
the bar being opened). Anything that uses the bar's own range still belongs in `on_bar`.

## Consequences

- Fills inside the opening bar are pessimistic by construction: with a stop at the open, the bar's
  low is at or below it by definition, so a stop entry that fills on its own bar is a one-stop loss.
  That is the convention the idea's spec states, now implemented instead of skipped.
- The engine fingerprint (`ledger._hash_engine`) covers this code, so every cached run in the
  ledger stops being served and re-runs recompute. Nothing is lost; `hermes runs` still lists them.
- Strategies must not pass a bar-derived value into the hook's orders. Review it like any
  decision code (`check_lookahead` still truncates and compares).
