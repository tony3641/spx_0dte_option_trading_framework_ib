"""Local 1-minute history store: import, day loading, exclusion, flags and coverage.

All bars are invented and written to ``tmp_path``; no test reads the real store.
"""
from datetime import date, datetime, time, timedelta

import numpy as np
import pandas as pd
import pytest

from spx_trade_desk.sim import history


def _minutes(day: date, start: time, end: time) -> list[datetime]:
    t = datetime.combine(day, start)
    stop = datetime.combine(day, end)
    out = []
    while t <= stop:
        out.append(t)
        t += timedelta(minutes=1)
    return out


def _write_csv(path, stamps, base=1000.0, step=0.25, extra_date_col=False):
    """Invented bars: a slow ramp so every bar's close is distinct."""
    n = len(stamps)
    close = base + step * np.arange(n)
    df = pd.DataFrame({
        "open": close - 0.1, "high": close + 0.5, "low": close - 0.5, "close": close,
        "ts": [s.strftime("%Y-%m-%d %H:%M:%S") for s in stamps],
    })
    if extra_date_col:
        df["date"] = ""
    df.to_csv(path, index=False)
    return df


def _spx_open_labels(day: date, end: time = time(15, 59)):
    return _minutes(day, time(9, 30), end)


def _vix1d_open_labels(day: date, end: time = time(15, 59)):
    return _minutes(day, time(9, 31), end)


def _import_day(tmp_path, day: date, end: time = time(15, 59)):
    root = tmp_path / "store"
    _write_csv(tmp_path / f"spx_{day}.csv", _spx_open_labels(day, end), extra_date_col=True)
    _write_csv(tmp_path / f"vix1d_{day}.csv", _vix1d_open_labels(day, end), base=15.0, step=0.01)
    history.import_csvs([str(tmp_path / f"spx_{day}.csv")], "SPX", root=root)
    history.import_csvs([str(tmp_path / f"vix1d_{day}.csv")], "VIX1D", root=root)
    return root


def test_import_normalizes_bar_open_labels_and_dedupes(tmp_path):
    d1, d2 = date(2026, 3, 2), date(2026, 3, 3)
    stamps = _spx_open_labels(d1) + _spx_open_labels(d2)
    dupes = [stamps[5], stamps[100], stamps[500]]
    raw = tmp_path / "spx_raw.csv"
    _write_csv(raw, stamps + dupes, extra_date_col=True)
    vix_raw = tmp_path / "vix1d_raw.csv"
    _write_csv(vix_raw, _vix1d_open_labels(d1) + _vix1d_open_labels(d2), base=15.0, step=0.01)
    root = tmp_path / "store"

    res = history.import_csvs([str(raw)], "SPX", root=root)
    history.import_csvs([str(vix_raw)], "VIX1D", root=root)

    assert res["added"] == len(stamps) == 2 * 390
    assert res["dupes"] == 3
    for d in (d1, d2):
        bars = history.load_day(d, root=root)
        assert bars is not None
        assert bars.ts[0] == np.datetime64(f"{d.isoformat()}T09:31", "m")
        assert bars.ts[-1] == np.datetime64(f"{d.isoformat()}T16:00", "m")
        assert len(bars.ts) == 390
    # the 09:30 bar-open row became the 09:31 bar-close row with the same prices
    bars = history.load_day(d1, root=root)
    assert bars.close[0] == pytest.approx(1000.0)
    assert history.trading_days(d1, d2, root=root) == [d1, d2]

    # re-importing the same file adds nothing
    again = history.import_csvs([str(raw)], "SPX", root=root)
    assert again["added"] == 0
    assert again["dupes"] == len(stamps) + 3


