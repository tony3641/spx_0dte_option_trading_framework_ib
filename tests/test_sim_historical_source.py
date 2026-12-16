# tests/test_sim_historical_source.py
"""HistoricalModelSource prices a real day's puts from the day's own VIX1D (invented data)."""
import math
from datetime import date, time

import numpy as np
import pytest

from spx_trade_desk.sim.clock import CAL_TO_SIM, sim_rate, t_cal, t_sim
from spx_trade_desk.sim.historical_source import (STRESS_VARS, CTable, HistoricalModelSource,
                                               SkewCorrection,
                                               stress_series)
from spx_trade_desk.sim.history import DayBars
from spx_trade_desk.sim.price_source import PriceSource, Quote
from spx_trade_desk.sim.pricing import RISK_FREE_RATE, bsm_put
from spx_trade_desk.sim.pricing_model import ratio_at, tau_row_weights
from spx_trade_desk.sim.pricing_tables import (G_TAU, N_MID, N_TAU, TAU_CENTERS, Z_GRID,
                                               PricingTables)

DAY = date(2031, 3, 4)          # invented


def _tables() -> PricingTables:
    # Invented skewed smile: richer puts below the money, slightly steeper near expiry.
    f = np.stack([1.0 - (0.04 + 0.005 * b) * Z_GRID for b in range(N_TAU)])
    hs = np.tile(np.linspace(0.05, 0.60, N_MID), (N_TAU, 1))
    return PricingTables(f=f, f_sweeps=np.full(N_TAU, 50), g=np.ones(len(G_TAU)), hs=hs,
                         atm_vix1d_ratio=0.9)


def _day(vix1d=None, close_time=time(16, 0)) -> DayBars:
    start = np.datetime64(f"{DAY.isoformat()}T09:31", "m")
    end = np.datetime64(f"{DAY.isoformat()}T{close_time.strftime('%H:%M')}", "m")
    ts = np.arange(start, end + np.timedelta64(1, "m"), np.timedelta64(1, "m"))
    n = len(ts)
    rng = np.random.default_rng(7)
    close = 4321.0 + np.cumsum(rng.normal(0.0, 0.8, n))
    if vix1d is None:
        vix1d = 14.0 + 3.0 * np.sin(np.linspace(0.0, 3.0, n))
    return DayBars(day=DAY, ts=ts, open=close.copy(), high=close + 0.5, low=close - 0.5,
                   close=close, vix1d=np.asarray(vix1d, dtype=float), vix=None,
                   session_close=close_time,
                   flags={"half_day": close_time != time(16, 0), "fomc": False, "nfp": False,
                          "weekday": DAY.weekday()})


def _ladder(spot):
    return np.arange(math.floor(spot * 0.97 / 5) * 5, math.ceil(spot * 1.01 / 5) * 5 + 1, 5.0)


def test_steps_and_tau_follow_the_session_close():
    src = HistoricalModelSource(_day(), _tables(), None)
    assert isinstance(src, PriceSource)
    assert src.steps == 390
    assert src.tau_min[0] == 389.0 and src.tau_min[-1] == 0.0
    half = HistoricalModelSource(_day(close_time=time(13, 0)), _tables(), None)
    assert half.steps == 210
    assert half.tau_min[0] == 209.0 and half.tau_min[-1] == 0.0


def test_atm_follows_vix1d():
    vix = np.full(390, 15.0)
    vix[120] = 30.0
    src = HistoricalModelSource(_day(vix1d=vix), _tables(), None)
    assert src.atm(120) == pytest.approx(2.0 * src.atm(119))
    assert src.atm(119) == pytest.approx(0.15)
    scaled = HistoricalModelSource(_day(vix1d=vix), _tables(), None, atm_scale=0.9)
    assert scaled.atm(119) == pytest.approx(0.135)


