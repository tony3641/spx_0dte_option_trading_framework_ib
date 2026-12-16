"""Fill calibration: per-leg skew correction, stress term, exit slippage and commissions
(invented data).

Every bar, strike, credit and commission here is made up. The history store is written to
``tmp_path``; the fills are planted from a known skew correction and stress weight so the fit
can be checked against them.
"""
import json
import logging
import math
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd
import pytest

from spx_trade_desk.sim import fillcal, history
from spx_trade_desk.sim.historical_source import HistoricalModelSource, SkewCorrection
from spx_trade_desk.sim.pricing_tables import (G_TAU, N_MID, N_TAU, N_Z, TAU_CENTERS,
                                               PricingTables)
from spx_trade_desk.tradelog.io.load_activity_statement import FILLS_COLUMNS

FEB_A, FEB_B, MAR = date(2024, 2, 6), date(2024, 2, 8), date(2024, 3, 5)
FEB_PARTIAL = date(2024, 2, 7)          # too few bars: excluded from replay
FEB_ABSENT = date(2024, 2, 9)           # not in the store at all
SELL = date(2024, 2, 13)                # rallies to 11:00, sells off to 14:00, then flat
RISE = date(2024, 2, 15)                # a steady rally: next to no drawdown all day
TICK = 0.05
B345, B150, B90 = 0, 2, 3               # tau buckets whose centres are 345, 150 and 90 minutes


def _tables() -> PricingTables:
    """A flat smile (f = 1): the model IV is the ATM IV at every strike."""
    return PricingTables(f=np.ones((N_TAU, N_Z)), f_sweeps=np.full(N_TAU, 50),
                         g=np.ones(len(G_TAU)), hs=np.tile(np.linspace(0.05, 0.6, N_MID), (N_TAU, 1)),
                         atm_vix1d_ratio=1.0)


def _stamps(day: date, end: time = time(16, 0)) -> list[datetime]:
    t, stop, out = datetime.combine(day, time(9, 31)), datetime.combine(day, end), []
    while t <= stop:
        out.append(t)
        t += timedelta(minutes=1)
    return out


def _write(path, stamps, close):
    pd.DataFrame({"ts": [s.strftime("%Y-%m-%d %H:%M:%S") for s in stamps], "open": close,
                  "high": close + 0.5, "low": close - 0.5, "close": close}).to_csv(path, index=False)


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    """Three complete invented days (two in February, one in March), one partial day and a
    selloff day."""
    tmp = tmp_path_factory.mktemp("fillcal_store")
    root = tmp / "history"
    for i, (day, end) in enumerate(((FEB_A, time(16, 0)), (FEB_B, time(16, 0)),
                                    (MAR, time(16, 0)), (FEB_PARTIAL, time(10, 0)))):
        st = _stamps(day, end)
        n = len(st)
        spx = 4100.0 + 25.0 * i + 6.0 * np.sin(np.linspace(0.0, 4.0, n))
        vix1d = 13.0 + i + 2.0 * np.cos(np.linspace(0.0, 2.0, n))
        _write(tmp / f"spx_{day}.csv", st, spx)
        _write(tmp / f"vix1d_{day}.csv", st, vix1d)
        history.import_csvs([str(tmp / f"spx_{day}.csv")], "SPX", root=root, label="close")
        history.import_csvs([str(tmp / f"vix1d_{day}.csv")], "VIX1D", root=root, label="close")
    st = _stamps(SELL)
    n = len(st)
    spx = np.interp(np.arange(n), [0, 89, 269, n - 1], [4100.0, 4130.0, 3990.0, 3992.0])
    _write(tmp / "spx_sell.csv", st, spx)
    _write(tmp / "vix1d_sell.csv", st, np.full(n, 15.0))
    history.import_csvs([str(tmp / "spx_sell.csv")], "SPX", root=root, label="close")
    history.import_csvs([str(tmp / "vix1d_sell.csv")], "VIX1D", root=root, label="close")
    st = _stamps(RISE)
    n = len(st)
    _write(tmp / "spx_rise.csv", st, np.linspace(4100.0, 4140.0, n))
    _write(tmp / "vix1d_rise.csv", st, np.full(n, 15.0))
    history.import_csvs([str(tmp / "spx_rise.csv")], "SPX", root=root, label="close")
    history.import_csvs([str(tmp / "vix1d_rise.csv")], "VIX1D", root=root, label="close")
    return root


def _skew(level: float = 0.0, slope: float = 0.0) -> SkewCorrection:
    return SkewCorrection(tau_centers=np.asarray(TAU_CENTERS, dtype=float),
                          level=np.full(N_TAU, float(level)), slope=np.full(N_TAU, float(slope)))


