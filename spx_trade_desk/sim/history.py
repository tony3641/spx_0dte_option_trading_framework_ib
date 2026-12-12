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
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

from spx_trade_desk.market.hours import is_fomc_day, is_nfp_day, is_short_trading_day
from spx_trade_desk.resources import HISTORY_DIR
from spx_trade_desk.sim.clock import session_close_time

SERIES = ("SPX", "VIX1D", "VIX")
COLUMNS = ["ts", "open", "high", "low", "close"]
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


def _years_present(series: str, root=None) -> list[int]:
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

def _read_raw(path: str) -> pd.DataFrame:
    df = pd.read_csv(path)
    missing = [c for c in COLUMNS if c not in df.columns]
    if missing:
        raise ValueError(f"{path}: missing column(s) {missing}; need {COLUMNS}")
    df = df[COLUMNS].copy()            # unknown columns (an empty 'date', ...) are ignored
    df["ts"] = pd.to_datetime(df["ts"]).astype("datetime64[s]")
    for c in ("open", "high", "low", "close"):
        df[c] = pd.to_numeric(df[c], errors="raise").astype(float)
    return df


def _rth_mask(ts: pd.Series) -> np.ndarray:
    """True for bar-close stamps 09:31..that day's session close."""
    days = ts.dt.date
    closes = days.map({d: _session_close(d) for d in days.unique()})
    tod = ts.dt.time
    return ((tod >= FIRST_BAR) & (tod <= closes)).to_numpy()


def import_csvs(paths: list[str], series: str, root=None, label: str = "open") -> dict:
    """Merge 1-minute CSVs (columns ``ts,open,high,low,close``; others ignored) into the store.

    ``label="open"`` (IB bar-open stamps, the review's CSVs) shifts every row by +1 minute to
    the bar-close label; ``label="close"`` keeps the stamps. Rows outside 09:31..session close
    after the shift are dropped. Rows whose ts is already in the store, or repeats within the
    input, are skipped (the first one wins).

    Returns ``{"added": n, "dupes": n, "dropped": n}`` (dropped = outside RTH).
    """
    _check_series(series)
    if label not in LABELS:
        raise ValueError(f"label must be one of {LABELS}, got {label!r}")
    frames = [_read_raw(p) for p in paths]
    raw = pd.concat(frames, ignore_index=True) if frames else pd.DataFrame(columns=COLUMNS)
    if label == "close" and len(raw) and (raw["ts"].dt.time == time(9, 30)).any():
        raise ValueError("label='close' but rows are stamped 09:30: these look like bar-open "
                         "labels (import with label='open')")
    if label == "open":
        raw["ts"] = raw["ts"] + pd.Timedelta(minutes=1)
    keep = _rth_mask(raw["ts"]) if len(raw) else np.zeros(0, dtype=bool)
    dropped = int((~keep).sum())
    raw = raw[keep]

    added = dupes = 0
    for year, part in raw.groupby(raw["ts"].dt.year, sort=True):
        path = series_path(series, int(year), root)
        existing = _read_store_frame(path) if path.exists() else pd.DataFrame(columns=COLUMNS)
        n_before = len(existing)
        merged = pd.concat([existing, part], ignore_index=True) if n_before else part
        merged = merged.drop_duplicates(subset="ts", keep="first").sort_values("ts")
        new = len(merged) - n_before
        added += new
        dupes += len(part) - new
        if new:
            _write_store(path, merged)
    return {"added": added, "dupes": dupes, "dropped": dropped}


def _write_store(path: Path, df: pd.DataFrame) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    out = df[COLUMNS].copy()
    out["ts"] = pd.to_datetime(out["ts"]).dt.strftime(_TS_FORMAT)
    tmp = path.with_suffix(".csv.tmp")
    out.to_csv(tmp, index=False, lineterminator="\n")
    os.replace(tmp, path)


# ---------------------------------------------------------------- day access

def trading_days(start: date, end: date, root=None) -> list[date]:
    """Days in ``[start, end]`` with at least one SPX row in the store."""
    days: set[date] = set()
    for year in range(start.year, end.year + 1):
        y = _year("SPX", year, root)
        if len(y.ts):
            days.update(pd.DatetimeIndex(np.unique(y.ts.astype("datetime64[D]"))).date)
    return sorted(d for d in days if start <= d <= end)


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


def _spx_on_grid(grid: np.ndarray, y: _Year, sl: slice):
    ts = y.ts[sl]
    pos = ((ts - grid[0]) // _MIN).astype(np.int64)
    n = len(grid)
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
    o, h, lo, c = _spx_on_grid(grid, y, sl)
    vy, vsl = _day_slice("VIX1D", day, root)
    vix1d = _carry(grid, vy.ts[vsl], vy.close[vsl])
    xy, xsl = _day_slice("VIX", day, root)
    vix = _carry(grid, xy.ts[xsl], xy.close[xsl]) if xsl.stop > xsl.start else None
    return DayBars(day=day, ts=grid, open=o, high=h, low=lo, close=c, vix1d=vix1d, vix=vix,
                   session_close=_session_close(day), flags=day_flags(day))


def coverage(root=None) -> dict:
    """``{"days": n, "usable": n, "excluded": {date: reason}, "first": d, "last": d}``
    over every day with an SPX row in the store."""
    years = _years_present("SPX", root)
    days = trading_days(date(years[0], 1, 1), date(years[-1], 12, 31), root) if years else []
    excluded = {}
    for d in days:
        reason = exclusion_reason(d, root)
        if reason is not None:
            excluded[d] = reason
    return {"days": len(days), "usable": len(days) - len(excluded), "excluded": excluded,
            "first": days[0] if days else None, "last": days[-1] if days else None}


# ---------------------------------------------------------------- CLI

def _print_coverage(cov: dict) -> None:
    print(f"days: {cov['days']}  usable: {cov['usable']}  "
          f"first: {cov['first']}  last: {cov['last']}")
    print(f"excluded: {len(cov['excluded'])}")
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
    ref = sub.add_parser("refresh", help="fetch missing days from TWS (not yet available)")
    ref.add_argument("--since", default=None)
    ref.add_argument("--root", default=None)
    args = ap.parse_args(argv)

    if args.cmd == "import":
        res = import_csvs(args.paths, args.series, root=args.root, label=args.label)
        print(f"{args.series}: added {res['added']}, dupes {res['dupes']}, "
              f"dropped outside RTH {res['dropped']}")
        return 0
    if args.cmd == "coverage":
        _print_coverage(coverage(root=args.root))
        return 0
    print("refresh is not implemented yet")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
