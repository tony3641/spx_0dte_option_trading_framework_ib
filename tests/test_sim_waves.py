# tests/test_sim_waves.py
"""The simulator's wave runner (spec 5.3, 5.5): release, sizing, re-entry, the daily stop cap
and strike collision, on hand-built one-path days priced by a scripted PriceSource.

The scripted put mid is 10 * exp((K - S) / 20) and its |delta| half of exp((K - S) / 20), so
with a 0.05..0.30 delta band the richest 5-wide spread at spot S has its short at the highest
ladder strike <= S - 15 and a drop of 20 points stops a 2x-credit stop. All values invented.
"""
import math

import numpy as np
import pytest

from spx_trade_desk.sim import parallel
from spx_trade_desk.sim.config import SimRunConfig
from spx_trade_desk.sim.engine import (TrialResult, WaveTrade, resolve_costs, run_cell,
                                       run_entry, run_exits)
from spx_trade_desk.sim.paths import SimPaths
from spx_trade_desk.sim.price_source import Quote, ZModelSource
from spx_trade_desk.sim.pricing import build_ladder
from spx_trade_desk.sim.pricing_model import build_pricing_model
from spx_trade_desk.sim.waves import run_waves
from spx_trade_desk.strategy.models import (Condition, ExitRules, StopLoss, Strategy,
                                            TakeProfit, WaveSpec)

LADDER = np.arange(4800.0, 5001.0, 5.0)
STEPS = 30                                   # bars 0..29 = the 1-minute bars closing 09:31..10:00
LEGACY = dict(commission_per_contract=0.0, stop_fill="trigger", stop_slippage=None,
              stop_check="close", entry_fill="natural")


class StubSource:
    rate = 0.0

    def quote(self, t, spot, ladder, sigma):
        x = np.exp((ladder[None, :] - spot) / 20.0)
        mid = 10.0 * x
        return Quote(mid=mid, half_spread=np.full_like(mid, 0.05), delta=-0.5 * x)

    def mark(self, t, spot, ladder, sigma):
        return 10.0 * np.exp((ladder - float(spot)) / 20.0)

    def vix1d(self, t, sigma):                                  # pragma: no cover - unused
        return np.full(np.asarray(sigma).shape[0], np.nan)


def _cfg(**kw):
    cfg = SimRunConfig(strategy_name="WaveTest", bar_size="1m", stop_extra=0.10, tick_size=0.05)
    for k, v in dict(LEGACY, **kw).items():
        setattr(cfg, k, v)
    cfg.validate()
    return cfg


def _strategy(waves, width=(5, 5), credit=None, stop=2.0, tp=None, budget=None, cap=None):
    conds = [Condition(kind="short_delta", params={"min": 0.05, "max": 0.30}),
             Condition(kind="spread_width", params={"min": width[0], "max": width[1]})]
    if credit is not None:
        conds.append(Condition(kind="credit", params=credit))
    return Strategy(name="WaveTest", direction="bull_put", conditions=conds,
                    exit_rules=ExitRules(stop_loss=StopLoss(multiplier=stop),
                                         take_profit=tp),
                    budget=budget, waves=list(waves), daily_stop_cap=cap)


def _paths(script, steps=STEPS):
    """``script``: {first bar: spot}; the spot holds until the next key."""
    spots = np.empty(steps)
    keys = sorted(script)
    for i, k in enumerate(keys):
        end = keys[i + 1] if i + 1 < len(keys) else steps
        spots[k:end] = script[k]
    return SimPaths(spots=spots[None, :], sigmas=np.full((1, steps), 0.0005))


def _run(strategy, script, steps=STEPS, **cfg_kw):
    cfg = _cfg(**cfg_kw)
    return run_waves(None, cfg, strategy, _paths(script, steps), LADDER, source=StubSource(),
                     costs=resolve_costs(cfg))[0]


def _bar(hm):                                                # bar closing at hm, 1-minute bars
    h, m = hm.split(":")
    return int(h) * 60 + int(m) - 570 - 1


