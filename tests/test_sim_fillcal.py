"""Fill calibration: skew correction c(z, tau), exit slippage and commissions (invented data).

Every bar, strike, credit and commission here is made up. The history store is written to
``tmp_path``; the fills are planted from a known c so the fit can be checked against it.
"""
import json
import logging
import math
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd
import pytest

from spx_trade_desk.sim import fillcal, history
from spx_trade_desk.sim.historical_source import CTable, HistoricalModelSource
from spx_trade_desk.sim.pricing_tables import (G_TAU, N_MID, N_TAU, N_Z, TAU_CENTERS, Z_GRID,
                                               PricingTables, tau_bucket)
from spx_trade_desk.tradelog.io.load_activity_statement import FILLS_COLUMNS

FEB_A, FEB_B, MAR = date(2024, 2, 6), date(2024, 2, 8), date(2024, 3, 5)
FEB_PARTIAL = date(2024, 2, 7)          # too few bars: excluded from replay
FEB_ABSENT = date(2024, 2, 9)           # not in the store at all
SELL = date(2024, 2, 13)                # rallies to 11:00, sells off to 14:00, then flat
TICK = 0.05
Z_NODE = 18                             # Z_GRID[18] == -1.5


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
    return root


def _planted(log_c: float) -> CTable:
    return CTable(z_grid=np.asarray(Z_GRID), tau_centers=np.asarray(TAU_CENTERS),
                  log_c=np.full((N_TAU, N_Z), log_c), counts=np.zeros((N_TAU, N_Z)))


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


def _planted_rows(store, day, n, log_c, z=-1.5, start=time(11, 30), width=10.0, **kw):
    """n put-spread entries whose credits are the model mid with c = exp(log_c), the short
    strike placed at ``z`` on the bar containing each entry second."""
    bars = history.load_day(day, root=store)
    src = HistoricalModelSource(bars, _tables(), _planted(log_c))
    rows = []
    for i in range(n):
        when = datetime.combine(day, start) + timedelta(seconds=7 * i + 3)
        t = _bar(bars, when)
        spot = float(bars.close[t])
        sw = src.atm(t) * math.sqrt(float(src.t_cal[t]))
        ks = spot * math.exp(z * sw)
        marks = src.mark(t, spot, np.array([ks, ks - width]))
        rows.append(_row(entry_ts=when, k_short=ks, k_long=ks - width,
                         credit=float(marks[0] - marks[1]), **kw))
    return rows


def _cell(when: datetime, bars) -> tuple:
    t = _bar(bars, when)
    tau = (np.datetime64(datetime.combine(bars.day, bars.session_close), "m") - bars.ts[t])
    return int(tau_bucket(tau.astype(float))), Z_NODE


# ------------------------------------------------------------------------------ the c fit

def _two_stage(cells: dict) -> tuple:
    """Expected (cell values, level) for one bucket: {z node: (sum log c, n)}."""
    total = sum(v[0] for v in cells.values())
    n_b = sum(v[1] for v in cells.values())
    level = total / (n_b + 20)
    return {j: level + (sm - n * level) / (n + 20) for j, (sm, n) in cells.items()}, level


