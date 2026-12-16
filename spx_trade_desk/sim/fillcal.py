"""Fill calibration: skew correction, exit slippage and commissions fitted from real fills.

``python -m spx_trade_desk.sim.fillcal build --statement A.csv [--statement B.csv ...]``
reads IBKR Activity Statement CSVs (``tradelog.io.load_activity_statement``), replays each
SPXW put-spread entry on its day in the local 1-minute history store (``sim.history``) and
writes ``FILL_CALIBRATION_PATH`` = ``data/history/fill_calibration.json`` under the repo root
(``resources.HISTORY_DIR``; gitignored, because it is fitted from private statements):

- **Per-leg skew correction and selloff stress term**, one joint fit. The source prices
  each leg at its own IV,
  ``ATM x f(z) x c(z, tau) x exp(beta x stress[t] + gamma x stress[t] x clip(z))`` with
  ``log c = level(tau) + slope(tau) x clip(z)`` (``historical_source.SkewCorrection``, per
  ``pricing_tables.TAU_CENTERS`` bucket, linear in tau between centres) and ``stress`` =
  ``STRESS_VAR`` of the real day's bars (``historical_source.stress_series``: the drawdown
  from the session's running high in daily sigmas); gamma is a drawdown-dependent skew slope
  (positive: after a selloff the short's IV rises relative to the deeper long's, the wing
  flattening a level term cannot produce). ``scipy.optimize.least_squares`` fits
  (level[0..6], slope[0..6], beta, gamma) from zeros, soft_l1 with ``f_scale = F_SCALE`` on
  the data rows only (robust to bad prints; ``_soft_l1_rows`` with a linear loss, so the
  ridge rows stay quadratic), on two kinds of residuals, both weighted 1:

  - entries: ``log(model spread mid / real credit)`` per put-spread entry (0DTE, deduped on
    ``(entry_ts, right, k_short, k_long)`` because a try that exits in pieces repeats its
    entry), on the bar containing the entry second (the first bar-close label at or after
    it, rounded up to the minute), spot = that bar's close; real credits are taken as fills
    at mid;
  - stop exits: ``log(model spread mid / real exit_debit)`` over the slippage sample below,
    on the bar containing the exit second.

  Each residual prices both legs through ``historical_source.leg_sigma_sim``, the same
  definition the source marks with, so the fit cannot drift from pricing. Residuals are in
  log-IV units: each log-price residual is divided by its sample's sensitivity
  ``d log(model mid) / d log IV`` (a uniform shift of both legs, central difference at zero
  correction, floored at ``SENSITIVITY_FLOOR`` so near-ATM samples cannot blow up), fixed
  for the whole fit. Each bucket's level is a time-of-day curve plus a deviation,
  ``level_b = a + b x log(tau_centre_b / 60) + d_b``, so the curve learns the common level
  and the late-day rise from every entry. A ridge prior adds ``sqrt(lambda) x param`` per
  parameter: ``CURVE_LAMBDA`` for a and b, ``SKEW_LAMBDA`` for every deviation d_b and
  slope (with IV-unit residuals, the same shrinkage as the old ``sum / (n + 20)``, now
  toward the curve), ``BETA_LAMBDA`` for beta (bounded at >= 0) and ``GAMMA_LAMBDA`` for
  gamma (either sign). The stored per-bucket level is the curve plus its deviation. Each sample's legs (uncorrected IV, z, BSM
  inputs) and sensitivity are precomputed once; the optimizer only re-applies the
  correction.
- **Exit slippage**: what a replay stop pays over the model mid. ``engine.run_exits`` fills a
  stop at the model mid mark + ``slip``, so the calibration measures exactly that gap: over
  put-spread early closes that are a spread price at their second (``same_second_close``),
  not a roll, and at a loss (``exit_debit > credit``),
  ``(exit_debit - model spread mid) / TICK``, with the mid from the source built WITH the
  fitted skew and stress, on the bar containing the exit second. It therefore holds the bid/ask
  crossing, execution slippage AND whatever the model still misprices at the stop (the
  stop exits are in the skew fit, so it should sit near 0 when the fit works). Stored as
  median / p25 / p75 / p90 / n.
- **Commissions** per contract per leg: ``comm / (2 x qty)``. Opens: one per deduped entry
  (all rights; pieces summed). Closes: every ``early_close`` row with ``close_comm > 0``
  (expired legs pay none). Medians.

``holdout="odd-months"`` (default) fits on the even calendar months only (by entry month), so
the odd months are out of sample for ``replay validate``; ``"none"`` fits on everything. The
split applies to every fit. Pricing tables per day: the tier "auto" would select
(``select_tables`` with the library model and the Cold default; the VIX1D prior close is
the previous stored day's last VIX1D print).

``load_calibration`` returns None when the file is missing; a corrupt file or another
``version`` (1: no stress term; 2: the flat-IV c table; rebuild them) logs a warning and
returns None (never raises). ``load_calibration``, ``save_calibration`` and ``build`` with no
path resolve this module's ``FILL_CALIBRATION_PATH`` at call time (as ``engine.resolve_costs``
does), so the test session's isolation (which repoints the module attribute) reaches them.

Imports of pandas, the history store and the trade-log loader are deferred: the sim engine
imports this module, and spawned sim workers must stay light.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
from dataclasses import dataclass, field
from datetime import date, datetime, time
from pathlib import Path
from typing import TYPE_CHECKING, Dict, List, Optional, Sequence, Union

import numpy as np

from spx_trade_desk.resources import FILL_CALIBRATION_PATH

if TYPE_CHECKING:                                   # pragma: no cover
    from spx_trade_desk.sim.historical_source import SkewCorrection
    from spx_trade_desk.sim.pricing_tables import PricingTables

logger = logging.getLogger(__name__)

VERSION = 3                       # 2: the stress term; 3: the joint per-leg skew fit
STRESS_VAR = "dd_high"            # historical_source.STRESS_VARS; chosen on the user's fills
SKEW_LAMBDA = 20.0                # ridge lambda of every tau bucket's level deviation and slope
CURVE_LAMBDA = 1.0                # ridge lambda of the level curve's a and b
CURVE_TAU = 60.0                  # minutes at which the curve's log term is 0
BETA_LAMBDA = 1.0                 # ridge lambda of the stress beta
GAMMA_LAMBDA = 1.0                # ridge lambda of the stress skew slope gamma
LOSS = "soft_l1"                  # robust loss of the data rows (the ridge rows stay quadratic)
F_SCALE = 0.1                     # its soft margin, in log IV (the residuals' units)
MID_FLOOR = 1e-4                  # model spread mid floor inside the log residual
SENSITIVITY_FLOOR = 0.5           # floor of d log(mid) / d log IV, the residual's IV-unit divisor
SENSITIVITY_STEP = 1e-4           # log-IV step of its central difference
TICK = 0.05                       # SPX spread tick, per spread
HOLDOUTS = ("odd-months", "none")
_SESSION_OPEN = time(9, 30)


@dataclass
class FillCalibration:
    skew: "SkewCorrection"
    slippage_ticks: dict          # {"median", "p25", "p75", "p90"} ticks (NaN = no sample), "n"
    commission_open: float        # $ per contract per leg (median; NaN = no sample)
    commission_close: float
    provenance: dict
    stress: dict = field(default_factory=lambda: {"var": STRESS_VAR, "beta": 0.0, "gamma": 0.0,
                                                  "n": 0})


# ---------------------------------------------------------------------------- helpers

def _check_holdout(holdout: str) -> str:
    if holdout not in HOLDOUTS:
        raise ValueError(f"holdout must be one of {HOLDOUTS}, got {holdout!r}")
    return holdout


def is_train(month: int, holdout: str) -> bool:
    """True when an entry month is fitted on under ``holdout`` (``odd-months``: even months)."""
    return holdout == "none" or month % 2 == 0


def bar_index(bars, when) -> int:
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


def model_source(bars, tables: "PricingTables", cal: Optional[FillCalibration] = None,
                 ema_min: int = 0, bar_seconds: int = 60):
    """The ``HistoricalModelSource`` of one day priced with ``cal``'s skew correction and
    stress term (beta, gamma, var; None: no correction, no stress). The one construction
    path: ``Days.source`` (fit, validation) and replay's day source both call it."""
    from spx_trade_desk.sim.historical_source import HistoricalModelSource
    if cal is None:
        return HistoricalModelSource(bars, tables, bar_seconds=bar_seconds,
                                     stress_var=STRESS_VAR, vix1d_ema_min=ema_min)
    return HistoricalModelSource(bars, tables, skew=cal.skew, bar_seconds=bar_seconds,
                                 stress_beta=float(cal.stress["beta"]),
                                 stress_gamma=float(cal.stress["gamma"]),
                                 stress_var=str(cal.stress["var"]), vix1d_ema_min=ema_min)


