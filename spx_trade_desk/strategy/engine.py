"""Credit-spread strategy engine: candidate generation, condition evaluation,
and the evaluation/take-profit loops. Works off live AppState; no extra IO."""
import asyncio
import logging
import time
from dataclasses import dataclass, field, asdict
from typing import List, Optional

from spx_trade_desk.core.config import CHAIN_QUOTE_MAX_AGE_S
from spx_trade_desk.strategy.conditions import (
    spread_width, spread_margin, combo_credit, nearest_row,
    wilder_rsi, percent_change, atm_iv,
)
from spx_trade_desk.strategy.models import (Strategy, Condition, TriggerSpec, RuntimeState, ExitRules,
                                            StopLoss, SlotState)
from spx_trade_desk.strategy.sizing import available_budget, surplus, wave_qty
from spx_trade_desk.strategy.distance import distance_sd, passes_distance, live_vix1d
from spx_trade_desk.sim.clock import minutes_to_close
from spx_trade_desk.market.hours import (
    now_et, is_short_trading_day, is_nfp_day, is_fomc_day, is_pm_settle,
    resolve_trading_expiration,
)

logger = logging.getLogger(__name__)

# The stop bracket's limit is placed this far beyond its trigger (spread points: the larger
# of the fixed floor and the fraction of the trigger) so the stop can still fill after a gap.
STOP_LIMIT_CUSHION_MIN = 0.50
STOP_LIMIT_CUSHION_PCT = 0.25
# A parent's close is "expire" only once the regular session is over on its expiry day.
EXPIRY_CLOSE_HHMM = "16:00"


@dataclass
class Candidate:
    direction: str
    short_strike: float
    long_strike: float
    width_points: float
    margin: float
    credit_bid: float
    credit_ask: float
    credit_mid: float
    short_delta: float
    long_delta: float
    atm_iv: Optional[float]
    distance_sd: Optional[float] = None    # VIX1D-implied moves to the short (None: no live VIX1D)

    def to_dict(self) -> dict:
        return asdict(self)


def chain_rows(state) -> list:
    """Rows from the live chain quotes cache."""
    cache = getattr(state, "chain_quotes_cache", None) or {}
    return cache.get("strikes", [])


def _side_field(row: dict, right: str, field: str):
    prefix = "call" if right == "C" else "put"
    return row.get(f"{prefix}_{field}")


def _fresh(row: dict, right: str, max_age: float = CHAIN_QUOTE_MAX_AGE_S,
           extra_age: float = 0.0) -> bool:
    """A side without an age (stream payloads, older caches) counts as fresh.

    ``extra_age`` is how long ago the cache itself was built: the published ages are
    frozen at build time, so a cache that stops being replaced keeps ageing here."""
    age = _side_field(row, right, "age_s")
    return age is None or age + extra_age <= max_age


def _cache_age(state) -> float:
    """Seconds since the chain cache was published (0 for a cache without a stamp)."""
    built = (getattr(state, "chain_quotes_cache", None) or {}).get("built_mono")
    return max(0.0, time.monotonic() - built) if built else 0.0


def _num(params: dict, key: str) -> Optional[float]:
    """Float value of a param, or None when absent/"" (i.e. the bound is 'n/a')."""
    v = params.get(key)
    if v is None or v == "":
        return None
    return float(v)


def _lo(params: dict, key: str) -> float:
    """Lower bound. A present-but-unset bound means unbounded (-inf)."""
    v = _num(params, key)
    return float("-inf") if v is None else v


def _hi(params: dict, key: str) -> float:
    """Upper bound. A present-but-unset bound means unbounded (+inf)."""
    v = _num(params, key)
    return float("inf") if v is None else v


# Per-candidate condition kinds: filtered on each candidate after the global conditions.
PER_CANDIDATE_KINDS = ("short_delta", "short_distance", "spread_width", "credit")


def _short_points(direction: str, spot: float, short_strike: float) -> float:
    """Index points from spot to the short strike, positive out of the money."""
    return spot - short_strike if direction == "bull_put" else short_strike - spot


def _distance_inputs(state, now) -> tuple:
    """(live VIX1D or None, minutes to the close) for the distance measure."""
    vix1d = live_vix1d(state, time.monotonic())
    tau = minutes_to_close(now if now is not None else now_et())
    return vix1d, tau


def _candidate_distance(direction: str, spot: float, short_strike: float,
                        vix1d: Optional[float], tau: float) -> Optional[float]:
    if vix1d is None or not spot:
        return None
    d = distance_sd(spot, short_strike, vix1d, tau, direction)
    return None if d != d else d      # NaN (closed session) -> None


def generate_candidates(strategy: Strategy, state, max_n: int = 20, now=None) -> List[Candidate]:
    rows = chain_rows(state)
    cache_age = _cache_age(state)
    spot = float(getattr(state, "spx_price", 0) or 0.0)
    cond = {c.kind: c for c in strategy.conditions if c.enabled}
    delta_c = cond.get("short_delta")
    width_c = cond.get("spread_width")
    credit_c = cond.get("credit")
    dist_c = cond.get("short_distance")
    vix1d, tau = _distance_inputs(state, now)

    dmin, dmax = (_lo(delta_c.params, "min"), _hi(delta_c.params, "max")) if delta_c else (0.05, 0.35)
    wmin, wmax = (_lo(width_c.params, "min"), _hi(width_c.params, "max")) if width_c else (5, 50)
    cmin, cmax = (_lo(credit_c.params, "min"), _hi(credit_c.params, "max")) if credit_c else (0.0, 1e6)

    short_right = "P" if strategy.direction == "bull_put" else "C"
    long_right = short_right

    cands: List[Candidate] = []
    # Long leg sits on the opposite side of the short: for bull_put short_strike >
    # long_strike (long_sign -1); for bear_call short_strike < long_strike (+1).
    long_sign = -1 if strategy.direction == "bull_put" else 1
    for short_row in rows:
        s_strike = short_row.get("strike")
        if not s_strike:
            continue
        sd = _side_field(short_row, short_right, "delta")
        if sd is None or not (dmin <= abs(sd) <= dmax):
            continue
        if not _fresh(short_row, short_right, extra_age=cache_age):
            continue
        dist = _candidate_distance(strategy.direction, spot, s_strike, vix1d, tau)
        # Filter before the max_n cut so the richest shorts cannot crowd out passing ones.
        if dist_c is not None and not passes_distance(
                float("nan") if dist is None else dist,
                _short_points(strategy.direction, spot, s_strike), dist_c.params):
            continue
        for long_row in rows:
            l_strike = long_row.get("strike")
            if not l_strike:
                continue
            width = spread_width(strategy.direction, s_strike, l_strike)
            if not (wmin <= width <= wmax):
                continue
            if long_sign > 0 and l_strike <= s_strike:
                continue
            if long_sign < 0 and l_strike >= s_strike:
                continue
            if not _fresh(long_row, short_right, extra_age=cache_age):
                continue
            cr = combo_credit(short_row, long_row, short_right)
            if cr["mid"] is None or not (cmin <= cr["mid"] <= cmax):
                continue
            ld = _side_field(long_row, short_right, "delta")
            cands.append(Candidate(
                direction=strategy.direction,
                short_strike=s_strike,
                long_strike=l_strike,
                width_points=width,
                margin=spread_margin(width),
                credit_bid=cr["bid"], credit_ask=cr["ask"], credit_mid=cr["mid"],
                short_delta=sd, long_delta=ld if ld is not None else 0.0,
                atm_iv=atm_iv(rows, spot) if spot else None,
                distance_sd=dist,
            ))
    cands.sort(key=lambda c: c.credit_mid, reverse=True)
    return cands[:max_n]


def _find_row(rows: list, strike: float) -> Optional[dict]:
    for r in rows:
        if abs(r["strike"] - strike) < 0.01:
            return r
    return None


@dataclass
class StrategyEval:
    status: str                       # "ready" | "blocked"
    blocker: Optional[str] = None
    candidates: List[Candidate] = field(default_factory=list)
    values: dict = field(default_factory=dict)


def _passes_bucket(value: Optional[float], op: str, lo: Optional[float], hi: Optional[float]) -> bool:
    if value is None:
        return False
    if op == "above":
        return hi is None or value > hi
    if op == "below":
        return lo is None or value < lo
    if op == "range":
        return (lo is None or value >= lo) and (hi is None or value <= hi)
    return False


def _bucket_params(p: dict, base: str) -> tuple:
    op = p.get(f"{base}_op", "range")
    lo = _num(p, f"{base}_low")
    if lo is None:
        lo = _num(p, f"{base}_value")
    hi = _num(p, f"{base}_high")
    if hi is None and _num(p, f"{base}_value") is not None:
        hi = _num(p, f"{base}_value")
    return op, lo, hi


def _eval_condition(cond: Condition, state, now) -> tuple:
    """Return (passed, value) for a single condition; value is None on fail."""
    p = cond.params
    if cond.kind == "entry_window":
        hm = now.strftime("%H:%M")
        start, end = p.get("start", "09:30"), p.get("end", "15:30")
        return start <= hm <= end, hm
    if cond.kind == "volatility":
        vix = float(getattr(state, "vix", 0) or 0.0)
        vix_ok = True
        vix_val = None
        if p.get("vix_enabled", False):
            op, lo, hi = _bucket_params(p, "vix")
            vix_ok = _passes_bucket(vix, op, lo, hi)
            vix_val = vix
        atm_ok = True
        atm_val = None
        if p.get("atm_iv_enabled", False):
            rows = chain_rows(state)
            spot = float(getattr(state, "spx_price", 0) or 0.0)
            iv = atm_iv(rows, spot) if spot else None
            op, lo, hi = _bucket_params(p, "atm_iv")
            atm_ok = _passes_bucket(iv, op, lo, hi)
            atm_val = iv
        if not (p.get("vix_enabled", False) or p.get("atm_iv_enabled", False)):
            return True, None
        return (vix_ok and atm_ok), {"vix": vix_val, "atm_iv": atm_val}
    if cond.kind == "trend":
        closes = [b["close"] for b in getattr(state, "price_history", [])]
        indicator = p.get("indicator", "rsi")
        if indicator == "rsi":
            val = wilder_rsi(closes, int(p.get("period", 14)))
        else:
            val = percent_change(closes, int(p.get("minutes", 5)))
        op = p.get("op", "range")
        lo = _num(p, "low")
        if lo is None:
            lo = _num(p, "value")
        hi = _num(p, "high")
        if hi is None:
            hi = _num(p, "value") if _num(p, "value") is not None else lo
        return _passes_bucket(val, op, lo, hi), val
    # per-candidate conditions short-circuit in evaluate_conditions
    return True, None