def test_shrinkage_keeps_sparse_cell_near_one(store):
    # The bucket's level is pinned near 0 by 200 entries at c = 1 in another z cell, so the
    # two sparse entries at log c 0.5 only move their own cell a little.
    flat = _planted_rows(store, FEB_A, 200, 0.0, z=-3.0)
    rows = _planted_rows(store, FEB_A, 2, 0.5)
    cal = fillcal.fit(_frame(flat + rows), history_root=store, tables=_tables(), stress_beta=0.0)
    bars = history.load_day(FEB_A, root=store)
    b, j = _cell(rows[0]["entry_ts"], bars)
    assert _cell(flat[-1]["entry_ts"], bars)[0] == b
    j0 = Z_NODE - 6                                          # Z_GRID[12] == -3.0
    lc = cal.c_table.log_c
    assert cal.c_table.counts[b, j] == 2 and cal.c_table.counts[b, j0] == 200
    want, level = _two_stage({j: (1.0, 2), j0: (0.0, 200)})
    assert lc[b, j] == pytest.approx(want[j], abs=1e-6)
    assert 0.0 < lc[b, j] < 0.05
    assert lc[b, j0] == pytest.approx(want[j0], abs=1e-6)
    empty = [k for k in range(N_Z) if k not in (j, j0)]
    assert np.allclose(lc[b, empty], level, atol=1e-9)       # empty cells take the level
    others = [k for k in range(N_TAU) if k != b]
    assert np.all(lc[others] == 0.0)                         # empty buckets: c = 1


def test_level_recovered_per_tau_bucket(store):
    zs = np.linspace(-4.0, -0.5, 20)                         # spread over 15 z cells
    rows = []
    for i, z in enumerate(zs):
        rows += _planted_rows(store, FEB_A if i % 2 else FEB_B, 10, 0.3, z=float(z),
                              start=time(11, 30, i))
    cal = fillcal.fit(_frame(rows), history_root=store, tables=_tables(), stress_beta=0.0)
    b = _cell(rows[0]["entry_ts"], history.load_day(FEB_B, root=store))[0]
    assert {_cell(r["entry_ts"], history.load_day(r["entry_ts"].date(), root=store))[0]
            for r in rows} == {b}
    counts = cal.c_table.counts[b]
    assert counts.sum() == 200 and (counts > 0).sum() >= 10 and (counts == 0).sum() >= 10
    assert np.allclose(cal.c_table.log_c[b], 0.3, atol=0.03)  # every cell, empty ones too
    assert cal.provenance["tau_level_n"][b] == 200
    assert cal.provenance["tau_level_log_c"][b] == pytest.approx(60.0 / 220.0, abs=1e-6)


def test_recovers_planted_c(store):
    rows = (_planted_rows(store, FEB_A, 100, 0.15)
            + _planted_rows(store, FEB_B, 100, 0.15))
    cal = fillcal.fit(_frame(rows), history_root=store, tables=_tables(), stress_beta=0.0)
    b, j = _cell(rows[0]["entry_ts"], history.load_day(FEB_A, root=store))
    assert _cell(rows[-1]["entry_ts"], history.load_day(FEB_B, root=store)) == (b, j)
    assert cal.c_table.counts[b, j] == 200
    assert cal.c_table.log_c[b, j] == pytest.approx(0.15, abs=0.02)
    assert list(cal.c_table.z_grid) == list(Z_GRID)
    assert list(cal.c_table.tau_centers) == list(TAU_CENTERS)
    assert cal.provenance["rows"] == 200
    assert cal.provenance["from"] == FEB_A.isoformat()
    assert cal.provenance["to"] == FEB_B.isoformat()


def test_fit_sample_skips_and_dedupes(store):
    good = _planted_rows(store, FEB_A, 3, 0.15)
    # A try that exits in two pieces repeats its entry: it counts once.
    piece = dict(good[0], qty=0.5, open_comm=0.65)
    rows = good + [piece]
    call = _planted_rows(store, FEB_A, 1, 0.15, start=time(12, 0))[0]
    rows.append(dict(call, right="C"))
    rows += [dict(r, expiry=FEB_B)
             for r in _planted_rows(store, FEB_A, 1, 0.15, start=time(12, 30))]
    ghost = dict(good[1], entry_ts=datetime.combine(FEB_ABSENT, time(11, 30)), expiry=FEB_ABSENT)
    part = dict(good[2], entry_ts=datetime.combine(FEB_PARTIAL, time(9, 45)), expiry=FEB_PARTIAL)
    rows += [ghost, part]
    cal = fillcal.fit(_frame(rows), history_root=store, tables=_tables())
    p = cal.provenance
    assert p["rows"] == 3
    assert p["skipped_by_reason"] == {"call": 1, "not_0dte": 1, "day_missing": 1,
                                      "day_excluded": 1}
    assert p["skipped"] == 4


