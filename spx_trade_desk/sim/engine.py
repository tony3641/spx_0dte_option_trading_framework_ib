"""Strategy simulation over synthetic paths: entry scan, exit scans, family re-entry.

Pricing is computed per minute inside the loops (no path x step x strike tensors), always
through a ``PriceSource`` (``price_source.py``; ``None`` = the run's z-model).
Candidate masking/ranking mirrors strategy_engine.generate_candidates: conditions on
credit MID, best-first by mid; the FILL is the spec's combo rule (never better than
the natural, tick-floored) or, with ``entry_fill="mid"``, the tick-floored mid less a
concession. Entry window defaults and unset-bound semantics match strategy_engine._lo/_hi.

Costs (``resolve_costs``): commissions per contract per leg at entry and at a stop or
take-profit exit (none at expiry: index options cash-settle), and the stop's slippage.
A stop fills at the trigger (``stop_fill="trigger"``) or at the mark that tripped it, never
better than the trigger (``"mark"``: a gap-through fills at the gap). With
``stop_check="extreme"`` and paths that carry bar lows, the stop also checks the mark at the
low; the take profit stays on the close (conservative).
"""
import math
from dataclasses import dataclass
from typing import List, Optional, Tuple

import numpy as np

from spx_trade_desk.sim import fillcal
from spx_trade_desk.sim.calibrate import CalibratedModel
from spx_trade_desk.sim.clock import bar_tau_minutes
from spx_trade_desk.sim.config import SimRunConfig
from spx_trade_desk.sim.price_source import PriceSource, ZModelSource
from spx_trade_desk.sim.pricing import combo_fill_credit, tick_floor
from spx_trade_desk.sim.pricing_model import build_pricing_model
from spx_trade_desk.strategy.distance import distance_sd, passes_distance
from spx_trade_desk.strategy.models import Condition, Strategy

RTH_START_MIN = 570          # 09:30
# Live-engine default entry window end is 15:30 = 360 MINUTES after 09:30. window_minutes
# treats the tuple as a bar-index range and grid-clamps it (min(360, steps-1)), so for bars
# finer than 1m the clamp (not this constant) sets the true end bar.
DEFAULT_WINDOW = (0, 360)


@dataclass
class EntryState:
    entered: np.ndarray
    entry_minute: np.ndarray
    short_idx: np.ndarray
    long_idx: np.ndarray
    width: np.ndarray
    qty: np.ndarray
    fill_credit: np.ndarray
    theo_credit: np.ndarray


def _num(params: dict, key: str) -> Optional[float]:
    v = params.get(key)
    if v is None or v == "":
        return None
    return float(v)


def _reject_unsupported_strategy(strategy: Strategy) -> None:
    """Spec honesty rule (§3): never silently skip a gate the sim can't faithfully evaluate.

    Raises ValueError instead of mis-simulating a strategy the engine does not support:
    - direction other than ``bull_put`` (the geometry — short high put / long low put —
      is bull-put-only, so a bear_call would otherwise be silently simulated as a bull put);
    - an enabled ``trend`` entry condition (live pmove/RSI trend params use a schema the
      sim does not port — wilder_rsi / per-minute trend state are not evaluated, so refuse);
    - a ``volatility`` condition with ``atm_iv_enabled`` (only ``vix_enabled`` is simulated).
    Disabled conditions are inert and never raise.
    """
    if strategy.direction != "bull_put":
        raise ValueError(
            f"strategy '{strategy.name}' has direction '{strategy.direction}'; the simulator "
            f"only implements bull_put verticals and will not mis-simulate it as one")
    for c in strategy.conditions:
        if not c.enabled:
            continue
        if c.kind == "trend":
            raise ValueError(
                f"strategy '{strategy.name}' enables a '{c.kind}' (pmove/RSI) entry gate, "
                f"which the simulator cannot faithfully evaluate; it is not silently skipped")
        if c.kind == "volatility" and c.params.get("atm_iv_enabled"):
            raise ValueError(
                f"strategy '{strategy.name}' enables an atm_iv volatility gate, which the "
                f"simulator cannot faithfully evaluate (only vix_enabled is supported); "
                f"it is not silently skipped")