def test_c_is_one_outside_grid_and_continuous_at_edge():
    z = np.linspace(-3.0, 0.0, 7)
    centers = np.asarray(TAU_CENTERS)
    c = CTable(z_grid=z, tau_centers=centers, log_c=np.full((len(centers), len(z)), 0.2),
               counts=np.ones((len(centers), len(z)), dtype=int))
    step = z[1] - z[0]
    for tau in (400.0, 200.0, 5.0):               # inside and beyond the tau centres
        assert c.factor(np.array([z[0] - 2 * step]), tau)[0] == 1.0
        assert c.factor(np.array([z[-1] + 2 * step]), tau)[0] == 1.0
        mid = c.factor(np.array([z[0] - step / 2]), tau)[0]
        assert 1.0 < mid < math.exp(0.2)
        assert c.factor(np.array([z[0], -1.0, z[-1]]), tau) == pytest.approx(math.exp(0.2))
    # bilinear in tau between centres, flat beyond them
    log_c = np.zeros((len(centers), len(z)))
    log_c[0] = 0.4                                 # centre 345
    c2 = CTable(z_grid=z, tau_centers=centers, log_c=log_c, counts=np.ones_like(log_c))
    assert c2.factor(np.array([-1.0]), 500.0)[0] == pytest.approx(math.exp(0.4))
    w = (292.5 - 240.0) / (345.0 - 240.0)
    assert c2.factor(np.array([-1.0]), 292.5)[0] == pytest.approx(math.exp(0.4 * w))


def test_quote_shapes_and_put_ordering():
    day = _day()
    src = HistoricalModelSource(day, _tables(), None)
    for t in (0, 150, 380):
        spot = np.array([[day.close[t]], [day.close[t] - 20.0], [day.close[t] + 15.0]])
        ladder = _ladder(day.close[t])
        q = src.quote(t, spot, ladder, np.full((3, 1), 0.001))
        assert isinstance(q, Quote)
        assert q.mid.shape == q.half_spread.shape == q.delta.shape == (3, len(ladder))
        assert np.all(np.isfinite(q.mid)) and np.all(q.mid >= 0.0)
        assert np.all(np.diff(q.mid, axis=1) >= -1e-12)
        assert np.all(q.delta <= 0.0) and np.all(q.delta >= -1.0)
        assert np.all(q.half_spread > 0.0)
        m = src.mark(t, float(spot[1, 0]), ladder, 0.001)
        assert m.shape == (len(ladder),)
        assert np.allclose(m, q.mid[1], rtol=1e-12, atol=0.0)


def test_iv_is_atm_times_table_ratio_when_c_none():
    day, tables = _day(), _tables()
    src = HistoricalModelSource(day, tables, None)
    for t in (0, 200):
        S = float(day.close[t])
        K = np.array([S - 60.0, S - 25.0, S - 5.0, S + 10.0])
        atm = day.vix1d[t] / 100.0
        tau = 389.0 - t
        lo, w = tau_row_weights(tau)
        row = tables.f[lo] * (1.0 - w) + tables.f[lo + 1] * w
        sw = atm * math.sqrt(float(t_cal(tau)))
        iv = atm * ratio_at(row, np.log(K / S) / sw, sw)
        expected = bsm_put(S, K, float(t_sim(tau)), sim_rate(RISK_FREE_RATE), iv * CAL_TO_SIM)
        assert np.allclose(src.mark(t, S, K, 0.0), expected, rtol=1e-12, atol=1e-12)
        q = src.quote(t, np.array([[S]]), K, np.array([[0.0]]))
        assert np.allclose(q.mid[0], expected, rtol=1e-12, atol=1e-12)


def test_c_table_scales_iv_and_expiry_bar_is_intrinsic():
    day, tables = _day(), _tables()
    plain = HistoricalModelSource(day, tables, None)
    zg = np.asarray(Z_GRID)
    c = CTable(z_grid=zg, tau_centers=np.asarray(TAU_CENTERS),
               log_c=np.full((N_TAU, len(zg)), 0.1), counts=np.ones((N_TAU, len(zg))))
    rich = HistoricalModelSource(day, tables, c)
    t, S = 100, float(day.close[100])
    K = np.array([S - 40.0, S - 10.0])
    assert np.all(rich.mark(t, S, K, 0.0) > plain.mark(t, S, K, 0.0))
    last = plain.steps - 1
    Sx = float(day.close[last])
    Kx = np.array([Sx - 10.0, Sx + 10.0])
    assert np.array_equal(plain.mark(last, Sx, Kx, 0.0), np.maximum(Kx - Sx, 0.0))