def _src(bars, skew=None, beta: float = 0.0) -> HistoricalModelSource:
    return HistoricalModelSource(bars, _tables(), skew=skew, stress_beta=beta,
                                 stress_var="dd_high")


def _bar(bars, when: datetime) -> int:
    """The bar containing ``when``: the first close label at or after it, rounded up."""
    ceil = pd.Timestamp(when).ceil("min").to_datetime64().astype("datetime64[m]")
    return int(np.searchsorted(bars.ts, ceil, side="left"))


def _row(**kw) -> dict:
    row = {"entry_ts": None, "expiry": None, "right": "P", "k_short": 0.0, "k_long": 0.0,
           "qty": 1.0, "credit": 0.0, "exit_ts": None, "exit_kind": "expired",
           "exit_debit": 0.0, "open_comm": 1.3, "close_comm": 0.0,
           "same_second_close": False, "rolled": False}
    row.update(kw)
    if row["expiry"] is None:
        row["expiry"] = row["entry_ts"].date()
    if row["exit_ts"] is None:
        row["exit_ts"] = datetime.combine(row["expiry"], time(16, 0))
    return row


def _frame(rows) -> pd.DataFrame:
    df = pd.DataFrame(rows, columns=list(FILLS_COLUMNS))
    df["entry_ts"] = pd.to_datetime(df["entry_ts"])
    df["exit_ts"] = pd.to_datetime(df["exit_ts"])
    return df


def _strike(src, t: int, spot: float, z: float) -> float:
    return spot * math.exp(z * src.atm(t) * math.sqrt(float(src.t_cal[t])))


def _planted_rows(store, day, n, skew=None, beta=0.0, start=time(11, 30), step_s=7,
                  zs=(-1.5,), widths=(10.0,), **kw):
    """n put-spread entries whose credits are the model mid under the planted ``skew`` and
    stress weight ``beta``; entry i is at ``start`` + step_s * i + 3 seconds, its short at
    z = zs[i % len(zs)] on the bar containing it, its width widths[i % len(widths)]."""
    bars = history.load_day(day, root=store)
    src = _src(bars, skew, beta)
    rows = []
    for i in range(n):
        when = datetime.combine(day, start) + timedelta(seconds=step_s * i + 3)
        t = _bar(bars, when)
        spot = float(bars.close[t])
        ks = _strike(src, t, spot, zs[i % len(zs)])
        kl = ks - widths[i % len(widths)]
        m = src.mark(t, spot, np.array([ks, kl]))
        rows.append(_row(entry_ts=when, k_short=ks, k_long=kl, credit=float(m[0] - m[1]), **kw))
    return rows


def _iv_gaps(store, cal, rows, planted=None, beta=0.0) -> np.ndarray:
    """(n, 2): log(fitted IV / planted IV) of each row's short and long leg at its entry bar,
    the fitted IV with the calibration's skew, beta and gamma."""
    out = []
    for r in rows:
        bars = history.load_day(r["entry_ts"].date(), root=store)
        fit = HistoricalModelSource(bars, _tables(), skew=cal.skew, stress_beta=cal.stress["beta"],
                                    stress_gamma=cal.stress["gamma"], stress_var="dd_high")
        true = _src(bars, planted, beta)
        t = _bar(bars, r["entry_ts"])
        ks = np.array([r["k_short"], r["k_long"]])
        out.append(np.log(fit.iv_cal(t, float(bars.close[t]), ks)
                          / true.iv_cal(t, float(bars.close[t]), ks)))
    return np.array(out)


ZS = tuple(np.linspace(-4.0, -1.0, 7))
WIDTHS = (5.0, 10.0, 15.0, 25.0)


# ------------------------------------------------------------------------------ the skew fit

