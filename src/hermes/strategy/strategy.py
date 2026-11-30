"""Strategy: the primary user-facing API (ADR-0001).

Authors subclass ``Strategy``, declare Indicators + Parameters in :meth:`setup`,
and write logic in :meth:`on_bar`. The *same* subclass runs unchanged in backtest
and live — it only ever touches the injected DataSource/ExecutionVenue interfaces,
never their concrete types. Order helpers below emit imperative Orders; sizing is
expressed via a Sizer and resolved to native units before submission.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import datetime

from ..core import Bar, Instrument, Timeframe
from ..execution import Order, OrderStatus, OrderType, Side, Trade
from ..execution.venue import _UNSET
from ..indicators import Indicator
from .parameter import Parameter
from .reference import Reference
from .sizing import Sizer, SizingContext


class Strategy(ABC):
    """Base class for user strategies.

    The engine wires ``instrument``, the multi-timeframe view, the ExecutionVenue,
    the Account, and (optionally) the AI Advisor before the run starts. During the
    Lead-in the engine feeds bars to indicators but suppresses ``on_bar`` until
    every declared Indicator is warm; :meth:`on_start` fires when trading begins.

    **Indicator update mode** — controls how indicator values are advanced each bar:

    * ``"latest_confirmed"`` *(default)* — indicator values only advance when the
      Indicator's Timeframe bar fully closes.  Between closes the cached value is
      frozen at the last sealed bar.  This is the safe, honest default.
    * ``"latest"`` — the indicator recomputes on every Base step using the most
      recent available close (the Forming Bar's close for higher Timeframes),
      matching what you'd see on a live chart in real time.

    Set ``mode`` as a class attribute to apply it to all indicators of a Strategy;
    override per-indicator by passing ``mode=`` to the indicator constructor.
    This is a fixed design choice of the Strategy, not a tunable Parameter.
    """

    mode: str = "latest_confirmed"

    # Populated by the engine at wiring time.
    instrument: Instrument
    base_timeframe: Timeframe
    venue: object          # ExecutionVenue
    advisor: object | None  # AIAdvisor or None
    sizer: object | None    # Sizer set on the Backtest config; None means strategy decides

    def __init__(self) -> None:
        self._indicators: list[Indicator] = []
        self._params: dict[str, object] = {}
        self._param_specs: dict[str, Parameter] = {}
        self._references: list[Reference] = []
        self._view = None           # MultiTimeframeView, set by the engine
        self._current_bar: Bar | None = None
        self.venue = None
        self.advisor = None
        self.sizer = None

    # --- data access (inside on_bar) ------------------------------------------

    def data(self, timeframe: Timeframe):
        """The :class:`TimeframeSeries` for ``timeframe`` (closed bars + Forming
        Bar). Read ``.current()``, ``.closed()``, ``.forming`` from it."""
        return self._view[timeframe]

    def indicator_value(self, indicator: Indicator) -> dict[str, float | None]:
        """Return the pre-computed current value of an Indicator.  O(1) lookup —
        the engine drives all updates before ``on_bar`` fires."""
        return indicator.current_value()

    @property
    def price(self) -> float:
        """Current Base bar close."""
        return self._current_bar.close

    @property
    def registered_indicators(self) -> list[Indicator]:
        return self._indicators

    # --- declaration (called once) --------------------------------------------

    @abstractmethod
    def setup(self) -> None:
        """Declare Parameters and Indicators, subscribe Timeframes. Called once
        before any data flows."""

    def run_setup(self) -> None:
        """Clear previously declared state, then call :meth:`setup`.

        ``setup()`` appends to ``_indicators``/``_references``, so calling it twice
        on the same instance (a parameter sweep, a walk-forward grid discovery, a
        UI introspection pass followed by a run) would otherwise leave duplicate
        indicators and duplicate reference feeds behind.  The framework always
        enters ``setup()`` through here.
        """
        self._indicators = []
        self._references = []
        self._param_specs = {}
        self.setup()

    def param(self, spec: Parameter):
        """Declare a tunable Parameter and return its current value (an override seeded
        by the engine if present, else the default)."""
        self._param_specs[spec.name] = spec
        self._params.setdefault(spec.name, spec.default)
        return self._params[spec.name]

    def _validate_params(self) -> None:
        """Raise if any seeded override key was not consumed by a ``param()`` call
        during ``setup()``.  Catches typos in parameter names early."""
        declared = set(self._param_specs)
        supplied = set(self._params) - declared
        if supplied:
            raise ValueError(
                f"Unknown parameter(s) {supplied} — declared parameters are {declared}. "
                "Check for typos in your params dict."
            )

    def declared_parameters(self) -> list[Parameter]:
        """The Parameter specs this strategy declared in :meth:`setup` — what a UI
        renders as editable controls. Requires ``setup()`` to have run."""
        return list(self._param_specs.values())

    def timeframe_param(
        self, name: str, default: str = "1h", *, choices=None, description: str = ""
    ) -> Timeframe:
        """Declare a Timeframe-valued Parameter (a choice string like ``"15m"``) and
        return the parsed :class:`Timeframe`. It appears in the UI alongside the other
        Parameters, so a strategy's timeframes are editable without a new file."""
        value = self.param(Parameter(name, default, choices=choices, description=description))
        return Timeframe.parse(value)

    def use(self, indicator: Indicator) -> Indicator:
        """Register an Indicator so the engine updates it each Base step and sizes
        the Lead-in from its lookback.

        If the indicator was constructed without an explicit ``mode``, it inherits
        this Strategy's ``mode`` (default ``"latest_confirmed"``).
        """
        if indicator.mode is None:
            indicator.mode = self.mode
        self._indicators.append(indicator)
        return indicator

    def use_reference(self, symbol: str, *, source=None) -> Reference:
        """Declare a reference instrument to *observe* (not trade) — e.g. SPY for a
        regime filter. The engine steps it in lockstep with the trading clock. Put
        Indicators on the returned handle (``ref.use(...)``) and read ``ref.data(tf)`` /
        ``ref.value(ind)`` in ``on_bar``. ``source`` defaults to the Backtest's source."""
        ref = Reference(symbol, source)
        self._references.append(ref)
        return ref

    @property
    def references(self) -> list[Reference]:
        return self._references

    # --- lifecycle hooks (override as needed) ---------------------------------

    def on_start(self) -> None:
        """Called once when warmup completes and trading begins."""

    def on_bar_open(self, timestamp: datetime, open_price: float) -> None:
        """Called as a Base bar opens, before the bar is processed (ADR-0022).

        All it is given is the bar's timestamp and its open: the high, low and close do not
        exist yet, and neither the view nor any indicator has seen the bar. ``self.price`` is
        still the previous bar's close. An order placed here is tested against this same bar,
        so a stop set at ``open + k`` can fill on it; a stop-loss touched on its entry bar
        resolves stop-first. Use it for rules anchored to the open; everything else belongs in
        :meth:`on_bar`. Does not fire on the bar that starts trading."""

    @abstractmethod
    def on_bar(self, bar: Bar) -> None:
        """Called on each Base bar (after indicators update). Primary logic goes
        here; read higher-Timeframe series/Forming Bars and place orders."""

    def on_trade_closed(self, trade: Trade) -> None:
        """Called when any Trade closes (stop/target/manual)."""

    def on_stop(self) -> None:
        """Called once at the end of the run."""

    # --- order helpers (imperative API) ---------------------------------------

    def buy(
        self,
        size: Sizer | float,
        *,
        type: OrderType = OrderType.MARKET,
        limit: float | None = None,
        stop: float | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        tag: str | None = None,
    ) -> Order:
        return self._order(Side.BUY, size, type, limit, stop, stop_loss, take_profit, tag)

    def sell(
        self,
        size: Sizer | float,
        *,
        type: OrderType = OrderType.MARKET,
        limit: float | None = None,
        stop: float | None = None,
        stop_loss: float | None = None,
        take_profit: float | None = None,
        tag: str | None = None,
    ) -> Order:
        return self._order(Side.SELL, size, type, limit, stop, stop_loss, take_profit, tag)

    def close(self, trade: Trade) -> None:
        """Close a specific open Trade at market."""
        self.venue.close_trade(trade)

    def modify(self, trade: Trade, *, stop_loss=_UNSET, take_profit=_UNSET) -> None:
        """Change a live Trade's protective levels.

        An argument you omit is left **unchanged**; pass ``None`` explicitly to
        clear that level.  (Defaulting to ``None`` would silently wipe whichever
        level the caller did not mention.)
        """
        self.venue.modify_trade(trade, stop_loss=stop_loss, take_profit=take_profit)

    def _order(self, side, size, type, limit, stop, stop_loss, take_profit, tag) -> Order:
        effective_size = self.sizer if self.sizer is not None else size
        if isinstance(effective_size, Sizer):
            ctx = SizingContext(
                instrument=self.instrument,
                price=limit or stop or self.price,
                equity=self.venue.equity(),
                stop_price=stop_loss,
                quote_rate=self.venue.quote_rate(),
            )
            resolved = effective_size.resolve(ctx)
        else:
            resolved = self.instrument.to_native_units(float(effective_size))
        order = Order(
            instrument=self.instrument,
            side=side,
            size=abs(resolved),
            type=type,
            limit_price=limit,
            stop_price=stop,
            stop_loss=stop_loss,
            take_profit=take_profit,
            tag=tag,
        )
        return self.venue.submit(order)

    # --- optional AI confirmation gate (ADR-0005) -----------------------------

    def confirm_with_ai(self, order: Order, prompt: str) -> bool:
        """Ask the AI Advisor to approve/veto an already-formed candidate order.

        Returns True (approve / no advisor configured) or False (veto). The Advisor
        assembles look-ahead-safe context from the current view; in backtest the
        decision is served from the deterministic cache.

        Returns False immediately (no AI call) if the order was already rejected by
        the venue (e.g. insufficient margin) — no point evaluating an unfillable order.
        """
        if order.status == OrderStatus.REJECTED:
            return False
        if getattr(self, "advisor", None) is None:
            return True
        decision = self.advisor.evaluate(self, order, prompt)
        order.ai_decision = decision
        return decision.approved
