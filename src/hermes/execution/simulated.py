"""SimulatedVenue: the backtest ExecutionVenue (ADR-0004).

Owns every simulation concern so the rest of the framework stays honest:
  * market orders fill at the NEXT base bar's open; resting limit/stop entries fill
    when a bar's range touches their price (gaps fill at the open, worse);
  * SL/TP monitored each base step on trades open from a PRIOR bar; on a single-bar
    SL+TP clash, resolve via the Fill-resolution Timeframe (bar magnifier) if given,
    else assume Stop first;
  * Cost Model applied (spread + slippage embedded in fill price; commission +
    financing as explicit cash);
  * margin checked against the Account at submit AND at the fill (reject over-margin
    orders); equity at or below zero liquidates (ADR-0015).

The engine calls :meth:`on_base_bar` for every new base bar BEFORE the strategy
sees it, then the strategy places orders that fill on subsequent bars.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, datetime, timedelta

from ..core import Bar, Instrument
from .account import Account
from .costs import CostModel
from .order import Liquidity, Order, OrderStatus, OrderType, Side
from .trade import Position, Trade
from .venue import _UNSET, ExecutionVenue

# A fill stamped with a long bar's open time lands on the 17:00 New York rollover for FX
# 4h/1d bars, where the spread schedule is widest. A trader would wait out the rollover, so
# fills on bars at least ``_LONG_BAR`` long are priced ``_SETTLE`` after the open (past the
# 16:55-17:05 window). Shorter bars can resolve the window themselves and keep the open time.
_LONG_BAR = timedelta(hours=1)
_SETTLE = timedelta(minutes=10)


class SimulatedVenue(ExecutionVenue):
    def __init__(
        self,
        instrument: Instrument,
        account: Account,
        cost_model: CostModel,
        *,
        magnifier_bars: Callable[[Bar], list[Bar] | None] | None = None,
        unconstrained: bool = False,
        quote_rate: Callable[[datetime], float] | None = None,
    ) -> None:
        self.instrument = instrument
        self.account = account
        self.cost_model = cost_model
        self._magnifier = magnifier_bars
        self._unconstrained = unconstrained
        # quote currency -> account currency, from closed bars only (ADR-0002).
        self._quote_rate = quote_rate
        self._now: datetime | None = None

        self._working: list[Order] = []        # market + resting limit/stop entries
        self._pending_closes: list[Trade] = []  # exits decided last bar
        self._open: list[Trade] = []
        self._closed: list[Trade] = []
        self._vetoed: list[Order] = []          # AI-vetoed orders (never filled)
        self._last_bar: Bar | None = None
        self._last_day: object | None = None
        # Set by PortfolioBacktest to account for other legs' margin reservations
        # and their open (unrealised) P&L, both of which move shared free margin.
        self._external_margin: Callable[[], float] | None = None
        self._external_unrealised: Callable[[], float] | None = None
        # Quote-side offsets and limit penetration for the current bar (ADR-0015).
        self._buy_off = 0.0
        self._sell_off = 0.0
        self._pen = 0.0

    # --- engine hook -----------------------------------------------------------

    def on_base_bar(self, bar: Bar) -> None:
        # 1. Financing on a new trading day (positions carried overnight). Charge
        #    for every calendar night actually held, not just "a day" -- a
        #    Friday-to-Monday session gap is 3 nights (Fri, Sat, Sun), matching a
        #    broker's weekend carry, and a holiday gap is billed the same way.
        #    The "day" is the broker's financing day: it rolls at the session's
        #    ``day_anchor`` (17:00 New York for FX/CFDs), not at local midnight. The key is
        #    the date of the most recent rollover, so crossing Wed 17:00 charges the night
        #    that starts Wednesday (weight 3 under FX_NIGHT_WEIGHTS).
        self._now = bar.timestamp
        day = self._financing_day(bar.timestamp)
        if self._last_day is not None and day != self._last_day and self._open:
            self._accrue_financing(self._last_day + timedelta(days=1), (day - self._last_day).days)
        self._last_day = day
        self._buy_off, self._sell_off = self.cost_model.spread.quote_offsets(
            self.instrument, self._price_time(bar), bar.open)
        self._pen = self.cost_model.limit_penetration_ticks * self.instrument.tick_size

        # 2. Exits decided on the previous bar fill at this bar's open.
        for trade in list(self._pending_closes):
            self._close_trade(trade, bar.open, "signal", bar.timestamp, self._price_time(bar))
        self._pending_closes.clear()

        # 3. SL/TP on trades that were already open at the start of this bar.
        for trade in list(self._open):
            hit = self._check_exit(trade, bar)
            if hit is not None:
                raw_price, reason = hit
                self._close_trade(trade, raw_price, reason, bar.timestamp, self._price_time(bar))

        # 4. Working orders: market entries fill at open; limit/stop when touched.
        #    SL/TP is also evaluated on the fill bar so a trade can be stopped out
        #    on the same bar it was entered.
        #
        #    A MARKET order fills at this bar's open, so the whole bar's range lies
        #    after the fill and both levels are fairly reachable.  A resting
        #    LIMIT/STOP fills somewhere INSIDE the bar and we do not know where --
        #    the bar's favourable extreme may well have printed before the fill.
        #    Honouring a take-profit there books a profit the trade could not have
        #    made (a buy limit filling near the low, then "taking profit" at a high
        #    that came first).  So on an intrabar LIMIT entry only the stop-loss is
        #    allowed to trigger, matching the conservative bias of _resolve_clash.
        #
        #    A STOP entry is different: its target lies beyond the trigger in the
        #    direction of the move, so price cannot reach the target without first
        #    crossing the trigger (or gapping through it, which fills at the open).
        #    A fill-bar touch of the target therefore happened after the fill, and
        #    is honoured; a fill bar that also touches the stop-loss still resolves
        #    stop-first.
        for order in list(self._working):
            fill = self._try_fill_entry(order, bar)
            if fill is not None:
                # Re-check margin at the price the order actually fills at: a gap can
                # make an order that was affordable at submit unaffordable (ADR-0015).
                # Take it off the book first so it does not reserve against itself.
                self._working.remove(order)
                if not self._can_afford(order.side, order.size, fill):
                    order.status = OrderStatus.REJECTED
                    continue
                tp_reachable = order.type is not OrderType.LIMIT
                trade = self._open_trade(order, fill, bar.timestamp, self._price_time(bar))
                hit = self._check_exit(trade, bar, allow_take_profit=tp_reachable)
                if hit is not None:
                    raw_price, reason = hit
                    self._close_trade(trade, raw_price, reason, bar.timestamp, self._price_time(bar))

        self._last_bar = bar
        self._liquidate_if_bankrupt(bar)

    def _liquidate_if_bankrupt(self, bar: Bar) -> None:
        """Close everything at the bar close when equity (other legs' open P&L included)
        is at or below zero. A bankruptcy floor, not a broker stop-out (ADR-0015)."""
        if self._unconstrained or not self._open:
            return
        ext = self._external_unrealised() if self._external_unrealised else 0.0
        if self.account.equity(self.unrealised_pnl() + ext) > 0:
            return
        for trade in list(self._open):
            self._close_trade(trade, bar.close, "liquidation", bar.timestamp,
                              self._price_time(bar))
        for order in self._working:
            order.status = OrderStatus.CANCELLED
        self._working.clear()
        self._pending_closes.clear()

    def _financing_day(self, ts: datetime) -> date:
        session = self.instrument.session
        local = session.to_local(ts)
        anchor = session.day_anchor
        if anchor is not None and local.time() < anchor:
            return local.date() - timedelta(days=1)
        return local.date()

    @staticmethod
    def _price_time(bar: Bar) -> datetime:
        """Time used to look up time-varying spread for a fill on ``bar``."""
        if timedelta(seconds=bar.timeframe.seconds) >= _LONG_BAR:
            return bar.timestamp + _SETTLE
        return bar.timestamp

    # --- ExecutionVenue interface ---------------------------------------------

    def submit(self, order: Order) -> Order:
        if order.size <= 0:
            # A resolved size can floor to zero on a coarse lot step (e.g. a tiny
            # risk-based size rounded to the instrument's tick_size) -- fill it as
            # a no-op WORKING/FILLED order and it silently burns an entry slot
            # for zero economic effect. Reject instead.
            order.status = OrderStatus.REJECTED
            return order
        if self._last_bar is None and order.limit_price is None and order.stop_price is None:
            order.status = OrderStatus.REJECTED
            return order
        order.created_at = self._last_bar.timestamp if self._last_bar else None
        ref_price = order.limit_price or order.stop_price or (
            self._last_bar.close if self._last_bar else 0.0
        )
        if not self._can_afford(order.side, order.size, ref_price):
            order.status = OrderStatus.REJECTED
            return order
        order.status = OrderStatus.WORKING
        self._working.append(order)
        return order

    def cancel(self, order: Order) -> None:
        if order in self._working:
            self._working.remove(order)
            order.status = OrderStatus.CANCELLED
            ai = getattr(order, "ai_decision", None)
            if ai is not None and not ai.approved:
                self._vetoed.append(order)

    def modify_trade(self, trade, *, stop_loss=_UNSET, take_profit=_UNSET) -> None:
        if stop_loss is not _UNSET:
            trade.stop_loss = stop_loss
        if take_profit is not _UNSET:
            trade.take_profit = take_profit

    def close_trade(self, trade: Trade) -> None:
        if trade.is_open and trade not in self._pending_closes:
            self._pending_closes.append(trade)

    def open_trades(self) -> list[Trade]:
        return list(self._open)

    def force_close_all(self, ts: datetime) -> None:
        """Close all open positions at the last bar's close price (period end)."""
        if self._last_bar is None:
            return  # no bars arrived — nothing to close
        price = self._last_bar.close
        for trade in list(self._open):
            self._close_trade(trade, price, "period_end", ts)

    def position(self) -> Position:
        pos = Position(self.instrument)
        pos.open_trades = list(self._open)
        return pos

    # --- valuation -------------------------------------------------------------

    def unrealised_pnl(self, price: float | None = None) -> float:
        if price is None:
            price = self._last_bar.close if self._last_bar else 0.0
            if self._last_bar is None and self._open:
                return 0.0  # no bar yet — cannot value
        cs = self.instrument.contract_size()
        total = 0.0
        for t in self._open:
            direction = 1 if t.side is Side.BUY else -1
            total += (price - t.entry_price) * direction * t.size * cs
        return total * self._fx()

    def equity(self) -> float:
        return self.account.equity(self.unrealised_pnl())

    def used_margin(self) -> float:
        return sum(
            self._margin(t.entry_price, t.size) for t in self._open
        )

    def pending_margin(self) -> float:
        """Margin reserved for working (not yet filled) entry orders."""
        total = 0.0
        for o in self._working:
            ref = o.limit_price or o.stop_price or (self._last_bar.close if self._last_bar else 0.0)
            total += self._margin(ref, o.size)
        return total

    # --- internals -------------------------------------------------------------

    def _commission(self, price: float, size: float, liq: Liquidity) -> float:
        """Commission in the account currency."""
        model = self.cost_model.commission
        fee = model.commission(self.instrument, price, size, liq)
        return fee * self._fx() if model.notional_based else fee

    def _margin(self, price: float, size: float) -> float:
        """Margin to hold ``size`` at ``price``, in the account currency."""
        return Account.margin_required(self.instrument, price, size) * self._fx()

    def quote_rate(self) -> float:
        return self._fx()

    def _fx(self) -> float:
        """Account-currency value of one quote-currency unit at the current bar."""
        if self._quote_rate is None or self._now is None:
            return 1.0
        return self._quote_rate(self._now)

    def _can_afford(self, side: Side, size: float, price: float) -> bool:
        net_long = sum(t.size if t.side is Side.BUY else -t.size for t in self._open)
        reducing = (side is Side.SELL and net_long > 0) or (side is Side.BUY and net_long < 0)
        if reducing and size <= abs(net_long) + 1e-9:
            # Closes existing exposure -- it RELEASES margin, never consumes it.
            # Running the margin gate here would make a fully-invested position
            # impossible to exit with an order (only via close_trade).
            return True
        if side is Side.SELL and not self.instrument.can_short:
            # Reject if net long size doesn't cover the sell on non-shortable instruments.
            if net_long < size:
                return False
        if self._unconstrained:
            return True
        req = self._margin(price, size)
        external = self._external_margin() if self._external_margin else 0.0
        ext_pnl = self._external_unrealised() if self._external_unrealised else 0.0
        reserved = self.used_margin() + self.pending_margin()
        equity_pnl = self.unrealised_pnl() + ext_pnl
        return req <= self.account.free_margin(reserved + external, equity_pnl) + 1e-9

    def _try_fill_entry(self, order: Order, bar: Bar) -> float | None:
        """Return the RAW fill price if this bar fills the order, else None.

        Buy-side orders see the ask (``bar + buy_off``), sell-side the bid
        (``bar + sell_off``). A resting LIMIT must be traded through by ``_pen``; a STOP
        converts on a touch. A LIMIT is a maker, so its return value is its final price;
        a STOP/MARKET is a taker and the cost model adds the spread (ADR-0015).
        """
        b, s_off = self._buy_off, self._sell_off
        if order.type is OrderType.MARKET:
            return bar.open
        if order.type is OrderType.LIMIT:
            lp = order.limit_price
            if order.side is Side.BUY and bar.low + b <= lp - self._pen:
                return min(lp, bar.open + b)
            if order.side is Side.SELL and bar.high + s_off >= lp + self._pen:
                return max(lp, bar.open + s_off)
        if order.type is OrderType.STOP:
            sp = order.stop_price
            if order.side is Side.BUY and bar.high + b >= sp:
                return max(sp - b, bar.open)       # gap up fills worse
            if order.side is Side.SELL and bar.low + s_off <= sp:
                return min(sp - s_off, bar.open)   # gap down fills worse
        return None

    def _open_trade(
        self, order: Order, raw_price: float, ts: datetime, price_ts: datetime | None = None
    ) -> Trade:
        # A resting limit entry fills as a maker; market/stop entries are takers.
        liq = Liquidity.MAKER if order.type is OrderType.LIMIT else Liquidity.TAKER
        fill_price = self.cost_model.fill_price(self.instrument, order.side, raw_price, liq, price_ts or ts)
        commission = self._commission(fill_price, order.size, liq)
        self.account.debit(commission)
        trade = Trade(
            instrument=self.instrument,
            side=order.side,
            size=order.size,
            entry_price=fill_price,
            entry_time=ts,
            stop_loss=order.stop_loss,
            take_profit=order.take_profit,
            costs=commission,
            ai_decision=order.ai_decision,
            quote_rate=self._fx(),
        )
        order.status = OrderStatus.FILLED
        order.filled_at = ts
        order.fill_price = fill_price
        self._open.append(trade)
        return trade

    def _sl_touched(self, trade: Trade, low: float, high: float) -> bool:
        """Stop-loss: a long's is a sell stop (bid), a short's a buy stop (ask)."""
        sl = trade.stop_loss
        if sl is None:
            return False
        if trade.side is Side.BUY:
            return low + self._sell_off <= sl
        return high + self._buy_off >= sl

    def _tp_touched(self, trade: Trade, low: float, high: float) -> bool:
        """Take-profit: a resting limit that must be traded through by ``_pen``."""
        tp = trade.take_profit
        if tp is None:
            return False
        if trade.side is Side.BUY:
            return high + self._sell_off >= tp + self._pen
        return low + self._buy_off <= tp - self._pen

    def _check_exit(
        self, trade: Trade, bar: Bar, *, allow_take_profit: bool = True
    ) -> tuple[float, str] | None:
        long = trade.side is Side.BUY
        sl_hit = self._sl_touched(trade, bar.low, bar.high)
        tp_hit = allow_take_profit and self._tp_touched(trade, bar.low, bar.high)

        if sl_hit and tp_hit:
            reason = self._resolve_clash(trade, bar)
        elif sl_hit:
            reason = "stop_loss"
        elif tp_hit:
            reason = "take_profit"
        else:
            return None

        # Gap handling: a gap beyond the level fills at the open. A stop is a taker (the
        # cost model adds the spread, so the raw price is in bar terms); a take-profit is
        # a maker and is returned at its final price.
        if reason == "stop_loss":
            sl = trade.stop_loss
            raw = min(sl - self._sell_off, bar.open) if long else max(sl - self._buy_off, bar.open)
        else:
            tp = trade.take_profit
            raw = (max(tp, bar.open + self._sell_off) if long
                   else min(tp, bar.open + self._buy_off))
        return raw, reason

    def _resolve_clash(self, trade: Trade, bar: Bar) -> str:
        """Both SL and TP touched this bar. Use the magnifier if available, else
        assume Stop first (conservative)."""
        subbars = self._magnifier(bar) if self._magnifier else None
        if subbars:
            for sb in subbars:
                if self._sl_touched(trade, sb.low, sb.high):
                    return "stop_loss"
                if self._tp_touched(trade, sb.low, sb.high):
                    return "take_profit"
        return "stop_loss"

    def _close_trade(
        self, trade: Trade, raw_price: float, reason: str, ts: datetime,
        price_ts: datetime | None = None,
    ) -> None:
        if not trade.is_open:
            return
        exit_side = Side.SELL if trade.side is Side.BUY else Side.BUY
        # Take-profit is a resting limit (maker); stop-loss and signal exits cross the
        # book (taker).
        liq = Liquidity.MAKER if reason == "take_profit" else Liquidity.TAKER
        exit_price = self.cost_model.fill_price(self.instrument, exit_side, raw_price, liq, price_ts or ts)
        cs = self.instrument.contract_size()
        direction = 1 if trade.side is Side.BUY else -1
        gross = (exit_price - trade.entry_price) * direction * trade.size * cs * self._fx()
        exit_commission = self._commission(exit_price, trade.size, liq)
        self.account.credit(gross - exit_commission)

        trade.exit_price = exit_price
        trade.exit_time = ts  # the bar this fill occurs on (not the stale _last_bar)
        trade.exit_reason = reason
        trade.gross_pnl = gross
        trade.costs = (trade.costs or 0.0) + exit_commission
        self._open.remove(trade)
        self._closed.append(trade)

    def _accrue_financing(self, first_night, nights: int = 1) -> None:
        price = self._last_bar.close if self._last_bar else 0.0
        for t in self._open:
            notional = Account.notional(self.instrument, price, t.size)
            fin = self.cost_model.financing.charge_nights(
                self.instrument, notional, t.side, first_night, nights
            )
            fin *= self._fx()
            if fin:
                self.account.debit(fin)  # negative fin is carry received
                t.costs = (t.costs or 0.0) + fin

    @property
    def closed_trades(self) -> list[Trade]:
        return self._closed

    @property
    def vetoed_orders(self) -> list[Order]:
        return self._vetoed