def evaluate_conditions(strategy: Strategy, state, now=None, candidates=None) -> StrategyEval:
    """Evaluate global conditions in priority order, then per-candidate ones.

    Global conditions (entry_window, trend, volatility) are checked first, in
    user order; if any fails, return blocked without building candidates.
    Then build candidates and drop any failing per-candidate conditions
    (short_delta, short_distance, spread_width, credit). If none remain -> blocked.
    An enabled short_distance without a live VIX1D print blocks with "vix1d_stale".
    """
    import datetime as dt
    now = now or dt.datetime.now()
    values = {}
    enabled = [c for c in strategy.conditions if c.enabled]

    # 1) Global conditions, priority order, short-circuit.
    for cond in enabled:
        if cond.kind in PER_CANDIDATE_KINDS:
            continue
        passed, value = _eval_condition(cond, state, now)
        values[cond.kind] = value
        if not passed:
            return StrategyEval(status="blocked", blocker=cond.kind, values=values)

    per = {c.kind: c for c in enabled if c.kind in PER_CANDIDATE_KINDS}
    vix1d = tau = None
    if "short_distance" in per:
        vix1d, tau = _distance_inputs(state, now)
        if vix1d is None:
            return StrategyEval(status="blocked", blocker="vix1d_stale", values=values)

    # 2) Build candidates, then drop those failing per-candidate conditions.
    cands = candidates if candidates is not None else generate_candidates(strategy, state, now=now)
    if not per:
        cands = cands or generate_candidates(strategy, state, now=now)
        if not cands:
            return StrategyEval(status="blocked", blocker="no_candidate", values=values)
        return StrategyEval(status="ready", candidates=cands, values=values)

    passing = []
    for c in cands:
        ok = True
        if "short_delta" in per:
            p = per["short_delta"].params
            if not (_lo(p, "min") <= abs(c.short_delta) <= _hi(p, "max")):
                ok = False
        if "spread_width" in per:
            p = per["spread_width"].params
            if not (_lo(p, "min") <= c.width_points <= _hi(p, "max")):
                ok = False
        if "credit" in per:
            p = per["credit"].params
            if not (_lo(p, "min") <= c.credit_mid <= _hi(p, "max")):
                ok = False
        if ok and "short_distance" in per:
            spot = float(getattr(state, "spx_price", 0) or 0.0)
            c.distance_sd = _candidate_distance(c.direction, spot, c.short_strike, vix1d, tau)
            d = float("nan") if c.distance_sd is None else c.distance_sd
            if not passes_distance(d, _short_points(c.direction, spot, c.short_strike),
                                   per["short_distance"].params):
                ok = False
        if ok:
            passing.append(c)
    if not passing:
        return StrategyEval(status="blocked", blocker="no_candidate_pass", values=values)
    return StrategyEval(status="ready", candidates=passing, values=values)


def build_candidate_views(strategy: Strategy, state) -> list:
    """Best-first, budget-sized candidate views for display/selection.

    Reuses the engine's own condition evaluation; returns the same dict shape
    the evaluation loop publishes to ``state.strategy_candidates``.
    """
    ev = evaluate_conditions(strategy, state)
    return _sort_candidate_views([_candidate_view(c, strategy, state) for c in ev.candidates])


def signature_for_candidate(candidate: Candidate, state) -> set:
    """Contract signature (set of (strike, right)) to match a strategy to positions."""
    return {(candidate.short_strike, short_right_for(candidate.direction)),
            (candidate.long_strike, short_right_for(candidate.direction))}


def short_right_for(direction: str) -> str:
    return "P" if direction == "bull_put" else "C"


def get_runtime(state, name: str) -> RuntimeState:
    rt = getattr(state, "runtime", {}).get(name)
    if rt is None:
        rt = RuntimeState()
        state.runtime[name] = rt
    return rt


def reset_strategy_runtime(state, name: str) -> None:
    """Start a fresh arming cycle for a strategy and re-prime its children."""
    rt = get_runtime(state, name)
    rt.cycle += 1
    rt.entered = False
    rt.done = False
    rt.trade = None
    rt.time_met = False
    rt.parent_cycle = 0
    state.strategy_open_positions.pop(name, None)   # stale map entry (non-TP close) must not re-block
    _drop_idle_slots(state, name, rt)               # waves start over; open slots are kept
    parent = state.strategies.get(name)
    if parent is not None:
        for child in state.strategies.values():
            if child.parent_name == name:
                crt = get_runtime(state, child.name)
                crt.time_met = False
                crt.parent_cycle = 0


def _trigger_aggregate(child: Strategy, state, now=None):
    """Aggregate a child's enabled triggers against the parent's current trade."""
    now = now or now_et()   # spec §5: T1 time-of-day binds to the ET clock
    prt = get_runtime(state, child.parent_name)
    crt = get_runtime(state, child.name)
    ptrade = prt.trade
    enabled = [t for t in child.subsequent_triggers if t.enabled]
    if not enabled:
        return False

    def one(t):
        if t.kind == "time_of_day":
            if crt.time_met and crt.parent_cycle == prt.cycle:
                return True
            hm = now.strftime("%H:%M")
            start, end = t.params.get("start", "09:30"), t.params.get("end", "15:30")
            return start <= hm <= end
        if ptrade is None:
            return False
        if t.kind == "parent_exit_reason":
            return ptrade.get("close_reason") == t.params.get("reason")
        if t.kind == "parent_unrealized_pnl":
            credit = float(ptrade.get("credit") or 0.0)
            if credit <= 0:
                return False
            gain = t.params.get("gain_multiple")
            loss = t.params.get("loss_multiple")
            if gain is None and loss is None:
                return False
            hi = float(ptrade.get("high_water_mult") or 0.0)
            lo = float(ptrade.get("low_water_mult") or 0.0)
            if gain is not None and hi >= float(gain):
                return True
            if loss is not None and lo <= -float(loss):
                return True
            return False
        return False

    results = [one(t) for t in enabled]
    return all(results) if child.trigger_logic == "all" else any(results)


def _child_is_eligible(child: Strategy, state, now=None):
    """A child may be evaluated/entered only if its trigger fired AND its
    parent has closed its trade this cycle (child waits for parent flat)."""
    parent = state.strategies.get(child.parent_name)
    if parent is None:
        return False
    prt = get_runtime(state, parent.name)
    crt = get_runtime(state, child.name)
    if crt.entered or crt.done:
        return False
    if not prt.entered or not prt.done:
        return False   # parent must have traded AND closed
    # prt.done flips the moment a TP close order is accepted, possibly before
    # the close legs are confirmed dropped — the child must wait for the parent
    # to be truly flat (spec §3), or we'd briefly hold two positions in a branch.
    parent_trade = prt.trade
    if parent_trade is None:
        return False
    parent_cand = Candidate(**parent_trade["candidate"])
    if len(find_strategy_positions(parent_cand, state)) >= 2:
        return False   # parent not truly flat yet
    return _trigger_aggregate(child, state, now)


def _has_open_position(state, sig) -> bool:
    """True if any open position matches the signature set of (strike, right)."""
    for pos in getattr(state, "positions", []) or []:
        c = pos.get("contract") or {}
        if (float(c.get("strike", 0) or 0), c.get("right", "")) in sig:
            return True
    return False


def _has_margin(state, candidate, budget=None) -> bool:
    """Conservative buying-power check against account ExcessLiquidity and the
    strategy's per-trade budget cap.

    Allows placement when account data is unavailable (excess unknown) or when
    the candidate's margin requirement is within excess liquidity. When a
    per-strategy budget is set, the candidate's margin must also fit within it
    (a malformed budget refuses to auto-trade rather than slipping through).
    """
    summary = getattr(state, "account_summary", {}) or {}
    excess = summary.get("ExcessLiquidity")

    # Per-strategy budget cap on a single entry's margin requirement.
    if budget is not None:
        try:
            if candidate.margin > float(budget):
                return False
        except (TypeError, ValueError):
            return False   # malformed budget -> refuse to auto-trade

    # Account ExcessLiquidity (conservatively allow when unknown).
    if excess is not None:
        try:
            return candidate.margin <= float(excess)
        except (TypeError, ValueError):
            return True
    return True


