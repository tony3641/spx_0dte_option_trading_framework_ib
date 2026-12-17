"""Price 0DTE SPXW puts on a real historical day (replay spec, price source).

``HistoricalModelSource`` is a ``PriceSource`` for one recorded day: the spot comes from
the day's real 1-minute SPX bars (the engine hands it in), and the ATM level comes from
the same day's real 1-minute VIX1D:

    IV(K, t) = ATM(t) * f(z, tau) * c(z, tau) * exp(beta * stress[t]
                                                    + gamma * stress[t] * clip(z)),
    ATM(t) = VIX1D[t] / 100 * atm_scale,   z = ln(K / S) / (ATM(t) * sqrt(T_cal)).

f is the library smile (``pricing_model.ratio_at`` on the tau-interpolated f row, exactly
as the z-model reads it) and c is an optional fill-calibrated skew correction applied per
leg, at each strike's own z: ``SkewCorrection`` (``skew=``; log c = level(tau) + slope(tau)
* clip(z), fitted by ``fillcal``) or the legacy ``CTable`` (``c_table=``; never both;
``None`` = 1). ``leg_sigma_sim`` is the one definition of the corrected per-leg IV, shared
with the fit. ``stress`` is a selloff variable of the real day's own bars
(``stress_series``; replay's path is the real day), ``beta`` its fill-calibrated weight
(``stress_beta``) and ``gamma`` a drawdown-dependent skew slope on each leg's clipped z
(``stress_gamma``; same clip as ``SkewCorrection``); both default 0 = off, bit-identical to
no stress term. BSM runs on the sim
clock with sigma_sim = IV * CAL_TO_SIM and the sim-clock rate, like ``PricingModel``; the
half-spread comes from the tables. ``vix1d_ema_min`` > 0 anchors ATM on a causal EMA of the
VIX1D minute series instead of the raw prints (``vix1d_ema``; 0 = the raw series, exactly).
That smoothing is a pricing choice only: ``vix1d(t)``, the VIX1D the ``short_distance``
condition measures against, is always the day's raw ``DayBars.vix1d[t]``.

``RecordedChainSource`` replays the day's recorded chain-library snapshots on the same
clock and falls back to a ``HistoricalModelSource`` per strike and per bar.

Read-only: nothing here touches IB.
"""
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from scipy.optimize import brentq

from spx_trade_desk.sim.clock import CAL_TO_SIM, sim_rate, t_cal, t_sim
from spx_trade_desk.market.hours import ET
from spx_trade_desk.sim.history import DayBars
from spx_trade_desk.sim.library import fresh
from spx_trade_desk.sim.price_source import Quote
from spx_trade_desk.sim.pricing import RISK_FREE_RATE, bsm_put, bsm_put_delta
from spx_trade_desk.sim.pricing_model import (SIGMA_MAX, SIGMA_MIN, half_spread_at, ratio_at,
                                              tau_row_weights)
from spx_trade_desk.sim.pricing_tables import PricingTables, tau_bucket


STRESS_VARS = ("dd_high", "dd_close", "vix1d_log")
Z_CLIP = (-8.0, 1.0)            # z range the skew slopes (static and stress) act on


def stress_series(day: DayBars, var: str = "dd_high") -> np.ndarray:
    """The selloff variable per bar of a real day, from that day's bars only (no lookahead):

    - ``dd_high``: (running max of the bar highs so far - close) in daily sigmas, where one
      daily sigma = close * VIX1D(first bar) / 100 / sqrt(252);
    - ``dd_close``: the same with the running max of the closes;
    - ``vix1d_log``: log(VIX1D[t] / VIX1D(first bar)).

    A day without a usable first VIX1D print gives zeros (no stress).
    """
    if var not in STRESS_VARS:
        raise ValueError(f"stress var must be one of {STRESS_VARS}, got {var!r}")
    close = np.asarray(day.close, dtype=float)
    vix1d = np.asarray(day.vix1d, dtype=float)
    v0 = float(vix1d[0]) if len(vix1d) else math.nan
    if not (math.isfinite(v0) and v0 > 0.0):
        return np.zeros(len(close))
    if var == "vix1d_log":
        out = np.log(vix1d / v0)
    else:
        top = np.maximum.accumulate(np.asarray(day.high if var == "dd_high" else close, dtype=float))
        out = (top - close) / (close * v0 / 100.0 / math.sqrt(252.0))
    return np.nan_to_num(out, nan=0.0, posinf=0.0, neginf=0.0)


