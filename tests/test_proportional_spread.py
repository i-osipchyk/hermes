"""ADR-0023: a spread given in basis points of price, beside the fixed one in points.

Seam: ``SpreadModel`` and ``CostModel``; one test through the venue for the quote offsets."""

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hermes.core import Bar, Cfd, SessionCalendar, Symbol, Timeframe
from hermes.execution import (
    Account,
    CostModel,
    FinancingModel,
    PercentCommission,
    SimulatedVenue,
    SlippageModel,
    SpreadModel,
)
from hermes.execution.order import Order, OrderType, Side

H1 = Timeframe.parse("1h")
T0 = datetime(2024, 1, 2, tzinfo=UTC)
SESSION = SessionCalendar(timezone=ZoneInfo("UTC"), weekdays=(0, 1, 2, 3, 4, 5, 6))


def _cfd():
    return Cfd(Symbol("XYZ", "t"), session=SESSION, tick_size=0.01, lot_size=1.0, leverage=1.0)


def test_a_bps_spread_is_a_fraction_of_the_price_it_is_read_at():
    s = SpreadModel(bps=10.0)
    assert s.points_at(None, 2000.0) == pytest.approx(2.0)
    assert s.points_at(None, 1000.0) == pytest.approx(1.0)


def test_points_and_bps_add():
    assert SpreadModel(points=0.5, bps=10.0).points_at(None, 2000.0) == pytest.approx(2.5)


def test_a_bps_spread_with_no_price_is_an_error_not_a_free_fill():
    with pytest.raises(ValueError, match="price"):
        SpreadModel(bps=10.0).points_at(None)


def test_a_fixed_spread_needs_no_price_and_is_unchanged():
    assert SpreadModel(points=0.4).points_at(None) == 0.4


def test_fills_cross_the_spread_at_the_fill_price():
    s = SpreadModel(bps=20.0)                      # 0.2% of 500 = 1.0 point; a CFD's bars are bid
    inst = _cfd()
    assert s.adjust_fill(inst, Side.BUY, 500.0) == pytest.approx(501.0)    # a buy lifts the ask
    assert s.adjust_fill(inst, Side.SELL, 500.0) == pytest.approx(500.0)   # a sell hits the bid
    assert s.adjust_fill(inst, Side.BUY, 1000.0) == pytest.approx(1002.0)


def test_the_quote_offsets_follow_the_price():
    s = SpreadModel(bps=20.0)
    inst = _cfd()
    assert s.quote_offsets(inst, None, 500.0) == pytest.approx((1.0, 0.0))
    assert s.quote_offsets(inst, None, 1000.0) == pytest.approx((2.0, 0.0))


def test_the_cost_stress_doubles_a_bps_spread_too():
    cm = CostModel(PercentCommission(0.0), SpreadModel(points=0.1, bps=5.0), SlippageModel(0.0),
                   FinancingModel(0.0))
    twice = cm.scaled(2.0).spread
    assert (twice.points, twice.bps) == (pytest.approx(0.2), pytest.approx(10.0))


def test_a_venue_prices_the_same_bps_spread_differently_at_different_levels():
    def entry_price(level):
        cm = CostModel(PercentCommission(0.0), SpreadModel(bps=20.0), SlippageModel(0.0),
                       FinancingModel(0.0))
        v = SimulatedVenue(_cfd(), Account(1_000_000.0), cm)
        v.on_base_bar(Bar(T0, H1, level, level, level, level, 1.0))
        v.submit(Order(instrument=v.instrument, side=Side.BUY, size=1.0, type=OrderType.MARKET))
        v.on_base_bar(Bar(T0 + timedelta(hours=1), H1, level, level, level, level, 1.0))
        return v.open_trades()[0].entry_price

    assert entry_price(500.0) == pytest.approx(501.0)
    assert entry_price(5000.0) == pytest.approx(5010.0)