def test_two_overlapping_waves_both_enter_and_avoid_shared_strikes():
    r = _run(_strategy([WaveSpec("09:31", "09:40"), WaveSpec("09:31", "09:40")]), {0: 5000.0})
    assert [t.wave for t in r.trades] == [1, 2]
    w1, w2 = r.trades
    assert w1.entry_minute == w2.entry_minute == 0
    assert (w1.short_strike, w1.long_strike) == (4985.0, 4980.0)   # the richest spread
    assert {w1.short_strike, w1.long_strike}.isdisjoint({w2.short_strike, w2.long_strike})
    assert (w2.short_strike, w2.long_strike) == (4975.0, 4970.0)   # the next best, no shared strike
    assert all(t.exit_reason == "expired" for t in r.trades)


def test_wait_for_previous_released_by_fill():
    waves = [WaveSpec("09:35", "09:50"), WaveSpec("09:33", "09:50", wait_for_previous=True)]
    r = _run(_strategy(waves), {0: 5000.0})
    w1, w2 = r.trades
    assert w1.entry_minute == _bar("09:35")
    assert w2.entry_minute == w1.entry_minute + 1                # the bar after wave 1's fill
    # a released wave still waits for its own start
    waves[1] = WaveSpec("09:45", "09:50", wait_for_previous=True)
    r = _run(_strategy(waves), {0: 5000.0})
    assert r.trades[1].entry_minute == _bar("09:45")
    # without waiting, wave 2 starts at its own start before wave 1 fills
    waves[1] = WaveSpec("09:33", "09:50")
    r = _run(_strategy(waves), {0: 5000.0})
    assert [t.entry_minute for t in r.trades] == [_bar("09:33"), _bar("09:35")]
    assert [t.wave for t in r.trades] == [2, 1]                  # trades in entry order


def test_wait_for_previous_released_by_window_end():
    # spot far below the ladder during wave 1's window: every short fails the delta band
    waves = [WaveSpec("09:31", "09:40"), WaveSpec("09:31", "09:55", wait_for_previous=True)]
    r = _run(_strategy(waves), {0: 4700.0, _bar("09:41"): 5000.0})
    assert [t.wave for t in r.trades] == [2]
    assert r.trades[0].entry_minute == _bar("09:40") + 1


def test_reentry_after_stop_then_done_after_second_stop():
    script = {0: 5000.0, 3: 4980.0, 6: 4960.0}
    r = _run(_strategy([WaveSpec("09:31", "09:55", reentries=1)]), script)
    assert [(t.entry_minute, t.exit_minute, t.exit_reason) for t in r.trades] == [
        (0, 3, "stop"), (4, 6, "stop")]                          # re-entry from the bar after
    assert (r.trades[1].short_strike, r.trades[1].long_strike) == (4965.0, 4960.0)
    none = _run(_strategy([WaveSpec("09:31", "09:55")]), script)
    assert len(none.trades) == 1                                 # reentries=0: one spread


def test_reentry_needs_the_bar_after_the_stop_inside_the_window():
    r = _run(_strategy([WaveSpec("09:31", "09:34", reentries=1)]), {0: 5000.0, 3: 4980.0})
    assert len(r.trades) == 1                                    # stop on the window's last bar


def test_take_profit_ends_the_wave():
    s = _strategy([WaveSpec("09:31", "09:55", reentries=1)],
                  tp=TakeProfit(mode="pct_credit", value=0.5))
    r = _run(s, {0: 5000.0, 3: 5020.0})
    assert [(t.exit_minute, t.exit_reason) for t in r.trades] == [(3, "take_profit")]
    assert r.exit_reason == "take_profit"


def test_daily_stop_cap_blocks_third_wave():
    waves = [WaveSpec("09:31", "09:35"), WaveSpec("09:31", "09:35"), WaveSpec("09:40", "09:50")]
    script = {0: 5000.0, 3: 4980.0}
    free = _run(_strategy(waves), script)
    assert [t.wave for t in free.trades] == [1, 2, 3]
    assert [t.exit_reason for t in free.trades[:2]] == ["stop", "stop"]
    capped = _run(_strategy(waves, cap=2), script)
    assert [t.wave for t in capped.trades] == [1, 2]             # two stops reached the cap
    assert len(_run(_strategy(waves, cap=3), script).trades) == 3