def test_z_and_iv_cal_are_the_ones_mark_prices_with():
    day, tables = _day(), _tables()
    zg = np.asarray(Z_GRID)
    c = CTable(z_grid=zg, tau_centers=np.asarray(TAU_CENTERS),
               log_c=np.full((N_TAU, len(zg)), 0.1), counts=np.ones((N_TAU, len(zg))))
    for src in (HistoricalModelSource(day, tables, None), HistoricalModelSource(day, tables, c)):
        t = 90
        S = float(day.close[t])
        K = np.array([S - 40.0, S - 15.0, S + 5.0])
        sw = src.atm(t) * math.sqrt(float(src.t_cal[t]))
        assert np.allclose(src.z(t, S, K), np.log(K / S) / sw, rtol=1e-12)
        iv = src.iv_cal(t, S, K)
        expected = bsm_put(S, K, float(src.t_sim[t]), src.rate, iv * CAL_TO_SIM)
        assert np.allclose(src.mark(t, S, K), expected, rtol=1e-12, atol=1e-12)


def test_stress_zero_keeps_source_identical():
    day, tables = _day(), _tables()
    zg = np.asarray(Z_GRID)
    c = CTable(z_grid=zg, tau_centers=np.asarray(TAU_CENTERS),
               log_c=np.full((N_TAU, len(zg)), 0.1), counts=np.ones((N_TAU, len(zg))))
    for c_table in (None, c):
        plain = HistoricalModelSource(day, tables, c_table)
        for var in STRESS_VARS:
            zero = HistoricalModelSource(day, tables, c_table, stress_beta=0.0, stress_var=var)
            for t in (0, 150, 380):
                spot = np.array([[day.close[t]], [day.close[t] - 20.0]])
                ladder = _ladder(day.close[t])
                a, b = plain.quote(t, spot, ladder), zero.quote(t, spot, ladder)
                assert np.array_equal(a.mid, b.mid) and np.array_equal(a.delta, b.delta)
                assert np.array_equal(a.half_spread, b.half_spread)
                assert np.array_equal(plain.mark(t, float(day.close[t]), ladder),
                                      zero.mark(t, float(day.close[t]), ladder))


def test_stress_scales_iv_by_the_day_variable():
    n = 390
    close = np.concatenate([np.linspace(4300.0, 4340.0, 100), np.linspace(4340.0, 4200.0, 290)])
    vix = np.concatenate([np.full(200, 14.0), np.full(190, 21.0)])
    base = _day(vix1d=vix)
    day = DayBars(day=base.day, ts=base.ts, open=close.copy(), high=close + 1.0, low=close - 1.0,
                  close=close, vix1d=vix, vix=None, session_close=base.session_close,
                  flags=base.flags)
    sig = close * 0.14 / math.sqrt(252.0)
    dd_high = stress_series(day, "dd_high")
    assert dd_high[:100] == pytest.approx(1.0 / sig[:100])      # 1 point under the high
    assert dd_high[-1] == pytest.approx((4341.0 - 4200.0) / sig[-1])
    assert stress_series(day, "dd_close")[-1] == pytest.approx((4340.0 - 4200.0) / sig[-1])
    assert stress_series(day, "vix1d_log")[-1] == pytest.approx(math.log(21.0 / 14.0))
    assert np.all(stress_series(day, "dd_close")[:100] == 0.0)
    with pytest.raises(ValueError):
        stress_series(day, "nope")
    plain = HistoricalModelSource(day, _tables(), None)
    hot = HistoricalModelSource(day, _tables(), None, stress_beta=0.2)
    for t in (50, 300):
        K = np.array([close[t] - 40.0, close[t] - 10.0])
        assert hot.iv_cal(t, close[t], K) == pytest.approx(
            plain.iv_cal(t, close[t], K) * math.exp(0.2 * dd_high[t]), rel=1e-12)