def test_open_labels_align_spx_and_vix1d_wall_clock(tmp_path):
    """SPX's first bar-open label is 09:30 and VIX1D's is 09:31 (no 09:30 print): both shift
    by one minute, so the same wall-clock minute lines up across the two series."""
    day = date(2026, 3, 4)
    root = _import_day(tmp_path, day)
    spx_store = pd.read_csv(root / "SPX_1m_2026.csv")
    vix_store = pd.read_csv(root / "VIX1D_1m_2026.csv")
    assert list(spx_store.columns) == ["ts", "open", "high", "low", "close"]
    assert spx_store["ts"].iloc[0].startswith("2026-03-04 09:31")
    assert vix_store["ts"].iloc[0].startswith("2026-03-04 09:32")

    bars = history.load_day(day, root=root)
    # raw VIX1D row with bar-open label 10:00 is its 29th row (09:31 = index 0)
    i = int(np.nonzero(bars.ts == np.datetime64("2026-03-04T10:01", "m"))[0][0])
    assert bars.vix1d[i] == pytest.approx(15.0 + 0.01 * 29)
    # raw SPX row with bar-open label 10:00 is its 30th row (09:30 = index 0)
    assert bars.close[i] == pytest.approx(1000.0 + 0.25 * 30)
    assert bars.vix is None


def test_label_close_keeps_stamps_and_rejects_bar_open_rows(tmp_path):
    day = date(2026, 3, 5)
    root = tmp_path / "store"
    raw = tmp_path / "spx_close_labels.csv"
    _write_csv(raw, _minutes(day, time(9, 31), time(16, 0)))
    res = history.import_csvs([str(raw)], "SPX", root=root, label="close")
    assert res["added"] == 390
    bad = tmp_path / "spx_open_labels.csv"
    _write_csv(bad, _spx_open_labels(day))
    with pytest.raises(ValueError, match="09:30"):
        history.import_csvs([str(bad)], "SPX", root=tmp_path / "other", label="close")


def test_import_rejects_missing_columns_and_unknown_series(tmp_path):
    raw = tmp_path / "bad.csv"
    pd.DataFrame({"ts": ["2026-03-05 09:30:00"], "close": [1.0]}).to_csv(raw, index=False)
    with pytest.raises(ValueError, match="open"):
        history.import_csvs([str(raw)], "SPX", root=tmp_path / "store")
    with pytest.raises(ValueError, match="series"):
        history.import_csvs([str(raw)], "ACME", root=tmp_path / "store")


def test_import_drops_rows_outside_rth(tmp_path):
    day = date(2026, 3, 6)
    stamps = _minutes(day, time(8, 0), time(17, 0))
    raw = tmp_path / "spx_ext.csv"
    _write_csv(raw, stamps)
    res = history.import_csvs([str(raw)], "SPX", root=tmp_path / "store")
    assert res["added"] == 390          # open labels 09:30..15:59 -> close labels 09:31..16:00


def test_vix1d_leading_gap_uses_first_print(tmp_path):
    day = date(2026, 3, 9)
    root = tmp_path / "store"
    _write_csv(tmp_path / "spx.csv", _spx_open_labels(day))
    vstamps = [s for s in _minutes(day, time(9, 34), time(15, 59))
               if not (time(11, 0) <= s.time() <= time(11, 2))]
    vdf = _write_csv(tmp_path / "vix1d.csv", vstamps, base=15.0, step=0.01)
    history.import_csvs([str(tmp_path / "spx.csv")], "SPX", root=root)
    history.import_csvs([str(tmp_path / "vix1d.csv")], "VIX1D", root=root)

    bars = history.load_day(day, root=root)
    first = vdf["close"].iloc[0]                    # bar-open 09:34 -> bar-close 09:35
    assert bars.ts[4] == np.datetime64("2026-03-09T09:35", "m")
    np.testing.assert_allclose(bars.vix1d[:4], first)
    assert bars.vix1d[4] == pytest.approx(first)
    # bar-open 11:00..11:02 missing -> bar-close 11:01..11:03 carry the 11:00 close label
    i = int(np.nonzero(bars.ts == np.datetime64("2026-03-09T11:00", "m"))[0][0])
    np.testing.assert_allclose(bars.vix1d[i:i + 4], bars.vix1d[i])
    assert bars.vix1d[i + 4] != bars.vix1d[i]
    assert not np.isnan(bars.vix1d).any()