def test_daily_stop_cap_binds_on_the_bar_of_the_stop():
    # Both spreads stop at bar 3 (09:34): a wave starting on that bar opens nothing, as live
    # counts a stop the moment its order fills, before the next entry.
    waves = [WaveSpec("09:31", "09:35"), WaveSpec("09:31", "09:35"), WaveSpec("09:34", "09:50")]
    script = {0: 5000.0, 3: 4980.0}
    assert [t.wave for t in _run(_strategy(waves), script).trades] == [1, 2, 3]
    assert [t.wave for t in _run(_strategy(waves, cap=2), script).trades] == [1, 2]


def test_daily_stop_cap_blocks_a_reentry():
    waves = [WaveSpec("09:31", "09:55", reentries=2)]
    r = _run(_strategy(waves, cap=1), {0: 5000.0, 3: 4980.0})
    assert len(r.trades) == 1


def test_carry_surplus_sizes_wave_two():
    waves = [WaveSpec("09:31", "09:35", budget=15000, max_lots=2),
             WaveSpec("09:40", "09:50", budget=10000, carry_surplus=True, wait_for_previous=True)]
    r = _run(_strategy(waves, width=(50, 50)), {0: 5000.0})
    assert [t.qty for t in r.trades] == [2, 3]                   # 15000 - 2 x 5000 = 5000 carried
    waves[1] = WaveSpec("09:40", "09:50", budget=10000, wait_for_previous=True)
    r = _run(_strategy(waves, width=(50, 50)), {0: 5000.0})
    assert [t.qty for t in r.trades] == [2, 2]


def test_carry_surplus_of_a_wave_that_never_filled_is_its_whole_budget():
    waves = [WaveSpec("09:31", "09:35", budget=15000),
             WaveSpec("09:40", "09:50", budget=10000, carry_surplus=True, wait_for_previous=True)]
    r = _run(_strategy(waves, width=(50, 50)), {0: 4700.0, _bar("09:36"): 5000.0})
    assert [(t.wave, t.qty) for t in r.trades] == [(2, 5)]


def test_min_lots_blocks_until_cheaper_candidate():
    # credit max 1.2: at 5000 the richest passing spread is 10 wide (margin 1000, one spread
    # on a 1000 budget, below min 2); at 5003 the grid shifts and a 5-wide spread is richest.
    waves = [WaveSpec("09:31", "09:55", budget=1000, min_lots=2)]
    s = _strategy(waves, width=(5, 10), credit={"max": 1.2})
    r = _run(s, {0: 5000.0, 5: 5003.0})
    assert len(r.trades) == 1
    assert r.trades[0].entry_minute == 5 and r.trades[0].width == 5.0 and r.trades[0].qty == 2


def test_half_day_clamps_wave_windows():
    steps = 210                                                  # 09:30-13:00
    waves = [WaveSpec("12:55", "14:00"), WaveSpec("13:00", "13:30"), WaveSpec("13:30", "16:00")]
    r = _run(_strategy(waves), {0: 5000.0}, steps=steps)
    assert [(t.wave, t.entry_minute) for t in r.trades] == [(1, _bar("12:55"))]
    assert r.exit_minute == steps - 1
    # a wave that would only open after the close never enters, even alone
    late = _run(_strategy([WaveSpec("13:00", "15:00")]), {0: 5000.0}, steps=steps)
    assert not late.entered and late.trades == []


def test_single_minute_wave():
    one = [WaveSpec("09:40", "09:40")]
    r = _run(_strategy(one), {0: 5000.0})
    assert [t.entry_minute for t in r.trades] == [_bar("09:40")]
    # the minute fails: no entry before or after it
    r = _run(_strategy(one), {0: 5000.0, _bar("09:40"): 4700.0, _bar("09:41"): 5000.0})
    assert not r.entered and r.exit_reason == "never"


def test_aggregate_trial_fields():
    waves = [WaveSpec("09:31", "09:35"), WaveSpec("09:40", "09:50", max_lots=2)]
    r = _run(_strategy(waves), {0: 5000.0, 3: 4980.0})
    assert isinstance(r, TrialResult)
    w1, w2 = r.trades
    assert all(isinstance(t, WaveTrade) for t in r.trades)
    assert (w1.exit_reason, w2.exit_reason) == ("stop", "expired")
    assert r.entered and r.exit_reason == "stop"                  # any stop wins
    assert r.entry_minute == 0 and r.exit_minute == STEPS - 1
    assert r.qty == w1.qty + w2.qty == 3
    assert r.pnl == pytest.approx(w1.pnl + w2.pnl)
    assert r.commission == pytest.approx(w1.commission + w2.commission)
    assert r.fill_credit == pytest.approx((w1.fill_credit * 1 + w2.fill_credit * 2) / 3)
    assert np.isnan(r.mtm[:0]).all() and not np.isnan(r.mtm[0])
    assert r.mtm[0] == pytest.approx(0.0, abs=200.0)
    empty = _run(_strategy([WaveSpec("09:31", "09:35")]), {0: 4700.0})
    assert not empty.entered and empty.exit_reason == "never" and empty.trades == []
    assert empty.pnl == 0.0 and empty.qty == 0


