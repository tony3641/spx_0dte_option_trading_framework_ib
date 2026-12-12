"""Fill calibration: skew correction, exit slippage and commissions fitted from real fills.

``python -m spx_trade_desk.sim.fillcal build --statement A.csv [--statement B.csv ...]``
reads IBKR Activity Statement CSVs (``tradelog.io.load_activity_statement``), replays each
SPXW put-spread entry on its day in the local 1-minute history store (``sim.history``) and
writes ``FILL_CALIBRATION_PATH`` = ``data/history/fill_calibration.json`` under the repo root
(``resources.HISTORY_DIR``; gitignored, because it is fitted from private statements):

- **Skew correction c(z, tau).** Per put-spread entry (0DTE, deduped on
  ``(entry_ts, right, k_short, k_long)`` because a try that exits in pieces repeats its
  entry): on the bar containing the entry second (the first bar-close label at or after it,
  rounded up to the minute), spot = that bar's close, solve the flat calendar IV at which
  ``HistoricalModelSource``'s BSM spread mid equals the real credit (``brentq`` on
  [1e-3, 8]; real credits are taken as fills at mid). ``log(flat IV / model IV at the short
  strike with c = 1)`` is one sample, filed under the short strike's (tau bucket, nearest
  z node) with z and tau exactly as ``HistoricalModelSource`` defines them. Two shrunk
  stages: a per-tau-bucket level pooled over every z,
  ``level[b] = sum(log c) / (n_b + SHRINK_N)``, then a per-cell residual on what is left,
  ``resid = sum(log c - level[b]) / (n + SHRINK_N)``; the cell is ``level[b] + resid``. So a
  sparse cell stays near its bucket's level, an empty cell takes the level, and a bucket
  with no entries stays at 0 (c = 1). The grid is ``pricing_tables.TAU_CENTERS`` x
  ``Z_GRID``; log c is stored. Beyond the z grid ``CTable`` blends to c = 1.
- **Exit slippage.** Put-spread early closes that are a spread price at their second
  (``same_second_close``), not a roll, and at a loss (``exit_debit > credit``):
  ``(exit_debit - model mark) / TICK`` with the mark from the source built WITH the fitted
  c, on the bar containing the exit second. Stored as median / p25 / p75 / p90 / n.
- **Commissions** per contract per leg: ``comm / (2 x qty)``. Opens: one per deduped entry
  (all rights; pieces summed). Closes: every ``early_close`` row with ``close_comm > 0``
  (expired legs pay none). Medians.

``holdout="odd-months"`` (default) fits on the even calendar months only (by entry month), so
the odd months are out of sample for ``replay validate``; ``"none"`` fits on everything. The
split applies to all three fits. Pricing tables per day: the tier "auto" would select
(``select_tables`` with the library model and the Cold default; the VIX1D prior close is
the previous stored day's last VIX1D print).

``load_calibration`` returns None when the file is missing; a corrupt file or another
``version`` logs a warning and returns None (never raises). Callers pass
``FILL_CALIBRATION_PATH`` read from this module at call time, so the test session's
isolation (which repoints the module attribute) reaches them.

Imports of pandas, the history store and the trade-log loader are deferred: the sim engine
imports this module, and spawned sim workers must stay light.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
from dataclasses import dataclass
from datetime import date, datetime, time
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Sequence, Union

import numpy as np

from spx_trade_desk.resources import FILL_CALIBRATION_PATH

if TYPE_CHECKING:                                   # pragma: no cover
    from spx_trade_desk.sim.historical_source import CTable
    from spx_trade_desk.sim.pricing_tables import PricingTables

logger = logging.getLogger(__name__)

VERSION = 1
SHRINK_N = 20                     # shrinkage: sum / (n + SHRINK_N), per bucket level and per cell
TICK = 0.05                       # SPX spread tick, per spread
IV_BRACKET = (1e-3, 8.0)          # calendar IV search range for the flat-IV solve
HOLDOUTS = ("odd-months", "none")
_SESSION_OPEN = time(9, 30)


@dataclass
class FillCalibration:
    c_table: "CTable"
    slippage_ticks: dict          # {"median", "p25", "p75", "p90"} ticks (NaN = no sample), "n"
    commission_open: float        # $ per contract per leg (median; NaN = no sample)
    commission_close: float
    provenance: dict


# ---------------------------------------------------------------------------- helpers

def _check_holdout(holdout: str) -> str:
    if holdout not in HOLDOUTS:
        raise ValueError(f"holdout must be one of {HOLDOUTS}, got {holdout!r}")
    return holdout


def _is_train(month: int, holdout: str) -> bool:
    return holdout == "none" or month % 2 == 0


def _bar_index(bars, when) -> int:
    """Index of the bar containing ``when``: the first close label >= when rounded up to the
    minute (an entry at 10:00:30 uses the bar labelled 10:01); ``len(ts)`` after the close."""
    import pandas as pd
    ceil = pd.Timestamp(when).ceil("min").to_datetime64().astype("datetime64[m]")
    return int(np.searchsorted(bars.ts, ceil, side="left"))


def _quantiles(x: Sequence[float]) -> dict:
    a = np.asarray(x, dtype=float)
    if not len(a):
        return {"median": math.nan, "p25": math.nan, "p75": math.nan, "p90": math.nan, "n": 0}
    p25, med, p75, p90 = np.percentile(a, [25, 50, 75, 90])
    return {"median": float(med), "p25": float(p25), "p75": float(p75), "p90": float(p90),
            "n": int(len(a))}


def _median(x: Sequence[float]) -> float:
    return float(np.median(x)) if len(x) else math.nan


class _Days:
    """Per-day bars, exclusion reasons and pricing tables, loaded once per build."""

    def __init__(self, history_root=None, tables: Optional["PricingTables"] = None):
        from spx_trade_desk.sim import history
        self.history = history
        self.root = history_root
        self.fixed_tables = tables
        self._bars: Dict[date, object] = {}
        self._why: Dict[date, Optional[str]] = {}
        self._tables: Dict[date, "PricingTables"] = {}
        self._sources: Dict[tuple, object] = {}
        self._model = self._cold = None
        self.tiers: Dict[str, int] = {}

    def reason(self, day: date) -> Optional[str]:
        """None when the day replays, else ``day_missing`` / ``day_excluded``."""
        if day not in self._why:
            why = self.history.exclusion_reason(day, self.root)
            if why is None:
                self._bars[day] = self.history.load_day(day, self.root)
                if self._bars[day] is None:                       # pragma: no cover
                    why = "excluded"
            self._why[day] = (None if why is None
                              else "day_missing" if why.startswith("spx bars 0/")
                              else "day_excluded")
        return self._why[day]

    def bars(self, day: date):
        return self._bars[day] if self.reason(day) is None else None

    def _vix1d_prev(self, day: date) -> Optional[float]:
        from datetime import timedelta
        for d in reversed(self.history.trading_days(day - timedelta(days=10),
                                                   day - timedelta(days=1), self.root)):
            b = self.bars(d)
            if b is not None and len(b.vix1d) and math.isfinite(float(b.vix1d[-1])):
                return float(b.vix1d[-1])
        return None

    def tables(self, day: date) -> "PricingTables":
        if self.fixed_tables is not None:
            return self.fixed_tables
        if day not in self._tables:
            from spx_trade_desk.sim import library
            from spx_trade_desk.sim.pricing_tables import load_cold, read_model_file, select_tables
            if self._cold is None:
                self._cold = load_cold()
                self._model, err = read_model_file(library.MODEL_PATH)
                if err:
                    logger.warning(err)
            t, info, _ = select_tables(self._model, self._cold, "auto", self._vix1d_prev(day), day)
            self._tables[day] = t
            self.tiers[info["tier"]] = self.tiers.get(info["tier"], 0) + 1
        return self._tables[day]

    def source(self, day: date, c_table=None):
        from spx_trade_desk.sim.historical_source import HistoricalModelSource
        key = (day, id(c_table))
        if key not in self._sources:
            self._sources[key] = HistoricalModelSource(self.bars(day), self.tables(day), c_table)
        return self._sources[key]


def _flat_iv(src, t: int, spot: float, k_short: float, k_long: float,
             credit: float) -> Optional[float]:
    """Calendar IV at which the BSM spread mid on ``src``'s clock equals ``credit``."""
    from scipy.optimize import brentq

    from spx_trade_desk.sim.clock import CAL_TO_SIM
    from spx_trade_desk.sim.pricing import bsm_put
    T = float(src.t_sim[t])
    ks = np.array([k_short, k_long], dtype=float)

    def gap(iv: float) -> float:
        p = bsm_put(spot, ks, T, src.rate, iv * CAL_TO_SIM)
        return float(p[0] - p[1]) - credit

    lo, hi = IV_BRACKET
    g_lo, g_hi = gap(lo), gap(hi)
    if not (math.isfinite(g_lo) and math.isfinite(g_hi)) or g_lo * g_hi > 0:
        return None
    return float(brentq(gap, lo, hi, xtol=1e-12))