# ------------------------------------------------------------------------------ slippage

def _model_ask(store, cal, row) -> float:
    """The modeled spread ask at the bar containing the exit: mid + both half-spreads, with
    the calibration's c and stress term."""
    bars = history.load_day(row["exit_ts"].date(), root=store)
    src = HistoricalModelSource(bars, _tables(), cal.c_table, stress_beta=cal.stress["beta"],
                                stress_var=cal.stress["var"])
    t = _bar(bars, row["exit_ts"])
    q = src.quote(t, np.array([[float(bars.close[t])]]),
                  np.array([row["k_short"], row["k_long"]], dtype=float))
    return float(q.mid[0, 0] - q.mid[0, 1] + q.half_spread[0, 0] + q.half_spread[0, 1])


def test_slippage_net_of_half_spread(store):
    bars = history.load_day(FEB_A, root=store)
    base = _planted_rows(store, FEB_A, 40, 0.15)
    stops = []
    for i, k in enumerate((1, 2, 3, 4, 10, 7, 7, 7, 7)):
        t = _bar(bars, datetime.combine(FEB_A, time(13, 0)))
        ks = round(float(bars.close[t]))                   # near the money at the exit
        stops.append(_row(entry_ts=datetime.combine(FEB_A, time(10, 0, 5 + i)), k_short=ks,
                          k_long=ks - 10.0, credit=0.30, exit_kind="early_close",
                          exit_ts=datetime.combine(FEB_A, time(13, 0, 10 + i)),
                          close_comm=1.3, same_second_close=True))
    stops[5]["rolled"] = True                             # a roll, not a stop
    stops[6]["same_second_close"] = False                 # legs closed apart: not a price
    stops[7]["exit_kind"] = "expired"
    stops[8]["credit"] = 50.0                             # closed for less than the credit
    # A fixed stress weight: the c fit then depends on the entries only.
    first = fillcal.fit(_frame(base + stops), history_root=store, tables=_tables(),
                        stress_beta=0.1)
    asks = []
    for s, k in zip(stops, (1, 2, 3, 4, 10, 7, 7, 7, 7)):
        asks.append(_model_ask(store, first, s))
        s["exit_debit"] = asks[-1] + k * TICK
    stops[8]["exit_debit"] = 49.0
    cal = fillcal.fit(_frame(base + stops), history_root=store, tables=_tables(),
                      stress_beta=0.1)
    assert np.array_equal(cal.c_table.log_c, first.c_table.log_c)   # exits don't move c
    assert cal.stress["beta"] == 0.1 and cal.provenance["stress_fixed"]
    # the half-spreads are part of the modeled ask, not of the slippage
    bars_t = _bar(bars, stops[0]["exit_ts"])
    src = HistoricalModelSource(bars, _tables(), cal.c_table, stress_beta=0.1)
    mid = src.mark(bars_t, float(bars.close[bars_t]),
                   np.array([stops[0]["k_short"], stops[0]["k_long"]]))
    assert asks[0] - float(mid[0] - mid[1]) >= 2 * 0.025
    ticks = np.array([1, 2, 3, 4, 10], dtype=float)
    s = cal.slippage_ticks
    assert s["n"] == 5
    assert s["median"] == pytest.approx(3.0, abs=1e-6)
    assert s["p25"] == pytest.approx(np.percentile(ticks, 25), abs=1e-6)
    assert s["p75"] == pytest.approx(np.percentile(ticks, 75), abs=1e-6)
    assert s["p90"] == pytest.approx(np.percentile(ticks, 90), abs=1e-6)


# ------------------------------------------------------------------------------ stress term