def vix1d_ema(vix1d, span_min: int, bar_seconds: int = 60) -> np.ndarray:
    """Causal EMA of a VIX1D bar series: span N = ``span_min`` minutes in bars, alpha =
    2 / (N + 1), seeded with the first print; bar t uses bars <= t only. A non-finite print
    leaves the EMA where it was (a series that starts non-finite seeds on its first finite
    print)."""
    v = np.asarray(vix1d, dtype=float)
    n_bars = max(float(span_min) * 60.0 / float(bar_seconds), 1.0)
    a = 2.0 / (n_bars + 1.0)
    out = np.empty_like(v)
    e = math.nan
    for i, x in enumerate(v):
        if math.isfinite(x):
            e = x if not math.isfinite(e) else e + a * (x - e)
        out[i] = e
    return out


@dataclass(frozen=True, eq=False)
class CTable:
    """Fill-calibrated multiplicative skew correction c(z, tau) = exp(log_c).

    ``log_c`` is (n_tau, n_z) on ``tau_centers`` x ``z_grid`` (either order of centres);
    ``counts`` holds the fills behind each cell. A non-finite cell reads as 0 (c = 1).
    """
    z_grid: np.ndarray        # (n_z,) ascending, n_z >= 2
    tau_centers: np.ndarray   # (n_tau,) minutes to the close
    log_c: np.ndarray         # (n_tau, n_z)
    counts: np.ndarray        # (n_tau, n_z)

    def _log_row(self, tau: float) -> np.ndarray:
        centers = np.asarray(self.tau_centers, dtype=float)
        log_c = np.nan_to_num(np.asarray(self.log_c, dtype=float), nan=0.0,
                              posinf=0.0, neginf=0.0)
        order = np.argsort(centers)
        centers, log_c = centers[order], log_c[order]
        if len(centers) == 1:
            return log_c[0]
        # Linear between centres, flat beyond the first and last (like tau_row_weights).
        x = float(np.interp(float(tau), centers, np.arange(len(centers), dtype=float)))
        lo = min(int(math.floor(x)), len(centers) - 2)
        w = x - lo
        return log_c[lo] * (1.0 - w) + log_c[lo + 1] * w

    def factor(self, z, tau: float) -> np.ndarray:
        """c at z (any shape) and tau: bilinear in log c inside the grid; beyond either
        z edge log c blends linearly to 0 over one z step, then c is exactly 1."""
        zg = np.asarray(self.z_grid, dtype=float)
        row = self._log_row(tau)
        zx = np.concatenate(([zg[0] - (zg[1] - zg[0])], zg, [zg[-1] + (zg[-1] - zg[-2])]))
        vx = np.concatenate(([0.0], row, [0.0]))
        return np.exp(np.interp(np.asarray(z, dtype=float), zx, vx, left=0.0, right=0.0))


@dataclass(frozen=True, eq=False)
class SkewCorrection:
    """Fill-calibrated per-leg skew correction: log c(z, tau) = level(tau) + slope(tau) *
    clip(z, z_lo, z_hi).

    ``level`` and ``slope`` are given at ``tau_centers`` (``pricing_tables.TAU_CENTERS``,
    either order) and are linear in tau between centres, flat beyond the first and last
    (like ``tau_row_weights``). Each leg's IV is multiplied by ``factor`` at its own z, so the
    correction can flatten or steepen the smile between a spread's short and long strikes.
    level = slope = 0 is c = 1 exactly.
    """
    tau_centers: np.ndarray   # (n_tau,) minutes to the close
    level: np.ndarray         # (n_tau,) log-IV shift at z = 0
    slope: np.ndarray         # (n_tau,) d log-IV / dz
    z_lo: float = Z_CLIP[0]   # z is clipped to [z_lo, z_hi] before the slope applies
    z_hi: float = Z_CLIP[1]

    def _at(self, tau):
        centers = np.asarray(self.tau_centers, dtype=float)
        order = np.argsort(centers)
        c = centers[order]
        tau = np.asarray(tau, dtype=float)
        return (np.interp(tau, c, np.asarray(self.level, dtype=float)[order]),
                np.interp(tau, c, np.asarray(self.slope, dtype=float)[order]))

    def log_factor(self, z, tau) -> np.ndarray:
        """level(tau) + slope(tau) * clip(z); ``tau`` (scalar or array) broadcasts with z."""
        level, slope = self._at(tau)
        return level + slope * np.clip(np.asarray(z, dtype=float), self.z_lo, self.z_hi)

    def factor(self, z, tau) -> np.ndarray:
        return np.exp(self.log_factor(z, tau))


