"""Refresh the local 1-minute history store from TWS (spec section 1). Read-only.

    python -m spx_trade_desk.sim.history refresh [--since YYYY-MM-DD] [--until YYYY-MM-DD]

For each series (SPX, VIX1D, VIX: ``IND`` on ``CBOE``) the NYSE sessions in ``[since, until]``
that the store lacks are requested as 1-minute RTH ``TRADES`` bars through the client's
data-lane ``req_historical_bars_paced``. A month with ``MONTH_MIN_MISSING`` or more missing
sessions gets one ``'1 M'`` request; every session still missing after it (TWS's ``'1 M'``
misses the first trading day after a 31-day month) and every session of a sparser month gets
a ``'1 D'`` request. Bars are merged with ``history.import_frame_locked(..., label="open")``.

Every read and merge of a year file runs in a worker thread (``_off_loop``): a merge rewrites
the whole year file, which takes a fraction of a second on a big store and would hold up the
event loop that also acks orders. The refresh holds the store lock for the whole run, and a
cancel waits for the merge in flight, so the lock is never released under a running writer.

TWS conventions this module pins:
- ``formatDate=2`` (epoch seconds) always: without it TWS returns session-local (Central)
  times. Epoch stamps are converted to ET-naive bar-open stamps here.
- The end time is UTC in the dash form ``YYYYMMDD-HH:MM:SS``.
- IB error 162 or 10197 (another session holds the market-data entitlement, or HMDS refused)
  stops the refresh: what was written so far stays and the result gets an ``"error"`` key.
  It is never retried in a loop. Other errors leave that request's days missing.
- Requests are spaced ``REQUEST_GAP_S`` apart and each one waits on the client's request pacer
  first (``ib/pacing.py``), so a long refresh never queues ahead of an order on the shared
  connection.

Nothing here places, modifies or cancels orders.
"""
import asyncio
import logging
import sys
from datetime import date, datetime, time, timedelta, timezone
from itertools import groupby
from typing import Optional
from zoneinfo import ZoneInfo

import pandas as pd
from ibapi.contract import Contract

from spx_trade_desk.core import config
from spx_trade_desk.core.loop import run as run_loop
from spx_trade_desk.market.hours import nyse_sessions
from spx_trade_desk.sim import history
from spx_trade_desk.sim.clock import session_close_time
from spx_trade_desk.sim.history_lock import HistoryLocked, history_lock

logger = logging.getLogger(__name__)

ET = ZoneInfo("America/New_York")
EXCHANGE = "CBOE"
END_TOD = time(20, 0)                   # ET, after every close: an end time covers the session
MONTH_MIN_MISSING = 3                   # fewer missing sessions in a month: '1 D' requests only
REQUEST_GAP_S = 2.0                     # >= 2 s between historical requests
MONTH_TIMEOUT_S = 120.0
DAY_TIMEOUT_S = 30.0
STOP_CODES = (162, 10197)
SETTLED_AFTER_CLOSE = timedelta(minutes=15)
CATCH_UP_SESSIONS = 20                  # the after-close step refills holes this many sessions back
_EPOCH_RANGE = (1e9, 1e10)              # 2001..2286: anything else is not epoch seconds
_sleep = asyncio.sleep                  # tests replace it


class HistoryAccessError(RuntimeError):
    """IB refused historical data in a way that retrying will not fix (162 / 10197)."""

    def __init__(self, code: int, message: str):
        super().__init__(f"IB error {code}: {message}")
        self.code, self.message = code, message


# ---------------------------------------------------------------- conversions

def bar_time_et(value) -> datetime:
    """An IB bar time as an ET-naive datetime.

    Takes epoch seconds (``formatDate=2``, as a str or number) or a tz-aware datetime (the
    client's converted form). A naive datetime or a ``YYYYMMDD`` stamp is ambiguous and raises.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            raise ValueError(f"naive bar time {value!r}: its time zone is unknown")
        return value.astimezone(ET).replace(tzinfo=None)
    try:
        epoch = float(value)
    except (TypeError, ValueError):
        raise ValueError(f"unrecognised bar time {value!r} (request formatDate=2)") from None
    if not _EPOCH_RANGE[0] <= epoch < _EPOCH_RANGE[1]:
        raise ValueError(f"bar time {value!r} is not epoch seconds (request formatDate=2)")
    return datetime.fromtimestamp(epoch, ET).replace(tzinfo=None)


def utc_end(day: date) -> str:
    """``END_TOD`` ET on ``day`` as the UTC dash-form end time TWS takes."""
    end = datetime.combine(day, END_TOD, tzinfo=ET).astimezone(timezone.utc)
    return end.strftime("%Y%m%d-%H:%M:%S")


def _contract(series: str) -> Contract:
    c = Contract()
    c.symbol, c.secType, c.exchange, c.currency = series, "IND", EXCHANGE, "USD"
    return c


def _bars_frame(bars) -> pd.DataFrame:
    """ET-naive bar-open stamps and OHLC, in the history store's column order."""
    df = pd.DataFrame({
        "ts": [bar_time_et(b.date) for b in bars],
        "open": [float(b.open) for b in bars], "high": [float(b.high) for b in bars],
        "low": [float(b.low) for b in bars], "close": [float(b.close) for b in bars],
    }, columns=history.COLUMNS)
    df["ts"] = pd.to_datetime(df["ts"])
    return df