def test_per_leg_fit_recovers_planted_skew(store):
    """Entries priced with a planted level 0.1 and slope 0.08 in two tau buckets (at their
    centres, 345 and 150 minutes) are recovered where the strikes are: the fitted IV of each
    leg matches the planted one. (Level is the correction at z = 0, outside the traded
    strikes; the ridge splits the fitted correction between level and slope toward the
    smaller pair, so the two are not recovered one by one.) Buckets nothing touches sit on
    the level curve with no slope."""
    planted = _skew(0.1, 0.08)
    rows = []
    for day in (FEB_A, FEB_B):
        for start in (time(10, 14, 0), time(13, 29, 0)):        # bars 10:15 and 13:30
            rows += _planted_rows(store, day, 200, planted, start=start, step_s=0.25, zs=ZS,
                                  widths=WIDTHS)
    cal = fillcal.fit(_frame(rows), history_root=store, tables=_tables())
    sk = cal.skew
    gaps = _iv_gaps(store, cal, rows, planted)
    assert np.median(np.abs(gaps[:, 0])) < 0.03                # short legs
    assert np.median(np.abs(gaps[:, 1])) < 0.03                # long legs
    for b in (B345, B150):
        assert sk.slope[b] > 0.03                              # the planted tilt's sign
    curve = cal.provenance["level_curve"]
    on_curve = curve["a"] + curve["b"] * np.log(np.asarray(TAU_CENTERS) / 60.0)
    for b in (1, 3, 4, 5, 6):            # no sample weighs on them: the curve, no wiggle
        assert sk.level[b] == pytest.approx(on_curve[b], abs=1e-6)
        assert abs(sk.slope[b]) < 1e-6 and abs(curve["dev"][b]) < 1e-6
    # the level curve (lambda 1) carries the common level, so beta no longer stands in for
    # it; gamma (lambda 1 against a slope's 20) still stands in for part of the planted tilt
    # on calm-day stress. The leg IVs above (which include both) are what the data identify
    assert cal.stress["beta"] < 0.03 and abs(cal.stress["gamma"]) < 0.15
    for b in (B345, B150):
        assert sk.level[b] > 0.07                              # planted 0.1, near it
    p = cal.provenance
    assert p["rows"] == 800                                    # n large: ridge shrink ~5%
    assert p["skew_n_entries"][B345] == 400 and p["skew_n_entries"][B150] == 400
    assert sum(p["skew_n_exits"]) == 0
    assert p["skew_lambda"] == 20.0 and p["beta_lambda"] == 1.0 and p["gamma_lambda"] == 1.0
    assert p["cost_after"] < p["cost_before"]
    assert p["skew_level"] == pytest.approx(list(sk.level)) and len(p["skew_slope"]) == N_TAU


def test_shrinkage_keeps_sparse_entries_near_zero(store):
    """The analogue of the old sparse-cell test: 200 entries at no correction pin their
    bucket, so two entries planted at 0.5 in the same bucket barely move it."""
    flat = []
    for day in (FEB_A, FEB_B):
        flat += _planted_rows(store, day, 100, None, start=time(13, 29, 0), step_s=0.5, zs=ZS,
                              widths=WIDTHS)
    rows = _planted_rows(store, FEB_A, 2, _skew(0.5), start=time(13, 29, 55), step_s=1,
                         zs=(-2.0, -1.0), widths=(10.0, 20.0))
    cal = fillcal.fit(_frame(flat + rows), history_root=store, tables=_tables())
    assert cal.provenance["skew_n_entries"][B150] == 202
    assert 0.0 < cal.skew.level[B150] < 0.05
    assert abs(cal.skew.slope[B150]) < 0.05


# the bars whose tau is (nearly) each bucket centre: 345, 240, 150, 90, 45, 23, 8 minutes
CENTRE_STARTS = (time(10, 14), time(11, 59), time(13, 29), time(14, 29), time(15, 14),
                 time(15, 36), time(15, 51))
NEAR = (-2.5, -2.0, -1.5, -1.0, -0.5)                  # strikes the last hour still prices


def test_level_curve_absorbs_common_offset(store):
    """Entries at a flat +0.2 with next to no drawdown in every bucket: the time-of-day curve
    (lambda 1) carries the common level, so every bucket fits near 0.2 and beta (which could
    stand in for a level only through the drawdown) stays near 0."""
    rows = []
    for start in CENTRE_STARTS:
        rows += _planted_rows(store, RISE, 30, _skew(0.2), start=start, step_s=1, zs=NEAR,
                              widths=WIDTHS)
    cal = fillcal.fit(_frame(rows), history_root=store, tables=_tables())
    assert cal.provenance["skew_n_entries"] == [30] * N_TAU
    assert np.allclose(cal.skew.level, 0.2, atol=0.03)
    assert cal.stress["beta"] < 0.03
    curve = cal.provenance["level_curve"]
    assert curve["a"] == pytest.approx(0.2, abs=0.03) and abs(curve["b"]) < 0.03
    assert curve["lambda"] == 1.0 and curve["dev_lambda"] == 20.0