def _two_stage(sums: np.ndarray, counts: np.ndarray):
    """(log c per (tau bucket, z node), level per bucket): the bucket level pooled over z
    plus the cell's shrunk residual around it (an empty cell is the level)."""
    level = sums.sum(axis=1) / (counts.sum(axis=1) + SHRINK_N)            # (n_tau,)
    resid = (sums - counts * level[:, None]) / (counts + SHRINK_N)
    return level[:, None] + resid, level


def _months(dates) -> List[str]:
    return sorted({f"{d.year:04d}-{d.month:02d}" for d in dates})


# ---------------------------------------------------------------------------- the fit

def fit(fills, holdout: str = "odd-months", history_root=None,
        tables: Optional["PricingTables"] = None) -> FillCalibration:
    """Fit a ``FillCalibration`` from a fills frame (``load_activity_statement.FILLS_COLUMNS``).

    ``history_root`` is the history store (None: ``history.HISTORY_DIR``); ``tables`` fixes
    the pricing tables for every day (None: the tier "auto" resolves per day).
    """
    import pandas as pd

    from spx_trade_desk.sim.historical_source import CTable
    from spx_trade_desk.sim.pricing_tables import N_TAU, N_Z, TAU_CENTERS, Z_GRID, Z_STEP, tau_bucket

    _check_holdout(holdout)
    days = _Days(history_root, tables)
    df = fills.copy()
    df["entry_ts"] = pd.to_datetime(df["entry_ts"])
    df["exit_ts"] = pd.to_datetime(df["exit_ts"])
    entry_day = df["entry_ts"].dt.date
    train = np.array([_is_train(d.month, holdout) for d in entry_day], dtype=bool)
    key = ["entry_ts", "right", "k_short", "k_long"]
    entries = (df.assign(is_train=train)
               .groupby(key, sort=True, as_index=False)
               .agg(expiry=("expiry", "first"), credit=("credit", "first"), qty=("qty", "sum"),
                    open_comm=("open_comm", "sum"), is_train=("is_train", "first")))

    # --- c(z, tau): one sample per put-spread entry
    sums = np.zeros((N_TAU, N_Z))
    counts = np.zeros((N_TAU, N_Z), dtype=int)
    skipped: Dict[str, int] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    used_days: List[date] = []
    for e in entries.itertuples(index=False):
        when = e.entry_ts.to_pydatetime()
        day = when.date()
        if e.right != "P":
            skip("call")
            continue
        if not e.is_train:
            skip("holdout")
            continue
        if pd.Timestamp(e.expiry).date() != day:
            skip("not_0dte")
            continue
        why = days.reason(day)
        if why is not None:
            skip(why)
            continue
        bars = days.bars(day)
        t = _bar_index(bars, when)
        if when.time() < _SESSION_OPEN or t >= len(bars.ts):
            skip("outside_session")
            continue
        src = days.source(day)
        if src.tau_min[t] <= 0.0:
            skip("at_close")
            continue
        spot = float(bars.close[t])
        flat = _flat_iv(src, t, spot, float(e.k_short), float(e.k_long), float(e.credit))
        if flat is None:
            skip("no_iv_root")
            continue
        z = float(src.z(t, spot, [float(e.k_short)])[0])
        j = int(round((z - Z_GRID[0]) / Z_STEP))
        if not 0 <= j < N_Z:
            skip("z_off_grid")
            continue
        model_iv = float(src.iv_cal(t, spot, [float(e.k_short)])[0])
        b = int(tau_bucket(float(src.tau_min[t])))
        sums[b, j] += math.log(flat / model_iv)
        counts[b, j] += 1
        used_days.append(day)
    log_c, level = _two_stage(sums, counts)
    c_table = CTable(z_grid=np.asarray(Z_GRID, dtype=float),
                     tau_centers=np.asarray(TAU_CENTERS, dtype=float),
                     log_c=log_c, counts=counts)

    # --- exit slippage against the model mark with the fitted c
    stops = df[train & (df["right"] == "P") & (df["exit_kind"] == "early_close")
               & df["same_second_close"].astype(bool) & ~df["rolled"].astype(bool)
               & (df["exit_debit"] > df["credit"])]
    ticks: List[float] = []
    slip_skipped: Dict[str, int] = {}
    for r in stops.itertuples(index=False):
        when = r.exit_ts.to_pydatetime()
        day = when.date()
        if day != r.entry_ts.date() or pd.Timestamp(r.expiry).date() != day:
            reason = "not_0dte"
        else:
            reason = days.reason(day)
        if reason is None:
            bars = days.bars(day)
            t = _bar_index(bars, when)
            if when.time() < _SESSION_OPEN or t >= len(bars.ts):
                reason = "outside_session"
        if reason is not None:
            slip_skipped[reason] = slip_skipped.get(reason, 0) + 1
            continue
        src = days.source(day, c_table)
        m = src.mark(t, float(bars.close[t]), np.array([r.k_short, r.k_long], dtype=float))
        ticks.append((float(r.exit_debit) - float(m[0] - m[1])) / TICK)

    # --- commissions per contract per leg
    opens = entries[entries["is_train"] & (entries["open_comm"] > 0) & (entries["qty"] > 0)]
    open_pc = (opens["open_comm"] / (2.0 * opens["qty"])).tolist()
    closes = df[train & (df["exit_kind"] == "early_close") & (df["close_comm"] > 0)
                & (df["qty"] > 0)]
    close_pc = (closes["close_comm"] / (2.0 * closes["qty"])).tolist()

    all_days = sorted(set(entry_day))
    provenance = {
        "from": all_days[0].isoformat() if all_days else None,
        "to": all_days[-1].isoformat() if all_days else None,
        "split": holdout,
        "train_months": _months(d for d, k in zip(entry_day, train) if k),
        "holdout_months": _months(d for d, k in zip(entry_day, train) if not k),
        "rows": int(counts.sum()),
        "skipped": int(sum(skipped.values())),
        "skipped_by_reason": dict(sorted(skipped.items())),
        "fit_days": len(set(used_days)),
        "cells_n_ge_20": int((counts >= SHRINK_N).sum()),
        "shrink_n": SHRINK_N,
        "fit": "two-stage: tau-bucket level + shrunk cell residual",
        "tau_level_log_c": _plain(level.tolist()),
        "tau_level_n": [int(n) for n in counts.sum(axis=1)],
        "tick": TICK,
        "slippage_rows": len(ticks),
        "slippage_skipped": dict(sorted(slip_skipped.items())),
        "commission_open_rows": len(open_pc),
        "commission_close_rows": len(close_pc),
        "pricing_tiers": dict(sorted(days.tiers.items())) if tables is None else {"fixed": 1},
    }
    return FillCalibration(c_table=c_table, slippage_ticks=_quantiles(ticks),
                           commission_open=_median(open_pc), commission_close=_median(close_pc),
                           provenance=provenance)