def extract_conditions(strategy: Strategy) -> dict:
    """Same unset-bound semantics as strategy_engine._lo/_hi.

    Raises ValueError for enabled unsupported conditions (see _reject_unsupported_strategy)
    so a gate the sim cannot faithfully evaluate is a loud refusal, never a silent skip.
    """
    _reject_unsupported_strategy(strategy)
    cond = {c.kind: c for c in strategy.conditions if c.enabled}
    out = dict(dmin=0.05, dmax=0.35, wmin=5.0, wmax=50.0, cmin=0.0, cmax=float("inf"),
               vix=None, trend=None, distance=None)
    if "short_delta" in cond:
        p = cond["short_delta"].params
        out["dmin"] = _num(p, "min") if _num(p, "min") is not None else 0.05
        out["dmax"] = _num(p, "max") if _num(p, "max") is not None else 0.35
    if "spread_width" in cond:
        p = cond["spread_width"].params
        out["wmin"] = _num(p, "min") if _num(p, "min") is not None else 5.0
        out["wmax"] = _num(p, "max") if _num(p, "max") is not None else 50.0
    if "credit" in cond:
        p = cond["credit"].params
        out["cmin"] = _num(p, "min") if _num(p, "min") is not None else 0.0
        out["cmax"] = _num(p, "max") if _num(p, "max") is not None else float("inf")
    if "volatility" in cond and cond["volatility"].params.get("vix_enabled"):
        out["vix"] = cond["volatility"].params
    if "short_distance" in cond:                       # min_sd / max_sd / min_points
        out["distance"] = dict(cond["short_distance"].params)
    return out


def window_minutes(strategy: Strategy, steps: int, bar_seconds: int) -> Tuple[int, int]:
    """Entry window as bar-index range [w0, w1] inclusive."""
    cond = {c.kind: c for c in strategy.conditions if c.enabled}
    if "entry_window" not in cond:
        return DEFAULT_WINDOW[0], max(DEFAULT_WINDOW[0], min(DEFAULT_WINDOW[1], steps - 1))
    p = cond["entry_window"].params
    w0 = max(hhmm_to_bar(p.get("start", "09:30"), bar_seconds), 0)
    w1 = min(hhmm_to_bar(p.get("end", "15:30"), bar_seconds), steps - 1)
    return w0, max(w0, w1)