class Days:
    """Per-day bars, exclusion reasons, pricing tables and sources, loaded once per build
    (also the day store ``replay`` and ``replay_report`` price against)."""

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

    def source(self, day: date, cal: Optional["FillCalibration"] = None, ema_min: int = 0):
        """The day's ``HistoricalModelSource`` priced with ``cal``'s skew correction and
        stress term (None: no correction, no stress), cached per (day, cal, ema_min)."""
        key = (day, id(cal), int(ema_min))
        if key not in self._sources:
            src = model_source(self.bars(day), self.tables(day), cal, ema_min=ema_min)
            self._sources[key] = (cal, src)          # holding cal keeps its id unique
        return self._sources[key][1]


# ---------------------------------------------------------------------------- the samples

ENTRY_KEY = ["entry_ts", "right", "k_short", "k_long"]


def entry_frame(df, train: np.ndarray):
    """One row per entry (a try that exits in pieces repeats its entry): deduped on
    ``ENTRY_KEY``, with the first credit and expiry, summed qty and opening commission, and
    ``is_train`` from the row mask ``train``."""
    return (df.assign(is_train=train)
            .groupby(ENTRY_KEY, sort=True, as_index=False)
            .agg(expiry=("expiry", "first"), credit=("credit", "first"), qty=("qty", "sum"),
                 open_comm=("open_comm", "sum"), is_train=("is_train", "first")))


