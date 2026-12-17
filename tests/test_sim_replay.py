# tests/test_sim_replay.py
"""Replay of a strategy through real history days (here: an invented history store).

Every bar, price and strategy below is invented and written to ``tmp_path``; no test reads
the developer's history store, chain library or fill calibration. The invented week sits in
late 2027 so the exchange calendar marks its Friday after Thanksgiving as a half day.
"""
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd
import pytest

from spx_trade_desk.sim import replay
from spx_trade_desk.sim.config import SimRunConfig
from spx_trade_desk.sim.history import DayBars
from spx_trade_desk.strategy.models import (Condition, ExitRules, StopLoss, Strategy,
                                            TriggerSpec)

MON, TUE, WED, FRI, MON2 = (date(2027, 11, 22), date(2027, 11, 23), date(2027, 11, 24),
                            date(2027, 11, 26), date(2027, 11, 29))
WEEK = (MON, TUE, WED, FRI, MON2)
HALF_DAY = FRI                     # the exchange calendar closes it at 13:00
SPOT = 4000.0


# ---------------------------------------------------------------- invented store

def _stamps(day: date, close: time) -> list:
    t, stop, out = datetime.combine(day, time(9, 31)), datetime.combine(day, close), []
    while t <= stop:
        out.append(t)
        t += timedelta(minutes=1)
    return out


def _bar_index(day: date, hhmm: str) -> int:
    h, m = map(int, hhmm.split(":"))
    return (h * 60 + m) - (9 * 60 + 31)


def _day_spec(day: date, close=None, low=None, vix1d=15.0, vix=None, n_bars=None):
    """Bars of one invented day: a quiet drift around SPOT unless ``close`` is given."""
    end = time(13, 0) if day == HALF_DAY else time(16, 0)
    stamps = _stamps(day, end)
    if n_bars is not None:
        stamps = stamps[:n_bars]
    n = len(stamps)
    if close is None:
        close = SPOT + 0.5 * np.sin(np.linspace(0.0, 6.0, n))
    close = np.asarray(close, dtype=float)[:n]
    low = close - 0.5 if low is None else np.asarray(low, dtype=float)[:n]
    vix1d = np.broadcast_to(np.asarray(vix1d, dtype=float), (n,))
    return dict(stamps=stamps, close=close, low=low, vix1d=vix1d,
                vix=None if vix is None else np.broadcast_to(np.asarray(vix, dtype=float), (n,)))


def _write_store(root, specs) -> None:
    rows = {"SPX": [], "VIX1D": [], "VIX": []}
    for s in specs:
        ts = [t.strftime("%Y-%m-%d %H:%M:%S") for t in s["stamps"]]
        c, lo = s["close"], s["low"]
        rows["SPX"].append(pd.DataFrame({"ts": ts, "open": c, "high": np.maximum(c, lo) + 0.5,
                                         "low": lo, "close": c}))
        rows["VIX1D"].append(pd.DataFrame({"ts": ts, "open": s["vix1d"], "high": s["vix1d"],
                                           "low": s["vix1d"], "close": s["vix1d"]}))
        if s["vix"] is not None:
            rows["VIX"].append(pd.DataFrame({"ts": ts, "open": s["vix"], "high": s["vix"],
                                             "low": s["vix"], "close": s["vix"]}))
    root.mkdir(parents=True, exist_ok=True)
    for series, frames in rows.items():
        if frames:
            pd.concat(frames).to_csv(root / f"{series}_1m_2027.csv", index=False)


def _crash(day: date, at: str = "11:00", to: float = 3900.0):
    n = len(_stamps(day, time(13, 0) if day == HALF_DAY else time(16, 0)))
    close = np.full(n, SPOT)
    close[_bar_index(day, at):] = to
    return _day_spec(day, close=close)


@pytest.fixture
def store(tmp_path):
    root = tmp_path / "history"
    _write_store(root, [_day_spec(d) for d in WEEK])
    return root


# ---------------------------------------------------------------- invented strategies

def _strategy(name="MyStrategy", mult=2.0, window=("10:00", "10:30"), extra=(), **kw):
    conds = [Condition(kind="short_delta", params={"min": 0.10, "max": 0.30}),
             Condition(kind="spread_width", params={"min": 10, "max": 20}),
             Condition(kind="credit", params={"min": 0.10}),
             Condition(kind="entry_window", params={"start": window[0], "end": window[1]})]
    conds += [Condition(kind=k, params=p) for k, p in extra]
    return Strategy(name=name, direction="bull_put", conditions=conds,
                    exit_rules=ExitRules(stop_loss=StopLoss(multiplier=mult)), budget=None, **kw)