def _position_size(state, budget, margin) -> int:
    """Contracts to trade: floor(budget/margin), capped by account ExcessLiquidity.

    No budget -> 1 contract (legacy behavior). 0 when a single spread doesn't fit.
    """
    if budget is None:
        return 1
    if margin is None or margin <= 0:
        return 0
    cap = float(budget)
    excess = (getattr(state, "account_summary", {}) or {}).get("ExcessLiquidity")
    if excess is not None:
        cap = min(cap, float(excess))
    if cap <= 0:
        return 0
    return int(cap // margin)   # 0 when a single spread exceeds capacity


def _candidate_view(candidate: Candidate, strategy: Strategy, state) -> dict:
    """Candidate dict enriched with budget-based sizing and totals."""
    size = _position_size(state, strategy.budget, candidate.margin)
    d = candidate.to_dict()
    d["size"] = size
    d["total_margin"] = round(candidate.margin * size, 2)
    d["total_credit"] = round((candidate.credit_mid or 0) * size, 4)
    return d


def _sort_candidate_views(views: list) -> list:
    """Best-first: highest total_credit, then fewer spreads (size asc),
    then lower total_margin (more efficient margin use for equal credit)."""
    return sorted(views, key=lambda d: (-(d.get("total_credit") or 0.0),
                                        d.get("size", 1),
                                        d.get("total_margin", 0.0)))


def _build_entry_payload(strategy: Strategy, candidate: Candidate, state, qty=1) -> dict:
    from spx_trade_desk.core.config import spx_tick_for_price, round_signed_to_tick
    rows = chain_rows(state)
    short_row = _find_row(rows, candidate.short_strike)
    long_row = _find_row(rows, candidate.long_strike)
    right = short_right_for(candidate.direction)
    tick = spx_tick_for_price(abs(candidate.credit_mid))
    # Per-leg limit: SELL leg uses bid (receive), BUY leg uses ask (pay) — mirror order-entry.js.
    short_lmt = _side_field(short_row, right, "bid") if short_row else candidate.credit_mid
    long_lmt = _side_field(long_row, right, "ask") if long_row else candidate.credit_mid
    trading_class = getattr(state, "trading_class", "SPXW")
    # Each leg's qty is the PER-COMBO ratio (1 for a 1:1 vertical), NOT the sized
    # count; the number of spreads lives in comboQuantity below. order_manager
    # maps leg qty -> ComboLeg.ratio and comboQuantity -> order.totalQuantity, so
    # putting the sized count in both would double-count (IB error 321).
    legs = [
        {"symbol": "SPX", "expiry": getattr(state, "expiration", ""), "strike": candidate.short_strike,
         "right": right, "action": "SELL", "qty": 1, "lmtPrice": float(short_lmt or 0.01),
         "secType": "OPT", "trading_class": trading_class},
        {"symbol": "SPX", "expiry": getattr(state, "expiration", ""), "strike": candidate.long_strike,
         "right": right, "action": "BUY", "qty": 1, "lmtPrice": float(long_lmt or 0.01),
         "secType": "OPT", "trading_class": trading_class},
    ]
    # Stop-loss bracket: the trigger price = |credit| * multiplier (signed
    # negative, e.g. credit -0.30 with 5x -> -1.50). order_manager abs()s the
    # stop/limit, so the sign is for clarity. The limit sits STOP_LIMIT_CUSHION
    # beyond the trigger: a limit equal to the trigger rests unfilled whenever the
    # spread gaps through it, which leaves the position without a working stop
    # exactly when it is needed.
    sl = strategy.exit_rules.stop_loss
    payload_stop_loss = None
    if sl is not None:
        stop_mag = abs(candidate.credit_mid) * sl.multiplier
        cushion = max(STOP_LIMIT_CUSHION_MIN, STOP_LIMIT_CUSHION_PCT * stop_mag)
        # A vertical never costs more than its width to close, so a limit past the width buys nothing.
        width = float(getattr(candidate, "width_points", 0.0) or 0.0)
        limit_mag = stop_mag + cushion
        if width > 0:
            limit_mag = max(stop_mag, min(limit_mag, width))
        payload_stop_loss = {
            "stopPrice": round_signed_to_tick(-stop_mag, spx_tick_for_price(stop_mag)),
            "limitPrice": round_signed_to_tick(-limit_mag, spx_tick_for_price(limit_mag)),
        }

    gth = getattr(strategy, "gth", False)
    return {
        "legs": legs,
        "orderType": "LMT", "tif": "GTC" if gth else "DAY",
        "comboAction": "BUY",
        "comboLmtPrice": round_signed_to_tick(-abs(candidate.credit_mid), tick),
        "comboQuantity": qty,
        "outsideRth": bool(gth),
        "stopLoss": payload_stop_loss,
    }


async def place_strategy_entry(ib, state, strategy, candidate, qty=1, key=None) -> dict:
    """Place one strategy entry. ``key`` is the ``strategy_open_positions`` key (a wave's
    ``slot_key``); the strategy name when None."""
    from spx_trade_desk.ib.orders import handle_place_order
    from spx_trade_desk.ib.account import refresh_account_state
    # PM-settle guard: never place a trade on an AM-settled (open) contract.
    trading_class = getattr(state, "trading_class", "SPXW")
    if not is_pm_settle(trading_class):
        logger.error(f"{strategy.name}: refusing to trade AM-settled class '{trading_class}'")
        resp = {"type": "order_status", "data": {"status": "Error", "message": "AM-settled option refused"}}
        state.strategy_log.append({
            "ts": time.monotonic(), "slug": "entry",
            "strategy": strategy.name, "candidate": candidate.to_dict(), "resp": resp,
            "status": "Error",
        })
        return resp
    payload = _build_entry_payload(strategy, candidate, state, qty=qty)
    resp = await handle_place_order(ib, state, payload, ws=None, refresh_fn=refresh_account_state)
    status = (resp.get("data") or {}).get("status", "")
    if status not in ("Error", ""):
        state.strategy_open_positions[key or strategy.name] = candidate.to_dict()
    state.strategy_log.append({
        "ts": time.monotonic(), "slug": "entry",
        "strategy": strategy.name, "candidate": candidate.to_dict(), "resp": resp,
        "status": status,
    })
    return resp


def _strategy_should_run_today(strat: Strategy, state, today=None) -> bool:
    """Schedule gate: is this strategy allowed to run on ``today``?

    Enforced in order: day-of-week → holiday/no-0DTE → early-close half-day →
    FOMC → NFP. The holiday check only applies once expiration data is loaded,
    so an unpopulated test state isn't mistaken for a holiday.
    """
    today = today or now_et().date()
    if today.weekday() not in strat.run_days:
        return False
    if (getattr(state, "expirations", None) or getattr(state, "monthly_expirations", None)):
        if resolve_trading_expiration(state, ref=today) is None:
            return False   # holiday / no 0DTE today
    if is_short_trading_day(ref=today) and not strat.short_day_enabled:
        return False
    if is_fomc_day(ref=today) and not strat.run_on_fomc:
        return False
    if is_nfp_day(ref=today) and not strat.run_on_nfp:
        return False
    return True


# An entry is a limit order at the mid credit and may rest unfilled. After this long without
# a fill it is cancelled and the strategy rescans; a rejected entry waits as long to retry.
ENTRY_FILL_TIMEOUT_S = 120
# While an entry's handle is missing, ask IB for its open orders at most this often.
OPEN_ORDERS_SYNC_INTERVAL_S = 30
# A trade's stop is repaired (resized or replaced) at most this many times, then alerted.
STOP_REPAIR_MAX_ATTEMPTS = 3
# Statuses after which an entry order can no longer fill.
_ENDED_STATUSES = ("Filled", "Cancelled", "ApiCancelled", "Inactive")


def _leg_key(strike, right: str) -> str:
    return f"{float(strike)}{right}"


def _leg_positions(state, cand: dict) -> dict:
    """Signed position per leg of the candidate dict ({"5100.0P": -2.0, ...}), 0 when not
    held. IB aggregates a contract into one position, so lots held by hand are included."""
    right = short_right_for(cand.get("direction", "bull_put"))
    held = {_leg_key(cand["short_strike"], right): 0.0, _leg_key(cand["long_strike"], right): 0.0}
    for pos in getattr(state, "positions", []) or []:
        c = pos.get("contract") or {}
        try:
            key = _leg_key(c.get("strike", 0) or 0, c.get("right", ""))
            if key in held:
                held[key] += float(pos.get("position") or 0)
        except (TypeError, ValueError):
            continue
    return held


def _entry_handle(state, order_id):
    """The entry order's handle, or None when it is no longer in ``state.active_trades``."""
    if order_id is None:
        return None
    return (getattr(state, "active_trades", None) or {}).get(order_id)


def _handle_status(handle) -> str:
    return str(getattr(handle, "status", "") or "") if handle is not None else ""


def _entry_filled_qty(state, pending: dict, handle) -> int:
    """Spreads of the pending entry that filled, capped at the order's size.

    The order handle is the source when there is one. Without it, the fill is the increase
    of both legs over the positions held when the order was placed, so lots that were
    already held (by hand or by another strategy) are never counted."""
    qty = int(pending.get("qty") or 0)
    if handle is not None:
        try:
            filled = float(getattr(handle, "filled", 0) or 0)
        except (TypeError, ValueError):
            filled = 0.0
        if _handle_status(handle) == "Filled" and filled <= 0:
            filled = qty
        return max(0, min(qty, int(round(filled))))
    return _held_over_baseline(state, pending["candidate"], pending.get("leg_baseline"), qty)


def _held_over_baseline(state, cand: dict, baseline: Optional[dict], cap: int) -> int:
    """Spreads held at the candidate's strikes beyond the leg positions in ``baseline``
    (both legs must have grown: a short leg grows negative), capped at ``cap``."""
    right = short_right_for(cand.get("direction", "bull_put"))
    s_key, l_key = _leg_key(cand["short_strike"], right), _leg_key(cand["long_strike"], right)
    base = baseline or {}
    now = _leg_positions(state, cand)
    short_added = float(base.get(s_key, 0.0)) - now[s_key]
    long_added = now[l_key] - float(base.get(l_key, 0.0))
    return max(0, min(int(cap), int(round(min(short_added, long_added)))))


def _strategy_held(state, trade: dict) -> int:
    """Spreads the strategy itself still holds: the increase over the leg positions held
    when its entry was placed, capped at the trade's size. Lots held before the entry (by
    hand or another strategy) never count; a manual close of the strategy's lots does."""
    return _held_over_baseline(state, trade["candidate"], trade.get("leg_baseline"),
                               int(trade.get("qty") or 0))


def new_pending_entry(resp: dict, candidate: dict, qty: int, now_mono: float,
                      leg_baseline: Optional[dict] = None) -> dict:
    """The pending-entry record of an entry order that was accepted but has not filled.
    ``leg_baseline`` is the leg positions held just before the order was placed."""
    data = resp.get("data") or {}
    return {"order_id": data.get("orderId"), "candidate": candidate, "qty": int(qty),
            "placed_mono": float(now_mono), "stop_order_id": data.get("stopOrderId"),
            "cancel_sent": False, "leg_baseline": dict(leg_baseline or {})}


def _promote_pending(holder, pending: dict, filled: int, now_mono: float) -> None:
    """Turn a filled pending entry into the holder's trade record, sized to the fill."""
    cand = pending["candidate"]
    holder.trade = {
        "candidate": cand,
        "credit": float(cand.get("credit_mid") or 0.0),
        "qty": int(filled),
        "stop_order_id": pending.get("stop_order_id"),
        "entry_order_id": pending.get("order_id"),
        "leg_baseline": dict(pending.get("leg_baseline") or {}),
        "stop_qty": int(filled),             # the spreads the engine keeps the stop working for
        "stop_fills_total": 0,               # the stop orders' reported fills
        "manual_closed": 0,                  # spreads closed by hand (settled reads)
        "open_ts": now_mono,
        "close_ts": None,
        "close_reason": None,
        "high_water_mult": 0.0,
        "low_water_mult": 0.0,
    }
    if hasattr(holder, "entered"):           # RuntimeState; a wave's SlotState counts entries itself
        holder.entered = True
    holder.pending = None


def _request_open_orders(ib) -> None:
    """Ask IB to resend its open orders (refills ``state.active_trades`` on the account refresh)."""
    try:
        if ib is not None and ib.isConnected():
            ib.req_open_orders()
    except Exception as e:
        logger.debug(f"open-orders sync request failed: {e}")


def _protect_filled_lots(ib, state, trade: dict, qty: int) -> bool:
    """Size the trade's stop to ``qty`` spreads (``resize_entry_stop``) and record the
    working stop's id. False, logged at ERROR and flagged on the trade, when a stop was
    placed with the entry but none can be made to cover the filled spreads."""
    stop_id = trade.get("stop_order_id")
    if stop_id is None:
        return True                          # the strategy has no stop
    from spx_trade_desk.ib import orders as ib_orders
    try:
        new_id = ib_orders.resize_entry_stop(ib, state, stop_id, qty)
    except Exception as e:
        logger.error(f"resizing entry stop {stop_id} failed: {e}")
        new_id = None
    if new_id is None:
        logger.error(f"entry filled {qty} spread(s) but stop {stop_id} could not be sized to it: "
                     f"the filled spreads may have no working stop")
        trade["stop_unprotected"] = True
        return False
    trade["stop_order_id"] = new_id
    trade.pop("stop_unprotected", None)
    return True


def _settle_pending(ib, state, holder, now_mono) -> Optional[str]:
    """"filled" or "cancelled" when the pending entry's outcome is known, else None.

    Full fill: promote. An order that ended (Filled/Cancelled/ApiCancelled/Inactive) after a
    partial fill: promote for the filled spreads and size the stop to them. Ended with
    nothing filled: clear; an order IB ended on its own (Inactive, or cancelled without our
    cancel) backs off like a rejection. A missing handle is never an outcome."""
    pending = holder.pending
    order_id = pending.get("order_id")
    handle = _entry_handle(state, order_id)
    qty = int(pending.get("qty") or 0)
    filled = _entry_filled_qty(state, pending, handle)
    status = _handle_status(handle)
    if qty > 0 and filled >= qty:
        _promote_pending(holder, pending, filled, now_mono)
        _observe_legs(state, holder.trade)
        return "filled"
    if handle is None or status not in _ENDED_STATUSES:
        return None
    if filled > 0:
        _promote_pending(holder, pending, filled, now_mono)
        _observe_legs(state, holder.trade)
        _protect_filled_lots(ib, state, holder.trade, filled)
        return "filled"
    holder.pending = None
    if status == "Inactive" or not pending["cancel_sent"]:
        holder.retry_after_mono = now_mono + ENTRY_FILL_TIMEOUT_S
    return "cancelled"


async def check_pending_entry(ib, state, holder, now_mono, window_open: bool) -> str:
    """Follow the holder's working entry order: ``"filled"``, ``"working"``, ``"cancelled"``
    or ``"none"`` (no pending entry).

    A full fill (order handle, else the leg increase over the placement baseline) promotes
    the pending entry to the trade. A partial fill keeps working like any working entry. An
    order not fully filled after ``ENTRY_FILL_TIMEOUT_S``, or still working when the window
    is over, is cancelled once. Once IB reports it ended, a partial fill becomes the trade
    for the filled spreads and its stop is sized to them (``_protect_filled_lots``: the
    bracket stop is resized if still working, else replaced by a standalone stop); nothing
    filled clears the pending entry and no entry is used up. An order whose handle is
    missing (e.g. right after a reconnect) is never taken as cancelled: an open-orders sync
    is requested and the entry stays pending."""
    pending = getattr(holder, "pending", None)
    if pending is None:
        return "none"
    settled = _settle_pending(ib, state, holder, now_mono)
    if settled:
        return settled
    order_id = pending.get("order_id")
    handle = _entry_handle(state, order_id)
    due = (not window_open) or now_mono - float(pending["placed_mono"]) >= ENTRY_FILL_TIMEOUT_S
    if not due:
        return "working"
    if handle is None:
        last = pending.get("sync_requested_mono")
        if last is None or now_mono - float(last) >= OPEN_ORDERS_SYNC_INTERVAL_S:
            pending["sync_requested_mono"] = now_mono
            _request_open_orders(ib)
        return "working"
    if not pending["cancel_sent"]:
        pending["cancel_sent"] = True
        from spx_trade_desk.ib import orders as ib_orders
        await ib_orders.handle_cancel_order(ib, state, order_id)
        settled = _settle_pending(ib, state, holder, now_mono)
        if settled:
            return settled
    return "working"


async def _alert_if_unprotected(name: str, trade: Optional[dict], broadcast_fn) -> None:
    if trade and trade.get("stop_unprotected"):
        await broadcast_fn({"type": "strategy_error", "data": {
            "name": name,
            "message": f"strategy {name}: its stop could not be kept sized to the strategy's "
                       f"spreads; check the stop by hand"}})


def _entry_window_open(strat: Strategy, now) -> bool:
    """False once the end of an enabled entry window has passed (the end minute is open)."""
    hm = now.strftime("%H:%M")
    for c in strat.conditions:
        if c.enabled and c.kind == "entry_window" and hm > c.params.get("end", "15:30"):
            return False
    return True


async def evaluate_strategy_tick(ib, state, name: str, strat: Strategy, broadcast_fn,
                                 now_mono: float, now=None) -> None:
    """One cadence of one strategy: follow a working entry, else scan and maybe enter.

    One-shot per strategy per day/cycle: a strategy is skipped once its cycle's trade is
    used (entered/done) or a position is awaiting close. A working entry is followed even
    if the strategy was disarmed, so it is never left behind. Children are gated on the
    parent's close triggers via _child_is_eligible; a positioned strategy's parent role
    is kept live via _update_parent_role (only once the entry filled: a working entry is
    never read as a close)."""
    now = now or now_et()
    rt = get_runtime(state, name)
    if rt.pending is not None:
        state.strategy_candidates[name] = []
        result = await check_pending_entry(ib, state, rt, now_mono, _entry_window_open(strat, now))
        if result == "filled":
            state.strategy_open_positions[name] = rt.trade["candidate"]   # take profit follows it
            await broadcast_fn({"type": "strategy_exit", "data": {"name": name, "event": "auto_entry"}})
            await _alert_if_unprotected(name, rt.trade, broadcast_fn)
        elif result == "cancelled":
            state.strategy_open_positions.pop(name, None)
            await broadcast_fn({"type": "strategy_exit", "data": {"name": name, "event": "entry_cancelled"}})
        return
    if rt.trade is not None and rt.entered:
        await _maintain_trade_stop(ib, state, name, rt.trade, broadcast_fn, done=rt.done)   # armed or not
    if not strat.armed:
        return
    if not _strategy_should_run_today(strat, state, today=now.date()):
        state.strategy_candidates[name] = []
        return
    if rt.entered or rt.done or name in state.strategy_open_positions:
        # this cycle's one trade is used (or a position is awaiting
        # close); keep the parent role live and do not re-enter
        await _update_parent_role(name, state, broadcast_fn, now=now)
        state.strategy_candidates[name] = []
        return
    if strat.parent_name:
        if not _child_is_eligible(strat, state, now):
            state.strategy_candidates[name] = []
            return
    ev = evaluate_conditions(strat, state, now=now)
    state.strategy_candidates[name] = _sort_candidate_views([_candidate_view(c, strat, state) for c in ev.candidates])
    if ev.status != "ready":
        return
    if getattr(state, "auto_trade_kill_switch", False):
        return
    # Always publish the live scan so the "Live candidates" pane
    # reflects it — even for auto-execute strategies, which show an
    # "(auto)" tag there instead of a Place button. Previously only
    # non-auto strategies broadcast candidates, so an auto-execute
    # strategy's scanner stayed empty even while the engine scanned.
    await broadcast_fn({"type": "strategy_candidate",
                        "data": {"name": name, "candidates": _sort_candidate_views([_candidate_view(c, strat, state) for c in ev.candidates])}})
    if not (strat.auto_execute and ev.candidates):
        return
    if now_mono < rt.retry_after_mono:
        return                               # a rejected entry backs off before retrying
    if not _positions_ready(state, name):
        return                               # positions unknown (boot/reconnect): no baseline yet
    best = ev.candidates[0]
    if not _has_margin(state, best, budget=strat.budget):
        logger.info(f"{strat.name}: insufficient margin/budget, skipping auto entry")
        return
    qty = _position_size(state, strat.budget, best.margin)
    if qty <= 0:
        return
    try:
        baseline = _leg_positions(state, best.to_dict())
        resp = await place_strategy_entry(ib, state, strat, best, qty=qty)
        status = (resp.get("data") or {}).get("status", "")
        if status in ("Error", ""):
            rt.retry_after_mono = now_mono + ENTRY_FILL_TIMEOUT_S
            return
        rt.pending = new_pending_entry(resp, best.to_dict(), qty, now_mono, baseline)
        if status == "Filled":
            _promote_pending(rt, rt.pending, qty, now_mono)
            state.strategy_open_positions[name] = rt.trade["candidate"]
            await broadcast_fn({"type": "strategy_exit", "data": {"name": name, "event": "auto_entry"}})
    except Exception as e:
        logger.error(f"Auto entry failed for {name}: {e}")


# ---------------------------------------------------------------------------
# Waves (spec 5.3, 5.6): each wave of a strategy is a slot with its own window, sizing,
# re-entries and trade. A slot's trade gets the legacy trade's treatment (working entry,
# fill, stop watch, take profit), keyed by ``slot_key`` instead of the strategy name.
# ---------------------------------------------------------------------------

# Half days close at 13:00: a wave window past it is cut there.
HALF_DAY_CLOSE_HHMM = "13:00"


def slot_key(name: str, wave: int) -> str:
    """The ``strategy_open_positions`` key of a wave's slot ("name#w{wave}")."""
    return f"{name}#w{int(wave)}"


def _parse_slot_key(key: str) -> Optional[tuple]:
    """(strategy name, wave) for a slot key, else None."""
    name, sep, wave = str(key).rpartition("#w")
    if not sep or not name or not wave.isdigit():
        return None
    return name, int(wave)


def _wave_end(spec, now) -> str:
    """The wave's last entry minute, cut at the close on a half day."""
    end = spec.end
    if is_short_trading_day(ref=now.date()) and end > HALF_DAY_CLOSE_HHMM:
        end = HALF_DAY_CLOSE_HHMM
    return end


def _slot_spec(strat: Strategy, wave: int):
    """The wave's spec, or None once the wave no longer exists (edited away)."""
    return strat.waves[wave - 1] if 1 <= wave <= len(strat.waves) else None


def _slot_window_open(strat: Strategy, slot: SlotState, now) -> bool:
    """True until the slot's window has ended (its end minute is open); a slot without a
    wave is over."""
    spec = _slot_spec(strat, slot.wave)
    return spec is not None and now.strftime("%H:%M") <= _wave_end(spec, now)


def _slot_trade_open(state, trade: Optional[dict]) -> bool:
    """The slot's spread is still open: not classified as closed, or its lots are still
    held (a take profit's close order not filled yet)."""
    if trade is None:
        return False
    return trade.get("close_reason") is None or _strategy_held(state, trade) > 0


def _slot_busy(state, slot: SlotState) -> bool:
    return slot.pending is not None or _slot_trade_open(state, slot.trade)


# Blocker reason while IB's account download (after boot or a reconnect) has not completed.
POSITIONS_LOADING = "positions_loading"


def _positions_ready(state, name: str) -> bool:
    """True once IB's account download completed (``state.positions_complete``). Until then
    no automated entry is placed: the account-strike check and the leg baseline would read an
    empty portfolio. The block is logged once per strategy and episode with blocker
    ``positions_loading`` and recorded in ``state.strategy_entry_blockers``."""
    blockers = getattr(state, "strategy_entry_blockers", None)
    if blockers is None:
        blockers = {}
        try:
            state.strategy_entry_blockers = blockers
        except AttributeError:
            pass
    if getattr(state, "positions_complete", False):
        blockers.pop(name, None)
        return True
    if blockers.get(name) != POSITIONS_LOADING:
        blockers[name] = POSITIONS_LOADING
        logger.info(f"{name}: auto entry blocked ({POSITIONS_LOADING}): waiting for IB's "
                    f"account download to complete")
    return False


def _legacy_stop_working(state, trade: Optional[dict]) -> bool:
    """A legacy trade's stop may still be working: it has one that was neither retired by the
    stop watcher nor filled."""
    if trade is None:
        return False
    stop_id = trade.get("stop_order_id")
    return (stop_id is not None and not trade.get("stop_retired")
            and not _stop_order_filled(state, stop_id))


def strategy_busy(state, name: str) -> bool:
    """The strategy holds a working entry, an open spread or a stop that may still be working,
    in either mode: legacy pending entry, open trade, open-position key or a done trade whose
    stop is not retired; or any wave slot with a working entry, an open spread or a stop not
    yet retired."""
    rt = getattr(state, "runtime", {}).get(name)
    if rt is None:
        return name in (getattr(state, "strategy_open_positions", None) or {})
    legacy_busy = (rt.pending is not None or (rt.trade is not None and not rt.done)
                   or name in state.strategy_open_positions
                   or _legacy_stop_working(state, rt.trade))   # done, its stop not yet retired
    return legacy_busy or any(_slot_busy(state, s) or _legacy_stop_working(state, s.trade)
                              for s in rt.slots.values())


def mode_switch_error(state, old: Optional[Strategy], new: Strategy) -> Optional[str]:
    """The save error for an edit that adds or removes waves (none <-> some) while the
    strategy holds a working entry or an open spread in either mode, else None. Changing the
    waves of a strategy that keeps having waves stays allowed."""
    if old is None or bool(old.waves) == bool(new.waves):
        return None
    if getattr(state, "runtime", {}).get(new.name) is None:
        return None
    if strategy_busy(state, new.name):
        return (f"strategy {new.name}: waves can't be added or removed while it has a working "
                f"entry or an open spread; save again once it is flat")
    return None


def delete_error(state, name: str) -> Optional[str]:
    """The error for deleting a strategy that is still busy (``strategy_busy``), else None:
    once deleted the engine would stop following its working entry, stop and take profit."""
    if strategy_busy(state, name):
        return (f"strategy {name}: can't be deleted while it has a working entry, an open "
                f"spread or a working stop; delete it once it is flat")
    return None


def _drop_idle_slots(state, name: str, rt: RuntimeState) -> None:
    """Drop the strategy's slots that hold neither a working entry nor an open spread."""
    for w in [w for w, s in rt.slots.items() if not _slot_busy(state, s)]:
        del rt.slots[w]
        state.strategy_open_positions.pop(slot_key(name, w), None)


def _slot_strikes(slot: SlotState) -> set:
    """(strike, right) of the slot's working entry, else of its trade."""
    rec = slot.pending or slot.trade
    if rec is None:
        return set()
    cand = rec["candidate"]
    right = short_right_for(cand.get("direction", "bull_put"))
    return {(float(cand["short_strike"]), right), (float(cand["long_strike"]), right)}


def _excess_liquidity(state) -> Optional[float]:
    v = (getattr(state, "account_summary", {}) or {}).get("ExcessLiquidity")
    try:
        return float(v) if v is not None else None
    except (TypeError, ValueError):
        return None


def _wave_budget(strat: Strategy, rt: RuntimeState, index: int) -> Optional[float]:
    """Wave ``index``'s (0-based) available budget: its budget (or the strategy's) plus, with
    ``carry_surplus``, wave N-1's surplus, fixed at N-1's first fill (its whole budget while it
    never filled). Chains carry through, as ``sim.waves`` does."""
    spec = strat.waves[index]
    carry = 0.0
    if index > 0 and spec.carry_surplus:
        prev_budget = _wave_budget(strat, rt, index - 1)
        prev = rt.slots.get(index)                       # wave N-1's slot (1-based key)
        fq = prev.first_fill_qty if prev is not None else None
        carry = surplus(prev_budget, fq, prev.first_fill_margin if fq is not None else None)
    return available_budget(spec.budget, strat.budget, carry)


def _on_slot_fill(slot: SlotState) -> None:
    """Count a promoted entry: an entry (a re-entry after the first), the first fill's size
    and margin (which fix the surplus handed on), and the wave on the trade record."""
    slot.trade["wave"] = slot.wave
    slot.entries += 1
    if slot.entries > 1:
        slot.reentries_used += 1
    if slot.first_fill_qty is None:
        slot.first_fill_qty = int(slot.trade["qty"])
        slot.first_fill_margin = float(slot.trade["candidate"].get("width_points") or 0.0) * 100.0


async def _announce_slot(broadcast_fn, name: str, wave: int, event: str) -> None:
    await broadcast_fn({"type": "strategy_exit", "data": {"name": name, "wave": wave,
                                                          "event": event}})


def _retire_working_stop(ib, state, key: str, trade: dict) -> None:
    """Cancel a closed trade's stop if IB still shows it working, before the trade is let go
    (the stop watcher only follows trades a slot still holds)."""
    stop_id = trade.get("stop_order_id")
    if ib is None or stop_id is None or trade.get("stop_retired"):
        return
    handle = _entry_handle(state, stop_id)
    if handle is not None and _handle_status(handle) not in _ENDED_STATUSES:
        try:
            ib.cancel_order(stop_id)
            logger.warning(f"{key}: spread closed, cancelling its stop {stop_id}")
        except Exception as e:
            logger.error(f"{key}: cancelling stop {stop_id} failed: {e}")
    trade["stop_retired"] = True


def _slot_flat_confirmed(state, trade: dict) -> bool:
    """The strategy's lots of the trade are gone on two distinct complete position refreshes
    (the stop watcher's rule): a lagging or partial read never closes a slot. Flat reads count
    only once the legs were seen held (``_flat_reads_count``)."""
    if _observe_legs(state, trade) > 0:
        trade["close_flat_checks"] = 0
        trade.pop("close_flat_seq", None)
        return False
    if not _flat_reads_count(state, trade):
        return False                                     # legs not seen yet: a lagging read
    seq = getattr(state, "positions_seq", None)
    if getattr(state, "positions_complete", False) and seq != trade.get("close_flat_seq"):
        trade["close_flat_seq"] = seq
        trade["close_flat_checks"] = int(trade.get("close_flat_checks") or 0) + 1
    return int(trade.get("close_flat_checks") or 0) >= 2


async def _track_slot_close(ib, state, name: str, strat: Strategy, rt: RuntimeState,
                            slot: SlotState, broadcast_fn, now) -> None:
    """Close tracking of the slot's spread (``classify_parent_close``). A ``stop_loss`` counts
    toward the daily cap and may free the slot for a re-entry (re-entries left, inside the
    window, cap not reached): the stopped legs are gone by then. Any other close ends it."""
    trade = slot.trade
    key = slot_key(name, slot.wave)
    if not _slot_flat_confirmed(state, trade):
        return
    reason = classify_parent_close(strat, Candidate(**trade["candidate"]), state, trade, now=now)
    if trade.get("stop_counted"):
        reason = "stop_loss"                             # its stop fired (counted at the fill)
    trade["close_ts"] = time.monotonic()
    trade["close_reason"] = reason
    state.strategy_open_positions.pop(key, None)
    slot.done, slot.done_reason = True, reason
    if reason == "stop_loss":
        _count_slot_stop(strat, rt, slot, now)           # once: a no-op when counted at the fill
        if trade.get("reentry_ok") and _slot_window_open(strat, slot, now):
            _retire_working_stop(ib, state, key, trade)
            slot.done, slot.done_reason = False, ""
            slot.trade = None                            # idle: may re-enter
        elif trade.get("reentry_blocked_by_cap"):
            slot.done_reason = "daily_cap"
    await _announce_slot(broadcast_fn, name, slot.wave, reason)


def _stop_fill_evidence(state, trade: dict) -> bool:
    """IB shows the trade's stop executing: an execution or Filled status, or a partial fill
    on its handle."""
    stop_id = trade.get("stop_order_id")
    if stop_id is None:
        return False
    if _stop_order_filled(state, stop_id):
        return True
    handle = _entry_handle(state, stop_id)
    try:
        return handle is not None and float(getattr(handle, "filled", 0) or 0) > 0
    except (TypeError, ValueError):
        return False


def _count_slot_stop(strat: Strategy, rt: RuntimeState, slot: SlotState, now) -> None:
    """Count the slot's stop toward the daily cap once, and fix its re-entry rule at that
    moment: a re-entry needs re-entries left, the window open and the cap not reached."""
    trade = slot.trade
    if trade.get("stop_counted"):
        return
    trade["stop_counted"] = True
    rt.stops_today += 1
    spec = _slot_spec(strat, slot.wave)
    cap = strat.daily_stop_cap
    may_reenter = (spec is not None and slot.entries <= int(spec.reentries or 0)
                   and _slot_window_open(strat, slot, now))
    cap_ok = cap is None or rt.stops_today < cap
    trade["reentry_ok"] = bool(may_reenter and cap_ok)
    trade["reentry_blocked_by_cap"] = bool(may_reenter and not cap_ok)


async def _follow_slot(ib, state, name: str, strat: Strategy, rt: RuntimeState,
                       slot: SlotState, broadcast_fn, now, now_mono) -> None:
    """A slot's working entry, stop watch and close tracking, armed or not."""
    key = slot_key(name, slot.wave)
    if slot.pending is not None:
        window_open = _slot_window_open(strat, slot, now)
        result = await check_pending_entry(ib, state, slot, now_mono, window_open)
        if result == "filled":
            _on_slot_fill(slot)
            state.strategy_open_positions[key] = slot.trade["candidate"]   # take profit follows it
            await _announce_slot(broadcast_fn, name, slot.wave, "auto_entry")
            await _alert_if_unprotected(key, slot.trade, broadcast_fn)
        elif result == "cancelled":
            state.strategy_open_positions.pop(key, None)
            await _announce_slot(broadcast_fn, name, slot.wave, "entry_cancelled")
            if not window_open:
                slot.done, slot.done_reason = True, "window_end"
        return
    trade = slot.trade
    if trade is None:
        return
    closed = trade.get("close_reason") is not None
    if (not trade.get("stop_counted") and strat.exit_rules.stop_loss is not None
            and _stop_fill_evidence(state, trade)):
        _count_slot_stop(strat, rt, slot, now)           # the cap binds from the stop's fill
    await _maintain_trade_stop(ib, state, key, trade, broadcast_fn, done=closed)
    if not closed:
        await _track_slot_close(ib, state, name, strat, rt, slot, broadcast_fn, now)


def _slot_released(strat: Strategy, rt: RuntimeState, index: int, hm: str, now) -> bool:
    """Wave ``index`` (0-based) is released: at its own start, or with ``wait_for_previous``
    at the earlier of wave N-1's first fill and the end of wave N-1's window, never before
    its own start."""
    spec = strat.waves[index]
    if hm < spec.start:
        return False
    if index == 0 or not (spec.wait_for_previous or spec.carry_surplus):
        return True
    prev = rt.slots.get(index)
    if prev is not None and prev.first_fill_qty is not None:
        return True
    return hm > _wave_end(strat.waves[index - 1], now)


# Readable words for the engine's own done reasons; a close reason is shown as it is.
_DONE_REASON_TEXT = {"window_end": "window ended", "daily_cap": "daily stop cap"}


def _strike_text(x) -> str:
    return f"{float(x):g}"


def wave_status(strategy: Strategy, rt: Optional[RuntimeState], now) -> List[dict]:
    """One status dict per wave (spec 5.6) for the Strategies card and Discord:
    ``{"wave", "state", "reason", "strikes", "qty", "reentries"}``. ``state`` is waiting
    (reason "before start", "waiting for wave N", "daily stop cap", or "not armed" when the
    strategy is disarmed), scanning, pending (an entry order working), open, or done (the close
    reason, or "window ended"). ``strikes``/``qty`` come from the working entry or the trade;
    ``reentries`` is "used/allowed". Read-only: it never changes ``rt``."""
    rt = rt if rt is not None else RuntimeState()
    hm = now.strftime("%H:%M")
    cap = strategy.daily_stop_cap
    out = []
    for i, spec in enumerate(strategy.waves):
        slot = rt.slots.get(i + 1)
        rec = None
        if slot is not None:
            rec = slot.pending if slot.pending is not None else slot.trade
        strikes = qty = None
        if rec is not None:
            cand = rec.get("candidate") or {}
            if cand.get("short_strike") is not None and cand.get("long_strike") is not None:
                strikes = f"{_strike_text(cand['short_strike'])}/{_strike_text(cand['long_strike'])}"
            qty = int(rec["qty"]) if rec.get("qty") is not None else None
        used = slot.reentries_used if slot is not None else 0
        reason = ""
        if slot is not None and slot.pending is not None:
            st = "pending"
        elif slot is not None and slot.trade is not None and slot.trade.get("close_reason") is None:
            st = "open"
        elif slot is not None and slot.done:
            st = "done"
            reason = _DONE_REASON_TEXT.get(slot.done_reason, slot.done_reason)
        elif hm > _wave_end(spec, now):
            st, reason = "done", "window ended"
        elif hm < spec.start:
            st, reason = "waiting", "before start"
        elif not ((slot is not None and slot.released_at is not None)
                  or _slot_released(strategy, rt, i, hm, now)):
            st, reason = "waiting", f"waiting for wave {i}"
        elif cap is not None and rt.stops_today >= cap:
            st, reason = "waiting", "daily stop cap"
        elif not strategy.armed:
            st, reason = "waiting", "not armed"
        else:
            st = "scanning"
        if st in ("waiting", "scanning"):
            strikes = qty = None                         # an idle slot's last trade is history
        out.append({"wave": i + 1, "state": st, "reason": reason, "strikes": strikes,
                    "qty": qty, "reentries": f"{used}/{int(spec.reentries or 0)}"})
    return out


async def _wave_strategy_tick(ib, state, name: str, strat: Strategy, broadcast_fn,
                              now, now_mono) -> None:
    """One cadence of a strategy with waves (spec 5.3).

    Every slot's working entry, stop and close are followed first (slots of waves edited
    away included, until they close; then they are dropped). Then, armed and on a run day,
    the slots are visited in wave order: release, window, idle, back-off, daily stop cap,
    re-entries left. The global conditions and candidates are evaluated once per tick; an
    eligible slot takes the best candidate whose strikes no other slot holds (working entry
    or open spread) and no open account position holds (spreads placed by hand), and sizes
    it from its own budget (``sizing.wave_qty``, capped by ExcessLiquidity). Lower waves
    choose first."""
    rt = get_runtime(state, name)
    for w in sorted(rt.slots):
        await _follow_slot(ib, state, name, strat, rt, rt.slots[w], broadcast_fn, now, now_mono)
    for w in [w for w in rt.slots if _slot_spec(strat, w) is None]:
        if not _slot_busy(state, rt.slots[w]):           # an edited-away wave, now closed
            del rt.slots[w]
            state.strategy_open_positions.pop(slot_key(name, w), None)
    if not strat.waves or not strat.armed:
        return
    if not _strategy_should_run_today(strat, state, today=now.date()):
        state.strategy_candidates[name] = []
        return
    hm = now.strftime("%H:%M")
    cap = strat.daily_stop_cap
    eligible = []
    for i, spec in enumerate(strat.waves):
        slot = rt.slots.setdefault(i + 1, SlotState(wave=i + 1))
        if slot.done:
            continue
        if slot.released_at is None and _slot_released(strat, rt, i, hm, now):
            slot.released_at = hm
        if _slot_busy(state, slot):
            continue
        if hm > _wave_end(spec, now):
            slot.done, slot.done_reason = True, "window_end"
            continue
        if slot.released_at is None or hm < spec.start:
            continue
        if slot.entries > int(spec.reentries or 0):
            slot.done, slot.done_reason = True, "stop_loss"   # re-entries cut by an edit
            continue
        if cap is not None and rt.stops_today >= cap:
            continue
        if now_mono < slot.retry_after_mono:
            continue
        eligible.append(i)
    if not eligible:
        state.strategy_candidates[name] = []
        return
    ev = evaluate_conditions(strat, state, now=now)
    views = _sort_candidate_views([_candidate_view(c, strat, state) for c in ev.candidates])
    state.strategy_candidates[name] = views
    if ev.status != "ready" or getattr(state, "auto_trade_kill_switch", False):
        return
    await broadcast_fn({"type": "strategy_candidate",
                        "data": {"name": name, "candidates": views,
                                 "eligible_waves": [i + 1 for i in eligible]}})
    if not (strat.auto_execute and ev.candidates):
        return
    if not _positions_ready(state, name):
        return              # positions unknown (boot/reconnect): the strike check would be blind
    excess = _excess_liquidity(state)
    for i in eligible:
        slot = rt.slots[i + 1]
        spec = strat.waves[i]
        held = set()
        for w, other in rt.slots.items():
            if w != slot.wave and _slot_busy(state, other):
                held |= _slot_strikes(other)
        best = None
        for c in ev.candidates:
            sig = signature_for_candidate(c, state)
            if sig & held or _has_open_position(state, sig):
                continue
            best = c
            break
        if best is None:
            continue
        budget = _wave_budget(strat, rt, i)
        slot.budget_avail = budget
        qty = wave_qty(budget, float(best.width_points) * 100.0, spec.min_lots, spec.max_lots,
                       excess=excess)
        if qty <= 0:
            continue                                     # too small: keep scanning
        key = slot_key(name, slot.wave)
        try:
            baseline = _leg_positions(state, best.to_dict())
            resp = await place_strategy_entry(ib, state, strat, best, qty=qty, key=key)
            status = (resp.get("data") or {}).get("status", "")
            if status in ("Error", ""):
                slot.retry_after_mono = now_mono + ENTRY_FILL_TIMEOUT_S
                continue
            slot.pending = new_pending_entry(resp, best.to_dict(), qty, now_mono, baseline)
            state.strategy_open_positions[key] = best.to_dict()
            if status == "Filled":
                _promote_pending(slot, slot.pending, qty, now_mono)
                _on_slot_fill(slot)
                await _announce_slot(broadcast_fn, name, slot.wave, "auto_entry")
        except Exception as e:
            logger.error(f"Auto entry failed for {key}: {e}")


async def run_strategy_tick(ib, state, broadcast_fn, now, now_mono) -> None:
    """One full pass over every strategy, what the loop runs every 3 s: a strategy with waves
    (or with slots still open after its waves were edited away) runs its slots
    (``_wave_strategy_tick``); one without waves runs the strategy-level path
    (``evaluate_strategy_tick``), unchanged."""
    for name, strat in list(state.strategies.items()):
        rt = getattr(state, "runtime", {}).get(name)
        if strat.waves or (rt is not None and rt.slots):
            await _wave_strategy_tick(ib, state, name, strat, broadcast_fn, now, now_mono)
        if not strat.waves:
            await evaluate_strategy_tick(ib, state, name, strat, broadcast_fn, now_mono, now=now)


async def strategy_evaluation_loop(ib, state, broadcast_fn):
    """On a cadence, reset at the day roll and run ``run_strategy_tick``."""
    interval = 3.0
    while True:
        try:
            await asyncio.sleep(interval)
            if not getattr(state, "connected", False):
                continue
            now = now_et()
            day_key = now.date().isoformat()
            if getattr(state, "day_key", None) != day_key:
                _daily_reset(state)
                state.day_key = day_key
            await run_strategy_tick(ib, state, broadcast_fn, now, time.monotonic())
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"strategy_evaluation_loop error: {e}")
            await asyncio.sleep(3)


