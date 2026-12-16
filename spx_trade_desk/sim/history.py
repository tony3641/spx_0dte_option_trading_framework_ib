"""Local 1-minute history store for replaying real days (spec section 1).

One CSV per series per year, ``{root}/{SERIES}_1m_{YYYY}.csv`` with the header
``ts,open,high,low,close``. ``ts`` is ET-naive ISO and RTH only, with bar-CLOSE labels:
the bar stamped 09:31 covers 09:30-09:31, which is how ``clock.bar_tau_minutes`` reads
bars. The store is gitignored local data (``resources.HISTORY_DIR``).

Every function takes ``root=None`` and resolves it to this module's ``HISTORY_DIR`` at call
time, so the test session's isolation (which repoints the module attribute) reaches them.

Read-only with respect to IB: nothing here places, modifies or cancels orders.
"""
import argparse
import functools
import os
import sys
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from spx_trade_desk.market.hours import (is_fomc_day, is_nfp_day, is_short_trading_day,
                                         nyse_calendar_range, nyse_sessions)
from spx_trade_desk.resources import HISTORY_DIR
from spx_trade_desk.sim.clock import session_close_time
from spx_trade_desk.sim.history_lock import HistoryLocked, history_lock

SERIES = ("SPX", "VIX1D", "VIX")
COLUMNS = ["ts", "open", "high", "low", "close"]
_PRICES = COLUMNS[1:]
LABELS = ("open", "close")
FIRST_BAR = time(9, 31)                 # bar-close label of the 09:30-09:31 bar
MAX_MISSING_FRAC = 0.05                 # a day missing more SPX bars than this is excluded
_TS_FORMAT = "%Y-%m-%d %H:%M:%S"
_MIN = np.timedelta64(1, "m")


@dataclass
class DayBars:
    day: date
    ts: np.ndarray              # datetime64[m], ET-naive, bar-close labels 09:31..close
    open: np.ndarray            # SPX, small gaps forward-filled
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray
    vix1d: np.ndarray           # forward-filled, leading gap = first print
    vix: Optional[np.ndarray]   # None when the store has no VIX rows for the day
    session_close: time         # clock.session_close_time(day)
    flags: dict                 # {"half_day", "fomc", "nfp", "weekday"}


# ---------------------------------------------------------------- paths and caches

def _root(root) -> Path:
    return Path(root) if root is not None else HISTORY_DIR


def _check_series(series: str) -> str:
    if series not in SERIES:
        raise ValueError(f"unknown series {series!r}; expected one of {SERIES}")
    return series


def series_path(series: str, year: int, root=None) -> Path:
    return _root(root) / f"{_check_series(series)}_1m_{year}.csv"


@functools.lru_cache(maxsize=None)
def _session_close(d: date) -> time:
    return session_close_time(d)


def expected_bars(d: date) -> int:
    """Bar-close stamps 09:31..session close inclusive: 390 on a full day, 210 on a half day."""
    close = _session_close(d)
    return (close.hour * 60 + close.minute) - (FIRST_BAR.hour * 60 + FIRST_BAR.minute) + 1


@dataclass(frozen=True)
class _Year:
    ts: np.ndarray      # datetime64[m], sorted, unique
    open: np.ndarray
    high: np.ndarray
    low: np.ndarray
    close: np.ndarray


_EMPTY = _Year(np.array([], dtype="datetime64[m]"), *(np.array([], dtype=float),) * 4)


def _read_store_frame(path: Path) -> pd.DataFrame:
    df = pd.read_csv(path)
    df["ts"] = pd.to_datetime(df["ts"]).astype("datetime64[s]")
    return df[COLUMNS]


@functools.lru_cache(maxsize=32)
def _year_cached(path_str: str, mtime_ns: int, size: int) -> _Year:
    df = _read_store_frame(Path(path_str))
    return _Year(df["ts"].to_numpy().astype("datetime64[m]"),
                 *(df[c].to_numpy(dtype=float) for c in ("open", "high", "low", "close")))


def _year(series: str, year: int, root=None) -> _Year:
    path = series_path(series, year, root)
    try:
        st = path.stat()
    except FileNotFoundError:
        return _EMPTY
    return _year_cached(str(path), st.st_mtime_ns, st.st_size)