def test_aggregate_mtm_is_nan_before_the_first_entry():
    r = _run(_strategy([WaveSpec("09:35", "09:40")]), {0: 5000.0})
    assert np.isnan(r.mtm[:_bar("09:35")]).all()
    assert not np.isnan(r.mtm[_bar("09:35"):]).any()


def test_aggregate_mtm_carries_realized_losses_into_the_drawdown():
    from spx_trade_desk.sim.risk import intraday_max_dd
    # wave 1 stops at bar 3; wave 2 enters at 09:40 and marks lower as spot drifts down
    waves = [WaveSpec("09:31", "09:35", max_lots=5), WaveSpec("09:40", "09:50", max_lots=5)]
    r = _run(_strategy(waves), {0: 5000.0, 3: 4980.0, 12: 4975.0})
    w1, w2 = r.trades
    assert w1.exit_reason == "stop" and w1.pnl < 0 and w2.exit_reason == "expired"
    # between the spreads the curve holds wave 1's realized loss (not 0)
    assert (r.mtm[w1.exit_minute + 1:w2.entry_minute] == w1.pnl).all()
    # while wave 2 is open, its own mark adds to that loss
    w2_mtm = r.mtm[w2.entry_minute:w2.exit_minute + 1] - w1.pnl
    w2_low = float(w2_mtm.min())
    assert w2_low < 0
    after = r.mtm[w1.exit_minute + 1:]
    assert float(np.nanmin(after)) == pytest.approx(w1.pnl + w2_low)
    # the drawdown sees the combined loss, more than wave 1's alone
    assert intraday_max_dd(r.mtm) >= float(r.mtm[0]) - (w1.pnl + w2_low) - 1e-9
    assert intraday_max_dd(r.mtm[w1.exit_minute + 1:]) == pytest.approx(-w2_low)
    assert np.isnan(r.mtm[w2.exit_minute + 1:]).all()


def test_aggregate_mtm_matches_the_single_trade_convention():
    one = _run(_strategy([WaveSpec("09:31", "09:40")]), {0: 5000.0, 3: 4980.0})
    tr = one.trades[0]
    assert tr.exit_reason == "stop"
    assert np.isnan(one.mtm[tr.exit_minute + 1:]).all()            # NaN tail after the last exit
    assert not np.isnan(one.mtm[tr.entry_minute:tr.exit_minute + 1]).any()
    # identical to the legacy run_exits curve for the same spread
    legacy = _strategy([])
    legacy.conditions.append(Condition(kind="entry_window", params={"start": "09:31", "end": "09:40"}))
    cfg = _cfg()
    ref = run_cell(None, cfg, legacy, _paths({0: 5000.0, 3: 4980.0}), LADDER,
                   source=StubSource(), costs=resolve_costs(cfg))[0]
    assert np.array_equal(one.mtm, ref.mtm, equal_nan=True)


def test_run_cell_dispatches_waves_and_refuses_dynamic_k():
    s = _strategy([WaveSpec("09:31", "09:40")])
    cfg = _cfg()
    out = run_cell(None, cfg, s, _paths({0: 5000.0}), LADDER, source=StubSource(),
                   costs=resolve_costs(cfg))
    assert out[0].trades is not None and len(out[0].trades) == 1
    # the swept stop multiplier reaches the wave exits
    tight = run_cell(None, cfg, s, _paths({0: 5000.0, 3: 4993.0}), LADDER, source=StubSource(),
                     costs=resolve_costs(cfg), sl_multiplier=1.2)
    assert tight[0].exit_reason == "stop"
    with pytest.raises(ValueError, match="dynamic k is not supported with waves"):
        run_cell(None, cfg, s, _paths({0: 5000.0}), LADDER, k=1.0, source=StubSource(),
                 costs=resolve_costs(cfg))


