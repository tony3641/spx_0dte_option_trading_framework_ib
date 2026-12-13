# tests/test_holdout.py
"""The hold-out split of replayed days and the per-span summaries (invented data only).

Every date, trade and amount below is made up; nothing reads the history store.
"""
import math
from datetime import date, timedelta

import pandas as pd
import pytest

from spx_trade_desk.sim import holdout, replay

FIRST = date(2031, 3, 3)
NOTICE = ("Too few days to hold any out ({n} < {min_days}): all days are used and results "
          "are not held out.")


def _dates(n, start=FIRST):
    return [start + timedelta(days=i) for i in range(n)]


# ---------------------------------------------------------------- split_days

def test_split_chronological_75_25():
    dates = _dates(100)
    tuned, held_out, notice = holdout.split_days(dates)
    assert tuned == dates[:75]
    assert held_out == dates[75:]
    assert notice is None
    assert tuned[-1] < held_out[0]


def test_split_sorts_and_drops_duplicates_before_it_splits():
    dates = _dates(60)
    jumbled = list(reversed(dates)) + dates[:5]                # out of order, five repeated
    tuned, held_out, notice = holdout.split_days(jumbled)
    assert tuned == dates[:45] and held_out == dates[45:] and notice is None


def test_split_below_minimum_gives_notice_and_no_holdout():
    dates = _dates(39)
    tuned, held_out, notice = holdout.split_days(dates)
    assert tuned == dates
    assert held_out == []
    assert notice == NOTICE.format(n=39, min_days=40)


def test_split_at_the_minimum_holds_out_a_quarter():
    dates = _dates(40)
    tuned, held_out, notice = holdout.split_days(dates)
    assert (len(tuned), len(held_out), notice) == (30, 10, None)


def test_split_one_and_zero_days():
    one = _dates(1)
    assert holdout.split_days(one) == (one, [], NOTICE.format(n=1, min_days=40))
    assert holdout.split_days([]) == ([], [], NOTICE.format(n=0, min_days=40))


@pytest.mark.parametrize("n, expected_held_out", [(41, 11), (50, 13), (79, 20), (80, 20)])
def test_split_holds_out_the_ceiling_of_the_fraction(n, expected_held_out):
    tuned, held_out, _ = holdout.split_days(_dates(n))
    assert len(held_out) == expected_held_out
    assert len(tuned) == n - expected_held_out


def test_split_does_not_round_float_noise_up_to_another_day():
    # 100 * 0.07 is 7.000000000000001 in floating point: still seven days, not eight
    tuned, held_out, _ = holdout.split_days(_dates(100), fraction=0.07)
    assert len(held_out) == 7 and len(tuned) == 93


def test_split_takes_its_numbers_from_the_arguments():
    dates = _dates(10)
    tuned, held_out, notice = holdout.split_days(dates, fraction=0.5, min_days=10)
    assert (len(tuned), len(held_out), notice) == (5, 5, None)
    assert holdout.split_days(dates, fraction=0.5, min_days=11)[2] == NOTICE.format(n=10,
                                                                                    min_days=11)


def test_split_always_keeps_a_tuned_day():
    # a fraction near 1 on two days would hold both out; one day stays tuned
    tuned, held_out, notice = holdout.split_days(_dates(2), fraction=0.9, min_days=2)
    assert (len(tuned), len(held_out), notice) == (1, 1, None)
    # and one day alone cannot be split however small the minimum is set
    one = _dates(1)
    assert holdout.split_days(one, min_days=1)[:2] == (one, [])
    assert holdout.split_days(one, min_days=1)[2] is not None


@pytest.mark.parametrize("fraction", [0, 1, -0.25, 1.5, math.nan, math.inf, True, "0.25", None])
def test_split_refuses_a_fraction_outside_zero_to_one(fraction):
    with pytest.raises(ValueError, match="fraction"):
        holdout.split_days(_dates(50), fraction=fraction)


def test_the_defaults_are_the_documented_numbers():
    assert holdout.HOLDOUT_FRACTION == 0.25
    assert holdout.MIN_DAYS == 40


# ---------------------------------------------------------------- replayed dates and span summaries

def _row(day, net=None, reason=None, exit_reason="expired", vix1d=15.0):
    """A DAY_COLUMNS row: a traded day when ``net`` is given, else skipped for ``reason``
    (or a replayed day without an entry when ``reason`` is None)."""
    row = {c: None for c in replay.DAY_COLUMNS}
    traded = net is not None
    row.update(date=day.isoformat(), traded=traded, skip_reason=reason, qty=1 if traded else 0,
               gross=net if traded else 0.0, commission=0.0, net=net if traded else 0.0,
               vix1d_entry=vix1d if traded else math.nan, source="model")
    if traded:
        row.update(exit_reason=exit_reason, entry_time="10:05", exit_time="15:59",
                   short=3990.0, long=3975.0, width=15.0, fill_credit=0.6, exit_debit=0.0)
    return row


