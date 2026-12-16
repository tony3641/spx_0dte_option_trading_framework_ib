"""Short-strike distance in VIX1D-implied standard moves of the remaining session.

d = ln(S / K) / (VIX1D / 100 * sqrt(tau / 525600)) for a bull put (ln(K / S) for a bear
call), on the calendar clock every stored IV uses. Shared by the live strategy filter and
the simulator. Live VIX1D comes from ``state.vix1d_stream`` and is refused when stale.
"""
from typing import Optional

import numpy as np

CAL_MIN_PER_YEAR = 525600.0
VIX1D_MAX_AGE_S = 120.0


def distance_sd(spot, strike, vix1d, minutes_to_close, direction="bull_put"):
    """Scalar or numpy-broadcast. bull_put: ln(S/K) / (vix1d/100 * sqrt(tau/525600));
    bear_call: ln(K/S) / (...). Returns NaN where vix1d <= 0, vix1d is NaN, or tau <= 0."""
    s = np.asarray(spot, dtype=float)
    k = np.asarray(strike, dtype=float)
    v = np.asarray(vix1d, dtype=float)
    tau = np.asarray(minutes_to_close, dtype=float)
    ok = (v > 0) & (tau > 0) & (s > 0) & (k > 0)
    with np.errstate(divide="ignore", invalid="ignore"):
        m = np.log(s / k) if direction == "bull_put" else np.log(k / s)
        move = v / 100.0 * np.sqrt(np.where(tau > 0, tau, np.nan) / CAL_MIN_PER_YEAR)
        d = np.where(ok, m / move, np.nan)
    return float(d) if np.ndim(d) == 0 else d


def _bound(params: dict, key: str) -> Optional[float]:
    v = (params or {}).get(key)
    if v is None or v == "" or isinstance(v, bool):
        return None
    return float(v)


def passes_distance(d, points, params: dict):
    """params: min_sd, max_sd, min_points (each None/"" = unbounded). NaN d fails."""
    lo, hi, pmin = _bound(params, "min_sd"), _bound(params, "max_sd"), _bound(params, "min_points")
    d_arr = np.asarray(d, dtype=float)
    p_arr = np.asarray(points, dtype=float)
    ok = ~np.isnan(d_arr)
    if lo is not None:
        ok = ok & (d_arr >= lo)
    if hi is not None:
        ok = ok & (d_arr <= hi)
    if pmin is not None:
        ok = ok & (p_arr >= pmin)
    return bool(ok) if np.ndim(ok) == 0 else ok


def live_vix1d(state, now_mono: float) -> Optional[float]:
    """state.vix1d_stream.last if > 0 and now_mono - last_tick_mono <= VIX1D_MAX_AGE_S, else None."""
    stream = getattr(state, "vix1d_stream", None)
    if stream is None:
        return None
    last = getattr(stream, "last", None)
    try:
        last = float(last) if last is not None else None
    except (TypeError, ValueError):
        return None
    if last is None or not (last > 0):
        return None
    tick = getattr(stream, "last_tick_mono", None)
    if tick is None or now_mono - float(tick) > VIX1D_MAX_AGE_S:
        return None
    return last