# ------------------------------------------------------------------ per-leg skew correction

def _skew(level, slope, **kw) -> SkewCorrection:
    return SkewCorrection(tau_centers=np.asarray(TAU_CENTERS, dtype=float),
                          level=np.broadcast_to(np.asarray(level, dtype=float), (N_TAU,)).copy(),
                          slope=np.broadcast_to(np.asarray(slope, dtype=float), (N_TAU,)).copy(),
                          **kw)


def test_skew_zero_matches_legacy_c_none():
    day, tables = _day(), _tables()
    for beta in (0.0, 0.2):
        plain = HistoricalModelSource(day, tables, None, stress_beta=beta)
        zero = HistoricalModelSource(day, tables, skew=_skew(0.0, 0.0), stress_beta=beta)
        for t in (0, 150, 380, plain.steps - 1):
            spot = np.array([[day.close[t]], [day.close[t] - 20.0]])
            ladder = _ladder(day.close[t])
            a, b = plain.quote(t, spot, ladder), zero.quote(t, spot, ladder)
            assert np.array_equal(a.mid, b.mid) and np.array_equal(a.delta, b.delta)
            assert np.array_equal(a.half_spread, b.half_spread)
            assert np.array_equal(plain.mark(t, float(day.close[t]), ladder),
                                  zero.mark(t, float(day.close[t]), ladder))
            assert np.array_equal(plain.iv_cal(t, float(day.close[t]), ladder),
                                  zero.iv_cal(t, float(day.close[t]), ladder))


def test_skew_log_factor_is_level_plus_slope_times_clipped_z():
    level = np.linspace(0.3, -0.3, N_TAU)             # by TAU_CENTERS: 345 ... 7.5
    slope = np.linspace(0.1, 0.0, N_TAU)
    s = _skew(level, slope)
    z = np.array([-12.0, -8.0, -2.0, 0.0, 0.5, 1.0, 4.0])
    zc = np.clip(z, -8.0, 1.0)
    assert np.allclose(s.log_factor(z, 345.0), 0.3 + 0.1 * zc, rtol=0, atol=1e-15)
    assert np.allclose(s.log_factor(z, 500.0), 0.3 + 0.1 * zc, rtol=0, atol=1e-15)   # flat beyond
    assert np.allclose(s.log_factor(z, 1.0), level[-1] + slope[-1] * zc, rtol=0, atol=1e-15)
    w = (292.5 - 240.0) / (345.0 - 240.0)                                  # linear between
    lv, sl = level[0] * w + level[1] * (1 - w), slope[0] * w + slope[1] * (1 - w)
    assert np.allclose(s.log_factor(z, 292.5), lv + sl * zc, rtol=0, atol=1e-12)
    assert np.allclose(s.factor(z, 292.5), np.exp(lv + sl * zc), rtol=1e-12)
    # vectorised over (sample, leg): tau per sample broadcasts against z per leg
    taus = np.array([[345.0], [292.5]])
    zz = np.array([[-2.0, -4.0], [-1.0, -9.0]])
    got = s.log_factor(zz, taus)
    assert got.shape == (2, 2)
    assert got[1, 1] == pytest.approx(lv + sl * -8.0)
    assert np.array_equal(s.z_lo, -8.0) and s.z_hi == 1.0


def test_skew_applies_per_leg_on_each_legs_own_z():
    day, tables = _day(), _tables()
    plain = HistoricalModelSource(day, tables, None, stress_beta=0.1)
    skew = _skew(0.1, 0.08)
    rich = HistoricalModelSource(day, tables, skew=skew, stress_beta=0.1)
    for t in (30, 200):
        S = float(day.close[t])
        K = np.array([S - 60.0, S - 25.0, S - 5.0, S + 10.0])
        z = rich.z(t, S, K)
        want = plain.iv_cal(t, S, K) * np.exp(0.1 + 0.08 * np.clip(z, -8.0, 1.0))
        assert np.allclose(rich.iv_cal(t, S, K), want, rtol=1e-12)
        iv = rich.iv_cal(t, S, K)
        expected = bsm_put(S, K, float(rich.t_sim[t]), rich.rate, iv * CAL_TO_SIM)
        assert np.allclose(rich.mark(t, S, K), expected, rtol=1e-12, atol=1e-12)
    # a positive slope lowers the wing put's IV relative to the near-money one
    t, S = 100, float(day.close[100])
    K = np.array([S - 80.0, S - 10.0])
    ratio = rich.iv_cal(t, S, K) / plain.iv_cal(t, S, K)
    assert ratio[0] < ratio[1]