def find_strategy_positions(candidate, state) -> list:
    """Positions matching the candidate's leg signature."""
    sig = signature_for_candidate(candidate, state)
    out = []
    for pos in getattr(state, "positions", []) or []:
        c = pos.get("contract") or {}
        key = (float(c.get("strike", 0) or 0), c.get("right", ""))
        if key in sig:
            out.append(pos)
    return out


def _stop_order_filled(state, stop_order_id) -> bool:
    """True when the bracket stop with this order id has executed.

    Checks the order handle's status as well as the executions list: the status
    arrives with the fill, while ``state.executions`` is only re-serialized on the
    account refresh and can lag the position disappearing by a tick.
    """
    if stop_order_id is None:
        return False
    for ex in getattr(state, "executions", None) or []:
        if ex.get("orderId") == stop_order_id:
            return True
    handle = (getattr(state, "active_trades", None) or {}).get(stop_order_id)
    return str(getattr(handle, "status", "") or "") == "Filled"


def classify_parent_close(strat: Strategy, cand: Candidate, state, trade: Optional[dict] = None,
                          now=None) -> str:
    """Why did the parent's trade close? TP is set by take_profit_loop; for every
    other close the position just disappears, so the reason is inferred from evidence:

    * ``stop_loss`` — the stop bracket order itself executed (a configured stop is
      not enough: the user can flatten the position by hand before it fires);
    * ``expire`` — the expiry day's regular session is over, so it settled;
    * ``manual`` — anything else.
    """
    stop_id = (trade or {}).get("stop_order_id")
    if strat.exit_rules.stop_loss is not None and _stop_order_filled(state, stop_id):
        return "stop_loss"
    exp = getattr(state, "expiration", "")
    if exp:
        now = now or now_et()
        today = now.strftime("%Y%m%d")
        if exp < today or (exp == today and now.strftime("%H:%M") >= EXPIRY_CLOSE_HHMM):
            return "expire"
    return "manual"