def test_stress_beta_recovered(store):
    """Entries in the morning rally and stop exits after the selloff, all priced by a source
    with a planted beta of 0.15 on the drawdown (exits at the modeled ask)."""
    bars = history.load_day(SELL, root=store)
    planted = HistoricalModelSource(bars, _tables(), None, stress_beta=0.15, stress_var="dd_high")
    rows = []
    for i in range(60):                                   # calm entries, short at z = -2
        when = datetime.combine(SELL, time(9, 45)) + timedelta(seconds=60 * i + 3)
        t = _bar(bars, when)
        spot = float(bars.close[t])
        ks = spot * math.exp(-2.0 * planted.atm(t) * math.sqrt(float(planted.t_cal[t])))
        m = planted.mark(t, spot, np.array([ks, ks - 10.0]))
        rows.append(_row(entry_ts=when, k_short=ks, k_long=ks - 10.0, credit=float(m[0] - m[1])))
    for i in range(40):                                   # stops after the selloff
        entry = datetime.combine(SELL, time(10, 50)) + timedelta(seconds=5 * i + 1)
        exit_ = datetime.combine(SELL, time(13, 0)) + timedelta(seconds=90 * i + 7)
        te, tx = _bar(bars, entry), _bar(bars, exit_)
        sx = float(bars.close[tx])
        ks = sx * math.exp(-1.5 * planted.atm(tx) * math.sqrt(float(planted.t_cal[tx])))
        me = planted.mark(te, float(bars.close[te]), np.array([ks, ks - 10.0]))
        q = planted.quote(tx, np.array([[sx]]), np.array([ks, ks - 10.0]))
        ask = float(q.mid[0, 0] - q.mid[0, 1] + q.half_spread[0, 0] + q.half_spread[0, 1])
        rows.append(_row(entry_ts=entry, k_short=ks, k_long=ks - 10.0,
                         credit=float(me[0] - me[1]), exit_kind="early_close", exit_ts=exit_,
                         exit_debit=ask, close_comm=1.3, same_second_close=True))
    assert planted.stress[_bar(bars, datetime.combine(SELL, time(14, 0)))] > 3.0
    cal = fillcal.fit(_frame(rows), history_root=store, tables=_tables())
    assert cal.stress["var"] == "dd_high"
    assert cal.stress["beta"] == pytest.approx(0.15, abs=0.03)
    assert cal.provenance["stress_n_exits"] == 40
    assert cal.stress["n"] == cal.provenance["stress_n_entries"] + 40
    assert not cal.provenance["stress_fixed"]
    assert abs(cal.slippage_ticks["median"]) < 1.0       # the planted exits are at the ask
    # A plain model (beta 0) leaves the stop exits far above its ask.
    flat = fillcal.fit(_frame(rows), history_root=store, tables=_tables(), stress_beta=0.0)
    assert flat.slippage_ticks["median"] > 5.0