def load_fills(statement_paths: Sequence[Union[str, Path]]):
    """The fills frame of every statement, concatenated (overlapping statements deduped)."""
    import pandas as pd

    from spx_trade_desk.tradelog.io.load_activity_statement import (FILLS_COLUMNS,
                                                                     load_activity_trades,
                                                                     load_cash_settlements,
                                                                     spread_tries)
    frames = []
    for p in statement_paths:
        f = spread_tries(load_activity_trades(p), load_cash_settlements(p))
        if len(f):
            frames.append(f)
    if not frames:
        return pd.DataFrame(columns=list(FILLS_COLUMNS))
    df = pd.concat(frames, ignore_index=True)
    # A try in two overlapping statements appears twice with the same pieces.
    return df.drop_duplicates(["entry_ts", "right", "k_short", "k_long", "exit_ts", "qty",
                               "exit_kind"]).reset_index(drop=True)


def build(statement_paths: List[str], out: Path = FILL_CALIBRATION_PATH,
          holdout: str = "odd-months", history_root=None,
          tables: Optional["PricingTables"] = None) -> FillCalibration:
    """Fit from IBKR Activity Statement CSVs and write the calibration JSON to ``out``."""
    _check_holdout(holdout)
    cal = fit(load_fills(statement_paths), holdout=holdout, history_root=history_root,
              tables=tables)
    cal.provenance["statements"] = len(statement_paths)
    cal.provenance["built"] = datetime.now().isoformat(timespec="seconds")
    save_calibration(cal, out)
    return cal