def test_sparse_bucket_is_shrunk_toward_the_curve(store):
    """lambda = 20 on each bucket's deviation from the curve and on each slope. Two entries
    alone in a bucket at 0.5, among three well-sampled buckets at 0.1, fit near the curve
    (about 0.1), not near their own 0.5. Residuals are in IV units."""
    rows = []
    for start in CENTRE_STARTS[2:5]:                                # 150, 90, 45 minutes
        for day in (FEB_A, FEB_B):
            rows += _planted_rows(store, day, 30, _skew(0.1), start=start, step_s=1, zs=NEAR,
                                  widths=WIDTHS)
    rows += _planted_rows(store, FEB_A, 2, _skew(0.5), start=time(10, 14, 0), step_s=1,
                          zs=(-2.0, -1.0), widths=(10.0, 20.0))
    cal = fillcal.fit(_frame(rows), history_root=store, tables=_tables(), stress_beta=0.0,
                      stress_gamma=0.0)
    p = cal.provenance
    assert p["skew_lambda"] == 20.0
    curve = p["level_curve"]
    on_curve = curve["a"] + curve["b"] * math.log(TAU_CENTERS[B345] / 60.0)
    assert cal.skew.level[B345] < 0.2                          # planted 0.5: near the curve
    assert abs(cal.skew.level[B345] - on_curve) < 0.1          # the deviation is shrunk
    for b in (2, 3, 4):
        assert cal.skew.level[b] == pytest.approx(0.1, abs=0.03)
    assert p["resid_units"] == "log IV" and p["sensitivity_floor"] == 0.5
    sens = p["sensitivity_median"]
    assert sens["entries"] > 1.0 and sens["exits"] is None    # OTM spreads: > 1x IV


def test_ridge_stays_quadratic_under_the_robust_loss(store):
    """The robust loss applies to the data rows only: the ridge rows stay quadratic. 40
    consistent entries at a flat +0.30 in one bucket are shrunk, not overshot, and every
    leg keeps the planted sign. A soft_l1 ridge acts like L1 past |p| ~ 0.02 and let the
    fit push the long legs about 0.17 above the planted IV (median)."""
    rows = []
    for day in (FEB_A, FEB_B):
        rows += _planted_rows(store, day, 20, _skew(0.3), start=time(13, 29, 0), step_s=1,
                              zs=ZS, widths=WIDTHS)
    cal = fillcal.fit(_frame(rows), history_root=store, tables=_tables(), stress_beta=0.0,
                      stress_gamma=0.0)
    gaps = _iv_gaps(store, cal, rows, _skew(0.3))              # fitted - planted, log IV
    assert np.median(gaps[:, 0]) <= 0.0                        # shorts: shrunk, not overshot
    assert np.median(gaps[:, 1]) <= 0.01                       # longs: at the planted IV
    shift = gaps + 0.3                                         # fitted - no correction
    assert np.all(shift > 0.0)                                 # every leg keeps the sign
    assert cal.skew.level[B150] > 0.0
    # the reported cost is soft_l1 on the data rows plus the quadratic ridge
    p = cal.provenance
    assert p["cost_after"] < p["cost_before"]


def test_negative_fixed_beta_is_rejected(store):
    rows = _planted_rows(store, FEB_A, 3, _skew(0.1))
    with pytest.raises(ValueError):
        fillcal.fit(_frame(rows), history_root=store, tables=_tables(), stress_beta=-0.1)


def test_exit_residuals_pull_the_fit(store):
    """Truth: no skew correction, stress beta 0.15. Calm entries cannot see beta. A sample of
    stop exits after a selloff (their entries stamped before the open, so only the exits
    enter the fit), priced at the planted mid, pulls beta to it without moving the skew of
    the bucket the calm entries pin."""
    rows = []
    for i in range(2):
        rows += _planted_rows(store, RISE, 40, None, 0.15, start=time(14, 10, 20 * i + 1),
                              step_s=60, zs=ZS, widths=WIDTHS)
    bars = history.load_day(SELL, root=store)
    truth = _src(bars, None, 0.15)
    stops = []
    for i in range(30):
        entry = datetime.combine(SELL, time(9, 0)) + timedelta(seconds=5 * i + 1)
        exit_ = datetime.combine(SELL, time(14, 10)) + timedelta(seconds=60 * i + 7)
        tx = _bar(bars, exit_)
        sx = float(bars.close[tx])
        ks = _strike(truth, tx, sx, ZS[i % len(ZS)] / 2.0)
        kl = ks - WIDTHS[i % len(WIDTHS)]
        mx = truth.mark(tx, sx, np.array([ks, kl]))
        stops.append(_row(entry_ts=entry, k_short=ks, k_long=kl, credit=0.05,
                          exit_kind="early_close", exit_ts=exit_,
                          exit_debit=float(mx[0] - mx[1]), close_comm=1.3,
                          same_second_close=True))
    assert min(s["exit_debit"] for s in stops) > 0.05           # stops: closed at a loss
    assert truth.stress[_bar(bars, datetime.combine(SELL, time(14, 30)))] > 3.0
    held = [dict(s, exit_kind="expired") for s in stops]       # the same tries, no stop exit
    without = fillcal.fit(_frame(rows + held), history_root=store, tables=_tables())
    with_exits = fillcal.fit(_frame(rows + stops), history_root=store, tables=_tables())
    for cal in (without, with_exits):
        assert cal.provenance["rows"] == 80
        assert cal.provenance["skipped_by_reason"] == {"outside_session": 30}
    assert without.provenance["stress_n_exits"] == 0
    assert with_exits.provenance["stress_n_exits"] == 30
    assert sum(with_exits.provenance["skew_n_exits"]) == 30
    assert without.stress["beta"] < 0.05
    assert with_exits.stress["beta"] == pytest.approx(0.15, abs=0.03)
    assert abs(with_exits.stress["gamma"]) < 0.02              # no planted stress slope
    for cal in (without, with_exits):                          # the calm entries' bucket
        assert abs(cal.skew.level[B90]) < 0.02 and abs(cal.skew.slope[B90]) < 0.02
    ra = with_exits.provenance["resid_median_abs"]["exits"]
    assert ra[1] < 0.1 * ra[0]                                 # the exits are now priced
    assert with_exits.stress["n"] == 80 + 30
    assert not with_exits.provenance["stress_fixed"]