def _child():
    return Strategy(name="MyChild", direction="bull_put",
                    conditions=[Condition(kind="short_delta", params={"min": 0.05, "max": 0.45}),
                                Condition(kind="spread_width", params={"min": 10, "max": 20}),
                                Condition(kind="credit", params={"min": 0.05})],
                    exit_rules=ExitRules(stop_loss=StopLoss(multiplier=6.0)), budget=None,
                    parent_name="MyStrategy",
                    subsequent_triggers=[TriggerSpec(kind="parent_exit_reason",
                                                     params={"reason": "stop_loss"})])


def _cfg(**kw):
    base = dict(strategy_name="MyStrategy", commission_per_contract=0.65, stop_slippage=1,
                price_source="model", n_workers=1)
    base.update(kw)
    return SimRunConfig(**base)


def _run(store, tmp_path, strategy=None, cfg=None, children=None, start=MON, end=MON2):
    return replay.run_replay(strategy or _strategy(), cfg or _cfg(), start, end,
                             children=children, history_root=store,
                             library_root=tmp_path / "no_library")


def _row(res, day):
    rows = res.days[res.days["date"] == day.isoformat()]
    assert len(rows) == 1
    return rows.iloc[0]


# ---------------------------------------------------------------- tests

def test_day_columns_and_one_row_per_day(store, tmp_path):
    res = _run(store, tmp_path)
    assert tuple(res.days.columns) == replay.DAY_COLUMNS
    assert list(res.days["date"]) == [d.isoformat() for d in WEEK]
    traded = res.days[res.days["traded"]]
    assert len(traded) == 4                       # the half day is skipped by default
    assert set(traded["source"]) == {"model"}
    assert (traded["entry_time"] >= "10:00").all() and (traded["entry_time"] <= "10:30").all()
    assert (traded["short"] > traded["long"]).all()
    assert res.meta["caveats"]                    # model-priced days carry the caveat
    assert res.meta["source_days"] == {"model": 4, "recorded": 0}


def test_serial_equals_parallel(store, tmp_path, monkeypatch):
    monkeypatch.setattr(replay, "CHUNK_DAYS", 2)              # 3 chunks over the 5 days
    serial = _run(store, tmp_path, cfg=_cfg(n_workers=1))
    parallel = _run(store, tmp_path, cfg=_cfg(n_workers=2))
    assert parallel.meta["workers"] == 2 and serial.meta["workers"] == 1
    pd.testing.assert_frame_equal(serial.days, parallel.days)
    pd.testing.assert_frame_equal(serial.days_by_strategy, parallel.days_by_strategy)
    assert serial.summary == parallel.summary


def test_skip_reasons_reported(tmp_path):
    root = tmp_path / "history"
    partial = date(2027, 12, 6)                                 # a Monday with 100 bars
    _write_store(root, [_day_spec(d) for d in WEEK] + [_day_spec(partial, n_bars=100)])
    res = replay.run_replay(_strategy(run_days=[0]), _cfg(), MON, partial,
                            history_root=root, library_root=tmp_path / "no_library")
    reasons = dict(zip(res.days["date"], res.days["skip_reason"]))
    for d in (TUE, WED, FRI):
        assert reasons[d.isoformat()] == "run_days"
    assert pd.isna(reasons[MON.isoformat()]) and pd.isna(reasons[MON2.isoformat()])
    assert reasons[partial.isoformat()] == "excluded"
    assert res.meta["excluded"] == {partial.isoformat(): "spx bars 100/390"}
    # Nov 30 - Dec 3 are sessions the store lacks: days too, here skipped by run_days first
    assert res.meta["skipped_by_reason"] == {"run_days": 7, "excluded": 1}
    assert any("4 session(s) have no SPX bars" in w for w in res.meta["warnings"])
    assert not res.days.set_index("date").loc[TUE.isoformat(), "traded"]


