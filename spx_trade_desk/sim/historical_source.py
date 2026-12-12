"""Price 0DTE SPXW puts on a real historical day (replay spec, price source).

``HistoricalModelSource`` is a ``PriceSource`` for one recorded day: the spot comes from
the day's real 1-minute SPX bars (the engine hands it in), and the ATM level comes from
the same day's real 1-minute VIX1D:

    IV(K, t) = ATM(t) * f(z, tau) * c(z, tau) * exp(beta * stress[t]),
    ATM(t) = VIX1D[t] / 100 * atm_scale,   z = ln(K / S) / (ATM(t) * sqrt(T_cal)).

f is the library smile (``pricing_model.ratio_at`` on the tau-interpolated f row, exactly
as the z-model reads it) and c is an optional fill-calibrated skew correction
(``CTable``, ``None`` = 1). ``stress`` is a selloff variable of the real day's own bars
(``stress_series``; replay's path is the real day) and ``beta`` its fill-calibrated weight
(``stress_beta``, default 0 = off, bit-identical to no stress term). BSM runs on the sim clock with sigma_sim = IV * CAL_TO_SIM and
the sim-clock rate, like ``PricingModel``; the half-spread comes from the tables.

Read-only: nothing here touches IB.
"""
import math
from dataclasses import dataclass
from datetime import datetime
from typing import Optional

import numpy as np

from spx_trade_desk.sim.clock import CAL_TO_SIM, sim_rate, t_cal, t_sim
from spx_trade_desk.sim.history import DayBars
from spx_trade_desk.sim.price_source import Quote
from spx_trade_desk.sim.pricing import RISK_FREE_RATE, bsm_put, bsm_put_delta
from spx_trade_desk.sim.pricing_model import (SIGMA_MAX, SIGMA_MIN, half_spread_at, ratio_at,
                                              tau_row_weights)
from spx_trade_desk.sim.pricing_tables import PricingTables, tau_bucket


STRESS_VARS = ("dd_high", "dd_close", "vix1d_log")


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


class HistoricalModelSource:
    """The z-model smile anchored to one real day's minute-by-minute VIX1D.

    ATM anchor: ``atm(t) = vix1d[t] / 100 * atm_scale``. Unlike the Monte Carlo
    ``PricingModel`` there is no ``atm_vix1d_ratio`` and no intraday ``g`` curve: those
    map the PRIOR-day VIX1D close to ATM(09:45) and model the intraday ATM path, while the
    real VIX1D minute series already carries both the day's level and its intraday path.
    The residual level/shape offset around the traded strikes is absorbed by the
    fill-calibrated ``CTable``; ``atm_scale`` (default 1) is a plain level knob.

    Time to expiry: ``tau_min[t]`` = minutes from bar t's close label to the day's
    session close (half days work). z uses calendar time floored at half a bar (never
    divides by 0); BSM uses the unfloored sim-clock time, so the expiry bar (tau = 0)
    prices at intrinsic, which is where the engine settles. ``sigma`` is ignored.
    """

    def __init__(self, day: DayBars, tables: PricingTables, c_table: Optional[CTable] = None,
                 bar_seconds: int = 60, atm_scale: float = 1.0, stress_beta: float = 0.0,
                 stress_var: str = "dd_high"):
        self.day = day
        self.tables = tables
        self.c_table = c_table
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
        self.vix1d = np.asarray(day.vix1d, dtype=float)
        lo, w = tau_row_weights(self.tau_min)
        f = np.asarray(tables.f, dtype=float)
        self.f_rows = f[lo] * (1.0 - w)[:, None] + f[lo + 1] * w[:, None]
        self.hs_rows = np.asarray(tables.hs, dtype=float)[tau_bucket(self.tau_min)]
        self.stress_beta = float(stress_beta)
        self.stress_var = stress_var
        self.stress = stress_series(day, stress_var)            # per bar, precomputed

    def atm(self, t: int) -> float:
        """Calendar-unit ATM IV at bar t."""
        return float(self.vix1d[t]) / 100.0 * self.atm_scale

    def z(self, t: int, spot: float, strikes) -> np.ndarray:
        """z of ``strikes`` at bar t and ``spot``: ln(K / S) / (ATM(t) * sqrt(T_cal))."""
        m = np.log(np.asarray(strikes, dtype=float) / float(spot))
        return m / (self.atm(t) * math.sqrt(float(self.t_cal[t])))

    def iv_cal(self, t: int, spot: float, strikes) -> np.ndarray:
        """Calendar-unit IV of ``strikes`` at bar t and ``spot``: the IV ``mark`` prices with
        (c included when the source has a ``c_table``), divided back by CAL_TO_SIM."""
        return self._iv_sim(np.log(np.asarray(strikes, dtype=float) / float(spot)), t) / CAL_TO_SIM

    def _iv_sim(self, m: np.ndarray, t: int) -> np.ndarray:
        atm = self.atm(t)
        sw = atm * math.sqrt(float(self.t_cal[t]))
        z = m / sw
        iv = atm * ratio_at(self.f_rows[t], z, sw)
        if self.c_table is not None:
            iv = iv * self.c_table.factor(z, float(self.tau_min[t]))
        if self.stress_beta:                                     # 0: exactly the plain source
            iv = iv * math.exp(self.stress_beta * float(self.stress[t]))
        return np.clip(iv * CAL_TO_SIM, SIGMA_MIN, SIGMA_MAX)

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