def _frames():
    """Seven days: a win, a skipped day, a stop, a day without an entry, two wins, a stop."""
    days = _dates(7)
    nets = [200.0, None, -900.0, None, 150.0, 120.0, -700.0]
    reasons = [None, "run_days", None, None, None, None, None]
    rows = [_row(d, nets[i], reasons[i], "stop" if (nets[i] or 0) < 0 else "expired",
                 vix1d=11.0 + 3 * i)
            for i, d in enumerate(days)]
    # a family: the child traded on the first stop day (and stopped too), so "stops" counts
    # members, not days
    child = []
    for i, d in enumerate(days):
        if i == 2:
            child.append(_row(d, -300.0, None, "stop"))
        else:
            child.append(_row(d, None, "run_days" if i == 1 else None))
    parent = pd.DataFrame(rows).assign(strategy="MyStrategy")
    kid = pd.DataFrame(child).assign(strategy="MyChild")
    by_strategy = pd.concat([parent, kid], ignore_index=True)
    return days, pd.DataFrame(rows, columns=list(replay.DAY_COLUMNS)), by_strategy


def _same(a, b):
    """Deep equality that treats NaN as equal to NaN (an empty span has NaN rates)."""
    if isinstance(a, dict):
        return isinstance(b, dict) and a.keys() == b.keys() and all(_same(a[k], b[k]) for k in a)
    if isinstance(a, (list, tuple)):
        return (isinstance(b, (list, tuple)) and len(a) == len(b)
                and all(_same(x, y) for x, y in zip(a, b)))
    if isinstance(a, float) and math.isnan(a):
        return isinstance(b, float) and math.isnan(b)
    return a == b


def test_summarize_span_matches_replay_summarize_on_slice():
    days, frame, by_strategy = _frames()
    span = days[2:6]                                            # days 3 to 6: a stop, a gap, two wins
    got = holdout.summarize_span(frame, span, by_strategy)
    on_slice = replay.summarize(frame.iloc[2:6], by_strategy[by_strategy["date"].isin(
        [d.isoformat() for d in span])])
    assert _same(got, on_slice)
    # the slice really is a slice: its numbers are not the whole run's
    assert got["total"] == pytest.approx(-900.0 + 150.0 + 120.0)
    assert got["days"] == 4 and got["traded"] == 3
    assert got["stops"] == 2                                    # parent and child both stopped
    whole = replay.summarize(frame, by_strategy)
    assert whole["days"] == 7 and whole["total"] != got["total"]


def test_summarize_span_without_a_family_frame_counts_the_rows_stops():
    days, frame, _ = _frames()
    got = holdout.summarize_span(frame, days[:3])
    assert _same(got, replay.summarize(frame.iloc[:3]))
    assert got["stops"] == 1


def test_summarize_span_of_no_dates_is_the_empty_summary():
    days, frame, by_strategy = _frames()
    empty = holdout.summarize_span(frame, [], by_strategy)
    assert _same(empty, replay.summarize(frame.iloc[0:0], by_strategy.iloc[0:0]))
    assert (empty["days"], empty["traded"], empty["stops"]) == (0, 0, 0)
    assert empty["total"] == 0.0 and empty["max_dd"] == 0.0
    assert empty["by_year"] == {} and empty["worst_days"] == []
    assert math.isnan(empty["win_rate"]) and math.isnan(empty["cvar5"])
    # dates the frame does not have select nothing either
    assert _same(holdout.summarize_span(frame, [date(2040, 1, 1)], by_strategy), empty)
    # the empty summary has every key a full one has
    assert empty.keys() == replay.summarize(frame, by_strategy).keys()


def test_two_spans_that_partition_the_days_add_up_to_the_whole():
    days, frame, by_strategy = _frames()
    first = holdout.summarize_span(frame, days[:5], by_strategy)
    second = holdout.summarize_span(frame, days[5:], by_strategy)
    whole = replay.summarize(frame, by_strategy)
    assert first["total"] + second["total"] == pytest.approx(whole["total"])
    assert first["traded"] + second["traded"] == whole["traded"]
    assert first["stops"] + second["stops"] == whole["stops"]
    assert first["days"] + second["days"] == whole["days"]


def test_replayed_dates_leave_out_scheduled_and_excluded_days():
    d = _dates(8)
    rows = [_row(d[0], 100.0), _row(d[1], None), _row(d[2], None, "run_days"),
            _row(d[3], None, "half_day"), _row(d[4], None, "fomc"), _row(d[5], None, "nfp"),
            _row(d[6], None, "excluded"), _row(d[7], -50.0, None, "stop")]
    frame = pd.DataFrame(rows, columns=list(replay.DAY_COLUMNS))
    # a day with an entry or without one is a replayed day; a skipped day is not
    assert holdout.replayed_dates(frame) == [d[0], d[1], d[7]]
    # the same when the skip column has read back as NaN instead of None
    frame["skip_reason"] = frame["skip_reason"].map(lambda r: math.nan if r is None else r)
    assert holdout.replayed_dates(frame) == [d[0], d[1], d[7]]


def test_replayed_dates_are_sorted_and_empty_for_no_rows():
    d = _dates(3)
    frame = pd.DataFrame([_row(d[2], 1.0), _row(d[0], 2.0), _row(d[1], 3.0)],
                         columns=list(replay.DAY_COLUMNS))
    assert holdout.replayed_dates(frame) == d
    assert holdout.replayed_dates(frame.iloc[0:0]) == []