def test_day_skip_reason_order():
    s = _strategy(run_days=[0, 1, 2, 3, 4], short_day_enabled=False, run_on_fomc=False,
                  run_on_nfp=False)
    flags = {"half_day": True, "fomc": True, "nfp": True, "weekday": FRI.weekday()}
    day = DayBars(day=FRI, ts=np.array([], dtype="datetime64[m]"), open=np.array([]),
                  high=np.array([]), low=np.array([]), close=np.array([]), vix1d=np.array([]),
                  vix=None, session_close=time(13, 0), flags=flags)
    assert replay.day_skip_reason(s, day) == "half_day"
    s.short_day_enabled = True
    assert replay.day_skip_reason(s, day) == "fomc"
    s.run_on_fomc = True
    assert replay.day_skip_reason(s, day) == "nfp"
    s.run_on_nfp = True
    assert replay.day_skip_reason(s, day) is None
    s.run_days = [0]
    assert replay.day_skip_reason(s, day) == "run_days"


def test_half_day_expires_at_1300(store, tmp_path):
    skipped = _row(_run(store, tmp_path, start=FRI, end=FRI), FRI)
    assert skipped["skip_reason"] == "half_day" and not skipped["traded"]
    res = _run(store, tmp_path, strategy=_strategy(short_day_enabled=True), start=FRI, end=FRI)
    row = _row(res, FRI)
    assert row["traded"]
    assert row["exit_reason"] == "expired"
    assert row["exit_time"] == "13:00"            # 210 bars, not 390


def test_steps_guard_names_the_day(store, tmp_path, monkeypatch):
    from spx_trade_desk.sim import fillcal
    real = fillcal.model_source

    def short(*a, **kw):                                      # replay's one model-source path
        src = real(*a, **kw)
        src.steps -= 1
        return src

    monkeypatch.setattr(fillcal, "model_source", short)
    with pytest.raises(ValueError, match=MON.isoformat()):
        _run(store, tmp_path, start=MON, end=MON)


def test_engine_rejects_a_source_of_another_length():
    from spx_trade_desk.sim import engine
    day = replay.DayPaths(spots=np.full((1, 10), SPOT), sigmas=np.zeros((1, 10)),
                          lows=np.full((1, 10), SPOT))

    class TenPlusOne:
        rate, steps = 0.0, 11
    with pytest.raises(ValueError, match="steps"):
        engine.run_entry(None, _cfg(), _strategy(), day, np.arange(3900.0, 4100.0, 5.0),
                         source=TenPlusOne())


def test_gap_day_stop_uses_low(tmp_path):
    root = tmp_path / "history"
    n = len(_stamps(MON, time(16, 0)))
    low = np.full(n, SPOT - 0.5)
    low[_bar_index(MON, "12:00")] = 3850.0               # one bar crashes through and recovers
    _write_store(root, [_day_spec(MON, close=np.full(n, SPOT), low=low)])

    def run(check):
        return replay.run_replay(_strategy(), _cfg(stop_check=check), MON, MON,
                                 history_root=root, library_root=tmp_path / "no_library")
    extreme = _row(run("extreme"), MON)
    assert extreme["exit_reason"] == "stop" and extreme["exit_time"] == "12:00"
    assert extreme["exit_debit"] <= extreme["width"] + 1e-9
    close = _row(run("close"), MON)
    assert close["exit_reason"] == "expired" and close["exit_debit"] == 0.0


def test_family_child_reenters_after_stop(tmp_path):
    root = tmp_path / "history"
    _write_store(root, [_crash(MON)])
    res = replay.run_replay(_strategy(), _cfg(), MON, MON, children=[_child()],
                            history_root=root, library_root=tmp_path / "no_library")
    by = res.days_by_strategy.set_index("strategy")
    assert by.loc["MyStrategy", "exit_reason"] == "stop"
    assert by.loc["MyChild", "traded"]
    assert by.loc["MyChild", "entry_time"] > by.loc["MyStrategy", "exit_time"]
    row = _row(res, MON)
    assert row["net"] == pytest.approx(by["net"].sum())
    assert row["commission"] == pytest.approx(by["commission"].sum())
    assert res.summary["stops"] >= 1


