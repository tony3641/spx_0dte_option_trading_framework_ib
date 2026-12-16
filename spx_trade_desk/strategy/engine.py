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
from spx_trade_desk.strategy.models import Strategy, Condition, TriggerSpec, RuntimeState, ExitRules, StopLoss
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


async def place_strategy_entry(ib, state, strategy, candidate, qty=1) -> dict:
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
        state.strategy_open_positions[strategy.name] = candidate.to_dict()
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
        "stop_basis_qty": int(filled),       # the trade qty stop_qty was last raised with
        "open_ts": now_mono,
        "close_ts": None,
        "close_reason": None,
        "high_water_mult": 0.0,
        "low_water_mult": 0.0,
    }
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
        return "filled"
    if handle is None or status not in _ENDED_STATUSES:
        return None
    if filled > 0:
        _promote_pending(holder, pending, filled, now_mono)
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
    if not _strategy_should_run_today(strat, state):
        state.strategy_candidates[name] = []
        return
    if rt.entered or rt.done or name in state.strategy_open_positions:
        # this cycle's one trade is used (or a position is awaiting
        # close); keep the parent role live and do not re-enter
        await _update_parent_role(name, state, broadcast_fn)
        state.strategy_candidates[name] = []
        return
    if strat.parent_name:
        if not _child_is_eligible(strat, state):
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


async def strategy_evaluation_loop(ib, state, broadcast_fn):
    """On a cadence, evaluate every strategy (``evaluate_strategy_tick``) and act."""
    interval = 3.0
    while True:
        try:
            await asyncio.sleep(interval)
            if not getattr(state, "connected", False):
                continue
            today = now_et().date()
            day_key = today.isoformat()
            if getattr(state, "day_key", None) != day_key:
                _daily_reset(state)
                state.day_key = day_key
            for name, strat in list(state.strategies.items()):
                await evaluate_strategy_tick(ib, state, name, strat, broadcast_fn, time.monotonic())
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


def classify_parent_close(strat: Strategy, cand: Candidate, state, trade: Optional[dict] = None) -> str:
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
        now = now_et()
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


async def _maintain_trade_stop(ib, state, name: str, trade: dict, broadcast_fn=None,
                              done: bool = False) -> None:
    """Each cadence, keep a strategy trade's stop working for the spreads the strategy
    itself still holds (``_strategy_held``), never for lots held by hand at the same strikes.

    * Strategy flat on two distinct position refreshes made after IB's account download
      completed (``state.positions_seq`` / ``positions_complete``): a stop still working is
      cancelled (WARNING) and the stop is retired; it is never replaced. The same snapshot
      read twice counts once, a snapshot from before the download ends never counts, and
      the stop is never retired while its order handle is unknown.
    * Open trade (not done): the target is ``stop_qty``, the spreads the stop should still
      work for. It drops by what the stop itself fills, drops to what the strategy holds
      after a partial manual close and rises only by a late fill of the entry. A stop that
      IB ended (Cancelled/ApiCancelled/Inactive) is replaced; one whose IB-reported
      ``remaining`` differs from the target is modified to filled + target
      (``resize_entry_stop``); a filled stop, or one whose handle is unknown, is left alone.
      At most ``STOP_REPAIR_MAX_ATTEMPTS`` repairs per trade, then an ERROR and a
      strategy_error. A modify IB hasn't confirmed is checked again next cadence and counts
      toward that cap.
    """
    stop_id = trade.get("stop_order_id")
    if ib is None or stop_id is None or trade.get("stop_retired"):
        return
    from spx_trade_desk.ib.orders import reported_order_filled, reported_order_remaining
    if not done:
        _sync_entry_fill(state, trade)
    qty = int(trade.get("qty") or 0)
    basis = int(trade.get("stop_basis_qty") or qty)
    stop_qty = int(trade["stop_qty"]) if trade.get("stop_qty") is not None else qty
    if qty > basis:
        stop_qty += qty - basis                        # a late entry fill raises the stop with it
    trade["stop_basis_qty"] = qty
    handle = _entry_handle(state, stop_id)
    status = _handle_status(handle)
    if handle is not None:
        # The stop's own fills close strategy spreads before positions show it (they refresh
        # every few seconds): take them off the target at once, so a lagging position read
        # never makes the target exceed what the stop still has to cover.
        seen = trade.get("stop_fill_seen") or {}
        prev = int(seen.get("filled") or 0) if seen.get("id") == stop_id else 0
        stop_filled = reported_order_filled(handle)
        if stop_filled > prev:
            stop_qty -= stop_filled - prev
        trade["stop_fill_seen"] = {"id": stop_id, "filled": max(prev, stop_filled)}
    trade["stop_qty"] = max(0, stop_qty)
    held = _strategy_held(state, trade)
    if held <= 0:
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
    if done or handle is None or status == "Filled":
        return
    target = min(trade["stop_qty"], held)
    if target <= 0:
        return
    trade["stop_qty"] = target                         # never raised by a lower holding later
    remaining = reported_order_remaining(handle)
    if status not in ("Cancelled", "ApiCancelled", "Inactive") and remaining == target:
        return
    attempts = int(trade.get("stop_repairs") or 0)
    if attempts >= STOP_REPAIR_MAX_ATTEMPTS:
        if not trade.get("stop_alerted"):
            trade["stop_alerted"] = True
            trade["stop_unprotected"] = True
            logger.error(f"{name}: stop {stop_id} is {status or 'unconfirmed'} with {remaining} "
                         f"working (want {target}) after {attempts} repairs")
            if broadcast_fn is not None:
                await _alert_if_unprotected(name, trade, broadcast_fn)
        return
    trade["stop_repairs"] = attempts + 1
    logger.warning(f"{name}: repairing stop {stop_id} ({status or 'no status'}, "
                   f"{remaining} working, want {target})")
    _protect_filled_lots(ib, state, trade, target)