def leg_sigma_sim(iv, z, tau, skew: Optional[SkewCorrection] = None,
                  c_table: Optional[CTable] = None, stress_log=0.0,
                  stress_slope=0.0) -> np.ndarray:
    """Sim-clock sigma of each leg: the uncorrected calendar ``iv`` (ATM x smile ratio) times
    the skew correction at the leg's own ``z`` and ``tau`` (``skew``, or the legacy
    ``c_table`` with a scalar tau), times exp(``stress_log`` = beta * stress), times
    exp(``stress_slope`` * clip(z)) with ``stress_slope`` = gamma * stress and the skew's z
    clip (``Z_CLIP`` without one), times CAL_TO_SIM, clipped to [SIGMA_MIN, SIGMA_MAX]. The
    single definition ``HistoricalModelSource`` prices with and ``fillcal`` fits with; arrays
    broadcast (the fit passes (n, 2) legs with (n, 1) tau and stress)."""
    if c_table is not None:
        iv = iv * c_table.factor(z, float(tau))
    if skew is not None:
        iv = iv * skew.factor(z, tau)
    if np.ndim(stress_log) == 0:
        if stress_log:                                           # 0: exactly the plain IV
            iv = iv * math.exp(float(stress_log))
    else:
        iv = iv * np.exp(np.asarray(stress_log, dtype=float))
    if np.ndim(stress_slope) != 0 or stress_slope:               # 0: exactly the plain IV
        lo, hi = (skew.z_lo, skew.z_hi) if skew is not None else Z_CLIP
        iv = iv * np.exp(np.asarray(stress_slope, dtype=float)
                         * np.clip(np.asarray(z, dtype=float), lo, hi))
    return np.clip(iv * CAL_TO_SIM, SIGMA_MIN, SIGMA_MAX)


