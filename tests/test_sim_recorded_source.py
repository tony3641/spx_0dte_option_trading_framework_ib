# tests/test_sim_recorded_source.py
"""RecordedChainSource replays recorded chain snapshots, model fallback per strike/bar
(invented data only: a 2031 day, invented spots and IVs)."""
import math
from datetime import date, datetime, time

import numpy as np
import pytest

from spx_trade_desk.market.hours import ET
from spx_trade_desk.sim.clock import CAL_TO_SIM, t_sim
from spx_trade_desk.sim.historical_source import (HistoricalModelSource, RecordedChainSource,
                                                  recorded_coverage)
from spx_trade_desk.sim.history import DayBars
from spx_trade_desk.sim.library import iter_records
from spx_trade_desk.sim.price_source import PriceSource, Quote
from spx_trade_desk.sim.pricing import bsm_put, bsm_put_delta
from spx_trade_desk.sim.pricing_tables import G_TAU, N_MID, N_TAU, Z_GRID, PricingTables
from tests.sim_chain_fixture import put_record, write_record

DAY = date(2031, 3, 4)          # invented
SPOT = 4300.0
STRIKES = np.arange(4200.0, 4325.0, 5.0)


def _tables() -> PricingTables:
    f = np.stack([1.0 - (0.04 + 0.005 * b) * Z_GRID for b in range(N_TAU)])
    hs = np.tile(np.linspace(0.05, 0.60, N_MID), (N_TAU, 1))
    return PricingTables(f=f, f_sweeps=np.full(N_TAU, 50), g=np.ones(len(G_TAU)), hs=hs,
                         atm_vix1d_ratio=0.9)


def _day() -> DayBars:
    start = np.datetime64(f"{DAY.isoformat()}T09:31", "m")
    end = np.datetime64(f"{DAY.isoformat()}T16:00", "m")
    ts = np.arange(start, end + np.timedelta64(1, "m"), np.timedelta64(1, "m"))
    n = len(ts)
    close = SPOT + 2.0 * np.sin(np.linspace(0.0, 6.0, n))
    return DayBars(day=DAY, ts=ts, open=close.copy(), high=close + 0.5, low=close - 0.5,
                   close=close, vix1d=np.full(n, 16.0), vix=None, session_close=time(16, 0),
                   flags={"half_day": False, "fomc": False, "nfp": False,
                          "weekday": DAY.weekday()})


def _at(hh: int, mm: int, ss: int = 0) -> datetime:
    return datetime(DAY.year, DAY.month, DAY.day, hh, mm, ss, tzinfo=ET)


def _bar(day: DayBars, hh: int, mm: int) -> int:
    t = int(np.flatnonzero(day.ts == np.datetime64(f"{DAY.isoformat()}T{hh:02d}:{mm:02d}", "m"))[0])
    return t


def _src(records, max_age_min=5.0):
    day = _day()
    fb = HistoricalModelSource(day, _tables(), None)
    return day, fb, RecordedChainSource(day, records, fb, max_age_min=max_age_min)


def _expected(fb, t, spot, iv_cal):
    T = float(fb.t_sim[t])
    sig = np.asarray(iv_cal, dtype=float) * CAL_TO_SIM
    return (bsm_put(spot, STRIKES[None, :], T, fb.rate, sig),
            bsm_put_delta(spot, STRIKES[None, :], T, fb.rate, sig))


def test_latest_snapshot_at_or_before_bar():
    recs = [put_record(_at(10, 0), SPOT, STRIKES, 0.40, 0.05),
            put_record(_at(10, 3), SPOT, STRIKES, 0.50, 0.05),
            put_record(_at(10, 5, 30), SPOT, STRIKES, 0.60, 0.05)]
    day, fb, src = _src(recs)
    assert isinstance(src, PriceSource)
    assert src.steps == fb.steps and src.rate == fb.rate
    spot = np.array([[4295.0]])
    for (hh, mm), iv in (((10, 2), 0.40), ((10, 3), 0.50), ((10, 5), 0.50), ((10, 6), 0.60)):
        t = _bar(day, hh, mm)
        q = src.quote(t, spot, STRIKES, np.full((1, 1), 0.001))
        assert isinstance(q, Quote)
        mid, delta = _expected(fb, t, spot, iv)
        assert q.mid.shape == q.half_spread.shape == q.delta.shape == (1, len(STRIKES))
        assert q.mid == pytest.approx(mid, rel=1e-6, abs=1e-9)
        assert q.delta == pytest.approx(delta, rel=1e-6, abs=1e-9)
    assert src.bars_recorded == 4 and src.bars_model == 0