def _spreads_held(positions: list, trade: dict) -> int:
    """Spreads the parent holds: the size of its smaller leg (IB reports signed position
    sizes), else the size recorded at entry, else 1."""
    sizes = []
    for p in positions:
        try:
            sizes.append(abs(float(p.get("position"))))
        except (TypeError, ValueError):
            continue
    if sizes:
        return max(1, int(round(min(sizes))))
    return max(1, int(trade.get("qty") or 1))


def _refresh_trade_credit(state, trade: dict) -> None:
    """Best-effort actual-credit update from fills (side SLD = short leg)."""
    cand = trade.get("candidate") or {}
    if not cand:
        return
    right = short_right_for(cand.get("direction", "bull_put"))
    short_strike = cand.get("short_strike")
    long_strike = cand.get("long_strike")
    short_fill = long_fill = None
    for ex in getattr(state, "executions", []) or []:
        if ex.get("strike") == short_strike and ex.get("right") == right and ex.get("side") == "SLD":
            short_fill = ex.get("price")
        if ex.get("strike") == long_strike and ex.get("right") == right and ex.get("side") == "BOT":
            long_fill = ex.get("price")
    if short_fill is not None and long_fill is not None:
        trade["credit"] = round(float(short_fill) - float(long_fill), 4)


def _latch_time_triggers(strat: Strategy, state) -> None:
    """While the parent is open, latch each child's time-of-day window."""
    prt = get_runtime(state, strat.name)
    hm = now_et().strftime("%H:%M")
    for child in state.strategies.values():
        if child.parent_name != strat.name:
            continue
        crt = get_runtime(state, child.name)
        if crt.parent_cycle != prt.cycle:
            crt.time_met = False
            crt.parent_cycle = prt.cycle
        for t in child.subsequent_triggers:
            if t.kind == "time_of_day" and t.enabled:
                start, end = t.params.get("start", "09:30"), t.params.get("end", "15:30")
                if start <= hm <= end:
                    crt.time_met = True