def _stops_after_selloff(store, truth_beta, truth_gamma, n=40):
    """n stop exits on the selloff day after 14:10, priced at the planted mid (entries
    stamped before the open, so only the exits enter the fit)."""
    bars = history.load_day(SELL, root=store)
    truth = HistoricalModelSource(bars, _tables(), stress_beta=truth_beta,
                                  stress_gamma=truth_gamma, stress_var="dd_high")
    stops = []
    for i in range(n):
        entry = datetime.combine(SELL, time(9, 0)) + timedelta(seconds=5 * i + 1)
        exit_ = datetime.combine(SELL, time(14, 10)) + timedelta(seconds=60 * i + 7)
        tx = _bar(bars, exit_)
        sx = float(bars.close[tx])
        ks = _strike(truth, tx, sx, ZS[i % len(ZS)] / 2.0)
        kl = ks - WIDTHS[i % len(WIDTHS)]
        mx = truth.mark(tx, sx, np.array([ks, kl]))
        stops.append(_row(entry_ts=entry, k_short=ks, k_long=kl, credit=0.01,
                          exit_kind="early_close", exit_ts=exit_,
                          exit_debit=float(mx[0] - mx[1]), close_comm=1.3,
                          same_second_close=True))
    assert min(s["exit_debit"] for s in stops) > 0.01
    return stops


def test_stress_slope_recovered(store):
    """Truth: no static skew correction, beta 0.15 and a stress skew slope gamma 0.1. Calm
    entries pin the static skew; stop exits after a selloff identify beta and gamma."""
    rows = []
    for i in range(2):
        rows += _planted_rows(store, RISE, 40, None, 0.15, start=time(14, 10, 20 * i + 1),
                              step_s=60, zs=ZS, widths=WIDTHS)
    stops = _stops_after_selloff(store, 0.15, 0.1)
    cal = fillcal.fit(_frame(rows + stops), history_root=store, tables=_tables())
    assert cal.stress["gamma"] == pytest.approx(0.1, abs=0.03)
    assert cal.stress["beta"] == pytest.approx(0.15, abs=0.03)
    assert abs(cal.skew.level[B90]) < 0.03 and abs(cal.skew.slope[B90]) < 0.03
    assert not cal.provenance["stress_gamma_fixed"]
    assert cal.provenance["stress_fitted_gamma"] == cal.stress["gamma"]
    fixed = fillcal.fit(_frame(rows + stops), history_root=store, tables=_tables(),
                        stress_gamma=0.0)
    assert fixed.stress["gamma"] == 0.0 and fixed.provenance["stress_gamma_fixed"]
    assert fixed.provenance["cost_after"] > cal.provenance["cost_after"]


def test_stress_beta_is_clipped_at_zero(store):
    """Fills cheaper after a selloff than the model would fit a negative beta: held at 0."""
    rows = _planted_rows(store, SELL, 30, None, -0.1, start=time(13, 30), step_s=60, zs=ZS,
                         widths=WIDTHS)
    cal = fillcal.fit(_frame(rows), history_root=store, tables=_tables())
    assert cal.stress["beta"] == pytest.approx(0.0, abs=1e-9)
    assert cal.stress["beta"] >= 0.0
    assert cal.provenance["stress_fitted_beta"] == cal.stress["beta"]


def test_fixed_beta_is_not_fitted(store):
    rows = _planted_rows(store, FEB_A, 20, _skew(0.1), start=time(13, 29, 0), step_s=1,
                         zs=ZS, widths=WIDTHS)
    cal = fillcal.fit(_frame(rows), history_root=store, tables=_tables(), stress_beta=0.07)
    assert cal.stress["beta"] == 0.07 and cal.provenance["stress_fixed"]