class HistoricalModelSource:
    """The z-model smile anchored to one real day's minute-by-minute VIX1D.

    ATM anchor: ``atm(t) = vix1d_atm[t] / 100 * atm_scale`` (``vix1d_atm`` is the EMA of the
    prints when ``vix1d_ema_min`` > 0, else the raw ``vix1d_raw``). Unlike the Monte Carlo
    ``PricingModel`` there is no ``atm_vix1d_ratio`` and no intraday ``g`` curve: those
    map the PRIOR-day VIX1D close to ATM(09:45) and model the intraday ATM path, while the
    real VIX1D minute series already carries both the day's level and its intraday path.
    The residual level/shape offset around the traded strikes is absorbed by the
    fill-calibrated ``SkewCorrection`` (``skew=``; the legacy ``CTable`` is ``c_table=``, never
    both); ``atm_scale`` (default 1) is a plain level knob.

    Time to expiry: ``tau_min[t]`` = minutes from bar t's close label to the day's
    session close (half days work). z uses calendar time floored at half a bar (never
    divides by 0); BSM uses the unfloored sim-clock time, so the expiry bar (tau = 0)
    prices at intrinsic, which is where the engine settles. ``sigma`` is ignored.
    """

    def __init__(self, day: DayBars, tables: PricingTables, c_table: Optional[CTable] = None,
                 bar_seconds: int = 60, atm_scale: float = 1.0, stress_beta: float = 0.0,
                 stress_var: str = "dd_high", vix1d_ema_min: int = 0,
                 skew: Optional[SkewCorrection] = None, stress_gamma: float = 0.0):
        if c_table is not None and skew is not None:
            raise ValueError("pass either c_table (legacy) or skew, not both")
        self.day = day
        self.tables = tables
        self.c_table = c_table
        self.skew = skew
        self.bar_seconds = int(bar_seconds)
        self.atm_scale = float(atm_scale)
        self.rate = sim_rate(RISK_FREE_RATE)
        ts = np.asarray(day.ts, dtype="datetime64[m]")
        self.steps = int(len(ts))
        close = np.datetime64(datetime.combine(day.day, day.session_close), "m")
        tau = (close - ts).astype("timedelta64[m]").astype(float)
        self.tau_min = np.maximum(tau, 0.0)
        self.t_cal = t_cal(np.maximum(self.tau_min, 0.5 * self.bar_seconds / 60.0))
        self.t_sim = t_sim(self.tau_min)
        self.vix1d_ema_min = int(vix1d_ema_min)
        self.vix1d_raw = np.asarray(day.vix1d, dtype=float)
        self.vix1d_atm = self.vix1d_raw                          # the series ATM is anchored on
        if self.vix1d_ema_min > 0:                               # 0: the raw prints, exactly
            self.vix1d_atm = vix1d_ema(self.vix1d_raw, self.vix1d_ema_min, self.bar_seconds)
        lo, w = tau_row_weights(self.tau_min)
        f = np.asarray(tables.f, dtype=float)
        self.f_rows = f[lo] * (1.0 - w)[:, None] + f[lo + 1] * w[:, None]
        self.hs_rows = np.asarray(tables.hs, dtype=float)[tau_bucket(self.tau_min)]
        self.stress_beta = float(stress_beta)
        self.stress_gamma = float(stress_gamma)
        self.stress_var = stress_var
        self.stress = stress_series(day, stress_var)            # per bar, precomputed

    def atm(self, t: int) -> float:
        """Calendar-unit ATM IV at bar t."""
        return float(self.vix1d_atm[t]) / 100.0 * self.atm_scale

    def vix1d(self, t: int, sigma) -> np.ndarray:
        """(n,) the day's raw VIX1D print at bar t, broadcast to the paths (never the EMA)."""
        n = int(np.asarray(sigma).shape[0]) if np.ndim(sigma) else 1
        return np.full(n, float(self.vix1d_raw[t]))

    def z(self, t: int, spot: float, strikes) -> np.ndarray:
        """z of ``strikes`` at bar t and ``spot``: ln(K / S) / (ATM(t) * sqrt(T_cal))."""
        m = np.log(np.asarray(strikes, dtype=float) / float(spot))
        return m / (self.atm(t) * math.sqrt(float(self.t_cal[t])))

    def iv_cal(self, t: int, spot: float, strikes) -> np.ndarray:
        """Calendar-unit IV of ``strikes`` at bar t and ``spot``: the IV ``mark`` prices with
        (the skew correction and stress term included), divided back by CAL_TO_SIM."""
        return self._iv_sim(np.log(np.asarray(strikes, dtype=float) / float(spot)), t) / CAL_TO_SIM

    def base_iv(self, t: int, spot, strikes) -> Tuple[np.ndarray, np.ndarray]:
        """(uncorrected calendar IV = ATM x smile ratio, z) of ``strikes`` at bar t and
        ``spot``: the inputs ``leg_sigma_sim`` corrects (``fillcal`` precomputes them once)."""
        m = np.log(np.asarray(strikes, dtype=float) / np.asarray(spot, dtype=float))
        return self._base(m, t)

    def _base(self, m: np.ndarray, t: int):
        atm = self.atm(t)
        sw = atm * math.sqrt(float(self.t_cal[t]))
        z = m / sw
        return atm * ratio_at(self.f_rows[t], z, sw), z

    def _iv_sim(self, m: np.ndarray, t: int) -> np.ndarray:
        iv, z = self._base(m, t)
        x = float(self.stress[t])
        stress_log = self.stress_beta * x if self.stress_beta else 0.0
        stress_slope = self.stress_gamma * x if self.stress_gamma else 0.0
        return leg_sigma_sim(iv, z, float(self.tau_min[t]), self.skew, self.c_table, stress_log,
                             stress_slope)

    def quote(self, t: int, spot: np.ndarray, ladder: np.ndarray, sigma=None) -> Quote:
        spot = np.asarray(spot, dtype=float)
        T = float(self.t_sim[t])
        iv = self._iv_sim(np.log(ladder / spot), t)                 # (n, M)
        put = bsm_put(spot, ladder[None, :], T, self.rate, iv)
        hs = half_spread_at(self.hs_rows[t], put)
        delta = bsm_put_delta(spot, ladder[None, :], T, self.rate, iv)
        return Quote(mid=put, half_spread=hs, delta=delta)

    def mark(self, t: int, spot: float, ladder: np.ndarray, sigma=None) -> np.ndarray:
        T = float(self.t_sim[t])
        iv = self._iv_sim(np.log(ladder / float(spot)), t)          # (M,)
        return bsm_put(float(spot), ladder, T, self.rate, iv)


# ---------------------------------------------------------------- recorded chains

HALF_TICK = 0.025               # half of the 0.05 SPXW tick: the half-spread floor
IV_BRACKET = (1e-3, 8.0)        # calendar-unit IV bracket of the per-strike inversion
_SQRT2 = math.sqrt(2.0)