async def fire_children(parent: Strategy, state, broadcast_fn=None) -> None:
    """Evaluate children's triggers at the parent's close and announce eligible ones."""
    for child in state.strategies.values():
        if child.parent_name != parent.name:
            continue
        if _trigger_aggregate(child, state):
            if broadcast_fn is not None:
                await broadcast_fn({"type": "strategy_trigger",
                                    "data": {"name": child.name, "event": "eligible"}})


def _sync_entry_fill(state, trade: dict) -> bool:
    """Raise the trade's size when its entry order reports more filled than the trade holds
    (a late fill report after the trade was promoted). True when the size was raised."""
    handle = _entry_handle(state, trade.get("entry_order_id"))
    if handle is None:
        return False
    try:
        filled = int(round(float(getattr(handle, "filled", 0) or 0)))
    except (TypeError, ValueError):
        return False
    if filled > int(trade.get("qty") or 0):
        trade["qty"] = filled
        return True
    return False


def _observe_legs(state, trade: dict) -> int:
    """``_strategy_held``, remembering when the trade's legs were seen held on a complete
    position refresh (``legs_seen``)."""
    held = _strategy_held(state, trade)
    if held > 0 and getattr(state, "positions_complete", False):
        trade["legs_seen"] = True
    return held


def _tp_close_filled(state, trade: dict) -> bool:
    oid = trade.get("tp_order_id")
    return oid is not None and _stop_order_filled(state, oid)


def _flat_reads_count(state, trade: dict) -> bool:
    """A flat position read may count toward a close only once the trade's legs were seen
    held on a complete refresh, or when its stop or take-profit close order shows filled: a
    fill promoted from the order handle before positions show the legs is not a close."""
    return (bool(trade.get("legs_seen")) or _stop_order_filled(state, trade.get("stop_order_id"))
            or _tp_close_filled(state, trade))


def _stop_reported_fill(handle) -> int:
    """Spreads IB reports the stop order filled: ``filled`` from orderStatus, the order's size
    when it is Filled without a fill count."""
    from spx_trade_desk.ib.orders import reported_order_filled, reported_order_size
    filled = reported_order_filled(handle)
    if _handle_status(handle) == "Filled":
        filled = max(filled, int(reported_order_size(handle) or 0))
    return filled