def _day_slice(series: str, d: date, root=None) -> tuple[_Year, slice]:
    y = _year(series, d.year, root)
    lo = np.datetime64(d.isoformat(), "m")
    hi = lo + np.timedelta64(1, "D")
    return y, slice(int(np.searchsorted(y.ts, lo, "left")), int(np.searchsorted(y.ts, hi, "left")))


def years_present(series: str, root=None) -> list[int]:
    base = _root(root)
    if not base.is_dir():
        return []
    years = []
    for p in base.glob(f"{series}_1m_*.csv"):
        tail = p.stem.rsplit("_", 1)[-1]
        if tail.isdigit():
            years.append(int(tail))
    return sorted(years)


# ---------------------------------------------------------------- import

def _normalize(df: pd.DataFrame, source: str) -> pd.DataFrame:
    missing = [c for c in COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"{source}: missing column(s) {missing}; need {COLUMNS}")
    df = df[COLUMNS].copy()            # unknown columns (an empty 'date', ...) are ignored
    df["ts"] = pd.to_datetime(df["ts"]).astype("datetime64[s]")
    for c in _PRICES:
        df[c] = pd.to_numeric(df[c], errors="raise").astype(float)
    return df


def _read_raw(path: str) -> pd.DataFrame:
    return _normalize(pd.read_csv(path), str(path))


def _rth_mask(ts: pd.Series) -> np.ndarray:
    """True for bar-close stamps 09:31..that day's session close."""
    days = ts.dt.date
    closes = days.map({d: _session_close(d) for d in days.unique()})
    tod = ts.dt.time
    return ((tod >= FIRST_BAR) & (tod <= closes)).to_numpy()


def _session_mask(days: pd.Series) -> np.ndarray:
    """True for NYSE session days. A day outside the calendar's range (it reaches about a
    year ahead; invented test data lives further out) counts when it is a weekday."""
    first, last = nyse_calendar_range()
    covered = ((days >= first) & (days <= last)).to_numpy()
    in_cal = days.isin(set(nyse_sessions(days.min(), days.max()))).to_numpy()
    weekday = np.array([d.weekday() < 5 for d in days], dtype=bool)
    return np.where(covered, in_cal, weekday)


def _keep_mask(raw: pd.DataFrame) -> np.ndarray:
    """Rows worth storing: finite, positive OHLC; a whole-minute stamp; an NYSE session day;
    inside 09:31..that session's close."""
    prices = raw[_PRICES].to_numpy()
    keep = np.isfinite(prices).all(axis=1) & (prices > 0).all(axis=1)
    keep &= (raw["ts"].dt.second == 0).to_numpy()
    keep &= _session_mask(raw["ts"].dt.date)
    if keep.any():
        keep[keep] = _rth_mask(raw["ts"][keep])
    return keep


def import_csvs(paths: list[str], series: str, root=None, label: str = "open",
                overwrite: bool = False) -> dict:
    """Merge 1-minute CSVs (columns ``ts,open,high,low,close``; others ignored) into the store.

    See ``import_frame`` for the label, filtering and dedupe rules. Takes the history-store
    lock like ``import_frame``; raises ``HistoryLocked`` when another process is writing it.
    """
    _check_series(series)
    _check_label(label)
    frames = [_read_raw(p) for p in paths]
    raw = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=COLUMNS)
    with history_lock(root, owner=f"import {series}"):
        return _merge(raw, series, root, label, overwrite)


def import_frame(df: pd.DataFrame, series: str, root=None, label: str = "open",
                 overwrite: bool = False) -> dict:
    """Merge a frame with columns ``ts,open,high,low,close`` (ET-naive stamps) into the store.

    ``label="open"`` (IB bar-open stamps) shifts every row by +1 minute to the bar-close label;
    ``label="close"`` keeps the stamps. Rows are dropped when any price is non-finite or
    <= 0, the stamp is not on a whole minute, the day is not an NYSE session, or the stamp is
    outside 09:31..session close after the shift.

    Dedupe: within one input the first row of a ts wins. A ts already in the store keeps the
    stored row (counted in ``dupes``), unless ``overwrite`` is True: then the incoming row
    replaces it (counted in ``replaced``).

    Returns ``{"added": n, "dupes": n, "dropped": n, "replaced": n}``. Raises
    ``spx_trade_desk.sim.history_lock.HistoryLocked`` when another process is writing the
    store.
    """
    _check_series(series)
    _check_label(label)
    frame = _normalize(df, "frame")
    with history_lock(root, owner=f"import {series}"):
        return _merge(frame, series, root, label, overwrite)