def stop_mask(df):
    """The stop-exit (slippage) sample rows, any month: put-spread early closes that are a
    spread price at their second (``same_second_close``), not a roll, at a loss."""
    return ((df["right"] == "P") & (df["exit_kind"] == "early_close")
            & df["same_second_close"].astype(bool) & ~df["rolled"].astype(bool)
            & (df["exit_debit"] > df["credit"]))


def locate_entry(days: Days, e) -> tuple:
    """(skip reason or None, bar) of an entry row (``entry_ts``, ``expiry``): 0DTE, a
    replayable day, inside the session and before the close bar. Bar = the one containing
    the entry second."""
    import pandas as pd
    when = pd.Timestamp(e.entry_ts).to_pydatetime()
    day = when.date()
    if pd.Timestamp(e.expiry).date() != day:
        return "not_0dte", -1
    why = days.reason(day)
    if why is not None:
        return why, -1
    t = bar_index(days.bars(day), when)
    if when.time() < _SESSION_OPEN or t >= len(days.bars(day).ts):
        return "outside_session", -1
    if days.source(day).tau_min[t] <= 0.0:
        return "at_close", -1
    return None, t


def locate_exit(days: Days, r) -> tuple:
    """(skip reason or None, bar) of an exit row (``entry_ts``, ``exit_ts``, ``expiry``):
    exited on its 0DTE entry day, a replayable day, inside the session. Bar = the one
    containing the exit second."""
    import pandas as pd
    when = pd.Timestamp(r.exit_ts).to_pydatetime()
    day = when.date()
    if day != pd.Timestamp(r.entry_ts).date() or pd.Timestamp(r.expiry).date() != day:
        return "not_0dte", -1
    why = days.reason(day)
    if why is not None:
        return why, -1
    t = bar_index(days.bars(day), when)
    if when.time() < _SESSION_OPEN or t >= len(days.bars(day).ts):
        return "outside_session", -1
    return None, t


