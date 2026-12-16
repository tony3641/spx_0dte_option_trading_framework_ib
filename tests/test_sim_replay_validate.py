"""replay validate: the model's prices against real fills (invented data only).

Every bar, strike, credit, debit and commission here is made up. The history store is
written to a tmp dir; the fills are planted from the model's own mid so the errors are known.
"""
import math
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd
import pytest

from spx_trade_desk.sim import fillcal, history, replay, replay_report
from spx_trade_desk.sim.fillcal import FillCalibration
from spx_trade_desk.sim.historical_source import HistoricalModelSource, SkewCorrection
from spx_trade_desk.sim.history import DayBars
from spx_trade_desk.sim.pricing_tables import G_TAU, N_MID, N_TAU, N_Z, TAU_CENTERS, PricingTables
from spx_trade_desk.tradelog.io.load_activity_statement import FILLS_COLUMNS

FEB = date(2031, 2, 4)           # invented; an even month: in sample
MAR = date(2031, 3, 4)           # an odd month: held out
SELL = date(2031, 3, 11)         # held out: flat to 11:00, sells off to 13:00, then flat
TICK = 0.05


def _tables() -> PricingTables:
    """A flat smile (f = 1): the model IV is the ATM IV at every strike."""
    return PricingTables(f=np.ones((N_TAU, N_Z)), f_sweeps=np.full(N_TAU, 50),
                         g=np.ones(len(G_TAU)),
                         hs=np.tile(np.linspace(0.05, 0.6, N_MID), (N_TAU, 1)),
                         atm_vix1d_ratio=1.0)


def _stamps(day: date) -> list:
    t, stop, out = datetime.combine(day, time(9, 31)), datetime.combine(day, time(16, 0)), []
    while t <= stop:
        out.append(t)
        t += timedelta(minutes=1)
    return out


def _write(path, stamps, close):
    pd.DataFrame({"ts": [s.strftime("%Y-%m-%d %H:%M:%S") for s in stamps], "open": close,
                  "high": close + 0.5, "low": close - 0.5, "close": close}).to_csv(path, index=False)


def _import(tmp, root, name, stamps, spx, vix1d):
    _write(tmp / f"spx_{name}.csv", stamps, spx)
    _write(tmp / f"vix1d_{name}.csv", stamps, vix1d)
    history.import_csvs([str(tmp / f"spx_{name}.csv")], "SPX", root=root, label="close")
    history.import_csvs([str(tmp / f"vix1d_{name}.csv")], "VIX1D", root=root, label="close")