async def _update_parent_role(name: str, state, broadcast_fn=None) -> None:
    """Maintain a strategy's parent role while positioned; on close, classify the
    reason and fire children. Idempotent via done."""
    strat = state.strategies.get(name)
    rt = get_runtime(state, name)
    if strat is None or rt.done or rt.trade is None:
        return
    trade = rt.trade
    cand = Candidate(**trade["candidate"])
    positions = find_strategy_positions(cand, state)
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
    trade["close_ts"] = time.monotonic()
    trade["close_reason"] = classify_parent_close(strat, cand, state, trade)
    rt.done = True
    await fire_children(strat, state, broadcast_fn)


def _daily_reset(state) -> None:
    """Start a fresh cycle each day, preserving any still-open position."""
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


def tp_should_close(tp, fill_credit: float, mark: Optional[float], net_pnl_dollars: float) -> bool:
    """The live take-profit trigger, in consistent units (the sim's rule for ``pct_credit``):

    * ``pct_credit``: the spread's mid mark is at or below ``value x fill_credit``;
    * ``dollar``: the position's total unrealized P&L in dollars reaches ``value``;
    * ``credit_price``: the mark is at or below ``value`` (a per-share price).

    Without a mark (no quotes on both legs) the mark-based modes don't close."""
    if tp is None:
        return False
    if tp.mode == "pct_credit":
        return mark is not None and mark <= tp.value * fill_credit
    if tp.mode == "dollar":
        return net_pnl_dollars >= tp.value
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


def _tp_close_qty(positions: list, trade: dict) -> int:
    """Spreads a take profit closes: the spreads held at the strikes, capped at the size
    the strategy opened when that is known (IB aggregates a contract into one position,
    so lots placed by hand or by another strategy at the same strikes are left alone)."""
    held = _spreads_held(positions, trade)
    try:
        opened = int(trade.get("qty") or 0)
    except (TypeError, ValueError):
        opened = 0
    return min(held, opened) if opened > 0 else held


async def maybe_flatten_at_take_profit(ib, state, candidate, positions, tp, gth=False,
                                       qty: Optional[int] = None,
                                       fill_credit: Optional[float] = None) -> bool:
    """Close every spread held when the take profit fires (``tp_should_close``).

    ``fill_credit`` is the trade's credit from fills, else the candidate's entry mid;
    ``qty`` is the spreads held (``_spreads_held``), derived from ``positions`` if None.
    Returns True only when a close order was actually accepted (not on Error),
    so the caller can broadcast an exit once and not re-attempt every cadence.
    """
    net_pnl = sum(float(p.get("unrealizedPNL", 0) or 0) for p in positions)
    credit = _usable_credit(fill_credit, candidate)
    if not tp_should_close(tp, credit, spread_mark(state, candidate), net_pnl):
        return False
    if qty is None:
        qty = _spreads_held(positions, {})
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
    return status not in ("Error",)


async def take_profit_loop(ib, state, broadcast_fn):
    """Watch strategy-tagged positions and flatten at take-profit target."""
    while True:
        try:
            await asyncio.sleep(3.0)
            if not getattr(state, "connected", False):
                continue
            for name, cand_dict in list(state.strategy_open_positions.items()):
                strat = state.strategies.get(name)
                if strat is None:
                    continue
                tp = strat.exit_rules.take_profit
                if tp is None:
                    continue
                rt = get_runtime(state, name)
                if rt.pending is not None:
                    continue      # a working entry holds nothing yet: lots there aren't its own
                cand = Candidate(**cand_dict)
                positions = find_strategy_positions(cand, state)
                if len(positions) < 2:
                    continue
                trade = rt.trade or {}
                if trade:
                    _refresh_trade_credit(state, trade)
                closed = await maybe_flatten_at_take_profit(
                    ib, state, cand, positions, tp, gth=getattr(strat, "gth", False),
                    qty=_tp_close_qty(positions, trade),
                    fill_credit=_usable_credit(trade.get("credit"), cand))
                if closed:
                    rt.done = True
                    if rt.trade is not None:
                        rt.trade["close_ts"] = time.monotonic()
                        rt.trade["close_reason"] = "take_profit"
                    state.strategy_open_positions.pop(name, None)
                    await broadcast_fn({"type": "strategy_exit", "data": {"name": name, "event": "take_profit"}})
                    await fire_children(strat, state, broadcast_fn)
        except asyncio.CancelledError:
            break
        except Exception as e:
            logger.error(f"take_profit_loop error: {e}")
            await asyncio.sleep(3)