# ---------------------------------------------------------------- requests

async def _request(ib, series: str, end_utc: str, duration: str, timeout: float) -> pd.DataFrame:
    errors = []
    bars = await ib.req_historical_bars_paced(
        _contract(history._check_series(series)), end_date_time=end_utc, duration=duration,
        bar_size="1 min", what_to_show="TRADES", use_rth=True, format_date=2, timeout=timeout,
        on_error=lambda code, msg: errors.append((code, msg)))
    for code, msg in errors:
        if code in STOP_CODES:
            raise HistoryAccessError(code, msg)
        logger.warning("%s %s ending %s: IB error %s: %s", series, duration, end_utc, code, msg)
    return _bars_frame(bars)


async def fetch_month(ib, series: str, month_end_utc: str) -> pd.DataFrame:
    """One ``'1 M'`` request of 1-minute RTH bars ending at ``month_end_utc`` (UTC dash form).
    Columns ``ts`` (ET-naive, bar-open) and OHLC; may hold days outside the month."""
    return await _request(ib, series, month_end_utc, "1 M", MONTH_TIMEOUT_S)


async def fetch_day(ib, series: str, day: date) -> pd.DataFrame:
    """One ``'1 D'`` request for ``day``'s RTH bars (rows of any other day are dropped)."""
    df = await _request(ib, series, utc_end(day), "1 D", DAY_TIMEOUT_S)
    return df[df["ts"].dt.date == day].reset_index(drop=True)


# ---------------------------------------------------------------- planning

def missing_days(have: set[date], start: date, end: date) -> list[date]:
    """NYSE sessions in ``[start, end]`` not in ``have``."""
    return [d for d in nyse_sessions(start, end) if d not in have]


def last_complete_session(now: Optional[datetime] = None) -> Optional[date]:
    """The latest session whose close was at least ``SETTLED_AFTER_CLOSE`` before ``now``."""
    now_et = (now or datetime.now(ET)).astimezone(ET)
    for d in reversed(nyse_sessions(now_et.date() - timedelta(days=14), now_et.date())):
        close = datetime.combine(d, session_close_time(d), tzinfo=ET)
        if now_et >= close + SETTLED_AFTER_CLOSE:
            return d
    return None


def catch_up_since(day: date, root=None) -> date:
    """Where the after-close refresh for ``day`` starts: ``CATCH_UP_SESSIONS`` sessions back
    (``day`` included), but never before the store's first SPX day, so a session an earlier
    refresh missed heals on a later day without backfilling past the store's start. An empty
    store starts at ``day``."""
    first = history.first_day("SPX", root)
    if first is None or first >= day:
        return day
    back = nyse_sessions(day - timedelta(days=2 * CATCH_UP_SESSIONS + 10), day)
    if not back:
        return day
    return max(first, back[-CATCH_UP_SESSIONS] if len(back) >= CATCH_UP_SESSIONS else back[0])


def _default_since(root) -> date:
    """The day after the earliest last stored day of the series that have rows. A series with
    no rows is left out here: ``refresh`` starts it at the store's first SPX day instead."""
    lasts = [d for d in (history.last_day(s, root) for s in history.SERIES) if d is not None]
    if not lasts:
        raise ValueError("the history store is empty: pass since (--since YYYY-MM-DD)")
    return min(lasts) + timedelta(days=1)


def _series_starts(since: date, root) -> dict:
    """``{series: first day to fill}``: ``since``, except that a series with no rows starts at
    the store's first SPX day (``since`` if earlier, or when the store has no SPX rows)."""
    first_spx = history.first_day("SPX", root)
    starts = {}
    for series in history.SERIES:
        empty = history.first_day(series, root) is None
        starts[series] = min(since, first_spx) if empty and first_spx is not None else since
    return starts


class _Spacer:
    """Waits ``REQUEST_GAP_S`` before every request but the first."""

    def __init__(self):
        self._first = True

    async def wait(self) -> None:
        if not self._first:
            await _sleep(REQUEST_GAP_S)
        self._first = False


async def _off_loop(fn, *args, **kwargs):
    """Run blocking ``fn`` in a worker thread and wait for it without holding the event loop.

    A thread cannot be interrupted, and the caller holds the history-store lock: if a cancel
    ended this await at once, the lock would be released while the worker was still rewriting
    a year file and a second writer could start on the same file. So a cancel waits for ``fn``
    to finish and is raised afterwards (a second cancel changes nothing)."""
    work = asyncio.ensure_future(asyncio.to_thread(fn, *args, **kwargs))
    cancelled = False
    while not work.done():
        try:
            await asyncio.wait({work})          # unlike awaiting it, a cancel leaves it running
        except asyncio.CancelledError:
            cancelled = True
    if cancelled:
        if not work.cancelled():
            work.exception()                    # the cancel wins; a worker error counts as seen
        raise asyncio.CancelledError
    return work.result()