@pytest.fixture(scope="module")
def store(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("validate_store")
    root = tmp / "history"
    for i, day in enumerate((FEB, MAR)):
        st = _stamps(day)
        n = len(st)
        _import(tmp, root, str(day), st, 4100.0 + 20.0 * i + 6.0 * np.sin(np.linspace(0, 4, n)),
                14.0 + np.cos(np.linspace(0.0, 2.0, n)))
    st = _stamps(SELL)
    n = len(st)
    spx = np.interp(np.arange(n), [0, 89, 209, n - 1], [4100.0, 4100.0, 4020.0, 4020.0])
    _import(tmp, root, "sell", st, spx, np.full(n, 15.0))
    return root


def _cal(level: float = 0.0, slope: float = 0.0, beta: float = 0.0, gamma: float = 0.0,
         slip: float = 3.0, split: str = "odd-months") -> FillCalibration:
    skew = SkewCorrection(tau_centers=np.asarray(TAU_CENTERS, dtype=float),
                          level=np.full(N_TAU, float(level)), slope=np.full(N_TAU, float(slope)))
    return FillCalibration(skew=skew,
                           slippage_ticks={"median": slip, "p25": slip, "p75": slip,
                                           "p90": slip, "n": 5},
                           commission_open=0.5, commission_close=0.5,
                           provenance={"split": split},
                           stress={"var": "dd_high", "beta": float(beta),
                                   "gamma": float(gamma), "n": 0})


def _src(store, cal, day, ema: int = 0) -> HistoricalModelSource:
    return HistoricalModelSource(history.load_day(day, root=store), _tables(), skew=cal.skew,
                                 stress_beta=cal.stress["beta"], stress_var=cal.stress["var"],
                                 vix1d_ema_min=ema, stress_gamma=cal.stress["gamma"])


def _bar(bars, when: datetime) -> int:
    ceil = pd.Timestamp(when).ceil("min").to_datetime64().astype("datetime64[m]")
    return int(np.searchsorted(bars.ts, ceil, side="left"))


def _mid(store, cal, when: datetime, ks: float, kl: float) -> float:
    src = _src(store, cal, when.date())
    t = _bar(src.day, when)
    m = src.mark(t, float(src.day.close[t]), np.array([ks, kl], dtype=float))
    return float(m[0] - m[1])


def _row(**kw) -> dict:
    row = {"entry_ts": None, "expiry": None, "right": "P", "k_short": 0.0, "k_long": 0.0,
           "qty": 1.0, "credit": 0.0, "exit_ts": None, "exit_kind": "expired",
           "exit_debit": 0.0, "open_comm": 1.0, "close_comm": 0.0,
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


def _entries(store, cal, day, n, ratio, start, z=-1.5, width=10.0):
    """n put entries with credit = the model mid (the calibration applied) x ratio."""
    src = _src(store, cal, day)
    rows = []
    for i in range(n):
        when = datetime.combine(day, start) + timedelta(seconds=7 * i + 3)
        t = _bar(src.day, when)
        spot = float(src.day.close[t])
        ks = spot * math.exp(z * src.atm(t) * math.sqrt(float(src.t_cal[t])))
        rows.append(_row(entry_ts=when, k_short=ks, k_long=ks - width,
                         credit=_mid(store, cal, when, ks, ks - width) * ratio))
    return rows


def _stop(store, cal, entry: datetime, exit_: datetime, debit_fn, ks=None, credit=0.4):
    """A same-second stop exit at a loss; ``debit_fn(model mid at the exit)`` sets its debit."""
    if ks is None:
        bars = history.load_day(exit_.date(), root=store)
        ks = float(round(float(bars.close[_bar(bars, exit_)])))     # near the money at the exit
    debit = debit_fn(_mid(store, cal, exit_, ks, ks - 10.0))
    return _row(entry_ts=entry, k_short=ks, k_long=ks - 10.0, credit=credit,
                exit_kind="early_close", exit_ts=exit_, exit_debit=debit, close_comm=1.0,
                same_second_close=True)


# ------------------------------------------------------------------------------ credit / stop

def test_validate_buckets_and_pass_flags(store):
    cal = _cal(level=0.1)                                     # skew applied to the model mid
    rows = (_entries(store, cal, FEB, 10, 1.1, time(11, 30))     # 180-300 min: err -1/11
            + _entries(store, cal, FEB, 10, 1.5, time(15, 30))   # last 30 min: err -1/3
            + _entries(store, cal, FEB, 10, 1.5, time(13, 30)))  # 120-180 min: err -1/3
    res = replay_report.validate_fills(_frame(rows), cal, history_root=store, tables=_tables())
    credit = res["credit"]
    early = credit[replay_report.bucket_label(1, "12-18")]
    assert early["n"] == 10
    assert early["median_err"] == pytest.approx(-1.0 / 11.0, abs=1e-6)
    assert early["threshold"] == 0.25 and early["pass"]
    assert early["iqr"][0] <= early["median_err"] <= early["iqr"][1]
    late = credit[replay_report.bucket_label(5, "12-18")]
    assert late["n"] == 10 and late["median_err"] == pytest.approx(-1.0 / 3.0, abs=1e-6)
    assert late["threshold"] == 0.40 and late["pass"]          # within 40% at or after 15:00
    noon = credit[replay_report.bucket_label(2, "12-18")]
    assert noon["n"] == 10 and noon["threshold"] == 0.25 and not noon["pass"]
    assert set(credit) == {early["label"], late["label"], noon["label"]}
    # every entry is in February: in sample only
    assert res["in_sample"]["credit"][early["label"]]["n"] == 10
    assert res["out_of_sample"]["credit"] == {}
    # the model |delta| of the real short at entry, by VIX1D regime
    d = res["entry_delta"]["12-18"]
    assert d["n"] == 30 and 0.0 < d["iqr"][0] <= d["median"] <= d["iqr"][1] < 0.5


def test_out_of_sample_uses_holdout_months(store):
    cal = _cal(slip=3.0)
    rows = (_entries(store, cal, FEB, 10, 1.1, time(11, 30))
            + _entries(store, cal, MAR, 10, 0.5, time(11, 30)))  # held out: err +1.0
    slip = 3.0 * TICK
    rows.append(_stop(store, cal, datetime.combine(FEB, time(10, 0, 5)),
                      datetime.combine(FEB, time(13, 0, 10)), lambda m: m + slip))
    rows.append(_stop(store, cal, datetime.combine(MAR, time(10, 0, 5)),
                      datetime.combine(MAR, time(13, 0, 10)), lambda m: 2.0 * (m + slip)))
    # not in the stop sample: a roll, legs closed apart, closed for less than the credit
    rows.append(dict(rows[-1], rolled=True))
    rows.append(dict(rows[-2], same_second_close=False))
    rows.append(dict(rows[-3], credit=50.0))
    res = replay_report.validate_fills(_frame(rows), cal, history_root=store, tables=_tables())
    label = replay_report.bucket_label(1, "12-18")
    ins, oos = res["in_sample"], res["out_of_sample"]
    assert ins["credit"][label]["n"] == 10
    assert ins["credit"][label]["median_err"] == pytest.approx(-1.0 / 11.0, abs=1e-6)
    assert oos["credit"][label]["n"] == 10
    assert oos["credit"][label]["median_err"] == pytest.approx(1.0, abs=1e-6)
    assert not oos["credit"][label]["pass"]
    # stop (a): model mid + the calibrated slippage; (b): the model mid alone
    a_in, b_in = ins["stop"]["model_plus_slippage"], ins["stop"]["model_only"]
    assert a_in["n"] == 1 and a_in["median_err"] == pytest.approx(0.0, abs=1e-9) and a_in["pass"]
    assert b_in["median_err"] < 0.0
    a_out = oos["stop"]["model_plus_slippage"]
    assert a_out["n"] == 1 and a_out["median_err"] == pytest.approx(-0.5, abs=1e-9)
    assert not a_out["pass"]
    assert res["stop"]["model_plus_slippage"]["n"] == 2
    # fitted on everything: nothing is held out
    every = replay_report.validate_fills(_frame(rows), _cal(split="none"), history_root=store,
                                         tables=_tables())
    assert every["in_sample"]["credit"][label]["n"] == 20
    assert every["out_of_sample"]["credit"] == {}
    assert every["out_of_sample"]["stop"]["model_plus_slippage"]["n"] == 0


# ------------------------------------------------------------------------------ stop incidence

def _walk(src, when: datetime, ks: float, kl: float, level: float):
    """Oracle: the first bar after the entry bar whose model mid reaches ``level``."""
    t0 = _bar(src.day, when)
    for t in range(t0 + 1, src.steps):
        m = src.mark(t, float(src.day.close[t]), np.array([ks, kl], dtype=float))
        if float(m[0] - m[1]) >= level:
            return t, float(m[0] - m[1])
    return None, None


def test_stop_incidence_confusion_counts(store):
    cal = _cal(slip=3.0)
    # in sample (February): three stops at exactly 2x the credit, so k = 2
    rows = [_stop(store, cal, datetime.combine(FEB, time(10, 0, s)),
                  datetime.combine(FEB, time(13, 0, s)), lambda m: 0.8, credit=0.4)
            for s in (5, 6, 7)]
    near, far = 4060.0, 3900.0
    t_a = datetime.combine(SELL, time(10, 0, 3))
    t_b = datetime.combine(SELL, time(10, 5, 3))
    t_c = datetime.combine(SELL, time(10, 15, 3))
    t_d = datetime.combine(SELL, time(10, 20, 3))
    c_a = _mid(store, cal, t_a, near, near - 10.0)
    c_b = _mid(store, cal, t_b, near, near - 10.0)
    held_out = [
        # A: the model stops, the user stopped
        _row(entry_ts=t_a, k_short=near, k_long=near - 10.0, credit=c_a,
             exit_kind="early_close", exit_ts=datetime.combine(SELL, time(12, 30)),
             exit_debit=3.0 * c_a, close_comm=1.0, same_second_close=True),
        # B: the model stops, the user held to a settled expiry
        _row(entry_ts=t_b, k_short=near, k_long=near - 10.0, credit=c_b,
             exit_kind="itm_settled", exit_debit=10.0),
        # C: the model holds (far OTM), the user stopped
        _row(entry_ts=t_c, k_short=far, k_long=far - 10.0, credit=0.5,
             exit_kind="early_close", exit_ts=datetime.combine(SELL, time(12, 0)),
             exit_debit=1.0, close_comm=1.0, same_second_close=True),
        # D: the model holds, the user let it expire
        _row(entry_ts=t_d, k_short=far, k_long=far - 10.0, credit=0.5),
    ]
    res = replay_report.validate_fills(_frame(rows + held_out), cal, history_root=store,
                                       tables=_tables())
    inc = res["stop_incidence"]
    assert inc["k"] == pytest.approx(2.0)
    src = _src(store, cal, SELL)
    ta, _ = _walk(src, t_a, near, near - 10.0, 2.0 * c_a)
    tb, _ = _walk(src, t_b, near, near - 10.0, 2.0 * c_b)
    assert ta is not None and tb is not None                      # planting holds
    assert _walk(src, t_c, far, far - 10.0, 1.0)[0] is None
    assert _walk(src, t_d, far, far - 10.0, 1.0)[0] is None
    minutes = lambda t, when: (pd.Timestamp(src.day.ts[t]) - pd.Timestamp(when)).total_seconds() / 60
    for anchor in ("raw", "ema15", "ema30"):                      # flat VIX1D: identical anchors
        o = inc["anchors"][anchor]["out_of_sample"]
        assert o["n"] == 4
        assert (o["model_stop_real_stop"], o["model_stop_real_hold"],
                o["model_hold_real_stop"], o["model_hold_real_hold"]) == (1, 1, 1, 1)
        assert o["model_stop_share"] == 0.5 and o["real_stop_share"] == 0.5
        assert o["real_minutes_median"] == pytest.approx(
            np.median([(datetime.combine(SELL, time(12, 30)) - t_a).total_seconds() / 60,
                       (datetime.combine(SELL, time(12, 0)) - t_c).total_seconds() / 60]))
        assert o["model_minutes_median"] == pytest.approx(
            np.median([minutes(ta, t_a), minutes(tb, t_b)]))
    # modeled P&L: a model stop pays the mid + slippage, a hold expires at intrinsic
    by_year = res["pnl_by_year"]["2031"]
    real = sum((r["credit"] - r["exit_debit"]) * r["qty"] * 100.0 - r["open_comm"] - r["close_comm"]
               for r in rows + held_out)
    assert by_year["real"] == pytest.approx(real)
    assert by_year["tries"] == 7


def test_skew_and_stress_reach_credit_stop_and_walk(store):
    """A nonzero skew, stress beta and stress slope gamma price every leg of the validation:
    entry credits, the stop exits and the stop-incidence walk all use the full calibration
    (planted at its own mid, every error is 0; dropping any term would move them)."""
    cal = _cal(level=0.1, slope=0.05, beta=0.2, gamma=0.05, slip=3.0)
    slip = 3.0 * TICK
    rows = [_stop(store, cal, datetime.combine(FEB, time(10, 0, s)),
                  datetime.combine(FEB, time(13, 0, s)), lambda m: 0.8, credit=0.4)
            for s in (5, 6, 7)]                                   # in sample: k = 2
    near = 4060.0
    entry = datetime.combine(SELL, time(10, 0, 3))
    exit_ = datetime.combine(SELL, time(12, 30, 3))               # after the selloff
    credit = _mid(store, cal, entry, near, near - 10.0)
    rows.append(_stop(store, cal, entry, exit_, lambda m: m + slip, ks=near, credit=credit))
    late = _entries(store, cal, SELL, 5, 1.0, time(12, 40))        # stressed entries
    res = replay_report.validate_fills(_frame(rows + late), cal, history_root=store,
                                       tables=_tables())
    oos = res["out_of_sample"]
    assert oos["credit_pooled"]["before_15:00"]["n"] == 6
    assert oos["credit_pooled"]["before_15:00"]["median_err"] == pytest.approx(0.0, abs=1e-9)
    assert oos["credit_pooled"]["before_15:00"]["iqr"] == pytest.approx([0.0, 0.0], abs=1e-9)
    a = oos["stop"]["model_plus_slippage"]
    assert a["n"] == 1 and a["median_err"] == pytest.approx(0.0, abs=1e-9)
    assert res["meta"]["stress"]["beta"] == 0.2 and res["meta"]["stress"]["gamma"] == 0.05
    src = _src(store, cal, SELL)                                 # the walk: same pricing
    minutes = []
    for r in [rows[3]] + late:
        t_stop, _ = _walk(src, r["entry_ts"], r["k_short"], r["k_long"], 2.0 * r["credit"])
        if t_stop is not None:
            minutes.append((pd.Timestamp(src.day.ts[t_stop])
                            - pd.Timestamp(r["entry_ts"])).total_seconds() / 60)
    assert minutes
    o = res["stop_incidence"]["anchors"]["raw"]["out_of_sample"]
    assert o["model_stop_real_stop"] + o["model_stop_real_hold"] == len(minutes)
    assert o["model_minutes_median"] == pytest.approx(float(np.median(minutes)))
    # the planting is sensitive to every term: dropping any one reprices the stop; at the
    # entry (no drawdown yet) only the static skew shows
    at_exit = _mid(store, cal, exit_, near, near - 10.0)
    for other in (_cal(level=0.1, slope=0.05, beta=0.2), _cal(beta=0.2, gamma=0.05),
                  _cal(level=0.1, slope=0.05, gamma=0.05)):
        assert abs(_mid(store, other, exit_, near, near - 10.0) / at_exit - 1.0) > 0.01
    no_skew = _mid(store, _cal(beta=0.2, gamma=0.05), entry, near, near - 10.0)
    assert abs(no_skew / credit - 1.0) > 0.01


# ------------------------------------------------------------------------------ the EMA anchor

def _day(vix1d) -> DayBars:
    day = date(2031, 4, 8)
    ts = np.arange(np.datetime64("2031-04-08T09:31", "m"), np.datetime64("2031-04-08T16:01", "m"),
                   np.timedelta64(1, "m"))
    n = len(ts)
    close = 4321.0 + np.cumsum(np.random.default_rng(3).normal(0.0, 0.8, n))
    return DayBars(day=day, ts=ts, open=close.copy(), high=close + 0.5, low=close - 0.5,
                   close=close, vix1d=np.asarray(vix1d, dtype=float), vix=None,
                   session_close=time(16, 0),
                   flags={"half_day": False, "fomc": False, "nfp": False, "weekday": 1})


def test_ema_zero_identical():
    vix = 14.0 + 3.0 * np.sin(np.linspace(0.0, 9.0, 390)) + np.random.default_rng(5).normal(0, 0.4, 390)
    day = _day(vix)
    plain = HistoricalModelSource(day, _tables(), None)
    zero = HistoricalModelSource(day, _tables(), None, vix1d_ema_min=0)
    assert np.array_equal(plain.vix1d_atm, zero.vix1d_atm)
    ladder = np.arange(4200.0, 4400.0, 5.0)
    for t in range(0, 390, 7):
        s = float(day.close[t])
        assert np.array_equal(plain.mark(t, s, ladder), zero.mark(t, s, ladder))
        assert plain.atm(t) == zero.atm(t)


def test_ema_is_causal_and_seeded_with_the_first_print():
    vix = 14.0 + 3.0 * np.sin(np.linspace(0.0, 9.0, 390))
    src = HistoricalModelSource(_day(vix), _tables(), None, vix1d_ema_min=15)
    a = 2.0 / (15 + 1)
    assert src.atm(0) == pytest.approx(vix[0] / 100.0)
    assert src.atm(1) == pytest.approx((vix[0] + a * (vix[1] - vix[0])) / 100.0)
    bumped = vix.copy()
    bumped[200:] += 10.0                                       # the future moves ...
    later = HistoricalModelSource(_day(bumped), _tables(), None, vix1d_ema_min=15)
    assert np.array_equal(src.vix1d_atm[:200], later.vix1d_atm[:200])  # ... the past does not
    assert later.vix1d_atm[200] > src.vix1d_atm[200]


# ------------------------------------------------------------------------------ report / CLI

def _statement_store(tmp_path):
    root = tmp_path / "history"
    for i, day in enumerate((date(2030, 6, 3), date(2030, 6, 4))):
        st = _stamps(day)
        n = len(st)
        _import(tmp_path, root, f"s{i}", st,
                5060.0 - 55.0 * i + 3.0 * np.sin(np.arange(n) / 40), np.full(n, 15.0))
    return root


def test_report_writes_html_without_real_paths(tmp_path):
    from tests.ledger_activity_fixture import ACCOUNT, write_activity_statement
    stmt_dir = tmp_path / "private_statements"
    stmt_dir.mkdir()
    stmt = write_activity_statement(stmt_dir)
    root = _statement_store(tmp_path)
    res = replay_report.validate([str(stmt)], cal=_cal(), history_root=root, tables=_tables())
    out = replay_report.write_report(res, tmp_path / "out")
    assert out.parent == tmp_path / "out" and out.suffix == ".html"
    html = out.read_text(encoding="utf-8")
    for secret in (stmt.name, stmt.stem, "private_statements", str(tmp_path), ACCOUNT, "12345"):
        assert secret not in html
    assert "<style>" in html and "var(--" in html and "<script" not in html
    assert "Credit error" in html and "Stop incidence" in html


def test_cli_validate(tmp_path, monkeypatch, capsys):
    from tests.ledger_activity_fixture import write_activity_statement
    stmt = write_activity_statement(tmp_path)
    root = _statement_store(tmp_path)
    out = tmp_path / "out"
    args = ["validate", "--statement", str(stmt), "--out", str(out), "--history-root", str(root)]
    assert replay.main(args) == 1                                 # no calibration yet
    assert "fillcal build" in capsys.readouterr().out
    cal_path = tmp_path / "cal" / "fill_calibration.json"
    fillcal.save_calibration(_cal(), cal_path)
    monkeypatch.setattr(fillcal, "FILL_CALIBRATION_PATH", cal_path)
    assert replay.main(args) == 0
    printed = capsys.readouterr().out
    assert (out / replay_report.REPORT_NAME).exists()
    assert "credit" in printed and "$" not in printed             # ratios only, no dollars