def _soft_l1_rows(r: np.ndarray) -> np.ndarray:
    """Data rows transformed so that their plain sum of squares is soft_l1's cost:
    t = f sign(r) sqrt(2 (sqrt(1 + (r/f)^2) - 1)), written as r sqrt(2 / (sqrt(1 + u) + 1))
    with u = (r/f)^2 (smooth through 0). The fit runs ``least_squares`` with a linear loss
    on [t, ridge rows], so the robust loss never reaches the ridge rows."""
    r = np.asarray(r, dtype=float)
    u = (r / F_SCALE) ** 2
    return r * np.sqrt(2.0 / (np.sqrt(1.0 + u) + 1.0))


def _robust_cost(rows: np.ndarray) -> float:
    """The fit's cost of its residual vector (soft_l1-transformed data rows, then the
    quadratic ridge rows): half the sum of squares, as ``least_squares`` reports it."""
    rows = np.asarray(rows, dtype=float)
    return float(0.5 * rows @ rows)


def _median_or_none(x) -> Optional[float]:
    x = np.asarray(x, dtype=float)
    return float(np.median(x)) if x.size else None


def _med_abs(r) -> Optional[float]:
    r = np.asarray(r, dtype=float)
    return float(np.median(np.abs(r))) if r.size else None


def _months(dates) -> List[str]:
    return sorted({f"{d.year:04d}-{d.month:02d}" for d in dates})


# ---------------------------------------------------------------------------- the fit