def test_vix_gate_reads_real_vix(tmp_path):
    root = tmp_path / "history"
    n = len(_stamps(MON, time(16, 0)))
    vix = np.full(n, 15.0)
    vix[_bar_index(MON, "10:30"):] = 25.0
    _write_store(root, [_day_spec(MON, vix=vix), _day_spec(TUE)])       # TUE has no VIX
    gated = _strategy(window=("10:00", "11:00"),
                      extra=[("volatility", {"vix_enabled": True, "vix_op": "range",
                                             "vix_low": 20.0, "vix_high": 30.0})])
    res = replay.run_replay(gated, _cfg(), MON, TUE, history_root=root,
                            library_root=tmp_path / "no_library")
    assert _row(res, MON)["entry_time"] == "10:30"
    # no 1-minute VIX: the gate is not applied, and the day is counted and warned about
    assert _row(res, TUE)["entry_time"] == "10:00"
    assert res.meta["vix_gate_unavailable_days"] == 1
    assert any("VIX" in w for w in res.meta["warnings"])


def test_summary_max_dd_and_by_year():
    nets = [("2026-03-02", 100.0, "expired", 14.0), ("2026-03-03", -300.0, "stop", 19.0),
            ("2026-03-04", None, None, None), ("2026-03-05", 50.0, "expired", 11.0),
            ("2027-01-04", 200.0, "expired", 26.0), ("2027-01-05", -100.0, "stop", 13.0)]
    rows = []
    for d, net, why, v in nets:
        r = {c: None for c in replay.DAY_COLUMNS}
        r.update(date=d, traded=net is not None, net=0.0 if net is None else net,
                 exit_reason=why, vix1d_entry=np.nan if v is None else v)
        if net is None:
            r["skip_reason"] = "run_days"
        rows.append(r)
    days = pd.DataFrame(rows, columns=list(replay.DAY_COLUMNS))
    s = replay.summarize(days)
    assert s["total"] == pytest.approx(-50.0)
    assert s["max_dd"] == pytest.approx(300.0)         # peak +100 to trough -200
    assert s["by_year"]["2026"]["net"] == pytest.approx(-150.0)
    assert s["by_year"]["2027"]["net"] == pytest.approx(100.0)
    assert s["by_year"]["2026"]["trades"] == 3
    assert s["win_rate"] == pytest.approx(3 / 5)
    assert s["stops"] == 2
    assert s["worst_days"][0] == {"date": "2026-03-03", "net": -300.0, "exit_reason": "stop"}
    assert len(s["worst_days"]) == 5
    assert s["cvar5"] == pytest.approx(-300.0)          # ceil(5% of 5) = the single worst day
    assert s["by_regime"]["<12"]["trades"] == 1
    assert s["by_regime"]["12-18"]["net"] == pytest.approx(0.0)
    assert s["by_regime"]["18-25"]["net"] == pytest.approx(-300.0)
    assert s["by_regime"][">=25"]["trades"] == 1


def test_calibration_missing_warns_and_is_recorded(store, tmp_path):
    res = _run(store, tmp_path, start=MON, end=MON)
    assert res.meta["calibration"] is None
    assert any("calibration" in w for w in res.meta["warnings"])


def _calibration_on_disk(tmp_path, monkeypatch):
    """An invented calibration with a nonzero skew, beta and gamma, saved and made current."""
    from spx_trade_desk.sim import fillcal
    from spx_trade_desk.sim.historical_source import SkewCorrection
    from spx_trade_desk.sim.pricing_tables import N_TAU, TAU_CENTERS
    cal = fillcal.FillCalibration(
        skew=SkewCorrection(tau_centers=np.asarray(TAU_CENTERS, dtype=float),
                            level=np.full(N_TAU, 0.2), slope=np.full(N_TAU, 0.03)),
        slippage_ticks={"median": 2.0, "p25": 1.0, "p75": 3.0, "p90": 4.0, "n": 5},
        commission_open=0.5, commission_close=0.5,
        provenance={"split": "odd-months", "from": "2027-01-04", "to": "2027-06-30"},
        stress={"var": "dd_high", "beta": 0.1, "gamma": 0.05, "n": 9})
    path = tmp_path / "cal" / "fill_calibration.json"
    fillcal.save_calibration(cal, path)
    monkeypatch.setattr(fillcal, "FILL_CALIBRATION_PATH", path)
    return fillcal.load_calibration(path)