def test_c_table_and_skew_are_exclusive():
    zg = np.asarray(Z_GRID)
    c = CTable(z_grid=zg, tau_centers=np.asarray(TAU_CENTERS),
               log_c=np.zeros((N_TAU, len(zg))), counts=np.zeros((N_TAU, len(zg))))
    with pytest.raises(ValueError):
        HistoricalModelSource(_day(), _tables(), c, skew=_skew(0.0, 0.0))


def test_stress_gamma_zero_is_bit_identical():
    day, tables = _day(), _tables()
    zg = np.asarray(Z_GRID)
    c = CTable(z_grid=zg, tau_centers=np.asarray(TAU_CENTERS),
               log_c=np.full((N_TAU, len(zg)), 0.1), counts=np.ones((N_TAU, len(zg))))
    for kw in ({}, {"c_table": c}, {"skew": _skew(0.1, 0.05)}):
        for beta in (0.0, 0.2):
            plain = HistoricalModelSource(day, tables, stress_beta=beta, **kw)
            zero = HistoricalModelSource(day, tables, stress_beta=beta, stress_gamma=0.0, **kw)
            for t in (0, 150, 380, plain.steps - 1):
                spot = np.array([[day.close[t]], [day.close[t] - 20.0]])
                ladder = _ladder(day.close[t])
                a, b = plain.quote(t, spot, ladder), zero.quote(t, spot, ladder)
                assert np.array_equal(a.mid, b.mid) and np.array_equal(a.delta, b.delta)
                assert np.array_equal(a.half_spread, b.half_spread)
                assert np.array_equal(plain.mark(t, float(day.close[t]), ladder),
                                      zero.mark(t, float(day.close[t]), ladder))


def test_stress_gamma_tilts_each_leg_by_the_drawdown():
    n = 390
    close = np.concatenate([np.linspace(4300.0, 4340.0, 100), np.linspace(4340.0, 4200.0, 290)])
    base = _day()
    day = DayBars(day=base.day, ts=base.ts, open=close.copy(), high=close + 1.0, low=close - 1.0,
                  close=close, vix1d=np.full(n, 14.0), vix=None,
                  session_close=base.session_close, flags=base.flags)
    dd = stress_series(day, "dd_high")
    plain = HistoricalModelSource(day, _tables(), None, stress_beta=0.1)
    tilted = HistoricalModelSource(day, _tables(), None, stress_beta=0.1, stress_gamma=0.1)
    skewed = HistoricalModelSource(day, _tables(), skew=_skew(0.0, 0.0, z_lo=-3.0, z_hi=0.5),
                                   stress_beta=0.1, stress_gamma=0.1)
    for t in (50, 300):
        S = float(close[t])
        K = np.array([S - 120.0, S - 40.0, S - 10.0, S + 30.0])
        z = plain.z(t, S, K)
        assert tilted.iv_cal(t, S, K) == pytest.approx(
            plain.iv_cal(t, S, K) * np.exp(0.1 * dd[t] * np.clip(z, -8.0, 1.0)), rel=1e-12)
        assert skewed.iv_cal(t, S, K) == pytest.approx(       # the skew's own z clip
            plain.iv_cal(t, S, K) * np.exp(0.1 * dd[t] * np.clip(z, -3.0, 0.5)), rel=1e-12)
    # after the selloff a positive gamma lifts the short's IV relative to the deeper long's
    t, S = 300, float(close[300])
    K = np.array([S - 40.0, S - 10.0])
    r = tilted.iv_cal(t, S, K) / plain.iv_cal(t, S, K)
    assert r[0] < r[1]