def _record_stop_fills(trade: dict, stop_id, handle) -> Optional[int]:
    """Add the stop's newly reported fills to ``stop_fills_total`` (the trade's stop fills
    over all its stop orders, counted once each: the only source of the stop's own fills).
    Returns this stop's reported fill, None while its handle is unknown."""
    if handle is None:
        return None
    filled = _stop_reported_fill(handle)
    seen = trade.get("stop_fill_seen") or {}
    prev = int(seen.get("filled") or 0) if seen.get("id") == stop_id else 0
    if filled > prev:
        trade["stop_fills_total"] = int(trade.get("stop_fills_total") or 0) + filled - prev
    trade["stop_fill_seen"] = {"id": stop_id, "filled": max(prev, filled)}
    return filled


def _stop_target(trade: dict) -> int:
    """Spreads the stop should still work for: the trade's size less the stop's own fills and
    the spreads closed by hand (``manual_closed``, set only from settled reads)."""
    return max(0, int(trade.get("qty") or 0) - int(trade.get("stop_fills_total") or 0)
               - int(trade.get("manual_closed") or 0))


def _stop_exec_spreads(state, trade: dict, stop_id) -> int:
    """Spreads the stop executed according to ``state.executions`` (the combo's shares, else
    its short leg's): IB's execDetails can arrive before the stop's orderStatus."""
    cand = trade.get("candidate") or {}
    right = short_right_for(cand.get("direction", "bull_put"))
    bag = leg = 0.0
    for ex in getattr(state, "executions", None) or []:
        if ex.get("orderId") != stop_id:
            continue
        try:
            shares = float(ex.get("shares") or 0)
            if ex.get("secType") == "BAG":
                bag += shares
            elif (ex.get("right") == right and ex.get("strike") is not None
                  and float(ex["strike"]) == float(cand.get("short_strike"))):
                leg += shares
        except (TypeError, ValueError):
            continue
    return int(round(max(bag, leg)))


def _stop_read_settled(state, trade: dict, held: int, stop_id, stop_filled: int) -> bool:
    """True once the strategy's holding and the stop's reported fills are the same on two
    distinct complete position refreshes, with no stop execution IB's orderStatus has not
    reported yet. Positions can show a stop's fill before its orderStatus: an unsettled drop
    in the holding is never read as a manual close."""
    if not getattr(state, "positions_complete", False):
        return False
    if _stop_exec_spreads(state, trade, stop_id) > stop_filled:
        trade.pop("stop_sync", None)
        return False
    fills = int(trade.get("stop_fills_total") or 0)
    seq = getattr(state, "positions_seq", None)
    sync = trade.get("stop_sync")
    if sync is None or sync.get("held") != held or sync.get("fills") != fills:
        trade["stop_sync"] = {"held": held, "fills": fills, "seq": seq, "reads": 1}
        return False
    if seq != sync.get("seq"):
        sync["seq"] = seq
        sync["reads"] = int(sync.get("reads") or 0) + 1
    return int(sync.get("reads") or 0) >= 2


def _reconcile_manual_closes(trade: dict, held: int) -> None:
    """On a settled read, bring ``manual_closed`` in line with the holding. Fewer spreads held
    than the stop works for: the difference was closed by hand. More held after the stop
    reported fills since a manual close was inferred: that close was the stop's own fill seen
    in positions first, so it is undone (by at most those fills). Lots added by hand later
    never raise the stop otherwise."""
    expected = _stop_target(trade)
    fills = int(trade.get("stop_fills_total") or 0)
    manual = int(trade.get("manual_closed") or 0)
    if held < expected:
        trade["manual_closed"] = manual + (expected - held)
        trade["manual_fill_mark"] = fills
    elif held > expected and manual > 0:
        undo = min(held - expected, manual, fills - int(trade.get("manual_fill_mark") or 0))
        if undo > 0:
            trade["manual_closed"] = manual - undo
            trade["manual_fill_mark"] = int(trade.get("manual_fill_mark") or 0) + undo


async def _stop_repairs_exhausted(name: str, trade: dict, stop_id, status: str, remaining,
                                  target: int, broadcast_fn) -> bool:
    """True (and an ERROR plus one strategy_error) once the trade used its stop repairs."""
    attempts = int(trade.get("stop_repairs") or 0)
    if attempts < STOP_REPAIR_MAX_ATTEMPTS:
        return False
    if not trade.get("stop_alerted"):
        trade["stop_alerted"] = True
        trade["stop_unprotected"] = True
        logger.error(f"{name}: stop {stop_id} is {status or 'unconfirmed'} with {remaining} "
                     f"working (want {target}) after {attempts} repairs")
        if broadcast_fn is not None:
            await _alert_if_unprotected(name, trade, broadcast_fn)
    return True


async def _replace_filled_stop(ib, state, name: str, trade: dict, qty: int,
                               broadcast_fn) -> None:
    """The stop is Filled while the strategy still holds ``qty`` spreads it should cover (a
    settled read): place a standalone copy for them, within the repair cap, and alert."""
    stop_id = trade.get("stop_order_id")
    if await _stop_repairs_exhausted(name, trade, stop_id, "Filled", 0, qty, broadcast_fn):
        return
    trade["stop_repairs"] = int(trade.get("stop_repairs") or 0) + 1
    logger.error(f"{name}: stop {stop_id} filled while the strategy still holds {qty} "
                 f"spread(s): placing a standalone stop for them")
    from spx_trade_desk.ib import orders as ib_orders
    try:
        new_id = ib_orders.replace_filled_stop(ib, state, stop_id, qty)
    except Exception as e:
        logger.error(f"{name}: replacing filled stop {stop_id} failed: {e}")
        new_id = None
    if new_id is None:
        trade["stop_unprotected"] = True
        if broadcast_fn is not None:
            await _alert_if_unprotected(name, trade, broadcast_fn)
        return
    trade["stop_order_id"] = new_id
    trade.pop("stop_sync", None)
    if broadcast_fn is not None:
        await broadcast_fn({"type": "strategy_error", "data": {
            "name": name,
            "message": f"strategy {name}: its stop filled while the strategy still held {qty} "
                       f"spread(s); a standalone stop was placed for them, check it by hand"}})


async def _maintain_trade_stop(ib, state, name: str, trade: dict, broadcast_fn=None,
                              done: bool = False) -> None:
    """Each cadence, keep a strategy trade's stop working for the spreads the strategy
    itself still holds (``_strategy_held``), never for lots held by hand at the same strikes.

    * Strategy flat on two distinct position refreshes made after IB's account download
      completed (``state.positions_seq`` / ``positions_complete``): a stop still working is
      cancelled (WARNING) and the stop is retired; it is never replaced. The same snapshot
      read twice counts once, a snapshot from before the download ends never counts, and
      the stop is never retired while its order handle is unknown.
    * Open trade (not done): the target (``stop_qty``, ``_stop_target``) is the trade's size
      less the stop's own fills as IB reports them on the order (``stop_fills_total``, each
      fill counted once) and less the spreads closed by hand (``manual_closed``). A lower
      holding is read as a manual close only on a settled read (``_stop_read_settled``: the
      same holding and stop fills on two distinct complete refreshes, no unreported stop
      execution), because positions can show the stop's own fill before its orderStatus;
      until then a working stop is left alone. A manual close inferred from positions that
      the stop's later fill report explains is undone (``_reconcile_manual_closes``), so the
      target never falls below the strategy's spreads because of the order the reports came
      in. The target rises with a late fill of the entry, never with lots added by hand.
      A stop that IB ended (Cancelled/ApiCancelled/Inactive) is replaced for min(target,
      held); a working one whose IB-reported ``remaining`` differs from the target is
      modified to filled + target (``resize_entry_stop``); a Filled stop while the strategy
      still holds spreads the target covers (settled read) is replaced by a standalone copy
      and alerted (``_replace_filled_stop``); one whose handle is unknown is left alone. At
      most ``STOP_REPAIR_MAX_ATTEMPTS`` repairs per trade, then an ERROR and a
      strategy_error. A modify IB hasn't confirmed is checked again next cadence and counts
      toward that cap.
    """
    stop_id = trade.get("stop_order_id")
    if ib is None or stop_id is None or trade.get("stop_retired"):
        return
    from spx_trade_desk.ib.orders import reported_order_remaining
    if not done:
        _sync_entry_fill(state, trade)
    handle = _entry_handle(state, stop_id)
    status = _handle_status(handle)
    stop_filled = _record_stop_fills(trade, stop_id, handle)
    target = _stop_target(trade)
    trade["stop_qty"] = target
    held = _observe_legs(state, trade)
    if held <= 0:
        trade.pop("stop_sync", None)
        if not _flat_reads_count(state, trade):
            return                                     # legs never seen held: a lagging read
        seq = getattr(state, "positions_seq", None)
        if getattr(state, "positions_complete", False) and seq != trade.get("flat_seq"):
            trade["flat_seq"] = seq                    # one count per distinct complete refresh
            trade["flat_checks"] = int(trade.get("flat_checks") or 0) + 1
        if int(trade.get("flat_checks") or 0) < 2:
            return                                     # not yet two independent flat reads
        if handle is None:
            return                                     # wait for the stop's handle; never retire blind
        if status not in _ENDED_STATUSES:
            try:
                ib.cancel_order(stop_id)
                logger.warning(f"{name}: strategy flat on two position refreshes, "
                               f"cancelling its stop {stop_id}")
            except Exception as e:
                logger.error(f"{name}: cancelling stop {stop_id} failed: {e}")
        trade["stop_retired"] = True
        return
    trade["flat_checks"] = 0
    trade.pop("flat_seq", None)
    if done or handle is None:
        return
    if _stop_read_settled(state, trade, held, stop_id, stop_filled):
        _reconcile_manual_closes(trade, held)
        target = _stop_target(trade)
        trade["stop_qty"] = target
        if status == "Filled" and target > 0:
            await _replace_filled_stop(ib, state, name, trade, min(target, held), broadcast_fn)
            return
    if status == "Filled":
        return
    if status in ("Cancelled", "ApiCancelled", "Inactive"):
        want = min(target, held)                       # an ended stop fills no more: no race
    elif held < target:
        return                                         # unsettled drop: may be the stop's own fill
    else:
        want = target
    if want <= 0:
        return
    remaining = reported_order_remaining(handle)
    if status not in ("Cancelled", "ApiCancelled", "Inactive") and remaining == want:
        return
    if await _stop_repairs_exhausted(name, trade, stop_id, status, remaining, want, broadcast_fn):
        return
    trade["stop_repairs"] = int(trade.get("stop_repairs") or 0) + 1
    logger.warning(f"{name}: repairing stop {stop_id} ({status or 'no status'}, "
                   f"{remaining} working, want {want})")
    _protect_filled_lots(ib, state, trade, want)