def _put_scalar(S: float, K: float, T: float, r: float, sig: float) -> float:
    """Scalar ``bsm_put`` (same formula, math.erfc) for the root finder's inner loop."""
    st = sig * math.sqrt(T)
    d1 = (math.log(S / K) + (r + 0.5 * sig * sig) * T) / st
    d2 = d1 - st
    return K * math.exp(-r * T) * 0.5 * math.erfc(d2 / _SQRT2) - S * 0.5 * math.erfc(d1 / _SQRT2)


@dataclass
class _Snapshot:
    ts: np.datetime64                    # ET-naive, seconds
    spot: float
    T: float                             # sim-clock years to the close at the snapshot
    puts: Dict[float, Tuple[float, float]]   # strike -> (mid, half-spread), usable rows only


def _snapshot_ts(rec: dict) -> Optional[datetime]:
    try:
        ts = datetime.fromisoformat(rec["ts"])
    except (KeyError, ValueError, TypeError):
        return None
    return ts.astimezone(ET).replace(tzinfo=None) if ts.tzinfo else ts


def _usable_snapshots(records: Sequence[dict], day: DayBars) -> List[_Snapshot]:
    """The day's usable snapshots, oldest first: the day's own 0DTE expiry, a positive spot,
    before the session close, and at least one put row with bid > 0, ask >= bid and a fresh
    quote (``library.fresh``)."""
    expiry = f"{day.day:%Y%m%d}"
    close = datetime.combine(day.day, day.session_close)
    out = []
    for rec in records:
        if rec.get("expiry") != expiry:
            continue
        ts = _snapshot_ts(rec)
        spot = rec.get("spot")
        if ts is None or ts.date() != day.day or not spot or not (spot > 0):
            continue
        tau = (close - ts).total_seconds() / 60.0
        if not tau > 0.0:
            continue
        puts: Dict[float, Tuple[float, float]] = {}
        for r in rec.get("rows") or []:
            k, bid, ask = r.get("k"), r.get("bid"), r.get("ask")
            if (r.get("r") != "P" or k is None or bid is None or ask is None
                    or not (bid > 0) or not (ask >= bid) or not fresh(r)):
                continue
            puts.setdefault(round(float(k), 4), ((bid + ask) / 2.0, (ask - bid) / 2.0))
        if puts:
            out.append(_Snapshot(ts=np.datetime64(ts, "s"), spot=float(spot),
                                 T=float(t_sim(tau)), puts=puts))
    out.sort(key=lambda s: s.ts)
    return out


def _snapshot_of_bar(snaps: Sequence[_Snapshot], day: DayBars, max_age_min: float) -> np.ndarray:
    """Per bar, the index of the latest usable snapshot at or before the bar's close label
    and at most ``max_age_min`` older than it; -1 when there is none."""
    bars = np.asarray(day.ts, dtype="datetime64[m]").astype("datetime64[s]")
    if not snaps:
        return np.full(len(bars), -1, dtype=int)
    st = np.array([s.ts for s in snaps], dtype="datetime64[s]")
    idx = np.searchsorted(st, bars, side="right") - 1
    ok = idx >= 0
    age = (bars - st[np.maximum(idx, 0)]).astype("timedelta64[s]").astype(float) / 60.0
    return np.where(ok & (age <= float(max_age_min)), idx, -1)


def recorded_coverage(records: Sequence[dict], day: DayBars, max_age_min: float = 5.0) -> float:
    """Share of the day's bars that would choose a usable snapshot."""
    n = len(day.ts)
    if n == 0:
        return 0.0
    sel = _snapshot_of_bar(_usable_snapshots(records, day), day, max_age_min)
    return float(np.count_nonzero(sel >= 0)) / n