def test_day_excluded_when_spx_bars_missing(tmp_path):
    day = date(2026, 3, 10)
    root = tmp_path / "store"
    stamps = _spx_open_labels(day)[:350]
    _write_csv(tmp_path / "spx.csv", stamps)
    _write_csv(tmp_path / "vix1d.csv", _vix1d_open_labels(day), base=15.0, step=0.01)
    history.import_csvs([str(tmp_path / "spx.csv")], "SPX", root=root)
    history.import_csvs([str(tmp_path / "vix1d.csv")], "VIX1D", root=root)

    assert history.load_day(day, root=root) is None
    reason = history.exclusion_reason(day, root=root)
    assert reason.startswith("spx bars")
    assert reason == "spx bars 350/390"
    cov = history.coverage(root=root)
    assert cov["days"] == 1
    assert cov["excluded"] == {day: reason}


def test_small_spx_gap_is_forward_filled(tmp_path):
    day = date(2026, 3, 11)
    root = tmp_path / "store"
    stamps = [s for s in _spx_open_labels(day)
              if not (time(12, 0) <= s.time() <= time(12, 4))]      # 5 of 390 missing
    _write_csv(tmp_path / "spx.csv", stamps)
    _write_csv(tmp_path / "vix1d.csv", _vix1d_open_labels(day), base=15.0, step=0.01)
    history.import_csvs([str(tmp_path / "spx.csv")], "SPX", root=root)
    history.import_csvs([str(tmp_path / "vix1d.csv")], "VIX1D", root=root)

    bars = history.load_day(day, root=root)
    assert bars is not None and len(bars.ts) == 390
    i = int(np.nonzero(bars.ts == np.datetime64("2026-03-11T12:01", "m"))[0][0])
    prior = bars.close[i - 1]
    for arr in (bars.open, bars.high, bars.low, bars.close):
        np.testing.assert_allclose(arr[i:i + 5], prior)
    assert bars.close[i + 5] != prior


def test_day_excluded_without_vix1d(tmp_path):
    day = date(2026, 3, 12)
    root = tmp_path / "store"
    _write_csv(tmp_path / "spx.csv", _spx_open_labels(day))
    history.import_csvs([str(tmp_path / "spx.csv")], "SPX", root=root)
    assert history.load_day(day, root=root) is None
    assert history.exclusion_reason(day, root=root) == "no vix1d"


def test_vix_series_loaded_when_present(tmp_path):
    day = date(2026, 3, 13)
    root = _import_day(tmp_path, day)
    _write_csv(tmp_path / "vix.csv", _spx_open_labels(day), base=18.0, step=0.001)
    history.import_csvs([str(tmp_path / "vix.csv")], "VIX", root=root)
    bars = history.load_day(day, root=root)
    assert bars.vix is not None and len(bars.vix) == 390
    assert bars.vix[0] == pytest.approx(18.0)


def test_coverage_reports_each_series(tmp_path):
    days = [date(2030, 1, 2), date(2030, 1, 3), date(2030, 1, 4)]
    for d in days:
        root = _import_day(tmp_path, d)
    _write_csv(tmp_path / "vix.csv", _spx_open_labels(days[1]), base=18.0, step=0.001)
    history.import_csvs([str(tmp_path / "vix.csv")], "VIX", root=root)

    cov = history.coverage(root)

    assert cov["series"]["VIX"] == {"first": date(2030, 1, 3), "last": date(2030, 1, 3), "days": 1}
    assert cov["series"]["SPX"]["days"] == 3
    assert cov["series"]["VIX1D"] == {"first": days[0], "last": days[-1], "days": 3}
    assert cov["days"] == 3          # existing keys unchanged


def test_coverage_series_of_an_empty_store(tmp_path):
    cov = history.coverage(tmp_path / "store")
    assert cov["series"] == {s: {"first": None, "last": None, "days": 0} for s in history.SERIES}


def test_half_day_session_close(tmp_path):
    day = date(2026, 11, 27)          # day after Thanksgiving: NYSE early close
    root = _import_day(tmp_path, day)  # raw bars run to 15:59; the import keeps RTH only
    bars = history.load_day(day, root=root)
    assert bars is not None
    assert bars.session_close == time(13, 0)
    assert bars.flags["half_day"] is True
    assert bars.ts[-1] == np.datetime64("2026-11-27T13:00", "m")
    assert len(bars.ts) == 210