def fit(fills, holdout: str = "odd-months", history_root=None,
        tables: Optional["PricingTables"] = None,
        stress_beta: Optional[float] = None,
        stress_gamma: Optional[float] = None) -> FillCalibration:
    """Fit a ``FillCalibration`` from a fills frame (``load_activity_statement.FILLS_COLUMNS``).

    ``history_root`` is the history store (None: ``history.HISTORY_DIR``); ``tables`` fixes
    the pricing tables for every day (None: the tier "auto" resolves per day);
    ``stress_beta`` / ``stress_gamma`` fix the stress weight / stress skew slope instead of
    fitting them (None: fit).
    """
    import pandas as pd
    from scipy.optimize import least_squares

    from spx_trade_desk.sim.clock import sim_rate
    from spx_trade_desk.sim.historical_source import SkewCorrection, leg_sigma_sim
    from spx_trade_desk.sim.pricing import RISK_FREE_RATE, bsm_put
    from spx_trade_desk.sim.pricing_tables import N_TAU, TAU_CENTERS, tau_bucket

    _check_holdout(holdout)
    for name, v in (("stress_beta", stress_beta), ("stress_gamma", stress_gamma)):
        if v is not None and not math.isfinite(float(v)):
            raise ValueError(f"{name} must be finite, got {v!r}")
    if stress_beta is not None and float(stress_beta) < 0.0:
        raise ValueError(f"stress_beta must be >= 0, got {stress_beta!r}")
    days = Days(history_root, tables)
    df = fills.copy()
    df["entry_ts"] = pd.to_datetime(df["entry_ts"])
    df["exit_ts"] = pd.to_datetime(df["exit_ts"])
    entry_day = df["entry_ts"].dt.date
    train = np.array([is_train(d.month, holdout) for d in entry_day], dtype=bool)
    entries = entry_frame(df, train)

    # --- entry samples: (is_exit, day, bar, spot, k_short, k_long, real price)
    skipped: Dict[str, int] = {}

    def skip(reason: str) -> None:
        skipped[reason] = skipped.get(reason, 0) + 1

    used_days: List[date] = []
    samples: List[tuple] = []
    for e in entries.itertuples(index=False):
        day = e.entry_ts.date()
        if e.right != "P":
            skip("call")
            continue
        if not e.is_train:
            skip("holdout")
            continue
        if not float(e.credit) > 0.0:
            skip("no_credit")
            continue
        why, t = locate_entry(days, e)
        if why is not None:
            skip(why)
            continue
        samples.append((False, day, t, float(days.bars(day).close[t]), float(e.k_short),
                        float(e.k_long), float(e.credit)))
        used_days.append(day)
    n_entries = len(samples)

    # --- the stop exits (the slippage sample); those before the close bar join the fit
    stops = df[train & stop_mask(df)]
    exits: List[tuple] = []                       # (row, day, bar, spot)
    slip_skipped: Dict[str, int] = {}
    exit_skipped: Dict[str, int] = {}
    for r in stops.itertuples(index=False):
        reason, t = locate_exit(days, r)
        if reason is not None:
            slip_skipped[reason] = slip_skipped.get(reason, 0) + 1
            continue
        day = r.exit_ts.date()
        spot = float(days.bars(day).close[t])
        exits.append((r, day, t, spot))
        if days.source(day).tau_min[t] <= 0.0:
            exit_skipped["at_close"] = exit_skipped.get("at_close", 0) + 1
        elif not float(r.exit_debit) > 0.0:
            exit_skipped["no_debit"] = exit_skipped.get("no_debit", 0) + 1
        else:
            samples.append((True, day, t, spot, float(r.k_short), float(r.k_long),
                            float(r.exit_debit)))
    n_exits = len(samples) - n_entries

    # --- precomputed once: each leg's uncorrected IV and z, BSM inputs, tau, stress
    n = len(samples)
    base = np.ones((n, 2))
    zs = np.zeros((n, 2))
    strikes = np.ones((n, 2))
    spot = np.ones(n)
    T = np.ones(n)
    tau = np.zeros(n)
    x = np.zeros(n)
    target = np.ones(n)
    is_exit = np.zeros(n, dtype=bool)
    for i, (ex, day, t, s, ks, kl, price) in enumerate(samples):
        src = days.source(day)
        base[i], zs[i] = src.base_iv(t, s, [ks, kl])
        strikes[i] = (ks, kl)
        spot[i], T[i], tau[i] = s, float(src.t_sim[t]), float(src.tau_min[t])
        x[i], target[i], is_exit[i] = float(src.stress[t]), price, ex
    rate = sim_rate(RISK_FREE_RATE)
    centers = np.asarray(TAU_CENTERS, dtype=float)
    bucket = np.asarray(tau_bucket(tau), dtype=int) if n else np.zeros(0, dtype=int)
    n_e = np.bincount(bucket[~is_exit], minlength=N_TAU)
    n_x = np.bincount(bucket[is_exit], minlength=N_TAU)
    fit_beta, fit_gamma = stress_beta is None, stress_gamma is None
    log_tau = np.log(centers / CURVE_TAU)
    i_beta = 2 + 2 * N_TAU                # parameter order: a, b, deviation, slope, beta, gamma
    i_gamma = i_beta + int(fit_beta)
    prior_w = np.sqrt(np.concatenate([np.full(2, CURVE_LAMBDA), np.full(2 * N_TAU, SKEW_LAMBDA)]
                                     + ([[BETA_LAMBDA]] if fit_beta else [])
                                     + ([[GAMMA_LAMBDA]] if fit_gamma else [])))

    def unpack(p: np.ndarray):
        beta = float(p[i_beta]) if fit_beta else float(stress_beta)
        gamma = float(p[i_gamma]) if fit_gamma else float(stress_gamma)
        level = p[0] + p[1] * log_tau + p[2:2 + N_TAU]
        return level, p[2 + N_TAU:2 + 2 * N_TAU], beta, gamma

    def log_mid(sig) -> np.ndarray:
        put = bsm_put(spot[:, None], strikes, T[:, None], rate, sig)
        return np.log(np.maximum(put[:, 0] - put[:, 1], MID_FLOOR))

    # each sample's d log(mid) / d log IV at zero correction: the residual's IV-unit divisor
    h = SENSITIVITY_STEP
    sens = np.maximum((log_mid(leg_sigma_sim(base, zs, tau[:, None], stress_log=h))
                       - log_mid(leg_sigma_sim(base, zs, tau[:, None], stress_log=-h)))
                      / (2.0 * h), SENSITIVITY_FLOOR)
    log_target = np.log(target)

    def price_resid(p: np.ndarray) -> np.ndarray:
        level, slope, beta, gamma = unpack(p)
        skew = SkewCorrection(tau_centers=centers, level=level, slope=slope)
        sig = leg_sigma_sim(base, zs, tau[:, None], skew=skew, stress_log=beta * x[:, None],
                            stress_slope=gamma * x[:, None])
        return log_mid(sig) - log_target

    def data_resid(p: np.ndarray) -> np.ndarray:
        return price_resid(p) / sens

    def resid(p: np.ndarray) -> np.ndarray:
        return np.concatenate([_soft_l1_rows(data_resid(p)), prior_w * p])

    p0 = np.zeros(2 + 2 * N_TAU + int(fit_beta) + int(fit_gamma))
    r0 = resid(p0)
    if n:
        lo = np.full(p0.shape, -np.inf)
        if fit_beta:
            lo[i_beta] = 0.0
        # dogbox: trf would move the on-bound start (beta = 0) to 1e-10 and seed its trust
        # radius from that norm, so its first steps are too small to beat ftol
        res = least_squares(resid, p0, bounds=(lo, np.full(p0.shape, np.inf)),
                            loss="linear", method="dogbox")
        p_hat, nfev, status = res.x, int(res.nfev), int(res.status)
    else:
        p_hat, nfev, status = p0, 0, 0
    if fit_beta:
        p_hat[i_beta] = max(0.0, float(p_hat[i_beta]))
    level, slope, beta, gamma = unpack(p_hat)
    r1 = resid(p_hat)
    skew = SkewCorrection(tau_centers=centers, level=np.array(level, dtype=float),
                          slope=np.array(slope, dtype=float))
    d0, d1 = data_resid(p0), data_resid(p_hat)
    q0, q1 = price_resid(p0), price_resid(p_hat)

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
        "rows": n_entries,
        "skipped": int(sum(skipped.values())),
        "skipped_by_reason": dict(sorted(skipped.items())),
        "fit_days": len(set(used_days)),
        "fit": "joint per-leg skew (level = time-of-day curve + deviation, + slope x clip(z) "
               "per tau bucket), stress beta and "
               "stress skew slope gamma: least_squares on entries and stop exits, log-IV "
               f"residuals, {LOSS} (f_scale {F_SCALE}) on the data rows, quadratic ridge",
        "skew_level": _plain(list(skew.level)),
        "skew_slope": _plain(list(skew.slope)),
        "level_curve": {"a": float(p_hat[0]), "b": float(p_hat[1]), "tau_ref": CURVE_TAU,
                        "dev": _plain(list(p_hat[2:2 + N_TAU])), "lambda": CURVE_LAMBDA,
                        "dev_lambda": SKEW_LAMBDA},
        "skew_z_clip": [skew.z_lo, skew.z_hi],
        "skew_n_entries": [int(v) for v in n_e],
        "skew_n_exits": [int(v) for v in n_x],
        "skew_lambda": SKEW_LAMBDA,
        "beta_lambda": BETA_LAMBDA,
        "gamma_lambda": GAMMA_LAMBDA,
        "cost_before": _robust_cost(r0),
        "cost_after": _robust_cost(r1),
        "resid_units": "log IV",
        "sensitivity_floor": SENSITIVITY_FLOOR,
        "sensitivity_median": {"entries": _median_or_none(sens[~is_exit]),
                               "exits": _median_or_none(sens[is_exit])},
        "resid_median_abs": {"entries": [_med_abs(d0[~is_exit]), _med_abs(d1[~is_exit])],
                             "exits": [_med_abs(d0[is_exit]), _med_abs(d1[is_exit])]},
        "price_resid_median_abs": {"entries": [_med_abs(q0[~is_exit]), _med_abs(q1[~is_exit])],
                                   "exits": [_med_abs(q0[is_exit]), _med_abs(q1[is_exit])]},
        "optimizer": {"nfev": nfev, "status": status},
        "tick": TICK,
        "stress_fixed": not fit_beta,
        "stress_fitted_beta": beta if fit_beta else None,
        "stress_gamma_fixed": not fit_gamma,
        "stress_fitted_gamma": gamma if fit_gamma else None,
        "stress_n_entries": n_entries,
        "stress_n_exits": n_exits,
        "stress_exit_skipped": dict(sorted(exit_skipped.items())),
        "slippage_basis": "exit debit - model spread mid, skew and stress applied",
        "commission_open_rows": len(open_pc),
        "commission_close_rows": len(close_pc),
    }
    cal = FillCalibration(skew=skew, slippage_ticks=_quantiles([]),
                          commission_open=_median(open_pc), commission_close=_median(close_pc),
                          provenance=provenance,
                          stress={"var": STRESS_VAR, "beta": beta, "gamma": gamma, "n": n})

    # --- exit slippage over the fitted model's mid: what the engine adds to a stop's mark
    ticks: List[float] = []
    for r, day, t, s in exits:
        m = days.source(day, cal).mark(t, s, np.array([r.k_short, r.k_long], dtype=float))
        ticks.append((float(r.exit_debit) - float(m[0] - m[1])) / TICK)
    cal.slippage_ticks = _quantiles(ticks)
    provenance["slippage_rows"] = len(ticks)
    provenance["slippage_skipped"] = dict(sorted(slip_skipped.items()))
    provenance["pricing_tiers"] = (dict(sorted(days.tiers.items())) if tables is None
                                   else {"fixed": 1})
    return cal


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