def hhmm_to_bar(hm: str, bar_seconds: int) -> int:
    """Index of the bar closing at ``hm`` (ET), unclamped. Seconds-offset // bar_seconds gives
    the bar closing at/after hm at ANY granularity (the old minutes-based formula divided by
    bar_seconds//60, which is 0 on sub-minute bars)."""
    h, m = hm.split(":")
    minutes = int(h) * 60 + int(m)
    return int((minutes - RTH_START_MIN) * 60 // bar_seconds) - 1


def vix_map(model: CalibratedModel, sigma_col: np.ndarray) -> np.ndarray:
    """Spec §5.4: VIX_t = clip(vix0 * sigma/sigma0, 5, 100)."""
    return np.clip(model.vix0 * sigma_col / model.sigma0, 5.0, 100.0)


def _qty_for(budget, margin: np.ndarray) -> np.ndarray:
    if budget is None:
        return np.ones(len(margin), dtype=np.int32)
    return np.maximum(np.floor(float(budget) / np.maximum(margin, 1.0)), 0).astype(np.int32)


Costs = Tuple[float, float, float, List[str]]


def _calibrated_commission(value, side: str, warnings: List[str]) -> float:
    """A calibrated per-contract commission, or 0 with a warning when it has no sample."""
    if value is not None and math.isfinite(float(value)):
        return float(value)
    warnings.append(f"costs: fill calibration has no {side} commission sample; "
                    f"{side} commission = 0.00 per contract")
    return 0.0


def resolve_costs(cfg: SimRunConfig, replay: bool = False) -> Costs:
    """``(commission_open, commission_close, stop_slippage_dollars, warnings)``.

    An explicit ``commission_per_contract`` sets both commissions; ``None`` takes the fill
    calibration's separate open and close medians. ``stop_slippage`` is ticks x tick_size,
    ``None`` = the legacy ``stop_extra`` dollars, ``"calibrated"`` = the calibration's median
    ticks, ``"auto"`` (the default) = ``"calibrated"`` when ``replay`` and ``stop_extra`` on
    the Monte Carlo: the median is measured against the replay model's mid, so it mostly
    carries that model's stop-pricing error and does not belong on the z-model pricer unless
    a run opts in. The calibration file is read only when a field asks for it; a missing
    calibration falls back to 0 commission / ``stop_extra`` with one warning per field, and so
    does each calibrated value without a sample (a null or non-finite commission or slippage
    median).
    """
    warnings: List[str] = []
    stop_slippage = cfg.stop_slippage
    if stop_slippage == "auto":
        stop_slippage = "calibrated" if replay else None
    cal = None
    if cfg.commission_per_contract is None or stop_slippage == "calibrated":
        cal = fillcal.load_calibration(fillcal.FILL_CALIBRATION_PATH)   # read at call time
    if cfg.commission_per_contract is not None:
        c_open = c_close = float(cfg.commission_per_contract)
    elif cal is not None:
        c_open = _calibrated_commission(cal.commission_open, "open", warnings)
        c_close = _calibrated_commission(cal.commission_close, "close", warnings)
    else:
        c_open = c_close = 0.0
        warnings.append("costs: no fill calibration; commission = 0.00 per contract")
    if stop_slippage is None:
        slip = float(cfg.stop_extra)
    elif stop_slippage == "calibrated":
        median = None if cal is None else cal.slippage_ticks.get("median")
        if median is not None and math.isfinite(float(median)):
            slip = float(median) * cfg.tick_size
        else:
            slip = float(cfg.stop_extra)
            why = "no fill calibration" if cal is None else "fill calibration has no slippage sample"
            warnings.append(f"costs: {why}; stop slippage = stop_extra "
                            f"({cfg.stop_extra:.2f})")
    else:
        slip = float(stop_slippage) * cfg.tick_size
    return c_open, c_close, slip, warnings


def entry_fill_credit(cfg: SimRunConfig, mid_credit: float, natural_credit: float) -> float:
    """Entry fill per ``cfg.entry_fill``: the natural-capped combo rule, or the tick-floored
    mid less ``entry_concession`` ticks, floored at one tick."""
    tick = cfg.tick_size
    if cfg.entry_fill == "mid":
        fill = round(tick_floor(mid_credit, tick) - float(cfg.entry_concession) * tick, 6)
        return float(max(tick, fill))
    return combo_fill_credit(mid_credit, natural_credit, tick)


def _ensure_source(model: CalibratedModel, cfg: SimRunConfig, source: Optional[PriceSource],
                   steps: int) -> PriceSource:
    if source is not None:
        # A source prices a fixed clock (tau per bar); paths of another length would price
        # every bar at the wrong time to the close. Sources without ``steps`` are scripted.
        src_steps = getattr(source, "steps", None)
        if src_steps is not None and int(src_steps) != int(steps):
            raise ValueError(f"price source has {src_steps} steps but the paths have {steps}")
        return source
    return ZModelSource(build_pricing_model(model, cfg), steps, BAR_SECONDS_GET(cfg),
                        atm_vix1d_ratio=model.pricing.atm_vix1d_ratio)


def candidate_widths(cond: dict, step: float) -> np.ndarray:
    """Spread widths the scan tries, ascending (``extract_conditions`` bounds on the grid)."""
    return np.arange(int(np.ceil(cond["wmin"] / step)) * step, cond["wmax"] + step / 2, step)


@dataclass
class BarQuote:
    """One bar's entry-scan inputs for every path: put mids, bid/ask, the per-strike short
    mask (delta band and ``short_distance``) and the per-path VIX gate."""
    put: np.ndarray
    bid: np.ndarray
    ask: np.ndarray
    short_ok: np.ndarray
    vok: np.ndarray


def bar_quote(model, source: PriceSource, cond: dict, paths, ladder: np.ndarray, t: int,
              tau_bar: Optional[np.ndarray], vix_series: Optional[np.ndarray]) -> BarQuote:
    """Quote bar ``t`` for all paths, as ``generate_candidates`` filters before ranking.
    ``tau_bar`` is ``bar_tau_minutes`` (needed only with ``short_distance``)."""
    n = paths.spots.shape[0]
    q_t = source.quote(t, paths.spots[:, t:t + 1], ladder, paths.sigmas[:, t:t + 1])
    put, hs = q_t.mid, q_t.half_spread
    bid, ask = put - hs, put + hs
    adelta = np.abs(q_t.delta)
    short_ok = (adelta >= cond["dmin"]) & (adelta <= cond["dmax"])
    dist = cond["distance"]
    if dist is not None:                                   # live: filtered before ranking
        spot_t = paths.spots[:, t:t + 1]
        v1d = np.asarray(source.vix1d(t, paths.sigmas[:, t]), dtype=float).reshape(n, 1)
        d = distance_sd(spot_t, ladder[None, :], v1d, tau_bar[t])
        short_ok = short_ok & passes_distance(d, spot_t - ladder[None, :], dist)
    if cond["vix"] is not None:
        from spx_trade_desk.strategy.engine import _passes_bucket, _bucket_params   # same bucket semantics
        op, lo, hi = _bucket_params(cond["vix"], "vix")
        if vix_series is not None:                         # one real VIX for every path
            vok = np.full(n, bool(_passes_bucket(float(vix_series[t]), op, lo, hi)))
        else:
            v = vix_map(model, paths.sigmas[:, t])
            vok = _passes_bucket(v, op, lo, hi)
    else:
        vok = np.ones(n, dtype=bool)
    return BarQuote(put=put, bid=bid, ask=ask, short_ok=short_ok, vok=vok)


def pick_best(bq: BarQuote, cand: np.ndarray, widths_all: np.ndarray, step: float, cond: dict,
              held: Optional[np.ndarray] = None):
    """Richest passing ``credit_mid`` per path among ``cand`` paths (ties: the first width,
    then the sort order, as ``generate_candidates``). ``held`` (n, M) drops spreads with a
    leg on a held strike. Returns ``(best_cm, best_cc, best_long_idx, best_width)``;
    ``best_cm`` is -inf where a path has no candidate."""
    put, bid, ask, short_ok = bq.put, bq.bid, bq.ask, bq.short_ok
    n = put.shape[0]
    best_cm = np.full(n, -np.inf)
    best_cc = np.zeros(n)
    best_s = np.full(n, -1, dtype=np.int32)
    best_w = np.zeros(n)
    n_strikes = put.shape[1]
    for w in widths_all:
        off = int(round(w / step))
        if off <= 0 or off >= n_strikes:
            continue
        # bull put: SHORT at the higher strike (i+off), LONG at the lower (i)
        cm = put[:, off:] - put[:, :-off]                  # credit mid = put[short]-put[long] >= 0
        cc = bid[:, off:] - ask[:, :-off]                  # nat: sell short at bid, buy long at ask
        ok = (cand[:, None] & short_ok[:, off:]
              & (cm >= cond["cmin"]) & (cm <= cond["cmax"]))
        if held is not None:                               # no leg on another open spread's strike
            ok &= ~held[:, off:] & ~held[:, :-off]
        if not ok.any():
            continue
        rows, cols = np.nonzero(ok)
        vals = cm[rows, cols]
        order = np.argsort(vals)                           # ascending; later wins ties? use >:
        for r, c, v in zip(rows[order], cols[order], vals[order]):
            if v > best_cm[r]:
                best_cm[r] = v
                best_cc[r] = cc[r, c]
                best_s[r] = c                     # best_s = LONG index (low strike)
                best_w[r] = w
    return best_cm, best_cc, best_s, best_w


def run_entry(model: CalibratedModel, cfg: SimRunConfig, strategy: Strategy,
              paths, ladder: np.ndarray, per_path_start=None, k: Optional[float] = None,
              source: Optional[PriceSource] = None,
              vix_series: Optional[np.ndarray] = None) -> EntryState:
    """``vix_series`` (steps,) is a real per-bar VIX (replay): the VIX gate reads it at the
    bar instead of mapping each path's sigma through ``vix_map`` (Monte Carlo, the default).

    An enabled ``short_distance`` masks short strikes before the ranking, like the live
    ``generate_candidates``: d = ``distance_sd(spot, K, source.vix1d(t, sigma), tau)`` with
    tau = ``bar_tau_minutes``[t]; a NaN VIX1D (or tau <= 0) fails every strike that bar.
    Without it ``source.vix1d`` is never called."""
    n, steps = paths.spots.shape
    source = _ensure_source(model, cfg, source, steps)
    bar_secs = BAR_SECONDS_GET(cfg)
    w0, w1 = window_minutes(strategy, steps, bar_secs)
    starts = np.broadcast_to(
        np.asarray(per_path_start if per_path_start is not None else 0, dtype=int), (n,)).copy()
    cond = extract_conditions(strategy)
    step = float(ladder[1] - ladder[0]) if len(ladder) > 1 else 5.0

    entered = np.zeros(n, dtype=bool)
    entry_minute = np.full(n, -1, dtype=np.int32)
    short_idx = np.full(n, -1, dtype=np.int32)
    long_idx = np.full(n, -1, dtype=np.int32)
    width = np.zeros(n)
    qty = np.zeros(n, dtype=np.int32)
    fill = np.zeros(n)
    theo = np.zeros(n)

    if k is not None:
        # ---- dynamic_k experiment: window-only gate, first window minute ----
        t = int(max(w0, int(starts.min())))
        if t >= steps:
            return EntryState(entered, entry_minute, short_idx, long_idx, width, qty, fill, theo)
        active = ~entered & (starts <= t)
        if not active.any():
            return EntryState(entered, entry_minute, short_idx, long_idx, width, qty, fill, theo)
        sigma_ann = model.sigma_annual(cfg)
        s_entry = paths.spots[:, t]
        target = s_entry * (1.0 - k * sigma_ann)
        s_idx = np.clip(((target - ladder[0]) / step).astype(int), 0, len(ladder) - 1)
        # ensure we never round UP past the target (short below target)
        s_idx = np.where(ladder[s_idx] > target, np.maximum(s_idx - 1, 0), s_idx)
        w_pts = float(cfg.width_points)
        l_idx = np.clip(s_idx - int(round(w_pts / step)), 0, len(ladder) - 1)
        ok = active & (s_idx > l_idx)
        q_t = source.quote(t, paths.spots[:, t:t + 1], ladder, paths.sigmas[:, t:t + 1])
        put, hs = q_t.mid, q_t.half_spread
        rows = np.arange(n)
        cm = put[rows, s_idx] - put[rows, l_idx]              # mid
        cc = (put[rows, s_idx] - hs[rows, s_idx]) - (put[rows, l_idx] + hs[rows, l_idx])
        margin = (s_idx - l_idx) * step * 100.0
        q = _qty_for(strategy.budget, np.where(ok, margin, 1.0))
        ok &= q > 0
        entered, entry_minute = ok, np.where(ok, t, -1).astype(np.int32)
        short_idx, long_idx = np.where(ok, s_idx, -1).astype(np.int32), np.where(ok, l_idx, -1).astype(np.int32)
        width, qty = np.where(ok, (s_idx - l_idx) * step, 0.0), np.where(ok, q, 0).astype(np.int32)
        theo = np.where(ok, cm, 0.0)
        fill = np.where(ok, [entry_fill_credit(cfg, a, b) for a, b in zip(cm, cc)], 0.0)
        return EntryState(entered, entry_minute, short_idx, long_idx, width, qty, fill, theo)

    # ---- engine mode: per-minute scan over the window, same semantics as generate_candidates ----
    # Enabled trend/pmove/RSI gates are rejected up front in _reject_unsupported_strategy,
    # so no trend series is computed here (nothing is silently skipped).
    widths_all = candidate_widths(cond, step)
    tau_bar = bar_tau_minutes(steps, bar_secs) if cond["distance"] is not None else None
    for t in range(int(max(w0, int(starts.min()))), w1 + 1):
        todo = (~entered) & (starts <= t)
        if not todo.any():
            continue
        bq = bar_quote(model, source, cond, paths, ladder, t, tau_bar, vix_series)
        cand = todo & bq.vok
        if not cand.any():
            continue
        best_cm, best_cc, best_s, best_w = pick_best(bq, cand, widths_all, step, cond)
        # commit the per-minute winners (best_s is the LONG index):
        newly = todo & np.isfinite(best_cm) & (best_cm > -np.inf)
        newly &= ~entered
        if newly.any():
            r = np.nonzero(newly)[0]
            q_r = _qty_for(strategy.budget, best_w[r] * 100.0)
            r_ok = r[q_r > 0]                                   # only spreads the path can afford
            if r_ok.size:
                entered[r_ok] = True
                entry_minute[r_ok] = t
                offs = np.round(best_w[r_ok] / step).astype(np.int32)   # width in ladder indices
                short_idx[r_ok] = best_s[r_ok] + offs                   # SHORT at high strike
                long_idx[r_ok] = best_s[r_ok]                           # LONG at low strike (best_s)
                width[r_ok] = best_w[r_ok]
                qty[r_ok] = q_r[q_r > 0]
                for j in r_ok:
                    fill[j] = entry_fill_credit(cfg, float(best_cm[j]), float(best_cc[j]))
                theo[r_ok] = best_cm[r_ok]
    return EntryState(entered, entry_minute, short_idx, long_idx, width, qty, fill, theo)


def BAR_SECONDS_GET(cfg: SimRunConfig) -> int:
    from spx_trade_desk.sim.config import BAR_SECONDS
    return BAR_SECONDS[cfg.bar_size]


@dataclass
class TrialResult:
    entered: bool
    entry_minute: int
    exit_minute: int
    exit_reason: str
    short_strike: float
    long_strike: float
    width: float
    qty: int
    fill_credit: float
    exit_debit: float
    pnl: float                          # net of commission
    mtm: Optional[np.ndarray] = None
    commission: float = 0.0             # entry legs + stop/take-profit exit legs, $
    trades: Optional[List["WaveTrade"]] = None   # wave strategies: every spread, entry order


@dataclass
class WaveTrade:
    """One spread opened by a wave (``wave`` is 1-based); prices per spread, P&L in $."""
    wave: int
    entry_minute: int
    exit_minute: int
    exit_reason: str
    short_strike: float
    long_strike: float
    width: float
    qty: int
    fill_credit: float
    exit_debit: float
    pnl: float                          # net of commission
    commission: float


def run_exits(model: CalibratedModel, cfg: SimRunConfig, strategy: Strategy,
              paths, ladder: np.ndarray, entry: EntryState,
              sl_multiplier: Optional[float] = None,
              source: Optional[PriceSource] = None,
              costs: Optional[Costs] = None) -> List[TrialResult]:
    """``costs`` is ``resolve_costs(cfg)``, resolved by the caller once per run (worker
    processes must not read the calibration themselves); None resolves it here."""
    n, steps = paths.spots.shape
    source = _ensure_source(model, cfg, source, steps)
    rules = exit_inputs(cfg, strategy, paths, sl_multiplier, costs)
    out: List[TrialResult] = []
    for p in range(n):
        if not entry.entered[p]:
            out.append(TrialResult(entered=False, entry_minute=-1, exit_minute=-1,
                                   exit_reason="never", short_strike=0.0, long_strike=0.0,
                                   width=0.0, qty=0, fill_credit=0.0, exit_debit=0.0, pnl=0.0))
            continue
        out.append(trade_exit(source, paths, ladder, rules, p, int(entry.short_idx[p]),
                              int(entry.long_idx[p]), float(entry.fill_credit[p]),
                              int(entry.qty[p]), int(entry.entry_minute[p]),
                              float(entry.width[p])))
    return out


@dataclass(frozen=True)
class ExitInputs:
    """A run's exit inputs, resolved once: stop multiple, take-profit fraction, bar lows for
    the extreme stop check, the stop fill mode and the costs."""
    mult: float
    tp_pct: Optional[float]
    lows: Optional[np.ndarray]
    fill_at_mark: bool
    c_open: float
    c_close: float
    slip: float


def exit_inputs(cfg: SimRunConfig, strategy: Strategy, paths,
               sl_multiplier: Optional[float] = None,
               costs: Optional[Costs] = None) -> ExitInputs:
    c_open, c_close, slip, _ = costs if costs is not None else resolve_costs(cfg)
    lows = getattr(paths, "lows", None) if cfg.stop_check == "extreme" else None
    if sl_multiplier is None:
        sl = strategy.exit_rules.stop_loss
        mult = float(sl.multiplier) if sl is not None else float("inf")
    else:
        mult = float(sl_multiplier)
    tp = strategy.exit_rules.take_profit
    tp_pct = float(tp.value) if (tp is not None and tp.mode == "pct_credit") else None
    return ExitInputs(mult=mult, tp_pct=tp_pct, lows=lows, fill_at_mark=cfg.stop_fill == "mark",
                     c_open=c_open, c_close=c_close, slip=slip)


def trade_exit(source: PriceSource, paths, ladder: np.ndarray, rules: ExitInputs, p: int,
               si: int, li: int, fc: float, qty: int, t0: int, width: float) -> TrialResult:
    """One spread on path ``p`` entered at bar ``t0`` (short/long ladder indices ``si``/``li``,
    fill credit ``fc``): marks it bar by bar to its stop, take profit or expiry."""
    steps = paths.spots.shape[1]
    lows, fill_at_mark, slip = rules.lows, rules.fill_at_mark, rules.slip
    spread_width = float(ladder[si] - ladder[li])          # a vertical never costs more to close
    stop_level = fc * rules.mult
    tp_price = fc * rules.tp_pct if rules.tp_pct is not None else None
    mtm = np.full(steps, np.nan)
    exit_t, exit_reason, exit_debit = -1, "expired", 0.0
    for t in range(t0, steps):
        put = source.mark(t, paths.spots[p, t], ladder, paths.sigmas[p, t])
        mark = float(put[si] - put[li])                    # mid mark of the spread
        mtm[t] = (fc - mark) * qty * 100.0
        if t == t0:
            continue                                       # no exit on the entry bar
        if stop_level < float("inf"):
            check = mark
            if lows is not None and lows[p, t] < paths.spots[p, t]:
                put_lo = source.mark(t, lows[p, t], ladder, paths.sigmas[p, t])
                check = max(mark, float(put_lo[si] - put_lo[li]))   # the bar's worst mark
            if check >= stop_level:
                exit_t, exit_reason = t, "stop"
                # legacy: trigger + stop_extra, exactly; "mark": a gap fills at the gap;
                # either way capped at the spread width (expiry caps at intrinsic)
                exit_debit = min(spread_width,
                                 (max(stop_level, check) if fill_at_mark else stop_level) + slip)
                break
        if tp_price is not None and mark <= tp_price:
            exit_t, exit_reason = t, "take_profit"
            exit_debit = tp_price
            break
        if t == steps - 1:
            Ks, Kl = float(ladder[si]), float(ladder[li])
            exit_debit = max(Ks - paths.spots[p, t], 0.0) - max(Kl - paths.spots[p, t], 0.0)
            exit_t = t
            break
    commission = rules.c_open * 2 * qty                    # 2 legs at entry
    if exit_reason in ("stop", "take_profit"):
        commission += rules.c_close * 2 * qty              # expiry cash-settles: no exit legs
    pnl = (fc - exit_debit) * qty * 100.0 - commission
    if exit_reason == "expired" and exit_t == -1:
        exit_t, exit_debit = steps - 1, 0.0                # single-bar edge: expiry, OTM
    return TrialResult(entered=True, entry_minute=t0, exit_minute=exit_t,
                       exit_reason=exit_reason, short_strike=float(ladder[si]),
                       long_strike=float(ladder[li]), width=width,
                       qty=qty, fill_credit=fc, exit_debit=exit_debit, pnl=pnl, mtm=mtm,
                       commission=commission)


def run_cell(model: CalibratedModel, cfg: SimRunConfig, strategy: Strategy,
             paths, ladder: np.ndarray, sl_multiplier: Optional[float] = None,
             k: Optional[float] = None,
             source: Optional[PriceSource] = None,
             costs: Optional[Costs] = None,
             vix_series: Optional[np.ndarray] = None) -> List[TrialResult]:
    source = _ensure_source(model, cfg, source, paths.spots.shape[1])
    if strategy.waves:
        if k is not None:
            raise ValueError("dynamic k is not supported with waves")
        from spx_trade_desk.sim.waves import run_waves   # waves builds on this module
        return run_waves(model, cfg, strategy, paths, ladder, source=source, costs=costs,
                         vix_series=vix_series, sl_multiplier=sl_multiplier)
    entry = run_entry(model, cfg, strategy, paths, ladder, k=k, source=source,
                      vix_series=vix_series)
    return run_exits(model, cfg, strategy, paths, ladder, entry,
                     sl_multiplier=sl_multiplier, source=source, costs=costs)


def _parse_hhmm_to_bar(hm: str, bar_seconds: int) -> int:
    h, m = hm.split(":")
    return max(0, int((int(h) * 60 + int(m) - RTH_START_MIN) // (bar_seconds // 60)) - 1)


def trigger_minutes(parent_results: List[TrialResult], child: Strategy,
                    steps: int, bar_seconds: int = 300) -> np.ndarray:
    """Per-path earliest child entry minute (-1 = never). Mirrors strategy_engine triggers."""
    if child.trigger_logic != "any":
        raise ValueError(f"trigger_logic '{child.trigger_logic}' unsupported (use 'any')")
    n = len(parent_results)
    fired = np.full(n, -1, dtype=np.int32)
    for trig in child.subsequent_triggers:
        if not trig.enabled:
            continue
        for p, res in enumerate(parent_results):
            if not res.entered:
                continue
            if trig.kind == "parent_exit_reason":
                reason = trig.params.get("reason", "")
                if reason == "stop_loss":                       # K-a: live close_reason -> sim "stop"
                    reason = "stop"
                if res.exit_reason == reason and res.exit_minute >= 0:
                    cand = res.exit_minute + 1
                    if fired[p] < 0 or cand < fired[p]:
                        fired[p] = cand
            elif trig.kind == "parent_unrealized_pnl":
                # Live semantics (engine._trigger_aggregate / _child_is_eligible): the parent's
                # high/low water marks latch while it is open, and the child only becomes
                # eligible once the parent has closed and is flat. A parent held to expiry
                # leaves no session for the child, so it never fires.
                gain = trig.params.get("gain_multiple")
                loss = trig.params.get("loss_multiple")
                mtm = res.mtm
                start = res.exit_minute + 1
                if (gain is None and loss is None) or mtm is None or res.exit_minute < 0 or start >= steps:
                    continue
                # mtm is the whole position in dollars; the live multiple is that over the
                # credit collected for every spread held (credit x 100 x qty).
                window = mtm[res.entry_minute + 1:res.exit_minute + 1] / (res.fill_credit * 100.0 * max(res.qty, 1))
                window = window[~np.isnan(window)]
                if window.size == 0:
                    continue
                hit = (gain is not None and window.max() >= float(gain)) or \
                      (loss is not None and window.min() <= -float(loss))
                if hit and (fired[p] < 0 or start < fired[p]):
                    fired[p] = start
            elif trig.kind == "time_of_day":
                latch = _parse_hhmm_to_bar(trig.params.get("time", "12:00"), bar_seconds)
                if res.entry_minute <= latch:
                    if fired[p] < 0 or latch + 1 < fired[p]:
                        fired[p] = latch + 1
    return fired


def run_family(model: CalibratedModel, cfg: SimRunConfig, root: Strategy,
               children: List[Strategy], paths, ladder: np.ndarray,
               source: Optional[PriceSource] = None, costs: Optional[Costs] = None,
               vix_series: Optional[np.ndarray] = None):
    """Root cell (its own stop multiplier — SL/k sweeps are rejected in family mode);
    children re-enter per their own triggers/rules."""
    source = _ensure_source(model, cfg, source, paths.spots.shape[1])
    if costs is None:
        costs = resolve_costs(cfg)
    root_results = run_cell(model, cfg, root, paths, ladder, source=source, costs=costs,
                            vix_series=vix_series)
    results = {root.name: root_results}
    total = np.array([r.pnl for r in root_results])
    bar_secs = BAR_SECONDS_GET(cfg)
    for child in children:
        if child.parent_name != root.name:
            continue
        starts = trigger_minutes(root_results, child, paths.spots.shape[1], bar_secs)
        eligible = starts >= 0
        starts_c = np.where(eligible, starts, paths.spots.shape[1])   # never-eligible -> out of range
        child_results = run_exits(
            model, cfg, child, paths, ladder,
            run_entry(model, cfg, child, paths, ladder, per_path_start=starts_c, source=source,
                      vix_series=vix_series),
            sl_multiplier=None, source=source, costs=costs)     # child keeps its own stop
        results[child.name] = child_results
        total = total + np.array([r.pnl if r.entered else 0.0 for r in child_results])
    return results, total
