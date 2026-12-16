"""Per-wave sizing helpers shared by the live engine and the simulator (spec 5.3).
All values are invented."""
from spx_trade_desk.strategy.sizing import available_budget, surplus, wave_qty


def test_wave_qty_budget_and_caps():
    assert wave_qty(15000, 5000, None, None) == 3
    assert wave_qty(15000, 5000, None, 2) == 2
    assert wave_qty(15000, 5000, 4, None) == 0           # below min_lots
    assert wave_qty(15000, 5000, None, None, excess=9000) == 1


def test_wave_qty_no_budget():
    assert wave_qty(None, 5000, None, 3) == 3 and wave_qty(None, 5000, None, None) == 1


def test_wave_qty_budget_below_one_margin_is_zero():
    assert wave_qty(4000, 5000, None, None) == 0
    assert wave_qty(None, 5000, 2, None) == 0            # max_lots/1 below min_lots


def test_surplus_rules():
    assert surplus(15000, 2, 5000) == 5000 and surplus(15000, None, None) == 15000 and surplus(None, 1, 5000) == 0.0
    assert surplus(15000, 4, 5000) == 0.0                # never negative


def test_available_budget_carry():
    assert available_budget(None, 10000, 2500) == 12500 and available_budget(None, None, 2500) is None
    assert available_budget(8000, 10000, 0.0) == 8000    # the wave's budget wins over the strategy's