def test_replay_prices_with_the_calibration_on_disk(store, tmp_path, monkeypatch):
    from spx_trade_desk.sim import fillcal
    plain = _run(store, tmp_path, start=MON, end=TUE)
    cal = _calibration_on_disk(tmp_path, monkeypatch)
    seen = []
    real = fillcal.model_source

    def spy(bars, tables, cal=None, **kw):
        src = real(bars, tables, cal, **kw)
        seen.append(src)
        return src
    monkeypatch.setattr(fillcal, "model_source", spy)        # serial: the same process
    res = _run(store, tmp_path, start=MON, end=TUE)
    info = res.meta["calibration"]
    assert info["stress_beta"] == 0.1 and info["stress_gamma"] == 0.05
    assert len(seen) == 2                                     # one model source per day
    for src in seen:                                          # the one path fillcal prices with
        assert np.array_equal(src.skew.level, cal.skew.level)
        assert np.array_equal(src.skew.slope, cal.skew.slope)
        assert src.stress_beta == 0.1 and src.stress_gamma == 0.05
        assert src.stress_var == "dd_high" and src.c_table is None
    a, b = _row(plain, MON), _row(res, MON)
    assert a["traded"] and b["traded"]
    assert (a["fill_credit"], a["short"]) != (b["fill_credit"], b["short"])   # it priced
    # the calibration crosses into spawned workers (pickled in the payload): same days
    monkeypatch.setattr(fillcal, "model_source", real)
    monkeypatch.setattr(replay, "CHUNK_DAYS", 1)
    parallel = _run(store, tmp_path, cfg=_cfg(n_workers=2), start=MON, end=TUE)
    pd.testing.assert_frame_equal(res.days, parallel.days)


def test_replay_default_stop_slippage_is_the_calibrated_median(store, tmp_path, monkeypatch):
    """stop_slippage "auto" (the default) is the calibration's median on a replay; the Monte
    Carlo default ignores it (tests/test_sim_realism.py)."""
    _calibration_on_disk(tmp_path, monkeypatch)              # median 2 ticks
    res = _run(store, tmp_path, cfg=_cfg(stop_slippage="auto", stop_extra=0.30),
               start=MON, end=MON)
    assert res.meta["costs"]["stop_slippage"] == pytest.approx(0.10)   # 2 x 0.05, not 0.30
    assert res.meta["cfg"]["stop_slippage"] == "auto"


def test_cli_run_writes_outputs(store, tmp_path, capsys):
    import json
    strategies = tmp_path / "strategies.json"
    strategies.write_text(json.dumps({"MyStrategy": _strategy().to_dict()}), encoding="utf-8")
    out = tmp_path / "out"
    code = replay.main(["run", "--strategy", "MyStrategy", "--strategies", str(strategies),
                        "--from", MON.isoformat(), "--to", MON2.isoformat(),
                        "--out", str(out), "--workers", "1", "--price-source", "model",
                        "--history-root", str(store), "--library-root",
                        str(tmp_path / "no_library")])
    assert code == 0
    assert (out / "days.csv").exists() and (out / "summary.json").exists()
    assert (out / "meta.json").exists()
    assert "days traded" in capsys.readouterr().out
    assert replay.main(["validate", "--statement", "x.csv"]) == 1      # no calibration


# ---------------------------------------------------------------- fix round 1

def test_child_is_gated_on_its_own_schedule(tmp_path):
    root = tmp_path / "history"
    _write_store(root, [_crash(MON)])
    child = _child()
    child.run_days = [1, 2, 3, 4]                       # the root runs Mondays, the child not
    res = replay.run_replay(_strategy(), _cfg(), MON, MON, children=[child],
                            history_root=root, library_root=tmp_path / "no_library")
    by = res.days_by_strategy.set_index("strategy")
    assert by.loc["MyStrategy", "exit_reason"] == "stop"
    assert not by.loc["MyChild", "traded"]
    assert by.loc["MyChild", "skip_reason"] == "run_days"
    assert _row(res, MON)["net"] == pytest.approx(by.loc["MyStrategy", "net"])


def test_recorded_without_library_is_a_model_day_with_the_caveat(store, tmp_path):
    res = _run(store, tmp_path, cfg=_cfg(price_source="recorded"), start=MON, end=MON)
    assert _row(res, MON)["source"] == "model"
    assert res.meta["source_days"] == {"model": 1, "recorded": 0}
    assert res.meta["caveats"] == [replay.MODEL_CAVEAT]