async def _store(df: pd.DataFrame, series: str, root) -> None:
    """Merge fetched bars into the store from a worker thread. The caller (``refresh``) holds
    the store lock, so this uses the entry point that does not take it."""
    if len(df):
        await _off_loop(history.import_frame_locked, df, series, root=root, label="open")


async def _fill_series(ib, series: str, todo: list[date], root, spacer: _Spacer) -> None:
    for _, month in groupby(todo, key=lambda d: (d.year, d.month)):
        days = list(month)
        if len(days) >= MONTH_MIN_MISSING:
            await spacer.wait()
            df = await fetch_month(ib, series, utc_end(days[-1]))
            await _store(df, series, root)
            if not (df["ts"].dt.date.isin(days)).any():
                # nothing at all for the month (before the index existed, say): per-day
                # requests would only repeat the answer, so leave the days missing
                logger.warning("%s: no bars for %d-%02d; not backfilling it day by day",
                               series, days[0].year, days[0].month)
                continue
            have = set(await _off_loop(history.series_days, series, days[0], days[-1], root))
            days = [d for d in days if d not in have]
        for d in days:
            await spacer.wait()
            await _store(await fetch_day(ib, series, d), series, root)


async def refresh(ib, since: Optional[date], root=None, *, until: Optional[date] = None) -> dict:
    """Fill the store's missing NYSE sessions in ``[since, until]`` for every series.

    ``since`` defaults to the day after the earliest of the series' last stored days (so a
    series an earlier refresh left behind catches up); ``until`` to the last completed
    session. A series with no rows at all (VIX added to an existing store, say) starts at the
    store's first SPX day, or at ``since`` when that is earlier, so it is backfilled over the
    whole store. ``root=None`` is ``history.HISTORY_DIR`` at call time.

    Returns ``{"SPX": n_days_added, "VIX1D": n, "VIX": n}``, plus ``"missing"``
    (``{series: [iso days]}``) when sessions are still absent, and ``"error"`` when IB refused
    the data (162 / 10197): the refresh stopped there and later series have no key.
    Holds the history-store lock for the whole run, so a concurrent writer gets
    ``HistoryLocked`` instead of interleaving year-file merges.
    """
    root = history._root(root)
    since = since or await _off_loop(_default_since, root)
    until = until or last_complete_session()
    result: dict = {}
    starts = await _off_loop(_series_starts, since, root)
    if until is None or min(starts.values()) > until:
        return {s: 0 for s in history.SERIES}
    with history_lock(root, owner=f"refresh {min(starts.values())}..{until}"):
        spacer = _Spacer()
        still: dict = {}
        for series in history.SERIES:
            start = starts[series]
            if start > until:
                result[series] = 0
                continue
            before = set(await _off_loop(history.series_days, series, start, until, root))
            try:
                await _fill_series(ib, series, missing_days(before, start, until), root, spacer)
            except HistoryAccessError as e:
                now = set(await _off_loop(history.series_days, series, start, until, root))
                result[series] = len(now - before)
                result["error"] = (f"{e}: refresh stopped (another session may hold the "
                                   f"market-data entitlement); rerun it later")
                break
            after = set(await _off_loop(history.series_days, series, start, until, root))
            result[series] = len(after - before)
            left = missing_days(after, start, until)
            if left:
                still[series] = [d.isoformat() for d in left]
        if still:
            result["missing"] = still
        return result


# ---------------------------------------------------------------- CLI

def _make_client():
    from spx_trade_desk.ib.client import IBClient
    return IBClient()


def cli_refresh(since: Optional[date], until: Optional[date], root=None) -> int:
    """Connect to the recorder's endpoint (``record_settings``: the dashboard's
    ``IB_HOST`` / ``IB_PORT`` in ``dashboard`` mode, the data login in ``separate`` mode) with
    ``RECORD_IB_CLIENT_ID``, refresh, print."""
    from spx_trade_desk.market import record_settings

    async def run() -> dict:
        s = record_settings.load_settings()
        host, port = s.endpoint(config.IB_HOST, config.IB_PORT)
        ib = _make_client()
        await ib.connect(host, port, s.client_id)
        try:
            return await refresh(ib, since, root=root, until=until)
        finally:
            ib.disconnect()

    try:
        res = run_loop(run())
    except HistoryLocked as e:
        print(f"refresh not started: {e}", file=sys.stderr)
        return 1
    except (ConnectionError, ValueError) as e:
        print(f"refresh failed: {e}", file=sys.stderr)
        return 1
    for series in history.SERIES:
        if series in res:
            print(f"{series}: {res[series]} day(s) added")
    for series, days in res.get("missing", {}).items():
        shown = ", ".join(days[:10]) + (" ..." if len(days) > 10 else "")
        print(f"{series}: {len(days)} session(s) still missing: {shown}")
    if "error" in res:
        print(res["error"], file=sys.stderr)
        return 1
    return 0