def test_fit_sample_skips_and_dedupes(store):
    good = _planted_rows(store, FEB_A, 3, _skew(0.15))
    # A try that exits in two pieces repeats its entry: it counts once.
    piece = dict(good[0], qty=0.5, open_comm=0.65)
    rows = good + [piece]
    call = _planted_rows(store, FEB_A, 1, _skew(0.15), start=time(12, 0))[0]
    rows.append(dict(call, right="C"))
    rows += [dict(r, expiry=FEB_B)
             for r in _planted_rows(store, FEB_A, 1, _skew(0.15), start=time(12, 30))]
    ghost = dict(good[1], entry_ts=datetime.combine(FEB_ABSENT, time(11, 30)), expiry=FEB_ABSENT)
    part = dict(good[2], entry_ts=datetime.combine(FEB_PARTIAL, time(9, 45)), expiry=FEB_PARTIAL)
    free = dict(_planted_rows(store, FEB_A, 1, start=time(12, 40))[0], credit=0.0)
    rows += [ghost, part, free]
    cal = fillcal.fit(_frame(rows), history_root=store, tables=_tables())
    p = cal.provenance
    assert p["rows"] == 3
    assert p["skipped_by_reason"] == {"call": 1, "not_0dte": 1, "day_missing": 1,
                                      "day_excluded": 1, "no_credit": 1}
    assert p["skipped"] == 5


# ------------------------------------------------------------------------------ slippage

def _model_mid(store, cal, row) -> float:
    """The model spread mid at the bar containing the exit, with the calibration's skew and
    stress term (what the engine adds the slippage to)."""
    bars = history.load_day(row["exit_ts"].date(), root=store)
    src = HistoricalModelSource(bars, _tables(), skew=cal.skew, stress_beta=cal.stress["beta"],
                                stress_var=cal.stress["var"], stress_gamma=cal.stress["gamma"])
    t = _bar(bars, row["exit_ts"])
    m = src.mark(t, float(bars.close[t]), np.array([row["k_short"], row["k_long"]], dtype=float))
    return float(m[0] - m[1])


def test_slippage_against_model_mid(store):
    bars = history.load_day(FEB_A, root=store)
    base = _planted_rows(store, FEB_A, 40, _skew(0.15), zs=ZS, widths=WIDTHS)
    stops = []
    for i, k in enumerate((1, 2, 3, 4, 10, 7, 7, 7, 7)):
        t = _bar(bars, datetime.combine(FEB_A, time(13, 0)))
        ks = round(float(bars.close[t]))                   # near the money at the exit
        stops.append(_row(entry_ts=datetime.combine(FEB_A, time(10, 0, 5 + i)), k_short=ks,
                          k_long=ks - 10.0, credit=0.30, exit_kind="early_close",
                          exit_ts=datetime.combine(FEB_A, time(13, 0, 10 + i)),
                          exit_debit=3.0 + k * TICK, close_comm=1.3, same_second_close=True))
    stops[5]["rolled"] = True                             # a roll, not a stop
    stops[6]["same_second_close"] = False                 # legs closed apart: not a price
    stops[7]["exit_kind"] = "expired"
    stops[8]["credit"] = 50.0                             # closed for less than the credit
    cal = fillcal.fit(_frame(base + stops), history_root=store, tables=_tables(),
                      stress_beta=0.1)
    assert cal.stress["beta"] == 0.1 and cal.provenance["stress_fixed"]
    # the slippage is measured over the FITTED model's mid (skew and stress applied)
    ticks = np.array([(s["exit_debit"] - _model_mid(store, cal, s)) / TICK for s in stops[:5]])
    s = cal.slippage_ticks
    assert s["n"] == 5
    assert s["median"] == pytest.approx(np.median(ticks), abs=1e-9)
    assert s["p25"] == pytest.approx(np.percentile(ticks, 25), abs=1e-9)
    assert s["p75"] == pytest.approx(np.percentile(ticks, 75), abs=1e-9)
    assert s["p90"] == pytest.approx(np.percentile(ticks, 90), abs=1e-9)


# ------------------------------------------------------------------------------ commissions