# ---------------------------------------------------------------- legacy path unchanged

def _engine_model():
    from tests.test_sim_engine import _model
    return _model()


def _engine_paths(n=12, steps=390, seed=3):
    rng = np.random.default_rng(seed)
    spots = 6000.0 + rng.normal(0, 3.0, (n, steps)).cumsum(axis=1)
    return SimPaths(spots=spots, sigmas=np.full((n, steps), 0.0005))


def _legacy_strategy(**kw):
    return Strategy(
        name="MyStrategy", direction="bull_put",
        conditions=[Condition(kind="short_delta", params={"min": 0.10, "max": 0.30}),
                    Condition(kind="spread_width", params={"min": 5, "max": 15}),
                    Condition(kind="entry_window", params={"start": "09:45", "end": "11:00"})],
        exit_rules=ExitRules(stop_loss=StopLoss(multiplier=3.0)), budget=None, **kw)


def _scalars(r):
    return (r.entered, r.entry_minute, r.exit_minute, r.exit_reason, r.short_strike,
            r.long_strike, r.width, r.qty, r.fill_credit, r.exit_debit, r.pnl, r.commission)


def test_no_waves_identical_to_run_cell():
    model, cfg = _engine_model(), _cfg()
    paths = _engine_paths()
    ladder = build_ladder(6000.0, 0.15)
    s = _legacy_strategy()
    costs = resolve_costs(cfg)
    via_cell = run_cell(model, cfg, s, paths, ladder, costs=costs)
    direct = run_exits(model, cfg, s, paths, ladder, run_entry(model, cfg, s, paths, ladder),
                       costs=costs)
    assert any(r.entered for r in direct)
    for a, b in zip(via_cell, direct):
        assert _scalars(a) == _scalars(b)
        assert a.trades is None and b.trades is None
        assert (a.mtm is None and b.mtm is None) or np.array_equal(a.mtm, b.mtm, equal_nan=True)


def test_one_wave_matches_the_entry_window():
    model, cfg = _engine_model(), _cfg()
    paths = _engine_paths()
    ladder = build_ladder(6000.0, 0.15)
    legacy = run_cell(model, cfg, _legacy_strategy(), paths, ladder, costs=resolve_costs(cfg))
    wave = _legacy_strategy()
    wave.conditions = [c for c in wave.conditions if c.kind != "entry_window"]
    wave.waves = [WaveSpec("09:45", "11:00")]
    waved = run_cell(model, cfg, wave, paths, ladder, costs=resolve_costs(cfg))
    assert sum(r.entered for r in legacy) >= 3
    for a, b in zip(legacy, waved):
        assert _scalars(a) == _scalars(b)


def test_waves_serial_equals_parallel():
    model = _engine_model()
    cfg = SimRunConfig(strategy_name="WaveTest", bar_size="1m", n_paths=6, chunk_size=6, seed=11,
                       **LEGACY)
    steps = cfg.steps_per_day()
    source = ZModelSource(build_pricing_model(model, cfg), steps, 60,
                          atm_vix1d_ratio=model.pricing.atm_vix1d_ratio)
    s = _legacy_strategy()
    s.conditions = [c for c in s.conditions if c.kind != "entry_window"]
    s.waves = [WaveSpec("09:45", "10:30", reentries=1),
               WaveSpec("10:00", "11:30", max_lots=2, wait_for_previous=True)]
    s.daily_stop_cap = 3
    ladder = build_ladder(6000.0, cfg.ladder_range_pct)
    payload = (cfg, model, s, [], ladder, source, {"sl_multiplier": None, "k": None},
               0, 0, 6, 6000.0, resolve_costs(cfg))
    a, b = parallel.compute_chunk(payload), parallel.compute_chunk(payload)
    assert len(a["trials"]) == 6
    assert sum(len(x.trades) for x in a["trials"]) >= 6
    for x, y in zip(a["trials"], b["trials"]):
        assert _scalars(x) == _scalars(y)
        assert np.array_equal(x.mtm, y.mtm, equal_nan=True) if x.mtm is not None else y.mtm is None
        assert [vars(t) for t in x.trades] == [vars(t) for t in y.trades]


# ---------------------------------------------------------------- per-wave tables

WAVE_KEYS = {"wave", "entries", "stops", "reentries", "net", "avg_credit"}


