"""Sim/live parity on scripted days (spec 5.9): the simulator's wave runner and the live
engine (with an emulated IB, ``tests/strategy_parity_fixture.py``) must open the same spreads
(wave, entry minute, strikes, qty) and close them the same way (exit minute, reason).
Invented data only: the day is 2030-03-12, the strategy WaveTest.

Spot 5000 with a 0.05..0.30 delta band and 10-wide spreads: the richest spread shorts 4985;
a 25-point drop stops a 2x stop, a 20-point rally takes a 50% take profit (see the fixture).
"""
import pytest

from spx_trade_desk.strategy.models import (Condition, ExitRules, StopLoss, Strategy,
                                            TakeProfit, WaveSpec)
from tests.strategy_parity_fixture import run_live, run_live_rig, run_sim, scripted_day


def _strategy(waves=(), *, cap=None, budget=None, tp=None, distance=None, window=None):
    conds = [Condition(kind="short_delta", params={"min": 0.05, "max": 0.30}),
             Condition(kind="spread_width", params={"min": 10, "max": 10})]
    if distance is not None:
        conds.append(Condition(kind="short_distance", params=distance))
    if window is not None:
        conds.append(Condition(kind="entry_window",
                               params={"start": window[0], "end": window[1]}))
    return Strategy(name="WaveTest", direction="bull_put", conditions=conds, armed=True,
                    auto_execute=True, budget=budget, waves=list(waves), daily_stop_cap=cap,
                    exit_rules=ExitRules(stop_loss=StopLoss(multiplier=2.0), take_profit=tp))


def _parity(day, strategy):
    live = run_live(day, strategy)
    sim = run_sim(day, strategy)
    assert live == sim
    assert live, "the scripted day must trade"
    return live


def _by_wave(trades):
    out = {}
    for tr in trades:
        out.setdefault(tr["wave"], []).append(tr)
    return out


# 1 ---------------------------------------------------------------------------------------
def test_overlapping_waves_without_wait_avoid_each_others_strikes():
    trades = _parity(scripted_day({}),
                     _strategy([WaveSpec("10:00", "10:30"), WaveSpec("10:00", "10:30")]))
    w = _by_wave(trades)
    assert [t["entry_hhmm"] for t in trades] == ["10:00", "10:00"]
    assert (w[1][0]["short"], w[1][0]["long"]) == (4985.0, 4975.0)
    assert {w[2][0]["short"], w[2][0]["long"]}.isdisjoint({4985.0, 4975.0})
    assert all(t["exit_reason"] == "expired" and t["exit_hhmm"] == "16:00" for t in trades)


# 2 ---------------------------------------------------------------------------------------
def test_wait_for_previous_released_by_the_fill_not_before_its_own_start():
    trades = _parity(scripted_day({}),
                     _strategy([WaveSpec("10:00", "10:30"),
                                WaveSpec("10:10", "10:40", wait_for_previous=True)]))
    w = _by_wave(trades)
    assert w[1][0]["entry_hhmm"] == "10:00"
    assert w[2][0]["entry_hhmm"] == "10:10"         # released at 10:01, starts at 10:10


def test_wait_for_previous_released_the_minute_after_a_late_fill():
    # VIX1D 60 keeps every short inside 1 move until 10:12; wave 1 fills then.
    day = scripted_day({}, vix1d={"09:31": 60.0, "10:12": 15.0})
    trades = _parity(day, _strategy([WaveSpec("10:00", "10:30"),
                                     WaveSpec("10:05", "10:40", wait_for_previous=True)],
                                    distance={"min_sd": 1.0, "max_sd": None,
                                              "min_points": None}))
    w = _by_wave(trades)
    assert w[1][0]["entry_hhmm"] == "10:12"
    assert w[2][0]["entry_hhmm"] == "10:13"


# 3 ---------------------------------------------------------------------------------------
def test_wait_for_previous_released_at_the_end_of_a_wave_that_never_fills():
    trades = _parity(scripted_day({}),
                     _strategy([WaveSpec("10:00", "10:20", budget=1000, min_lots=5),
                                WaveSpec("10:00", "10:40", wait_for_previous=True)]))
    assert [(t["wave"], t["entry_hhmm"]) for t in trades] == [(2, "10:21")]


# 4 ---------------------------------------------------------------------------------------
def test_sizing_budget_carried_surplus_and_min_lots():
    # 10 wide = 1000 margin: wave 1 opens 2 of 2500 (500 left), wave 2 opens 2 of
    # 1600 + 500, wave 3 can afford 2 but wants at least 3 and never enters.
    trades = _parity(scripted_day({}),
                     _strategy([WaveSpec("10:00", "10:30", budget=2500),
                                WaveSpec("10:00", "10:30", budget=1600, carry_surplus=True),
                                WaveSpec("10:00", "10:30", budget=2000, min_lots=3)]))
    assert [(t["wave"], t["entry_hhmm"], t["qty"]) for t in trades] == [
        (1, "10:00", 2), (2, "10:01", 2)]


