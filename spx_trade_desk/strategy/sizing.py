"""Per-wave entry sizing (spec 5.3), shared by the live engine and the simulator.

The budget is margin capacity: a spread's margin is ``width x 100`` (the credit is ignored).
Pure functions, no state: the engines keep each wave's available budget, first-fill
quantity and margin themselves and call these to size an entry and hand on the surplus.
"""
import math
from typing import Optional


def available_budget(wave_budget: Optional[float], strategy_budget: Optional[float],
                     carry_in: float) -> Optional[float]:
    """The wave's budget (or the strategy's when blank) plus the carried-in surplus.

    None when both budgets are blank: there is no budget to size from, so ``carry_in`` is
    ignored too."""
    base = wave_budget if wave_budget is not None else strategy_budget
    if base is None:
        return None
    return float(base) + float(carry_in or 0.0)


def wave_qty(budget: Optional[float], margin: float, min_lots: Optional[int],
             max_lots: Optional[int], excess: Optional[float] = None) -> int:
    """Spreads to open: ``floor(budget / margin)`` capped at ``max_lots`` (no budget:
    ``max_lots`` or 1), also capped at ``floor(excess / margin)`` when an excess liquidity is
    given (live only). 0 when that is below ``min_lots`` (blank = 1): the wave doesn't enter."""
    m = max(float(margin), 1.0)
    if budget is None:
        qty = int(max_lots) if max_lots is not None else 1
    else:
        qty = max(int(math.floor(float(budget) / m)), 0)
        if max_lots is not None:
            qty = min(qty, int(max_lots))
    if excess is not None:
        qty = min(qty, max(int(math.floor(float(excess) / m)), 0))
    floor_lots = int(min_lots) if min_lots is not None else 1
    return qty if qty >= floor_lots else 0


def surplus(budget: Optional[float], first_qty: Optional[int],
            margin: Optional[float]) -> float:
    """The budget a wave hands to the next one: its available budget minus the margin of its
    first entry, fixed at that fill; the whole budget when it never filled; 0 with no budget."""
    if budget is None:
        return 0.0
    if first_qty is None:
        return float(budget)
    return max(0.0, float(budget) - int(first_qty) * float(margin))