def _wt(wave, reason="expired", pnl=100.0, credit=1.0, entry=0):
    return WaveTrade(wave=wave, entry_minute=entry, exit_minute=entry + 5, exit_reason=reason,
                     short_strike=4990.0, long_strike=4985.0, width=5.0, qty=1,
                     fill_credit=credit, exit_debit=0.0, pnl=pnl, commission=1.3)


def _trial(trades):
    return TrialResult(entered=bool(trades), entry_minute=0, exit_minute=5, exit_reason="never",
                       short_strike=0.0, long_strike=0.0, width=0.0, qty=len(trades),
                       fill_credit=0.0, exit_debit=0.0, pnl=0.0, trades=trades)


def test_mc_wave_table_counts():
    from spx_trade_desk.sim.risk import wave_table
    trials = [
        _trial([_wt(1, "stop", -400.0, 1.0), _wt(1, "expired", 120.0, 2.0, entry=6),
                _wt(2, "take_profit", 50.0, 0.5)]),
        _trial([_wt(1, "stop", -300.0, 1.5), _wt(1, "stop", -200.0, 1.5, entry=6),
                _wt(1, "expired", 80.0, 1.0, entry=12)]),
        _trial([]),
    ]
    table = wave_table(trials, n_waves=3)
    assert [set(r) for r in table] == [WAVE_KEYS] * 3
    w1, w2, w3 = table
    assert (w1["wave"], w1["entries"], w1["stops"], w1["reentries"]) == (1, 5, 3, 1 + 2)
    assert w1["net"] == pytest.approx(-400.0 + 120.0 - 300.0 - 200.0 + 80.0)
    assert w1["avg_credit"] == pytest.approx((1.0 + 2.0 + 1.5 + 1.5 + 1.0) / 5)
    assert (w2["entries"], w2["stops"], w2["reentries"], w2["net"]) == (1, 0, 0, 50.0)
    assert w2["avg_credit"] == pytest.approx(0.5)
    # a wave that never entered on any path still has its row
    assert w3 == {"wave": 3, "entries": 0, "stops": 0, "reentries": 0, "net": 0.0,
                  "avg_credit": None}
    # without a count, the highest wave traded sets the rows
    assert [r["wave"] for r in wave_table(trials)] == [1, 2]
    # trials without wave trades (a strategy without waves): no table
    assert wave_table([TrialResult(entered=False, entry_minute=-1, exit_minute=-1,
                                   exit_reason="never", short_strike=0.0, long_strike=0.0,
                                   width=0.0, qty=0, fill_credit=0.0, exit_debit=0.0,
                                   pnl=0.0)]) is None


def test_mc_pipeline_reports_waves_per_cell_and_at_the_root():
    from spx_trade_desk.sim import jobs
    from spx_trade_desk.sim.data import load_bars
    from tests.test_sim_jobs import SPOT0, _cfg as _jobs_cfg
    jobs._CALIB_CACHE.clear()
    try:
        cfg = _jobs_cfg(strategy_name="WaveTest", sl_multipliers=[2.0, 4.0])
        bars = load_bars(cfg)
        s = _legacy_strategy()
        s.name = "WaveTest"
        s.conditions = [c for c in s.conditions if c.kind != "entry_window"]
        s.waves = [WaveSpec("09:45", "10:30", reentries=1), WaveSpec("10:00", "11:30")]
        out = jobs.execute_pipeline(cfg, bars, lambda p, m: None, spot0=SPOT0,
                                    strategy_override=(s, []))
        assert len(out["cells"]) == 2
        for cell in out["cells"]:
            assert [r["wave"] for r in cell["waves"]] == [1, 2]
            assert set(cell["waves"][0]) == WAVE_KEYS
        assert out["waves"] == out["cells"][0]["waves"]
        assert sum(r["entries"] for r in out["waves"]) >= 1
        legacy = _legacy_strategy()
        legacy.name = "WaveTest"
        plain = jobs.execute_pipeline(cfg, bars, lambda p, m: None, spot0=SPOT0,
                                      strategy_override=(legacy, []))
        assert plain["waves"] is None and all(c["waves"] is None for c in plain["cells"])
        assert set(plain) == {"meta", "cells", "spx_fan", "waves"}
    finally:
        jobs._CALIB_CACHE.clear()