def import_frame_locked(df: pd.DataFrame, series: str, root=None, label: str = "open",
                        overwrite: bool = False) -> dict:
    """``import_frame`` without taking the lock: the caller already holds ``history_lock``.

    The same checks, filtering and merge as ``import_frame``. The lock is keyed by
    thread and asyncio task, so a worker thread cannot re-enter its caller's hold and would be
    refused; ``history_fetch.refresh`` holds the lock for its whole run and merges here through
    ``asyncio.to_thread``, which keeps the year-file rewrite off the event loop. Anything that
    does not already hold the lock calls ``import_frame`` instead.
    """
    _check_series(series)
    _check_label(label)
    return _merge(_normalize(df, "frame"), series, root, label, overwrite)


def _check_label(label: str) -> None:
    if label not in LABELS:
        raise ValueError(f"label must be one of {LABELS}, got {label!r}")


def _merge(raw: pd.DataFrame, series: str, root, label: str, overwrite: bool) -> dict:
    out = {"added": 0, "dupes": 0, "dropped": 0, "replaced": 0}
    if not len(raw):
        return out
    if label == "close" and (raw["ts"].dt.time == time(9, 30)).any():
        raise ValueError("label='close' but rows are stamped 09:30: these look like bar-open "
                         "labels (import with label='open')")
    if label == "open":
        raw["ts"] = raw["ts"] + pd.Timedelta(minutes=1)
    keep = _keep_mask(raw)
    out["dropped"] = int((~keep).sum())
    raw = raw[keep]
    deduped = raw.drop_duplicates(subset="ts", keep="first")
    out["dupes"] = len(raw) - len(deduped)

    for year, part in deduped.groupby(deduped["ts"].dt.year, sort=True):
        path = series_path(series, int(year), root)
        existing = _read_store_frame(path) if path.exists() else pd.DataFrame(columns=COLUMNS)
        in_store = part["ts"].isin(existing["ts"]).to_numpy()
        n_in_store = int(in_store.sum())
        new = len(part) - n_in_store
        if overwrite:
            kept = existing[~existing["ts"].isin(part["ts"])]
            merged = pd.concat([kept, part], ignore_index=True) if len(kept) else part
            out["replaced"] += n_in_store
        else:
            fresh = part[~in_store]
            merged = pd.concat([existing, fresh], ignore_index=True) if len(existing) else fresh
            out["dupes"] += n_in_store
        out["added"] += new
        if new or (overwrite and n_in_store):
            _write_store(path, merged.sort_values("ts"))
    return out