def test_sticky_strike_reprice_moves_with_spot():
    iv = 0.30 + 0.003 * (SPOT - STRIKES)            # invented put skew, per strike
    half = np.where(STRIKES < 4230.0, 0.01, 0.15)   # far wing narrower than half a tick
    day, fb, src = _src([put_record(_at(10, 0), SPOT, STRIKES, iv, half)])
    t = _bar(day, 10, 2)
    spot = np.array([[SPOT], [SPOT - 20.0]])
    q = src.quote(t, spot, STRIKES, np.full((2, 1), 0.001))
    mid, delta = _expected(fb, t, spot, iv)          # same per-strike IV at the bar's spot and tau
    assert q.mid == pytest.approx(mid, rel=1e-6, abs=1e-9)
    assert q.delta == pytest.approx(delta, rel=1e-6, abs=1e-9)
    assert np.all(q.mid[1] > q.mid[0])                # the spot drop raises every put
    assert q.half_spread == pytest.approx(np.tile(np.maximum(half, 0.025), (2, 1)))
    m = src.mark(t, SPOT - 20.0, STRIKES, 0.001)
    assert m.shape == (len(STRIKES),)
    assert m == pytest.approx(q.mid[1], rel=1e-12)
    assert src.bars_recorded == 1                    # quote and mark on one bar count once


def test_stale_snapshot_falls_back_to_model():
    day, fb, src = _src([put_record(_at(10, 0), SPOT, STRIKES, 0.25)])
    t = _bar(day, 10, 7)
    spot = np.array([[SPOT]])
    q = src.quote(t, spot, STRIKES, np.full((1, 1), 0.001))
    ref = fb.quote(t, spot, STRIKES, None)
    assert np.array_equal(q.mid, ref.mid)
    assert np.array_equal(q.half_spread, ref.half_spread)
    assert np.array_equal(q.delta, ref.delta)
    assert np.array_equal(src.mark(t, SPOT, STRIKES, 0.001), fb.mark(t, SPOT, STRIKES))
    assert src.bars_model == 1 and src.bars_recorded == 0
    src.quote(t, spot, STRIKES, None)                # repeated calls on one bar: no double count
    assert src.bars_model == 1
    src.quote(_bar(day, 10, 3), spot, STRIKES, None)
    assert src.bars_model == 1 and src.bars_recorded == 1


def test_unusable_or_missing_strikes_fall_back_per_strike():
    rec = put_record(_at(10, 0), SPOT, STRIKES[1:], 0.60, stale=(4250.0,))   # 4200 missing
    for r in rec["rows"]:
        if r["r"] == "P" and r["k"] == 4260.0:
            r["bid"] = 0.0                          # no bid: unusable
        if r["r"] == "P" and r["k"] == 4270.0:
            r["bid"], r["ask"] = 3.0, 2.0           # crossed: unusable
        if r["r"] == "P" and r["k"] == 4320.0:
            r["bid"], r["ask"] = 5.0, 5.2           # mid below intrinsic: no IV root
    day, fb, src = _src([rec])
    t = _bar(day, 10, 1)
    spot = np.array([[SPOT]])
    q = src.quote(t, spot, STRIKES, None)
    ref = fb.quote(t, spot, STRIKES, None)
    mid, _ = _expected(fb, t, spot, 0.60)
    model_k = {4200.0, 4250.0, 4260.0, 4270.0, 4320.0}
    for j, k in enumerate(STRIKES):
        if k in model_k:
            assert q.mid[0, j] == ref.mid[0, j] and q.half_spread[0, j] == ref.half_spread[0, j]
        else:
            assert q.mid[0, j] == pytest.approx(mid[0, j], rel=1e-6, abs=1e-9)
            assert q.half_spread[0, j] == pytest.approx(0.10)
    assert src.bars_recorded == 1 and src.bars_model == 0


def test_expiry_bar_prices_at_intrinsic():
    day, fb, src = _src([put_record(_at(15, 58), SPOT, STRIKES, 0.30)])
    t = _bar(day, 16, 0)
    assert fb.tau_min[t] == 0.0
    spot = np.array([[4280.0]])
    q = src.quote(t, spot, STRIKES, None)
    assert np.array_equal(q.mid, np.maximum(STRIKES[None, :] - 4280.0, 0.0))
    assert np.array_equal(q.mid, fb.quote(t, spot, STRIKES, None).mid)
    assert src.bars_recorded == 1


def test_records_for_other_expiries_are_ignored():
    rec = put_record(_at(10, 0), SPOT, STRIKES, 0.20, expiry="20310305")
    day, fb, src = _src([rec])
    t = _bar(day, 10, 1)
    q = src.quote(t, np.array([[SPOT]]), STRIKES, None)
    assert np.array_equal(q.mid, fb.quote(t, np.array([[SPOT]]), STRIKES, None).mid)
    assert src.bars_model == 1


def test_recorded_coverage_partial_day(tmp_path):
    path = tmp_path / "20310304.jsonl.gz"
    for mm in range(60):                             # one snapshot a minute, 10:00..10:59
        write_record(path, put_record(_at(10, mm), SPOT, STRIKES, 0.20))
    stale = put_record(_at(14, 0), SPOT, STRIKES, 0.20, stale=tuple(STRIKES))
    write_record(path, stale)                        # every row stale: not a usable snapshot
    records = list(iter_records(path))
    day = _day()
    # bars 10:00..11:04 choose a snapshot at most 5 minutes old: 65 of 390
    assert recorded_coverage(records, day) == pytest.approx(65 / 390)
    assert recorded_coverage(records, day, max_age_min=1.0) == pytest.approx(61 / 390)
    assert recorded_coverage([], day) == 0.0
