"""Strategy rule checks beyond a single field (spec 5.1).

``wave_problems`` holds the structural rules that apply everywhere, Lab drafts included
(``Strategy.from_dict`` raises on them). ``live_rule_problems`` adds the rules a strategy must
meet to be saved to, or promoted into, the live set. Each returns a list of user-facing
messages; an empty list means ok. The Rule editor (static JS) uses the same strings.
"""
import re
from typing import Any, Dict, List

from spx_trade_desk.strategy.models import Strategy

_HHMM = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")
_SESSION_OPEN, _SESSION_CLOSE = "09:30", "16:00"
MAX_REENTRIES = 10

STOP_REQUIRED = "a strategy with waves needs a stop-loss multiplier (and can't hold to expiry)"
NO_FAMILY = "a strategy with waves can't be a parent or a child"
NO_ENTRY_WINDOW = ("a strategy with waves has no entry window condition "
                   "(each wave has its own window)")
DISTANCE_ORDER = "distance: max moves must not be below min moves"
STOP_CAP = "daily stop cap must be a whole number of at least 1"
TP_FRACTION = ("take profit: the fraction of credit must be greater than 0 and less than 1 "
               "(0.5 = close at half the credit)")


def _is_whole(v: Any) -> bool:
    return isinstance(v, int) and not isinstance(v, bool)


def _number(v: Any):
    if v is None or isinstance(v, bool):
        return None
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _one_wave(n: int, w) -> List[str]:
    out = []
    if not (isinstance(w.start, str) and isinstance(w.end, str)
            and _HHMM.match(w.start) and _HHMM.match(w.end)):
        out.append(f"wave {n}: start and end must be HH:MM")
    else:
        if w.start > w.end:
            out.append(f"wave {n}: start must not be after end")
        if w.start < _SESSION_OPEN or w.end > _SESSION_CLOSE:
            out.append(f"wave {n}: times must be within 09:30-16:00")
    if w.budget is not None and not (_number(w.budget) is not None and w.budget > 0):
        out.append(f"wave {n}: budget must be greater than 0")
    min_ok = w.min_lots is None or (_is_whole(w.min_lots) and w.min_lots >= 1)
    max_ok = w.max_lots is None or (_is_whole(w.max_lots) and w.max_lots >= 1)
    if not min_ok:
        out.append(f"wave {n}: min spreads must be a whole number of at least 1")
    if not max_ok:
        out.append(f"wave {n}: max spreads must be a whole number of at least 1")
    if (min_ok and max_ok and w.min_lots is not None and w.max_lots is not None
            and w.min_lots > w.max_lots):
        out.append(f"wave {n}: min spreads must not exceed max spreads")
    if not (_is_whole(w.reentries) and 0 <= w.reentries <= MAX_REENTRIES):
        out.append(f"wave {n}: re-entries must be a whole number from 0 to 10")
    return out


def wave_problems(strategy: Strategy) -> List[str]:
    """Structural rules of spec 5.1 (waves, distance bounds, daily stop cap)."""
    out: List[str] = []
    for i, w in enumerate(strategy.waves):
        out.extend(_one_wave(i + 1, w))
    if strategy.waves and any(c.kind == "entry_window" for c in strategy.conditions):
        out.append(NO_ENTRY_WINDOW)
    for c in strategy.conditions:
        if c.kind != "short_distance":
            continue
        lo, hi = _number(c.params.get("min_sd")), _number(c.params.get("max_sd"))
        if lo is not None and hi is not None and hi < lo:
            out.append(DISTANCE_ORDER)
    cap = strategy.daily_stop_cap
    if cap is not None and not (_is_whole(cap) and cap >= 1):
        out.append(STOP_CAP)
    return out


def take_profit_problems(strategy: Strategy) -> List[str]:
    """A ``pct_credit`` take profit is a fraction of the credit: 0 < value < 1. (The live
    rule closes when the spread's mark is at or below value x credit, so 1 or more would close
    every entry at once.)"""
    tp = strategy.exit_rules.take_profit
    if tp is None or tp.mode != "pct_credit":
        return []
    v = _number(tp.value)
    return [] if v is not None and 0 < v < 1 else [TP_FRACTION]


def live_rule_problems(strategy: Strategy, all_strategies: Dict[str, Strategy],
                       check_take_profit: bool = True) -> List[str]:
    """``wave_problems`` plus the live-only rules: a wave strategy is outside any
    parent/child family and has a stop-loss multiplier with hold-to-expiry off, and any
    strategy's ``pct_credit`` take profit is between 0 and 1 (``take_profit_problems``;
    ``check_take_profit=False`` leaves it out, for the load and for strategies a save does not
    touch, so an old file still loads)."""
    out = wave_problems(strategy)
    if strategy.waves:
        named_as_parent = any(o.parent_name == strategy.name
                              for n, o in all_strategies.items() if n != strategy.name)
        if strategy.parent_name or named_as_parent:
            out.append(NO_FAMILY)
        er = strategy.exit_rules
        if er.stop_loss is None or er.hold_to_expire:
            out.append(STOP_REQUIRED)
    if check_take_profit:
        out.extend(take_profit_problems(strategy))
    return out