def _write_store(path: Path, df: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    out = df[COLUMNS].copy()
    out["ts"] = pd.to_datetime(out["ts"]).dt.strftime(_TS_FORMAT)
    tmp = path.with_suffix(".csv.tmp")
    out.to_csv(tmp, index=False, lineterminator="\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------- day access

def series_days(series: str, start: date, end: date, root=None) -> list[date]:
    """Days in ``[start, end]`` with at least one row of ``series`` in the store."""
    _check_series(series)
    days: set[date] = set()
    for year in range(start.year, end.year + 1):
        y = _year(series, year, root)
        if len(y.ts):
            days.update(pd.DatetimeIndex(np.unique(y.ts.astype("datetime64[D]"))).date)
    return sorted(d for d in days if start <= d <= end)


def trading_days(start: date, end: date, root=None) -> list[date]:
    """Days in ``[start, end]`` with at least one SPX row in the store."""
    return series_days("SPX", start, end, root)


def days_without(series: str, start: date, end: date, root=None) -> list[date]:
    """Trading days (an SPX row) in ``[start, end]`` without a single row of ``series``."""
    have = set(series_days(series, start, end, root))
    return [d for d in trading_days(start, end, root) if d not in have]


def missing_sessions(start: date, end: date, root=None) -> list[date]:
    """NYSE sessions in ``[start, end]`` without a single SPX row in the store. The exchange
    calendar reaches about a year ahead; days past it are not checked."""
    have = set(trading_days(start, end, root))
    return [d for d in nyse_sessions(start, end) if d not in have]


def first_day(series: str, root=None) -> Optional[date]:
    """The earliest day with a row of ``series`` in the store, or None when it has none."""
    for year in years_present(_check_series(series), root):
        y = _year(series, year, root)
        if len(y.ts):
            return pd.Timestamp(y.ts[0]).date()
    return None


def last_day(series: str, root=None) -> Optional[date]:
    """The latest day with a row of ``series`` in the store, or None when it has none."""
    for year in reversed(years_present(_check_series(series), root)):
        y = _year(series, year, root)
        if len(y.ts):
            return pd.Timestamp(y.ts[-1]).date()
    return None


def exclusion_reason(day: date, root=None) -> Optional[str]:
    """Why ``day`` cannot be replayed, or None when it can."""
    y, sl = _day_slice("SPX", day, root)
    n, expected = sl.stop - sl.start, expected_bars(day)
    if expected - n > MAX_MISSING_FRAC * expected:
        return f"spx bars {n}/{expected}"
    _, vsl = _day_slice("VIX1D", day, root)
    if vsl.stop == vsl.start:
        return "no vix1d"
    return None


def _grid(day: date) -> np.ndarray:
    base = np.datetime64(datetime.combine(day, FIRST_BAR), "m")
    return base + np.arange(expected_bars(day)) * _MIN


def _carry(grid: np.ndarray, ts: np.ndarray, values: np.ndarray) -> np.ndarray:
    """Last value at or before each grid stamp; stamps before the first print take it."""
    j = np.searchsorted(ts, grid, side="right") - 1
    return values[np.clip(j, 0, None)]


def _spx_on_grid(day: date, grid: np.ndarray, y: _Year, sl: slice):
    ts = y.ts[sl]
    pos = ((ts - grid[0]) // _MIN).astype(np.int64)
    n = len(grid)
    off = (pos < 0) | (pos >= n)
    if off.any():
        raise ValueError(f"{day.isoformat()}: stored SPX stamp {ts[off][0]} is off the bar grid "
                         f"{grid[0]}..{grid[-1]} (hand-edited store file?)")
    have = np.zeros(n, dtype=bool)
    have[pos] = True
    if have.all():
        return tuple(a[sl].copy() for a in (y.open, y.high, y.low, y.close))
    o, h, lo, c = (np.empty(n) for _ in range(4))
    for full, src in ((o, y.open), (h, y.high), (lo, y.low), (c, y.close)):
        full[pos] = src[sl]
    idx = np.arange(n)
    last = np.maximum.accumulate(np.where(have, idx, -1))
    # a missing bar is flat at the prior close; a leading gap is flat at the first open
    fill = np.where(last >= 0, c[np.clip(last, 0, None)], o[pos[0]])
    for full in (o, h, lo, c):
        full[~have] = fill[~have]
    return o, h, lo, c


def day_flags(day: date) -> dict:
    return {"half_day": bool(is_short_trading_day(day)), "fomc": bool(is_fomc_day(day)),
            "nfp": bool(is_nfp_day(day)), "weekday": day.weekday()}


def load_day(day: date, root=None) -> Optional[DayBars]:
    """The day's bars on the full 09:31..close grid, or None when the day is excluded."""
    if exclusion_reason(day, root) is not None:
        return None
    grid = _grid(day)
    y, sl = _day_slice("SPX", day, root)
    o, h, lo, c = _spx_on_grid(day, grid, y, sl)
    vy, vsl = _day_slice("VIX1D", day, root)
    vix1d = _carry(grid, vy.ts[vsl], vy.close[vsl])
    xy, xsl = _day_slice("VIX", day, root)
    vix = _carry(grid, xy.ts[xsl], xy.close[xsl]) if xsl.stop > xsl.start else None
    return DayBars(day=day, ts=grid, open=o, high=h, low=lo, close=c, vix1d=vix1d, vix=vix,
                   session_close=_session_close(day), flags=day_flags(day))


def coverage(root=None) -> dict:
    """``{"days": n, "usable": n, "missing": n, "excluded": {date: reason}, "first": d,
    "last": d, "series": {...}}`` over the NYSE sessions from the store's first to its last SPX
    day. A session with no SPX row at all (a refresh that failed, say) counts as a day, is
    excluded as ``spx bars 0/N`` and is counted in ``missing``. ``series`` maps every series to
    ``{"first": d, "last": d, "days": n}``: its stored days over that SPX span (None, None, 0
    when it has none there)."""
    years = years_present("SPX", root)
    days = trading_days(date(years[0], 1, 1), date(years[-1], 12, 31), root) if years else []
    missing = missing_sessions(days[0], days[-1], root) if days else []
    days = sorted(set(days) | set(missing))
    excluded = {}
    for d in days:
        reason = exclusion_reason(d, root)
        if reason is not None:
            excluded[d] = reason
    series = {}
    for name in SERIES:
        have = series_days(name, days[0], days[-1], root) if days else []
        series[name] = {"first": have[0] if have else None, "last": have[-1] if have else None,
                        "days": len(have)}
    return {"days": len(days), "usable": len(days) - len(excluded), "missing": len(missing),
            "excluded": excluded, "first": days[0] if days else None,
            "last": days[-1] if days else None, "series": series}


# ---------------------------------------------------------------- CLI

def _print_coverage(cov: dict) -> None:
    print(f"days: {cov['days']}  usable: {cov['usable']}  "
          f"first: {cov['first']}  last: {cov['last']}")
    for name, c in cov.get("series", {}).items():
        span = f"{c['first']}..{c['last']}" if c["days"] else "none"
        print(f"  {name}: {c['days']} day(s)  {span}")
    print(f"excluded: {len(cov['excluded'])} (sessions with no SPX bars at all: "
          f"{cov.get('missing', 0)})")
    by_reason: dict[str, int] = {}
    for reason in cov["excluded"].values():
        key = "spx bars" if reason.startswith("spx bars") else reason
        by_reason[key] = by_reason.get(key, 0) + 1
    for key, n in sorted(by_reason.items()):
        print(f"  {key}: {n}")
    for d, reason in sorted(cov["excluded"].items()):
        print(f"  {d.isoformat()}  {reason}")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m spx_trade_desk.sim.history",
                                 description="Local 1-minute history store for replay.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    imp = sub.add_parser("import", help="merge 1-minute CSVs into the store")
    imp.add_argument("--series", required=True, choices=SERIES)
    imp.add_argument("--label", default="open", choices=LABELS,
                     help="whether the CSV stamps are bar-open (IB, default) or bar-close")
    imp.add_argument("--root", default=None, help="store directory (default: HISTORY_DIR)")
    imp.add_argument("paths", nargs="+")
    cov = sub.add_parser("coverage", help="print the coverage report")
    cov.add_argument("--root", default=None)
    ref = sub.add_parser("refresh", help="fetch missing sessions from TWS (read-only)")
    ref.add_argument("--since", default=None, type=date.fromisoformat,
                     help="first day to fill, YYYY-MM-DD (default: the day after the store's "
                          "last day)")
    ref.add_argument("--until", default=None, type=date.fromisoformat,
                     help="last day to fill (default: the last completed session)")
    ref.add_argument("--root", default=None)
    args = ap.parse_args(argv)

    if args.cmd == "import":
        try:
            res = import_csvs(args.paths, args.series, root=args.root, label=args.label)
        except HistoryLocked as e:
            print(f"import not started: {e}", file=sys.stderr)
            return 1
        print(f"{args.series}: added {res['added']}, dupes {res['dupes']}, dropped "
              f"{res['dropped']} (outside RTH, non-session day or bad price)")
        return 0
    if args.cmd == "coverage":
        _print_coverage(coverage(root=args.root))
        return 0
    from spx_trade_desk.sim import history_fetch   # lazy: replay never loads the IB layer
    return history_fetch.cli_refresh(args.since, args.until, root=args.root)


if __name__ == "__main__":
    raise SystemExit(main())
