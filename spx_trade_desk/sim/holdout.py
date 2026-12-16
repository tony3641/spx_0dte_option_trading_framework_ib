"""Hold-out split of a replay's days: the Strategy Lab's over-tuning guard.

The days a strategy was actually replayed on are split chronologically. The first 75% are the
**tuned span** (what a person looks at, tunes and ranks on) and the last 25% the **held-out
span** (shown beside it, never ranked on), so a rule that only fits the days it was tuned on
shows up as a gap between the two. The guard reduces over-fitting, it does not remove it: the
held-out days are still real days the person has seen, and replay stop results are optimistic
whatever span they fall in (``replay.MODEL_CAVEAT``).

- ``split_days``: the arithmetic. The held-out span is the last ``ceil(n * fraction)`` days; fewer
  than ``MIN_DAYS`` days cannot be split meaningfully, so every day is used and a notice says so.
- ``replayed_dates``: which days count. A day counts when the replay ran it (it may or may not
  have found an entry). A day the strategy's own schedule skips (``run_days``, ``half_day``,
  ``fomc``, ``nfp``) or the data excludes (``excluded``) is a row in the day table but not a day
  to split, so a Monday-only strategy holds out its last Mondays, not the last calendar days, and
  the minimum counts days that were really replayed.
- ``summarize_span``: ``replay.summarize`` over the rows of one span.

Pure functions over a ``replay`` day frame: no I/O, nothing here touches IB.
"""
import math
from datetime import date
from typing import List, Optional, Sequence, Tuple

import pandas as pd

from spx_trade_desk.sim import replay

HOLDOUT_FRACTION = 0.25      # share of the replayed days held out (the last ones)
MIN_DAYS = 40                # fewer replayed days than this are not split
_SPLIT_FLOOR = 2             # a split needs a tuned day and a held-out day, whatever min_days says


def split_days(dates: Sequence[date], fraction: float = HOLDOUT_FRACTION,
               min_days: int = MIN_DAYS) -> Tuple[List[date], List[date], Optional[str]]:
    """``(tuned, held_out, notice)`` for ``dates`` (sorted, repeats dropped).

    The held-out span is the last ``ceil(n * fraction)`` days and always leaves at least one
    tuned day. Below ``min_days`` days (never less than 2: one day cannot be split) every day
    is tuned, nothing is held out and ``notice`` says why; otherwise ``notice`` is None.
    ``fraction`` must be a number strictly between 0 and 1.
    """
    if (isinstance(fraction, bool) or not isinstance(fraction, (int, float))
            or not 0.0 < fraction < 1.0):
        raise ValueError(f"fraction must be a number between 0 and 1 (exclusive), "
                         f"got {fraction!r}")
    ordered = sorted(set(dates))
    n = len(ordered)
    floor = max(int(min_days), _SPLIT_FLOOR)
    if n < floor:
        return ordered, [], (f"Too few days to hold any out ({n} < {floor}): all days are used "
                             f"and results are not held out.")
    # round(): 100 * 0.07 is 7.000000000000001 in floating point, and that is seven days
    held_out = min(math.ceil(round(n * fraction, 9)), n - 1)
    return ordered[:n - held_out], ordered[n - held_out:], None


def replayed_dates(days: pd.DataFrame) -> List[date]:
    """The days the replay ran, oldest first: the rows of a ``replay`` day frame without a
    ``skip_reason`` (a day the strategy's schedule skipped or the data excluded has one)."""
    ran = days.loc[days["skip_reason"].isna(), "date"]
    return sorted(date.fromisoformat(str(d)) for d in ran)


def summarize_span(days: pd.DataFrame, dates: Sequence[date],
                   by_strategy: Optional[pd.DataFrame] = None,
                   by_wave: Optional[pd.DataFrame] = None, n_waves: int = 0) -> dict:
    """``replay.summarize`` over the rows of ``days`` (and of ``by_strategy``, the family
    detail frame, and ``by_wave``, the per-spread wave frame) whose ``date`` is in ``dates``.
    No matching rows give the summary of an empty frame: zero counts and totals, NaN rates,
    empty breakdowns (and every wave at zero)."""
    wanted = {str(d) for d in dates}                     # the frames hold ISO date strings
    rows = days[days["date"].isin(wanted)]
    members = None if by_strategy is None else by_strategy[by_strategy["date"].isin(wanted)]
    return replay.summarize(rows, members, by_wave, n_waves)