def test_commission_medians(tmp_path):
    d = datetime.combine(FEB_A, time(10, 0))
    rows = [
        # A: 2 spreads, both legs expire (no close commission)
        _row(entry_ts=d, k_short=4000, k_long=3990, qty=2, credit=0.4, open_comm=2.60),
        # B: 4 spreads split into a 1-lot early close and a 3-lot expiry (open pro rata)
        _row(entry_ts=d + timedelta(minutes=5), k_short=4010, k_long=4000, qty=1, credit=0.5,
             open_comm=0.70, exit_kind="early_close", close_comm=1.00, exit_debit=1.0,
             exit_ts=d + timedelta(hours=2)),
        _row(entry_ts=d + timedelta(minutes=5), k_short=4010, k_long=4000, qty=3, credit=0.5,
             open_comm=2.10),
        # C: a call spread closed early
        _row(entry_ts=d + timedelta(minutes=9), right="C", k_short=4200, k_long=4210, qty=1,
             credit=0.6, open_comm=1.40, exit_kind="early_close", close_comm=1.30,
             exit_debit=0.2, exit_ts=d + timedelta(hours=3)),
        # D: held-out month, absurd fees
        _row(entry_ts=datetime.combine(MAR, time(10, 0)), k_short=4000, k_long=3990, qty=1,
             credit=0.4, open_comm=50.0, exit_kind="early_close", close_comm=50.0,
             exit_debit=1.0, exit_ts=datetime.combine(MAR, time(12, 0))),
    ]
    cal = fillcal.fit(_frame(rows), history_root=tmp_path / "empty", tables=_tables())
    # opens per contract per leg: A 0.65, B (0.70 + 2.10) / (2 x 4) = 0.35, C 0.70
    assert cal.commission_open == pytest.approx(0.65)
    # closes: B 1.00 / 2 = 0.50, C 1.30 / 2 = 0.65
    assert cal.commission_close == pytest.approx(0.575)
    assert cal.provenance["commission_open_rows"] == 3
    assert cal.provenance["commission_close_rows"] == 2


# ------------------------------------------------------------------------------ holdout

def test_holdout_excludes_odd_months(store):
    feb = _planted_rows(store, FEB_A, 30, _skew(0.15), start=time(13, 29, 0), step_s=1, zs=ZS,
                        widths=WIDTHS)
    mar = _planted_rows(store, MAR, 30, _skew(0.5), start=time(13, 29, 0), step_s=1, zs=ZS,
                        widths=WIDTHS)
    cal = fillcal.fit(_frame(feb + mar), history_root=store, tables=_tables(), stress_beta=0.0)
    # 30 entries: the quadratic ridge (lambda 20) shrinks like the old sum / (n + 20), so the
    # short legs' shift sits between 0.15 x 30 / 50 (less 0.03) and the planted 0.15
    odd = np.median(_iv_gaps(store, cal, feb)[:, 0])             # vs no correction
    assert 0.15 * 30 / 50 - 0.03 < odd < 0.15
    p = cal.provenance
    assert p["split"] == "odd-months" and p["rows"] == 30
    assert p["train_months"] == ["2024-02"] and p["holdout_months"] == ["2024-03"]
    assert p["skipped_by_reason"] == {"holdout": 30}

    every = fillcal.fit(_frame(feb + mar), history_root=store, tables=_tables(), holdout="none",
                        stress_beta=0.0)
    assert every.provenance["rows"] == 60
    shift = np.median(_iv_gaps(store, every, feb + mar)[:, 0])    # vs no correction
    assert odd + 0.03 < shift < 0.5                            # March (0.5) now pulls it up
    assert every.provenance["split"] == "none"
    assert every.provenance["holdout_months"] == []
    with pytest.raises(ValueError):
        fillcal.fit(_frame(feb), history_root=store, tables=_tables(), holdout="even-days")


# ------------------------------------------------------------------------------ persistence