def test_fomc_flag_2024(tmp_path):
    day = date(2024, 1, 31)           # statement day of the Jan 30-31, 2024 meeting
    root = _import_day(tmp_path, day)
    bars = history.load_day(day, root=root)
    assert bars.flags["fomc"] is True
    assert bars.flags["half_day"] is False
    assert bars.flags["weekday"] == 2
    assert bars.session_close == time(16, 0)


def test_nfp_flag(tmp_path):
    day = date(2026, 3, 6)            # first Friday of the month
    root = _import_day(tmp_path, day)
    flags = history.load_day(day, root=root).flags
    assert flags["nfp"] is True and flags["fomc"] is False and flags["weekday"] == 4


def test_isolated_default_store_is_empty():
    """The autouse fixture points the module's default store at a missing directory."""
    assert history.trading_days(date(2024, 1, 1), date(2026, 12, 31)) == []
    assert history.coverage()["days"] == 0


def test_cli_import_and_coverage(tmp_path, capsys):
    day = date(2026, 3, 16)
    root = tmp_path / "store"
    _write_csv(tmp_path / "spx.csv", _spx_open_labels(day))
    _write_csv(tmp_path / "vix1d.csv", _vix1d_open_labels(day), base=15.0, step=0.01)
    assert history.main(["import", "--root", str(root), "--series", "SPX",
                         str(tmp_path / "spx.csv")]) == 0
    assert history.main(["import", "--root", str(root), "--series", "VIX1D", "--label", "open",
                         str(tmp_path / "vix1d.csv")]) == 0
    assert history.main(["coverage", "--root", str(root)]) == 0
    out = capsys.readouterr().out
    assert "days: 1" in out and "excluded: 0" in out
    assert "SPX: 1 day(s)  2026-03-16..2026-03-16" in out and "VIX: 0 day(s)  none" in out


# ---------------------------------------------------------------- import hardening

def test_import_drops_bad_prices_and_unaligned_stamps(tmp_path):
    day = date(2026, 3, 17)
    raw = tmp_path / "spx.csv"
    df = _write_csv(raw, _spx_open_labels(day))
    df.loc[10, "close"] = np.nan
    df.loc[20, "open"] = 0.0
    df.loc[30, "low"] = -1.0
    df.loc[40, "high"] = np.inf
    df.loc[50, "ts"] = "2026-03-17 10:20:30"          # not on a minute boundary
    df.to_csv(raw, index=False)

    res = history.import_csvs([str(raw)], "SPX", root=tmp_path / "store")

    assert res["dropped"] == 5 and res["added"] == 385
    stored = pd.read_csv(tmp_path / "store" / "SPX_1m_2026.csv")
    assert np.isfinite(stored[["open", "high", "low", "close"]].to_numpy()).all()
    assert (stored[["open", "high", "low", "close"]].to_numpy() > 0).all()


def test_import_drops_rows_on_non_session_days(tmp_path):
    session, saturday, holiday = date(2026, 3, 18), date(2026, 3, 21), date(2026, 4, 3)
    raw = tmp_path / "spx.csv"
    _write_csv(raw, _spx_open_labels(session) + _spx_open_labels(saturday)
               + _spx_open_labels(holiday))      # Apr 3 2026 is Good Friday

    res = history.import_csvs([str(raw)], "SPX", root=tmp_path / "store")

    assert res["added"] == 390 and res["dropped"] == 2 * 390
    assert history.trading_days(session, holiday, root=tmp_path / "store") == [session]

    # past the calendar's reach (about a year ahead) a weekday counts as a session
    far = tmp_path / "far.csv"
    _write_csv(far, _spx_open_labels(date(2099, 6, 1)) + _spx_open_labels(date(2099, 6, 6)))
    res = history.import_csvs([str(far)], "SPX", root=tmp_path / "far_store")
    assert res["added"] == 390 and res["dropped"] == 390     # Jun 6 2099 is a Saturday