def test_sizing_max_lots_cap_and_no_budget():
    trades = _parity(scripted_day({}),
                     _strategy([WaveSpec("10:00", "10:30", budget=10000, max_lots=3),
                                WaveSpec("10:00", "10:30", max_lots=2),
                                WaveSpec("10:00", "10:30")]))
    assert [(t["wave"], t["qty"]) for t in trades] == [(1, 3), (2, 2), (3, 1)]


def test_stop_then_reentry_then_a_second_stop_ends_the_slot():
    day = scripted_day({"10:30": 4975.0, "11:00": 4950.0})
    trades = _parity(day, _strategy([WaveSpec("10:00", "12:00", budget=2000, reentries=1)]))
    assert [(t["entry_hhmm"], t["exit_hhmm"], t["exit_reason"], t["qty"]) for t in trades] == [
        ("10:00", "10:30", "stop", 2), ("10:31", "11:00", "stop", 2)]


# 5 ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("wave3_start", ["10:40", "10:35"])
def test_daily_stop_cap_reached_in_two_waves_blocks_a_third(wave3_start):
    # Wave 1 stops at 10:20, wave 2 (opened 10:21) at 10:35: the cap of 2 is reached, and
    # wave 3 opens nothing, also when its window starts on the minute of the second stop.
    day = scripted_day({"10:20": 4975.0, "10:35": 4950.0})
    trades = _parity(day, _strategy([WaveSpec("10:00", "10:30"), WaveSpec("10:21", "10:30"),
                                     WaveSpec(wave3_start, "11:00")], cap=2))
    assert [(t["wave"], t["entry_hhmm"], t["exit_hhmm"], t["exit_reason"]) for t in trades] == [
        (1, "10:00", "10:20", "stop"), (2, "10:21", "10:35", "stop")]


# 6 ---------------------------------------------------------------------------------------
def test_short_distance_blocks_until_moves_and_points_both_pass():
    # min_points 30 rules out the richest shorts all day; VIX1D falls in steps, so no short
    # 30+ points away is a full move away before VIX1D drops.
    day = scripted_day({}, vix1d={"09:31": 60.0, "10:15": 40.0, "10:20": 25.0,
                                  "10:25": 15.0})
    trades = _parity(day, _strategy([WaveSpec("10:00", "11:00")],
                                    distance={"min_sd": 1.0, "max_sd": None,
                                              "min_points": 30}))
    (tr,) = trades
    # 10:20 (VIX1D 25) is the first minute a short 30+ points away is a full move away:
    # 4965, the richest such short (4970 is still under one move).
    assert (tr["entry_hhmm"], tr["short"]) == ("10:20", 4965.0)


# 7 ---------------------------------------------------------------------------------------
def test_take_profit_fires_the_same_minute_and_closes_every_lot():
    day = scripted_day({"10:45": 5020.0})
    strat = _strategy([WaveSpec("10:00", "10:30", budget=3000)],
                      tp=TakeProfit(mode="pct_credit", value=0.5))
    trades = _parity(day, strat)
    assert [(t["entry_hhmm"], t["qty"], t["exit_hhmm"], t["exit_reason"]) for t in trades] == [
        ("10:00", 3, "10:45", "take_profit")]
    rig = run_live_rig(day, strat)
    assert [(c["qty"]) for c in rig.tp_closes] == [3]   # one close order for all 3 spreads


# 8 ---------------------------------------------------------------------------------------
@pytest.mark.parametrize("spot,reason", [({"11:00": 4975.0}, "stop"),
                                         ({"10:45": 5020.0}, "take_profit"),
                                         ({}, "expired")])
def test_strategy_without_waves_enters_and_exits_as_before(spot, reason):
    trades = _parity(scripted_day(spot),
                     _strategy(window=("10:00", "10:30"),
                               tp=TakeProfit(mode="pct_credit", value=0.5)))
    (tr,) = trades
    assert (tr["wave"], tr["entry_hhmm"], tr["short"], tr["qty"]) == (None, "10:00", 4985.0, 1)
    assert tr["exit_reason"] == reason


# 9 ---------------------------------------------------------------------------------------
def test_single_minute_wave():
    trades = _parity(scripted_day({"10:15": 5010.0}),
                     _strategy([WaveSpec("10:15", "10:15"), WaveSpec("10:16", "10:16")]))
    assert [(t["wave"], t["entry_hhmm"], t["short"]) for t in trades] == [
        (1, "10:15", 4995.0), (2, "10:16", 4990.0)]