def test_recorded_day_counts_every_bar_and_keeps_the_caveat(store, tmp_path):
    from spx_trade_desk.market.hours import ET
    from tests.sim_chain_fixture import put_record, write_record
    lib = tmp_path / "library"
    lib.mkdir()
    strikes = np.arange(3800.0, 4100.0, 5.0)
    for mm in range(60):                                # snapshots 10:00..10:59 only
        ts = datetime(MON.year, MON.month, MON.day, 10, mm, tzinfo=ET)
        write_record(lib / f"{MON:%Y%m%d}.jsonl.gz", put_record(ts, SPOT, strikes, 0.15))
    res = replay.run_replay(_strategy(), _cfg(price_source="recorded"), MON, MON,
                            history_root=store, library_root=lib)
    assert _row(res, MON)["source"] == "recorded"
    bars = res.meta["source_bars"]
    assert bars["recorded"] > 0 and bars["model"] > 0
    assert bars["recorded"] + bars["model"] == 390
    assert res.meta["caveats"] == [replay.MODEL_CAVEAT]     # most bars fell back to the model


def test_summary_counts_stops_of_every_family_member():
    def row(d, name, why, net):
        r = {c: None for c in replay.DAY_COLUMNS}
        r.update(date=d, traded=True, exit_reason=why, net=net, vix1d_entry=15.0, strategy=name)
        return r
    by = pd.DataFrame([row("2026-03-02", "P", "stop", -200.0), row("2026-03-02", "C", "stop", -50.0),
                       row("2026-03-03", "P", "expired", 80.0)])
    days = by[by["strategy"] == "P"][list(replay.DAY_COLUMNS)].copy()
    days.loc[days["date"] == "2026-03-02", "net"] = -250.0
    s = replay.summarize(days, by)
    assert s["stops"] == 2
    assert s["worst_days"][0] == {"date": "2026-03-02", "net": -250.0, "exit_reason": "stop+stop"}


def test_cli_refuses_a_child_strategy(tmp_path):
    import json
    path = tmp_path / "strategies.json"
    path.write_text(json.dumps({"MyStrategy": _strategy().to_dict(),
                                "MyChild": _child().to_dict()}), encoding="utf-8")
    with pytest.raises(SystemExit, match="child of 'MyStrategy'"):
        replay.main(["run", "--strategy", "MyChild", "--strategies", str(path)])


# ---------------------------------------------------------------- final review fixes

def test_a_fully_missing_session_is_excluded_and_warned(tmp_path):
    root = tmp_path / "history"
    _write_store(root, [_day_spec(d) for d in WEEK if d != TUE])    # TUE never stored
    res = _run(root, tmp_path)
    assert TUE.isoformat() in list(res.days["date"])
    assert _row(res, TUE)["skip_reason"] == "excluded"
    assert res.meta["excluded"][TUE.isoformat()] == "spx bars 0/390"
    assert res.meta["days_total"] == len(WEEK)
    assert any("no SPX bars" in w and TUE.isoformat() in w for w in res.meta["warnings"])


def test_replay_distance_uses_raw_vix1d(tmp_path, monkeypatch):
    """The source anchors ATM on a 30-minute VIX1D EMA, but the distance condition reads the
    raw print: VIX1D drops from 30 to 10 at 10:00, so the short entered at 10:00 passes the
    floor under the raw 10 and would fail under the still-high EMA."""
    from spx_trade_desk.sim import fillcal
    from spx_trade_desk.sim.historical_source import HistoricalModelSource
    from spx_trade_desk.strategy.distance import distance_sd

    root = tmp_path / "history"
    n = len(_stamps(MON, time(16, 0)))
    entry = _bar_index(MON, "10:00")
    vix1d = np.full(n, 30.0)
    vix1d[entry:] = 10.0
    _write_store(root, [_day_spec(MON, close=np.full(n, SPOT), vix1d=vix1d)])
    real = fillcal.model_source
    seen = []

    def smoothed(bars, tables, cal=None, ema_min=0, bar_seconds=60):
        src = real(bars, tables, cal, ema_min=30, bar_seconds=bar_seconds)
        seen.append(src)
        return src

    monkeypatch.setattr(fillcal, "model_source", smoothed)
    strat = Strategy(
        name="MyStrategy", direction="bull_put",
        conditions=[Condition(kind="short_delta", params={"min": 0.01, "max": 0.60}),
                    Condition(kind="spread_width", params={"min": 10, "max": 20}),
                    Condition(kind="credit", params={"min": 0.05}),
                    Condition(kind="entry_window", params={"start": "10:00", "end": "10:00"}),
                    Condition(kind="short_distance", params={"min_sd": 1.0})],
        exit_rules=ExitRules(stop_loss=StopLoss(multiplier=2.0)), budget=None)
    res = replay.run_replay(strat, _cfg(), MON, MON, history_root=root,
                            library_root=tmp_path / "no_library")
    row = _row(res, MON)
    assert row["traded"] and row["entry_time"] == "10:00"
    (src,) = seen
    assert isinstance(src, HistoricalModelSource) and src.vix1d_ema_min == 30
    ema = float(src.vix1d_atm[entry])
    assert ema > 20.0                                     # the EMA still remembers 30
    assert src.vix1d(entry, np.zeros(1))[0] == 10.0       # the raw print
    tau = 390.0 - (entry + 1)                             # minutes after the 10:00 bar
    assert distance_sd(SPOT, row["short"], 10.0, tau) >= 1.0
    assert distance_sd(SPOT, row["short"], ema, tau) < 1.0