# ---------------------------------------------------------------------------- persistence

def _num(x) -> Optional[float]:
    x = float(x)
    return x if math.isfinite(x) else None


def _list(a) -> list:
    a = np.asarray(a, dtype=float)
    if a.ndim == 1:
        return [_num(v) for v in a]
    return [_list(r) for r in a]


def _plain(v):
    """JSON-safe copy: numpy scalars to Python, NaN to None."""
    if isinstance(v, dict):
        return {str(k): _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    if isinstance(v, (bool, np.bool_)):
        return bool(v)
    if isinstance(v, (int, np.integer)):
        return int(v)
    if isinstance(v, (float, np.floating)):
        return _num(v)
    return v


def to_dict(cal: FillCalibration) -> dict:
    c = cal.c_table
    return {"version": VERSION,
            "c_table": {"z_grid": _list(c.z_grid), "tau_centers": _list(c.tau_centers),
                        "log_c": _list(c.log_c),
                        "counts": [[int(n) for n in row] for row in np.asarray(c.counts)]},
            "slippage_ticks": _plain(cal.slippage_ticks),
            "commission_open": _num(cal.commission_open),
            "commission_close": _num(cal.commission_close),
            "provenance": _plain(cal.provenance)}


def _float(v) -> float:
    return math.nan if v is None else float(v)


def from_dict(d: dict) -> FillCalibration:
    from spx_trade_desk.sim.historical_source import CTable
    if not isinstance(d, dict) or d.get("version") != VERSION:
        raise ValueError(f"version {d.get('version') if isinstance(d, dict) else None!r} "
                         f"is not {VERSION}")
    c = d["c_table"]
    z = np.array(_float_list(c["z_grid"]), dtype=float)
    tau = np.array(_float_list(c["tau_centers"]), dtype=float)
    log_c = np.array([_float_list(r) for r in c["log_c"]], dtype=float)
    counts = np.array(c["counts"], dtype=int)
    if (z.ndim != 1 or len(z) < 2 or not np.all(np.diff(z) > 0) or tau.ndim != 1
            or log_c.shape != (len(tau), len(z)) or counts.shape != log_c.shape):
        raise ValueError("c_table shapes do not match its grid")
    slip = {k: (int(v) if k == "n" else _float(v)) for k, v in d["slippage_ticks"].items()}
    slip["median"]                                               # required by resolve_costs
    return FillCalibration(c_table=CTable(z_grid=z, tau_centers=tau, log_c=log_c, counts=counts),
                           slippage_ticks=slip,
                           commission_open=_float(d["commission_open"]),
                           commission_close=_float(d["commission_close"]),
                           provenance=dict(d.get("provenance") or {}))


def _float_list(v) -> list:
    return [_float(x) for x in v]


def save_calibration(cal: FillCalibration, path: Path = FILL_CALIBRATION_PATH) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(to_dict(cal), indent=1, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def load_calibration(path: Path = FILL_CALIBRATION_PATH) -> Optional[FillCalibration]:
    """The fitted calibration at ``path``; None when the file is missing, or (with a
    warning) unreadable, corrupt or of another version. Never raises."""
    path = Path(path)
    try:
        if not path.exists():
            return None
        return from_dict(json.loads(path.read_text(encoding="utf-8")))
    except Exception as e:
        logger.warning(f"fill calibration {path.name} unusable ({e!r}); ignoring it")
        return None


# ---------------------------------------------------------------------------- CLI

def _summary(cal: FillCalibration, out: Path) -> str:
    p = cal.provenance
    s = cal.slippage_ticks
    lc = np.asarray(cal.c_table.log_c)[np.asarray(cal.c_table.counts) > 0]
    rng = f"[{lc.min():+.3f}, {lc.max():+.3f}]" if lc.size else "n/a"

    def fmt(x):
        return "n/a" if x is None or not math.isfinite(x) else f"{x:.2f}"
    lines = [f"fill calibration written to {out}",
             f"  split {p['split']}: train {len(p['train_months'])} months, "
             f"held out {len(p['holdout_months'])}",
             f"  c fit: {p['rows']} entries used, {p['skipped']} skipped {p['skipped_by_reason']}",
             f"  cells: {int((np.asarray(cal.c_table.counts) > 0).sum())} filled, "
             f"{p['cells_n_ge_20']} with n >= {SHRINK_N}; log c range {rng}",
             "  tau-bucket levels (log c, n): " + ", ".join(
                 f"{fmt(v) if v is None else f'{v:+.3f}'} ({n})"
                 for v, n in zip(p["tau_level_log_c"], p["tau_level_n"])),
             f"  slippage: n={s['n']} median {fmt(s['median'])} p90 {fmt(s['p90'])} ticks",
             f"  commissions: open rows {p['commission_open_rows']}, "
             f"close rows {p['commission_close_rows']}"]
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m spx_trade_desk.sim.fillcal",
                                 description="Fit the replay fill calibration from IBKR "
                                             "Activity Statement CSVs.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    b = sub.add_parser("build", help="fit and write the calibration JSON")
    b.add_argument("--statement", action="append", required=True,
                   help="an IBKR Activity Statement CSV (repeatable)")
    b.add_argument("--out", default=None, help="output JSON (default: the history store's)")
    b.add_argument("--holdout", default="odd-months", choices=HOLDOUTS)
    args = ap.parse_args(argv)
    out = Path(args.out) if args.out else FILL_CALIBRATION_PATH
    cal = build(args.statement, out=out, holdout=args.holdout)
    print(_summary(cal, out))
    return 0


if __name__ == "__main__":                          # pragma: no cover
    raise SystemExit(main())