def test_stress_beta_is_clipped_at_zero(store):
    """Fills cheaper after a selloff than the model would fit a negative beta: clipped to 0."""
    bars = history.load_day(SELL, root=store)
    planted = HistoricalModelSource(bars, _tables(), None, stress_beta=-0.1)
    rows = []
    for i in range(30):
        when = datetime.combine(SELL, time(13, 30)) + timedelta(seconds=60 * i + 3)
        t = _bar(bars, when)
        spot = float(bars.close[t])
        ks = spot * math.exp(-2.0 * planted.atm(t) * math.sqrt(float(planted.t_cal[t])))
        m = planted.mark(t, spot, np.array([ks, ks - 10.0]))
        rows.append(_row(entry_ts=when, k_short=ks, k_long=ks - 10.0, credit=float(m[0] - m[1])))
    cal = fillcal.fit(_frame(rows), history_root=store, tables=_tables())
    assert cal.stress["beta"] == 0.0
    assert cal.provenance["stress_fitted_beta"] == 0.0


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
    feb = _planted_rows(store, FEB_A, 30, 0.15)
    mar = _planted_rows(store, MAR, 30, 0.5)
    b, j = _cell(feb[0]["entry_ts"], history.load_day(FEB_A, root=store))
    assert _cell(mar[0]["entry_ts"], history.load_day(MAR, root=store)) == (b, j)
    cal = fillcal.fit(_frame(feb + mar), history_root=store, tables=_tables(), stress_beta=0.0)
    assert cal.c_table.counts[b, j] == 30
    assert cal.c_table.log_c[b, j] == pytest.approx(_two_stage({j: (30 * 0.15, 30)})[0][j],
                                                    abs=1e-6)
    p = cal.provenance
    assert p["split"] == "odd-months"
    assert p["train_months"] == ["2024-02"] and p["holdout_months"] == ["2024-03"]
    assert p["skipped_by_reason"] == {"holdout": 30}

    every = fillcal.fit(_frame(feb + mar), history_root=store, tables=_tables(), holdout="none",
                        stress_beta=0.0)
    assert every.c_table.counts[b, j] == 60
    want = _two_stage({j: (30 * 0.15 + 30 * 0.5, 60)})[0][j]
    assert every.c_table.log_c[b, j] == pytest.approx(want, abs=1e-6)
    assert every.provenance["split"] == "none"
    assert every.provenance["holdout_months"] == []
    with pytest.raises(ValueError):
        fillcal.fit(_frame(feb), history_root=store, tables=_tables(), holdout="even-days")


# ------------------------------------------------------------------------------ persistence

def test_roundtrip_json(store, tmp_path, caplog):
    rows = _planted_rows(store, FEB_A, 25, 0.15)
    cal = fillcal.fit(_frame(rows), history_root=store, tables=_tables())
    assert math.isnan(cal.slippage_ticks["median"]) and cal.slippage_ticks["n"] == 0
    out = tmp_path / "fills" / "fill_calibration.json"
    fillcal.save_calibration(cal, out)
    raw = json.loads(out.read_text(encoding="utf-8"))
    assert raw["version"] == 2
    assert raw["stress"] == {"var": "dd_high", "beta": cal.stress["beta"], "n": cal.stress["n"]}
    assert raw["slippage_ticks"]["median"] is None              # NaN is stored as null
    back = fillcal.load_calibration(out)
    assert isinstance(back, fillcal.FillCalibration)
    assert np.array_equal(back.c_table.log_c, cal.c_table.log_c)
    assert np.array_equal(back.c_table.counts, cal.c_table.counts)
    assert np.array_equal(back.c_table.z_grid, cal.c_table.z_grid)
    assert np.array_equal(back.c_table.tau_centers, cal.c_table.tau_centers)
    assert back.commission_open == cal.commission_open
    assert math.isnan(back.commission_close) and math.isnan(cal.commission_close)  # no closes
    assert math.isnan(back.slippage_ticks["median"]) and back.slippage_ticks["n"] == 0
    assert back.stress == cal.stress
    assert back.provenance == json.loads(json.dumps(fillcal._plain(cal.provenance)))

    assert fillcal.load_calibration(tmp_path / "absent.json") is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    old = tmp_path / "old.json"
    old.write_text(json.dumps(dict(raw, version=1)), encoding="utf-8")   # before the stress term
    neg = tmp_path / "neg.json"
    neg.write_text(json.dumps(dict(raw, stress={"var": "dd_high", "beta": -0.1, "n": 5})),
                   encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=fillcal.__name__):
        assert fillcal.load_calibration(bad) is None
        assert fillcal.load_calibration(old) is None
        assert fillcal.load_calibration(neg) is None
    assert len([r for r in caplog.records if r.levelno == logging.WARNING]) == 3


def test_default_path_is_read_at_call_time(store, tmp_path, monkeypatch):
    cal = fillcal.fit(_frame(_planted_rows(store, FEB_A, 3, 0.15)), history_root=store,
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