class RecordedChainSource:
    """Replay of one day's recorded SPXW chain snapshots, model fallback per strike/bar.

    Bar t uses the latest usable snapshot at or before its close label, at most
    ``max_age_min`` old. Sticky strike: each put's calendar IV is implied from the
    snapshot's bid/ask mid at the snapshot's own spot and time to the close (``brentq`` on
    ``IV_BRACKET``), then re-priced with BSM at the bar's spot and tau on the fallback's sim
    clock and rate; delta uses the same IV. Half-spread = the snapshot's half-width,
    floored at half a tick. The expiry bar prices at intrinsic, like the fallback.

    A strike the snapshot lacks, an unusable row (no bid, crossed, stale) or a failed
    inversion takes the fallback's values for that strike; a bar with no usable snapshot
    takes the full fallback. ``bars_recorded`` / ``bars_model`` count distinct bars quoted
    or marked so far: recorded when at least one strike came from a snapshot.
    """

    def __init__(self, day: DayBars, records: list, fallback: HistoricalModelSource,
                 max_age_min: float = 5.0):
        self.day = day
        self.fallback = fallback
        self.max_age_min = float(max_age_min)
        self.steps = fallback.steps
        self.rate = fallback.rate
        self.bar_seconds = fallback.bar_seconds
        self.tau_min = fallback.tau_min
        self.t_sim = fallback.t_sim
        self.snapshots = _usable_snapshots(records, day)
        self.snap_of_bar = _snapshot_of_bar(self.snapshots, day, self.max_age_min)
        self._iv: Dict[Tuple[int, float], float] = {}          # (snapshot, strike) -> sigma_sim
        self._ladder: Dict[Tuple[int, bytes], tuple] = {}      # (snapshot, ladder) -> columns
        self._rec_bars: set = set()
        self._model_bars: set = set()

    @property
    def bars_recorded(self) -> int:
        return len(self._rec_bars)

    @property
    def bars_model(self) -> int:
        return len(self._model_bars - self._rec_bars)

    def _sigma(self, i: int, k: float) -> float:
        """Sim-clock sigma implied by snapshot i's put mid at strike k (nan: unusable)."""
        key = (i, k)
        if key not in self._iv:
            snap = self.snapshots[i]
            got = snap.puts.get(k)
            sig = math.nan
            if got is not None:
                mid = got[0]
                f = lambda iv: _put_scalar(snap.spot, k, snap.T, self.rate, iv * CAL_TO_SIM) - mid
                lo, hi = IV_BRACKET
                try:
                    if f(lo) * f(hi) < 0.0:
                        sig = float(brentq(f, lo, hi, xtol=1e-12)) * CAL_TO_SIM
                except (ValueError, ZeroDivisionError, OverflowError):
                    sig = math.nan
            self._iv[key] = sig
        return self._iv[key]

    def _columns(self, t: int, ladder: np.ndarray):
        """(snapshot index, usable mask, sigma_sim, half-spread) for the ladder at bar t,
        or None when bar t has no snapshot or no usable ladder strike."""
        i = int(self.snap_of_bar[t])
        if i < 0:
            return None
        key = (i, ladder.tobytes())
        if key not in self._ladder:
            snap = self.snapshots[i]
            ks = [round(float(k), 4) for k in ladder]
            sig = np.array([self._sigma(i, k) for k in ks], dtype=float)
            use = np.isfinite(sig)
            half = np.array([max(snap.puts[k][1], HALF_TICK) if u else math.nan
                             for k, u in zip(ks, use)], dtype=float)
            self._ladder[key] = (use, sig, half) if use.any() else None
        return self._ladder[key]

    def _count(self, t: int, recorded: bool) -> None:
        (self._rec_bars if recorded else self._model_bars).add(int(t))

    def quote(self, t: int, spot: np.ndarray, ladder: np.ndarray, sigma=None) -> Quote:
        ladder = np.asarray(ladder, dtype=float)
        ref = self.fallback.quote(t, spot, ladder, sigma)
        cols = self._columns(t, ladder)
        self._count(t, cols is not None)
        if cols is None:
            return ref
        use, sig, half = cols
        spot = np.asarray(spot, dtype=float)
        T = float(self.t_sim[t])
        s = np.where(use, sig, 1.0)[None, :]
        put = bsm_put(spot, ladder[None, :], T, self.rate, s)
        delta = bsm_put_delta(spot, ladder[None, :], T, self.rate, s)
        return Quote(mid=np.where(use, put, ref.mid),
                     half_spread=np.where(use, half, ref.half_spread),
                     delta=np.where(use, delta, ref.delta))

    def mark(self, t: int, spot: float, ladder: np.ndarray, sigma=None) -> np.ndarray:
        ladder = np.asarray(ladder, dtype=float)
        ref = self.fallback.mark(t, spot, ladder, sigma)
        cols = self._columns(t, ladder)
        self._count(t, cols is not None)
        if cols is None:
            return ref
        use, sig, _ = cols
        put = bsm_put(float(spot), ladder, float(self.t_sim[t]), self.rate,
                      np.where(use, sig, 1.0))
        return np.where(use, put, ref)

    def vix1d(self, t: int, sigma) -> np.ndarray:
        """The fallback's raw VIX1D print (snapshots carry no per-bar VIX1D of their own)."""
        return self.fallback.vix1d(t, sigma)