def test_roundtrip_json(store, tmp_path, caplog):
    rows = _planted_rows(store, FEB_A, 25, _skew(0.15), zs=ZS, widths=WIDTHS)
    cal = fillcal.fit(_frame(rows), history_root=store, tables=_tables())
    assert math.isnan(cal.slippage_ticks["median"]) and cal.slippage_ticks["n"] == 0
    out = tmp_path / "fills" / "fill_calibration.json"
    fillcal.save_calibration(cal, out)
    raw = json.loads(out.read_text(encoding="utf-8"))
    assert raw["version"] == 3 and "c_table" not in raw
    assert raw["stress"] == {"var": "dd_high", "beta": cal.stress["beta"],
                             "gamma": cal.stress["gamma"], "n": cal.stress["n"]}
    assert raw["slippage_ticks"]["median"] is None              # NaN is stored as null
    back = fillcal.load_calibration(out)
    assert isinstance(back, fillcal.FillCalibration)
    for name in ("tau_centers", "level", "slope"):
        assert np.array_equal(getattr(back.skew, name), getattr(cal.skew, name))
    assert back.skew.z_lo == cal.skew.z_lo and back.skew.z_hi == cal.skew.z_hi
    assert back.commission_open == cal.commission_open
    assert math.isnan(back.commission_close) and math.isnan(cal.commission_close)  # no closes
    assert math.isnan(back.slippage_ticks["median"]) and back.slippage_ticks["n"] == 0
    assert back.stress == cal.stress
    assert back.provenance == json.loads(json.dumps(fillcal._plain(cal.provenance)))

    assert fillcal.load_calibration(tmp_path / "absent.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    neg = tmp_path / "neg.json"
    neg.write_text(json.dumps(dict(raw, stress={"var": "dd_high", "beta": -0.1, "gamma": 0.0,
                                                "n": 5})), encoding="utf-8")
    nog = tmp_path / "nogamma.json"
    nog.write_text(json.dumps(dict(raw, stress={"var": "dd_high", "beta": 0.1, "gamma": None,
                                                "n": 5})), encoding="utf-8")
    short = tmp_path / "short.json"
    short.write_text(json.dumps(dict(raw, skew=dict(raw["skew"], level=[0.0] * 3))),
                     encoding="utf-8")
    nan = tmp_path / "nan.json"
    nan.write_text(json.dumps(dict(raw, skew=dict(raw["skew"], slope=[None] * N_TAU))),
                   encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=fillcal.__name__):
        assert fillcal.load_calibration(bad) is None
        assert fillcal.load_calibration(neg) is None
        assert fillcal.load_calibration(nog) is None
        assert fillcal.load_calibration(short) is None
        assert fillcal.load_calibration(nan) is None
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 5


def test_v2_calibration_rejected(store, tmp_path, caplog):
    """A version-2 file (the flat-IV c table) is rejected with a warning: rebuild it."""
    cal = fillcal.fit(_frame(_planted_rows(store, FEB_A, 5, _skew(0.1))), history_root=store,
                      tables=_tables())
    out = fillcal.save_calibration(cal, tmp_path / "v3.json")
    raw = json.loads(out.read_text(encoding="utf-8"))
    v2 = {k: v for k, v in raw.items() if k != "skew"}
    v2.update(version=2, c_table={"z_grid": [-1.0, 0.0], "tau_centers": [345.0],
                                  "log_c": [[0.0, 0.0]], "counts": [[0, 0]]})
    old = tmp_path / "v2.json"
    old.write_text(json.dumps(v2), encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=fillcal.__name__):
        assert fillcal.load_calibration(old) is None
        assert fillcal.load_calibration(tmp_path / "v3.json") is not None
    warned = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warned) == 1 and "version" in warned[0].getMessage()


def test_default_path_is_read_at_call_time(store, tmp_path, monkeypatch):
    cal = fillcal.fit(_frame(_planted_rows(store, FEB_A, 3, _skew(0.15))), history_root=store,
                      tables=_tables())
    target = tmp_path / "cal.json"
    fillcal.save_calibration(cal, target)
    monkeypatch.setattr(fillcal, "FILL_CALIBRATION_PATH", target)
    assert fillcal.load_calibration(fillcal.FILL_CALIBRATION_PATH) is not None


# ------------------------------------------------------------------------------ CLI

def test_build_cli_end_to_end(tmp_path, monkeypatch):
    from tests.ledger_activity_fixture import write_activity_statement
    from spx_trade_desk.tradelog.io.load_activity_statement import (load_activity_trades,
                                                                     load_cash_settlements,
                                                                     spread_tries)
    stmt = write_activity_statement(tmp_path)
    root = tmp_path / "history"
    for i, day in enumerate((date(2030, 6, 3), date(2030, 6, 4))):
        st = _stamps(day)
        n = len(st)
        _write(tmp_path / f"spx{i}.csv", st, 5060.0 - 55.0 * i + 3.0 * np.sin(np.arange(n) / 40))
        _write(tmp_path / f"vix{i}.csv", st, np.full(n, 15.0))
        history.import_csvs([str(tmp_path / f"spx{i}.csv")], "SPX", root=root, label="close")
        history.import_csvs([str(tmp_path / f"vix{i}.csv")], "VIX1D", root=root, label="close")
    monkeypatch.setattr(history, "HISTORY_DIR", root)
    out = tmp_path / "out" / "fill_calibration.json"
    assert fillcal.main(["build", "--statement", str(stmt), "--out", str(out)]) == 0
    cal = fillcal.load_calibration(out)
    assert cal is not None
    fills = spread_tries(load_activity_trades(stmt), load_cash_settlements(stmt))
    entries = fills.drop_duplicates(["entry_ts", "right", "k_short", "k_long"])
    p = cal.provenance
    assert p["rows"] >= 1
    assert p["rows"] + p["skipped"] == len(entries)
    assert p["skipped_by_reason"].get("call", 0) == int((entries["right"] == "C").sum())
    assert math.isfinite(cal.commission_open) and cal.commission_open > 0