# ---------------------------------------------------------------- waves

def _wave_strategy():
    from spx_trade_desk.strategy.models import WaveSpec
    s = _strategy(name="WaveTest")
    s.conditions = [c for c in s.conditions if c.kind != "entry_window"]
    s.waves = [WaveSpec("10:00", "11:30", reentries=1), WaveSpec("13:00", "13:30")]
    return s


def test_replay_wave_rows_and_summary(tmp_path):
    root = tmp_path / "history"
    _write_store(root, [_day_spec(MON), _crash(TUE, at="11:00")])
    res = replay.run_replay(_wave_strategy(), _cfg(strategy_name="WaveTest"), MON, TUE,
                            history_root=root, library_root=tmp_path / "no_library")
    assert list(res.days["waves_traded"]) == ["1,2", "1,2"]
    bw = res.by_wave
    assert tuple(bw.columns) == replay.WAVE_COLUMNS
    assert [(r.date, r.wave, r.entry_time, r.exit_time, r.exit_reason)
            for r in bw.itertuples(index=False)] == [
        (MON.isoformat(), 1, "10:00", "16:00", "expired"),
        (MON.isoformat(), 2, "13:00", "16:00", "expired"),
        (TUE.isoformat(), 1, "10:00", "11:00", "stop"),
        (TUE.isoformat(), 1, "11:01", "16:00", "expired"),      # the re-entry, the bar after
        (TUE.isoformat(), 2, "13:00", "16:00", "expired")]
    assert (bw["short"] > bw["long"]).all() and (bw["qty"] == 1).all()
    # the day's net is its spreads' net
    for day in (MON, TUE):
        assert _row(res, day)["net"] == pytest.approx(bw[bw["date"] == day.isoformat()]["net"].sum())
    w1, w2 = res.summary["waves"]
    assert (w1["wave"], w1["entries"], w1["stops"], w1["reentries"]) == (1, 3, 1, 1)
    assert (w2["wave"], w2["entries"], w2["stops"], w2["reentries"]) == (2, 2, 0, 0)
    assert w1["net"] == pytest.approx(bw[bw["wave"] == 1]["net"].sum())
    assert w2["avg_credit"] == pytest.approx(bw[bw["wave"] == 2]["fill_credit"].mean())
    # a span's table counts only its days
    tue = replay.summarize(res.days.iloc[1:], None, res.by_wave, res.n_waves)["waves"]
    assert [(w["entries"], w["reentries"]) for w in tue] == [(2, 1), (1, 0)]
    out = tmp_path / "out"
    replay.write_outputs(res, out)
    assert len(pd.read_csv(out / "by_wave.csv")) == 5


def test_no_waves_no_wave_keys(store, tmp_path):
    res = _run(store, tmp_path)
    assert res.by_wave is None and res.n_waves == 0
    assert res.summary["waves"] is None
    assert set(res.summary) == {"days", "traded", "total", "by_year", "win_rate", "max_dd",
                                "worst_days", "stops", "cvar5", "by_regime", "waves"}
    assert set(res.days["waves_traded"]) == {""}
    replay.write_outputs(res, tmp_path / "out")
    assert not (tmp_path / "out" / "by_wave.csv").exists()