def test_import_frame_matches_csv_import(tmp_path):
    day = date(2026, 3, 19)
    raw = tmp_path / "spx.csv"
    df = _write_csv(raw, _spx_open_labels(day))
    df["ts"] = pd.to_datetime(df["ts"])
    a = history.import_csvs([str(raw)], "SPX", root=tmp_path / "a")
    b = history.import_frame(df, "SPX", root=tmp_path / "b")
    assert a == b
    assert ((tmp_path / "a" / "SPX_1m_2026.csv").read_bytes()
            == (tmp_path / "b" / "SPX_1m_2026.csv").read_bytes())


def test_dedupe_policy_store_wins_unless_overwrite(tmp_path):
    day = date(2026, 3, 20)
    stamps = _spx_open_labels(day)
    root = tmp_path / "store"
    first = tmp_path / "first.csv"
    _write_csv(first, stamps, base=1000.0)
    history.import_csvs([str(first)], "SPX", root=root)

    second = tmp_path / "second.csv"
    _write_csv(second, stamps, base=2000.0)
    res = history.import_csvs([str(second)], "SPX", root=root)
    assert (res["added"], res["dupes"], res["replaced"]) == (0, 390, 0)
    stored = pd.read_csv(root / "SPX_1m_2026.csv")
    assert stored["close"].iloc[0] == pytest.approx(1000.0)            # the store wins

    res = history.import_csvs([str(second)], "SPX", root=root, overwrite=True)
    assert (res["added"], res["dupes"], res["replaced"]) == (0, 0, 390)
    stored = pd.read_csv(root / "SPX_1m_2026.csv")
    assert stored["close"].iloc[0] == pytest.approx(2000.0)
    assert len(stored) == 390

    # within one input the first row wins, with or without overwrite
    twice = pd.DataFrame({"ts": [datetime(2026, 3, 20, 9, 30)] * 2, "open": [5.0, 6.0],
                          "high": [5.0, 6.0], "low": [5.0, 6.0], "close": [5.0, 6.0]})
    for overwrite in (False, True):
        r = tmp_path / f"twice_{overwrite}"
        res = history.import_frame(twice, "SPX", root=r, overwrite=overwrite)
        assert (res["added"], res["dupes"]) == (1, 1)
        assert pd.read_csv(r / "SPX_1m_2026.csv")["close"].tolist() == [5.0]


def test_load_day_off_grid_stamp_raises_value_error(tmp_path):
    day = date(2026, 3, 23)
    root = _import_day(tmp_path, day)
    path = root / "SPX_1m_2026.csv"
    with open(path, "a", newline="") as f:        # a hand-edited row past the close
        f.write("2026-03-23 16:05:00,1.0,1.0,1.0,1.0\n")
    history._year_cached.cache_clear()

    with pytest.raises(ValueError, match="2026-03-23"):
        history.load_day(day, root=root)


# ---- final review: a session missing from the store is reported, not invisible ---------

def test_coverage_lists_a_fully_missing_session(tmp_path):
    root = tmp_path / "store"
    days = [date(2026, 7, 1), date(2026, 7, 2), date(2026, 7, 7)]   # Jul 3 is a holiday
    for d in days:
        _write_csv(tmp_path / f"spx_{d}.csv", _spx_open_labels(d))
        _write_csv(tmp_path / f"vix1d_{d}.csv", _vix1d_open_labels(d), base=15.0, step=0.01)
        history.import_csvs([str(tmp_path / f"spx_{d}.csv")], "SPX", root=root)
        history.import_csvs([str(tmp_path / f"vix1d_{d}.csv")], "VIX1D", root=root)

    cov = history.coverage(root=root)
    missing = date(2026, 7, 6)                                       # a Monday session
    assert cov["excluded"] == {missing: "spx bars 0/390"}
    assert (cov["days"], cov["usable"], cov["missing"]) == (4, 3, 1)
    assert history.missing_sessions(date(2026, 7, 1), date(2026, 7, 7), root=root) == [missing]