def build(statement_paths: List[str], out: Optional[Path] = None,
          holdout: str = "odd-months", history_root=None,
          tables: Optional["PricingTables"] = None,
          stress_beta: Optional[float] = None,
          stress_gamma: Optional[float] = None) -> FillCalibration:
    """Fit from IBKR Activity Statement CSVs and write the calibration JSON to ``out``
    (None: this module's ``FILL_CALIBRATION_PATH``, read at call time)."""
    _check_holdout(holdout)
    out = Path(out) if out is not None else FILL_CALIBRATION_PATH
    cal = fit(load_fills(statement_paths), holdout=holdout, history_root=history_root,
              tables=tables, stress_beta=stress_beta, stress_gamma=stress_gamma)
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
    k = cal.skew
    return {"version": VERSION,
            "skew": {"tau_centers": _list(k.tau_centers), "level": _list(k.level),
                     "slope": _list(k.slope), "z_lo": float(k.z_lo), "z_hi": float(k.z_hi)},
            "slippage_ticks": _plain(cal.slippage_ticks),
            "commission_open": _num(cal.commission_open),
            "commission_close": _num(cal.commission_close),
            "stress": {"var": str(cal.stress["var"]), "beta": float(cal.stress["beta"]),
                       "gamma": float(cal.stress.get("gamma", 0.0)), "n": int(cal.stress["n"])},
            "provenance": _plain(cal.provenance)}