async def _update_parent_role(name: str, state, broadcast_fn=None, now=None) -> None:
    """Maintain a strategy's parent role while positioned; on close, classify the
    reason and fire children. Idempotent via done."""
    strat = state.strategies.get(name)
    rt = get_runtime(state, name)
    if strat is None or rt.done or rt.trade is None:
        return
    trade = rt.trade
    cand = Candidate(**trade["candidate"])
    positions = find_strategy_positions(cand, state)
    _observe_legs(state, trade)    # this trade's own lots (over its baseline), never others'
    if len(positions) >= 2:
        # still open: refresh actual credit + water marks + time latches
        _sync_entry_fill(state, trade)
        _refresh_trade_credit(state, trade)
        net_pnl = sum(float(p.get("unrealizedPNL", 0) or 0) for p in positions)
        credit = float(trade.get("credit") or 0.0)
        if credit > 0:
            # unrealizedPNL is dollars for the whole position, the credit is per share and
            # per spread: scale it to dollars (x100 shares, x spreads held) before dividing.
            mult = net_pnl / (credit * 100.0 * _spreads_held(positions, trade))
            trade["high_water_mult"] = max(float(trade.get("high_water_mult", 0.0)), mult)
            trade["low_water_mult"] = min(float(trade.get("low_water_mult", 0.0)), mult)
        _latch_time_triggers(strat, state)
        return
    # closed
    if not _flat_reads_count(state, trade):
        return                     # legs never seen held: a fill the positions don't show yet
    trade["close_ts"] = time.monotonic()
    trade["close_reason"] = classify_parent_close(strat, cand, state, trade, now=now)
    rt.done = True
    getattr(state, "strategy_open_positions", {}).pop(name, None)   # nothing left for the TP
    await fire_children(strat, state, broadcast_fn)


def _daily_reset(state) -> None:
    """Start a fresh cycle each day, preserving any still-open position. Wave slots are all
    cleared (a slot's spread from the previous session is closed out as expired, so expired
    legs IB still lists never block the new day or carry yesterday's fill into its sizing)
    and the daily stop count is zeroed."""
    for name, strat in state.strategies.items():
        rt = get_runtime(state, name)
        if rt.trade is None:
            continue
        cand = Candidate(**rt.trade["candidate"])
        if len(find_strategy_positions(cand, state)) >= 2:
            continue   # open -> preserve
        rt.cycle += 1
        rt.entered = False
        rt.done = False
        rt.trade = None
        rt.time_met = False
        rt.parent_cycle = 0
        state.strategy_open_positions.pop(name, None)   # stale map entry (non-TP close) must not re-block
    for name, rt in list(getattr(state, "runtime", {}).items()):
        rt.stops_today = 0
        for w, slot in list(rt.slots.items()):          # a new session starts every wave fresh
            if slot.pending is not None:
                logger.warning(f"{slot_key(name, w)}: entry {slot.pending.get('order_id')} from "
                               f"the previous session dropped at the day roll")
            if slot.trade is not None and slot.trade.get("close_reason") is None:
                slot.trade["close_ts"] = time.monotonic()
                slot.trade["close_reason"] = "expire"   # a prior session's 0DTE spread expired
            state.strategy_open_positions.pop(slot_key(name, w), None)
        rt.slots.clear()


def tp_should_close(tp, fill_credit: float, mark: Optional[float],
                    net_pnl_dollars: Optional[float]) -> bool:
    """The live take-profit trigger, in consistent units (the sim's rule for ``pct_credit``):

    * ``pct_credit``: the spread's mid mark is at or below ``value x fill_credit``;
    * ``dollar``: the strategy's own P&L in dollars reaches ``value``
      (``net_pnl_dollars``, from the mark: ``(fill_credit - mark) x 100 x its spreads``);
    * ``credit_price``: the mark is at or below ``value`` (a per-share price).

    Without a mark (no quotes on both legs) no mode closes."""
    if tp is None:
        return False
    if tp.mode == "pct_credit":
        return mark is not None and mark <= tp.value * fill_credit
    if tp.mode == "dollar":
        return net_pnl_dollars is not None and net_pnl_dollars >= tp.value
    if tp.mode == "credit_price":
        return mark is not None and mark <= tp.value
    return False


def _leg_mid(row: Optional[dict], right: str) -> Optional[float]:
    """Mid of one leg's quote. A zero bid counts (a far OTM long near a take profit often
    has none), a missing or non-positive ask doesn't."""
    if row is None:
        return None
    bid, ask = _side_field(row, right, "bid"), _side_field(row, right, "ask")
    if bid is None or ask is None or bid < 0 or ask <= 0 or bid > ask:
        return None
    return (float(bid) + float(ask)) / 2.0


def spread_mark(state, candidate) -> Optional[float]:
    """Mid price to close the spread from chain quotes (short mid - long mid, per share,
    the same for puts and calls), or None without a fresh mid on both legs (the same
    freshness rule entries use: a stale leg must not fire a take profit)."""
    right = short_right_for(candidate.direction)
    rows = chain_rows(state)
    extra = _cache_age(state)
    mids = []
    for strike in (candidate.short_strike, candidate.long_strike):
        row = _find_row(rows, strike)
        if row is None or not _fresh(row, right, extra_age=extra):
            return None
        mids.append(_leg_mid(row, right))
    s_mid, l_mid = mids
    if s_mid is None or l_mid is None:
        return None
    return round(s_mid - l_mid, 4)


def _usable_credit(credit, candidate) -> float:
    """The fill credit when it is a positive number, else the candidate's entry mid (a
    zero or negative refreshed credit comes from mismatched fills and is unknown)."""
    try:
        c = float(credit)
    except (TypeError, ValueError):
        c = 0.0
    return c if c > 0 else float(candidate.credit_mid or 0)


async def maybe_flatten_at_take_profit(ib, state, candidate, positions, tp, gth=False,
                                       qty: Optional[int] = None,
                                       fill_credit: Optional[float] = None,
                                       trade: Optional[dict] = None) -> bool:
    """Close ``qty`` spreads when the take profit fires (``tp_should_close``).

    ``fill_credit`` is the trade's credit from fills, else the candidate's entry mid;
    ``qty`` is the spreads the strategy itself holds (``take_profit_tick`` passes
    ``_strategy_held``), derived from ``positions`` only when None. ``dollar`` mode measures
    the P&L of those ``qty`` spreads from the mark, never the unrealized P&L of every lot IB
    lists at the strikes. Returns True only when a close order was actually accepted (not on
    Error), so the caller can broadcast an exit once and not re-attempt every cadence.
    """
    credit = _usable_credit(fill_credit, candidate)
    if qty is None:
        qty = _spreads_held(positions, {})
    mark = spread_mark(state, candidate)
    pnl = (credit - mark) * 100.0 * int(qty) if mark is not None else None
    if not tp_should_close(tp, credit, mark, pnl):
        return False
    # Marketable close: BUY back the short at ask, SELL the long at bid. The
    # framework needs a real per-leg limit (LMT validation in handle_place_order);
    # _place_multi_leg recomputes the signed BAG limit from per-leg prices.
    from spx_trade_desk.ib.orders import handle_place_order
    from spx_trade_desk.ib.account import refresh_account_state
    from spx_trade_desk.core.config import spx_tick_for_price, round_signed_to_tick
    right = short_right_for(candidate.direction)
    rows = chain_rows(state)
    short_row = _find_row(rows, candidate.short_strike)
    long_row = _find_row(rows, candidate.long_strike)
    short_ask = _side_field(short_row, right, "ask") if short_row else None
    long_bid = _side_field(long_row, right, "bid") if long_row else None
    if short_ask is None or long_bid is None:
        return False   # no quotes — cannot price a marketable LMT close
    net = round(float(short_ask) - float(long_bid), 2)
    tick = spx_tick_for_price(abs(net))
    trading_class = getattr(state, "trading_class", "SPXW")
    legs = [
        {"symbol": "SPX", "expiry": getattr(state, "expiration", ""), "strike": candidate.short_strike,
         "right": right, "action": "BUY", "qty": 1, "lmtPrice": round(float(short_ask), 2),
         "secType": "OPT", "trading_class": trading_class},
        {"symbol": "SPX", "expiry": getattr(state, "expiration", ""), "strike": candidate.long_strike,
         "right": right, "action": "SELL", "qty": 1, "lmtPrice": round(float(long_bid), 2),
         "secType": "OPT", "trading_class": trading_class},
    ]
    payload = {"legs": legs, "orderType": "LMT", "tif": "GTC" if gth else "DAY", "comboAction": "BUY",
               "comboLmtPrice": round_signed_to_tick(net, tick), "comboQuantity": max(1, int(qty)),
               "outsideRth": bool(gth)}
    resp = await handle_place_order(ib, state, payload, ws=None, refresh_fn=refresh_account_state)
    status = (resp.get("data") or {}).get("status", "")
    if trade is not None and status not in ("Error",):
        trade["tp_order_id"] = (resp.get("data") or {}).get("orderId")   # its fill is close evidence
    return status not in ("Error",)


def _tp_holder(state, key: str):
    """(strategy, holder, wave) behind a ``strategy_open_positions`` key: the strategy's
    RuntimeState for a strategy name, the wave's SlotState for a slot key (wave None for a
    strategy). (None, None, None) when nothing holds it any more."""
    strat = state.strategies.get(key)
    if strat is not None:
        return strat, get_runtime(state, key), None
    parsed = _parse_slot_key(key)
    if parsed is None:
        return None, None, None
    name, wave = parsed
    strat = state.strategies.get(name)
    rt = getattr(state, "runtime", {}).get(name)
    slot = rt.slots.get(wave) if rt is not None else None
    if strat is None or slot is None:
        return None, None, None
    return strat, slot, wave


async def take_profit_tick(ib, state, broadcast_fn) -> None:
    """One take-profit pass over ``strategy_open_positions``: a strategy's trade, or a wave
    slot's spread (``slot_key``), each independently. A slot's take profit ends the slot for
    the day (no re-entry); a strategy's fires its children.

    Only the strategy's own spreads are ever closed: a trade that already closed (stop,
    manual, expiry) or a done holder is skipped, and the close is sized to ``_strategy_held``
    (the trade's lots over its placement baseline, capped at its size), never to the lots IB
    lists at the strikes, which include spreads held by hand."""
    for key, cand_dict in list(state.strategy_open_positions.items()):
        strat, holder, wave = _tp_holder(state, key)
        if strat is None:
            continue
        tp = strat.exit_rules.take_profit
        if tp is None:
            continue
        if holder.pending is not None:
            continue      # a working entry holds nothing yet: lots there aren't its own
        trade = holder.trade
        if trade is None or trade.get("close_reason") is not None or holder.done:
            continue      # nothing the strategy holds, or its spread already closed
        held = _strategy_held(state, trade)
        if held <= 0:
            continue      # its own lots are gone (or not shown yet): lots there aren't its own
        cand = Candidate(**cand_dict)
        _refresh_trade_credit(state, trade)
        closed = await maybe_flatten_at_take_profit(
            ib, state, cand, find_strategy_positions(cand, state), tp,
            gth=getattr(strat, "gth", False), qty=held,
            fill_credit=_usable_credit(trade.get("credit"), cand), trade=trade)
        if not closed:
            continue
        if holder.trade is not None:
            holder.trade["close_ts"] = time.monotonic()
            holder.trade["close_reason"] = "take_profit"
        state.strategy_open_positions.pop(key, None)
        if wave is not None:
            holder.done, holder.done_reason = True, "take_profit"
            await _announce_slot(broadcast_fn, strat.name, wave, "take_profit")
            continue
        holder.done = True
        await broadcast_fn({"type": "strategy_exit", "data": {"name": key, "event": "take_profit"}})
        await fire_children(strat, state, broadcast_fn)


async def take_profit_loop(ib, state, broadcast_fn):
    """Watch strategy-tagged positions and flatten at take-profit target."""
    while True:
        try:
            await asyncio.sleep(3.0)
            if not getattr(state, "connected", False):
                continue
            await take_profit_tick(ib, state, broadcast_fn)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"take_profit_loop error: {e}")
            await asyncio.sleep(3)