def _float(v) -> float:
    return math.nan if v is None else float(v)


def from_dict(d: dict) -> FillCalibration:
    from spx_trade_desk.sim.historical_source import SkewCorrection
    if not isinstance(d, dict) or d.get("version") != VERSION:
        raise ValueError(f"version {d.get('version') if isinstance(d, dict) else None!r} "
                         f"is not {VERSION}: rebuild the calibration")
    k = d["skew"]
    tau = np.array(_float_list(k["tau_centers"]), dtype=float)
    level = np.array(_float_list(k["level"]), dtype=float)
    slope = np.array(_float_list(k["slope"]), dtype=float)
    z_lo, z_hi = float(k["z_lo"]), float(k["z_hi"])
    if (tau.ndim != 1 or len(tau) < 1 or level.shape != tau.shape or slope.shape != tau.shape
            or len(set(tau.tolist())) != len(tau)
            or not np.all(np.isfinite(np.concatenate([tau, level, slope])))
            or not (math.isfinite(z_lo) and math.isfinite(z_hi) and z_lo < z_hi)):
        raise ValueError("skew correction shapes or values are not usable")
    slip = {k: (int(v) if k == "n" else _float(v)) for k, v in d["slippage_ticks"].items()}
    slip["median"]                                               # required by resolve_costs
    return FillCalibration(skew=SkewCorrection(tau_centers=tau, level=level, slope=slope,
                                               z_lo=z_lo, z_hi=z_hi),
                           slippage_ticks=slip,
                           commission_open=_float(d["commission_open"]),
                           commission_close=_float(d["commission_close"]),
                           provenance=dict(d.get("provenance") or {}),
                           stress=_stress(d["stress"]))


def _stress(v: dict) -> dict:
    from spx_trade_desk.sim.historical_source import STRESS_VARS
    var, beta, gamma = str(v["var"]), float(v["beta"]), float(v["gamma"])
    if (var not in STRESS_VARS or not math.isfinite(beta) or beta < 0.0
            or not math.isfinite(gamma)):
        raise ValueError(f"stress term {var!r} / {beta!r} / {gamma!r} is not usable")
    return {"var": var, "beta": beta, "gamma": gamma, "n": int(v["n"])}


def _float_list(v) -> list:
    return [_float(x) for x in v]


def save_calibration(cal: FillCalibration, path: Optional[Path] = None) -> Path:
    path = Path(path) if path is not None else FILL_CALIBRATION_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(to_dict(cal), indent=1, allow_nan=False) + "\n", encoding="utf-8")
    tmp.replace(path)
    return path


def load_calibration(path: Optional[Path] = None) -> Optional[FillCalibration]:
    """The fitted calibration at ``path`` (None: this module's ``FILL_CALIBRATION_PATH``,
    read at call time); None when the file is missing, or (with a warning) unreadable,
    corrupt or of another version. Never raises."""
    path = Path(path) if path is not None else FILL_CALIBRATION_PATH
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

    def fmt(x, nd=2):
        return "n/a" if x is None or not math.isfinite(x) else f"{x:.{nd}f}"
    ra, rq, sn = p["resid_median_abs"], p["price_resid_median_abs"], p["sensitivity_median"]
    lines = [f"fill calibration written to {out}",
             f"  split {p['split']}: train {len(p['train_months'])} months, "
             f"held out {len(p['holdout_months'])}",
             f"  skew fit: {p['rows']} entries used, {p['skipped']} skipped {p['skipped_by_reason']}; "
             f"{p['stress_n_exits']} stop exits (skipped {p['stress_exit_skipped']})",
             "  per tau bucket (level, slope, n entries + exits): " + "; ".join(
                 f"{lv:+.3f} {sl:+.3f} ({ne}+{nx})" for lv, sl, ne, nx in
                 zip(cal.skew.level, cal.skew.slope, p["skew_n_entries"], p["skew_n_exits"])),
             "  level curve: " + (
                 f"a {p['level_curve']['a']:+.3f}, b {p['level_curve']['b']:+.3f} x "
                 f"log(tau / {p['level_curve']['tau_ref']:g})" if "level_curve" in p else "n/a"),
             f"  stress: {cal.stress['var']} beta {cal.stress['beta']:.4f}"
             f"{' (fixed)' if p['stress_fixed'] else ''}, gamma {cal.stress['gamma']:+.4f}"
             f"{' (fixed)' if p['stress_gamma_fixed'] else ''} on n={cal.stress['n']}",
             f"  cost {fmt(p['cost_before'], 3)} -> {fmt(p['cost_after'], 3)} (IV units); "
             f"median sensitivity entries {fmt(sn['entries'])}, exits {fmt(sn['exits'])}",
             f"  median |log-IV resid| entries {fmt(ra['entries'][0], 3)} -> "
             f"{fmt(ra['entries'][1], 3)}, exits {fmt(ra['exits'][0], 3)} -> "
             f"{fmt(ra['exits'][1], 3)}; |log-price resid| entries {fmt(rq['entries'][0], 3)} -> "
             f"{fmt(rq['entries'][1], 3)}, exits {fmt(rq['exits'][0], 3)} -> "
             f"{fmt(rq['exits'][1], 3)}",
             f"  slippage over the model mid: n={s['n']} median {fmt(s['median'])} "
             f"p90 {fmt(s['p90'])} ticks",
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
