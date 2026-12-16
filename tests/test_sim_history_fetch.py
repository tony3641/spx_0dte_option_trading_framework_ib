"""History refresh from TWS (read-only): month requests, per-day backfill, epoch -> ET, errors.

Every bar is invented and served by ``MockIBClient.historical_bars_responder``; nothing here
talks to TWS or reads the developer's history store.
"""
import asyncio
import inspect
import re
import threading
import time as wall_time
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from spx_trade_desk.core import config
from spx_trade_desk.ib import client as ib_client
from spx_trade_desk.sim import history, history_fetch
from spx_trade_desk.sim.history_lock import HistoryLocked, history_lock
from tests.conftest import MockHistoricalReply

ET = ZoneInfo("America/New_York")
UTC = timezone.utc
JUL1, JUL2, JUL31 = date(2026, 7, 1), date(2026, 7, 2), date(2026, 7, 31)
BASES = {"SPX": 1000.0, "VIX1D": 15.0, "VIX": 18.0}


def _session_bars(day: date, base: float) -> list:
    """Bar-open stamped RTH bars of one day, dated in epoch seconds as TWS sends them."""
    start = datetime.combine(day, time(9, 30), tzinfo=ET)
    out = []
    for i in range(history.expected_bars(day)):
        c = base + 0.01 * i
        out.append(SimpleNamespace(date=str(int((start + timedelta(minutes=i)).timestamp())),
                                   open=c - 0.05, high=c + 0.1, low=c - 0.1, close=c,
                                   volume=0))
    return out


def _end_et(end_date_time: str) -> datetime:
    return datetime.strptime(end_date_time, "%Y%m%d-%H:%M:%S").replace(tzinfo=UTC).astimezone(ET)


def _responder(error_on=None):
    """'1 M' serves the sessions in (end - 30 days, end]: a request ending on Jul 31 misses
    Jul 1, like TWS. '1 D' serves the last session at or before the end. ``error_on`` maps a
    symbol to the IB error that ends its first request."""
    error_on = dict(error_on or {})

    def respond(contract, end_date_time, duration):
        end = _end_et(end_date_time)
        if contract.symbol in error_on:
            return MockHistoricalReply(bars=[], error=error_on.pop(contract.symbol))
        if duration == "1 M":
            days = history_fetch.missing_days(set(), (end - timedelta(days=29)).date(), end.date())
        else:
            days = history_fetch.missing_days(set(), end.date() - timedelta(days=7), end.date())[-1:]
        bars = []
        for d in days:
            bars.extend(_session_bars(d, BASES[contract.symbol]))
        return bars

    return respond


def _calls(ib, symbol=None):
    return [c for c in ib.call_log if c["method"] == "req_historical_bars"
            and (symbol is None or c["symbol"] == symbol)]


@pytest.fixture
def no_sleep(monkeypatch):
    slept = []

    async def fake_sleep(s):
        slept.append(s)

    monkeypatch.setattr(history_fetch, "_sleep", fake_sleep)
    return slept


@pytest.mark.asyncio
async def test_month_fetch_backfills_first_day_after_31_day_month(tmp_path, mock_ib, no_sleep):
    root = tmp_path / "store"
    mock_ib.historical_bars_responder = _responder()

    res = await history_fetch.refresh(mock_ib, JUL1, root=root, until=JUL31)

    n_sessions = len(history_fetch.missing_days(set(), JUL1, JUL31))
    assert res == {"SPX": n_sessions, "VIX1D": n_sessions, "VIX": n_sessions}
    for symbol in history.SERIES:
        calls = _calls(mock_ib, symbol)
        # 20:00 ET on Jul 31 (EDT) is 00:00 UTC on Aug 1; Jul 1 is backfilled by one '1 D'
        assert [(c["duration"], c["end_date_time"]) for c in calls] == [
            ("1 M", "20260801-00:00:00"), ("1 D", "20260702-00:00:00")]
        for c in calls:
            assert (c["secType"], c["exchange"], c["bar_size"]) == ("IND", "CBOE", "1 min")
            assert (c["what_to_show"], c["use_rth"], c["format_date"]) == ("TRADES", True, 2)
    jul1 = history.load_day(JUL1, root=root)
    assert jul1 is not None and jul1.vix is not None
    # the bar-open 09:30 bar is stored with the bar-close label 09:31
    assert jul1.ts[0] == history._grid(JUL1)[0]
    assert jul1.close[0] == pytest.approx(BASES["SPX"])
    assert jul1.vix1d[0] == pytest.approx(BASES["VIX1D"])
    assert history.load_day(JUL31, root=root) is not None


def test_epoch_to_et_conversion():
    summer = int(datetime(2026, 7, 1, 13, 30, tzinfo=UTC).timestamp())     # EDT, UTC-4
    winter = int(datetime(2026, 1, 5, 14, 30, tzinfo=UTC).timestamp())     # EST, UTC-5
    assert history_fetch.bar_time_et(str(summer)) == datetime(2026, 7, 1, 9, 30)
    assert history_fetch.bar_time_et(float(winter)) == datetime(2026, 1, 5, 9, 30)
    # the real client hands back tz-aware datetimes; a session-local (Central) time converts too
    central = datetime(2026, 7, 1, 8, 30, tzinfo=ZoneInfo("America/Chicago"))
    assert history_fetch.bar_time_et(central) == datetime(2026, 7, 1, 9, 30)
    # a 'YYYYMMDD' daily stamp or a naive time is ambiguous: refused, never guessed
    with pytest.raises(ValueError):
        history_fetch.bar_time_et("20260701")
    with pytest.raises(ValueError):
        history_fetch.bar_time_et(datetime(2026, 7, 1, 9, 30))


@pytest.mark.asyncio
async def test_fetch_day_returns_et_bar_open_frame(mock_ib):
    mock_ib.historical_bars_responder = _responder()
    df = await history_fetch.fetch_day(mock_ib, "VIX1D", JUL2)
    assert list(df.columns) == ["ts", "open", "high", "low", "close"]
    assert df["ts"].iloc[0] == datetime(2026, 7, 2, 9, 30)
    assert df["ts"].iloc[-1] == datetime(2026, 7, 2, 15, 59)
    assert df["close"].iloc[0] == pytest.approx(BASES["VIX1D"])
    assert _calls(mock_ib)[0]["end_date_time"] == "20260703-00:00:00"


def test_no_order_api_referenced():
    pattern = re.compile(r"placeOrder|cancelOrder|place_order|cancel_order|reqGlobalCancel")
    for mod in (history_fetch, history):
        assert not pattern.search(Path(mod.__file__).read_text(encoding="utf-8")), mod.__name__
    # the pieces of ib/client.py this task touched
    for obj in (ib_client.IBClient.req_historical_bars, ib_client.IBClient.req_historical_bars_paced,
                ib_client.IBClient.error, ib_client._Request):
        assert not pattern.search(inspect.getsource(obj)), obj.__qualname__


@pytest.mark.asyncio
async def test_every_history_request_waits_on_the_data_lane_pacer(tmp_path, mock_ib, no_sleep):
    """The refresh shares the connection with live orders: each request takes a pacer token
    first, so a long fetch never queues ahead of an order."""
    class CountingPacer:
        acquired = 0

        async def acquire(self, n=1):
            self.acquired += n
            return 0.0

    mock_ib.pacer = CountingPacer()
    mock_ib.historical_bars_responder = _responder()
    await history_fetch.refresh(mock_ib, JUL1, root=tmp_path / "store", until=JUL2)
    requests = _calls(mock_ib)
    assert len(requests) == 6 and mock_ib.pacer.acquired == len(requests)


# ---- the merges run off the event loop ---------------------------------------------------

@pytest.fixture
def slow_merge(monkeypatch):
    """Every store merge takes ``delay`` seconds, like a rewrite of a big year file; it notes
    the thread it ran on and, while ``gate`` is clear, waits there until the test lets it go."""
    real = history._merge
    st = SimpleNamespace(delay=0.25, threads=[], entered=threading.Event(), gate=threading.Event())
    st.gate.set()

    def merge(*args, **kwargs):
        st.threads.append(threading.get_ident())
        st.entered.set()
        st.gate.wait(2)
        wall_time.sleep(st.delay)
        return real(*args, **kwargs)

    monkeypatch.setattr(history, "_merge", merge)
    return st


async def _until(predicate, timeout=5.0):
    deadline = wall_time.monotonic() + timeout
    while not predicate():
        assert wall_time.monotonic() < deadline, "timed out waiting for the merge to start"
        await asyncio.sleep(0.005)


@pytest.mark.asyncio
async def test_a_slow_merge_does_not_stall_the_event_loop(tmp_path, mock_ib, no_sleep, slow_merge):
    """A merge reads and rewrites a whole year file, a fraction of a second on a big store. On
    the event loop that holds up order acks, so refresh runs every merge in a worker thread."""
    mock_ib.historical_bars_responder = _responder()
    slow_merge.delay = 0.0                                       # warm every code path first
    await history_fetch.refresh(mock_ib, JUL1, root=tmp_path / "warm", until=JUL1)
    slow_merge.delay = 0.25
    slow_merge.threads.clear()
    gaps, stop = [], asyncio.Event()

    async def ticker():
        last = wall_time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(0.005)
            now = wall_time.perf_counter()
            gaps.append(now - last)
            last = now

    watcher = asyncio.create_task(ticker())
    await asyncio.sleep(0.05)
    res = await history_fetch.refresh(mock_ib, JUL1, root=tmp_path / "store", until=JUL1)
    stop.set()
    await watcher

    assert res == {"SPX": 1, "VIX1D": 1, "VIX": 1}
    assert len(slow_merge.threads) == 3                          # one merge per series
    assert threading.get_ident() not in slow_merge.threads       # none of them on the loop thread
    assert max(gaps) < 0.1, f"the event loop stalled for {max(gaps):.2f} s during the refresh"


@pytest.mark.asyncio
async def test_refresh_reads_the_store_off_the_loop_too(tmp_path, mock_ib, no_sleep, monkeypatch):
    """After each write a read of a year file parses the whole file again, so the reads
    (the coverage checks and the default start day) leave the loop as well as the merges."""
    root = tmp_path / "store"
    mock_ib.historical_bars_responder = _responder()
    await history_fetch.refresh(mock_ib, JUL1, root=root, until=JUL1)       # something stored
    loop_thread, seen = threading.get_ident(), []

    def watched(real):
        def read(*args, **kwargs):
            seen.append((real.__name__, threading.get_ident()))
            return real(*args, **kwargs)
        read.__name__ = real.__name__
        return read

    monkeypatch.setattr(history, "series_days", watched(history.series_days))
    monkeypatch.setattr(history, "last_day", watched(history.last_day))
    await history_fetch.refresh(mock_ib, None, root=root, until=JUL2)       # since: the next day

    names = {name for name, _ in seen}
    assert names == {"series_days", "last_day"}, seen          # both kinds were exercised
    assert all(thread != loop_thread for _, thread in seen), seen


@pytest.mark.asyncio
async def test_the_store_stays_locked_while_a_merge_runs_in_its_thread(tmp_path, mock_ib, no_sleep,
                                                                      slow_merge):
    root = tmp_path / "store"
    mock_ib.historical_bars_responder = _responder()
    slow_merge.gate.clear()                                      # hold the first merge in its thread
    task = asyncio.create_task(history_fetch.refresh(mock_ib, JUL1, root=root, until=JUL1))
    await _until(slow_merge.entered.is_set)

    # The merge is running off the loop, and the refresh still owns the store: any other
    # writer (here, another task on the same loop) is refused, whichever way it asks.
    assert (root / ".history.lock").exists() and not task.done()
    with pytest.raises(HistoryLocked):
        with history_lock(root, owner="a second writer"):
            pass
    other = history_fetch._bars_frame(_session_bars(JUL1, BASES["SPX"]))
    with pytest.raises(HistoryLocked):
        history.import_frame(other, "SPX", root=root, label="open")

    slow_merge.gate.set()
    assert await task == {"SPX": 1, "VIX1D": 1, "VIX": 1}
    assert not (root / ".history.lock").exists()                 # released when the refresh ends
    with history_lock(root, owner="the next writer"):
        pass


@pytest.mark.asyncio
async def test_cancelling_a_refresh_waits_for_the_merge_in_flight(tmp_path, mock_ib, no_sleep,
                                                                  slow_merge):
    """asyncio cannot stop a running thread. A cancelled refresh must not give the store lock
    back while its worker is still rewriting the year file, or a second writer could start
    on the same file: it waits for the merge, then ends cancelled."""
    root = tmp_path / "store"
    mock_ib.historical_bars_responder = _responder()
    slow_merge.gate.clear()
    task = asyncio.create_task(history_fetch.refresh(mock_ib, JUL1, root=root, until=JUL1))
    await _until(slow_merge.entered.is_set)

    task.cancel()
    await asyncio.sleep(0.1)
    task.cancel()                                                # a second cancel changes nothing
    await asyncio.sleep(0.1)
    assert not task.done()                                       # still waiting for the merge
    assert (root / ".history.lock").exists()                     # and still holding the store

    slow_merge.gate.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not (root / ".history.lock").exists()
    assert history.series_days("SPX", JUL1, JUL1, root) == [JUL1]    # the merge in flight finished
    assert len(slow_merge.threads) == 1                          # and nothing new started after


def test_missing_days_uses_nyse_sessions():
    # Jul 3 2026 is the observed Independence Day holiday; Jul 4-5 a weekend
    assert history_fetch.missing_days({JUL1}, date(2026, 6, 29), date(2026, 7, 7)) == [
        date(2026, 6, 29), date(2026, 6, 30), JUL2, date(2026, 7, 6), date(2026, 7, 7)]
    assert history_fetch.missing_days(set(), JUL2, JUL1) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("code", [162, 10197])
async def test_entitlement_error_stops_refresh(tmp_path, mock_ib, no_sleep, code):
    root = tmp_path / "store"
    mock_ib.historical_bars_responder = _responder({"VIX1D": (code, "invented message")})

    res = await history_fetch.refresh(mock_ib, JUL1, root=root, until=JUL2)

    assert res["SPX"] == 2 and res["VIX1D"] == 0 and "VIX" not in res
    assert str(code) in res["error"]
    calls = _calls(mock_ib)
    assert len(_calls(mock_ib, "VIX1D")) == 1 and not _calls(mock_ib, "VIX")
    assert calls[-1]["symbol"] == "VIX1D"
    assert history.trading_days(JUL1, JUL2, root=root) == [JUL1, JUL2]   # what was written stays


@pytest.mark.asyncio
async def test_other_errors_leave_the_day_missing_and_continue(tmp_path, mock_ib, no_sleep):
    root = tmp_path / "store"
    mock_ib.historical_bars_responder = _responder({"VIX": (200, "invented: no definition")})

    res = await history_fetch.refresh(mock_ib, JUL1, root=root, until=JUL2)

    assert "error" not in res
    assert res["SPX"] == 2 and res["VIX1D"] == 2 and res["VIX"] == 1
    assert res["missing"] == {"VIX": ["2026-07-01"]}


@pytest.mark.asyncio
async def test_default_since_is_day_after_store_last_day(tmp_path, mock_ib, no_sleep):
    root = tmp_path / "store"
    mock_ib.historical_bars_responder = _responder()
    await history_fetch.refresh(mock_ib, JUL1, root=root, until=JUL1)
    mock_ib.call_log.clear()
    no_sleep.clear()

    res = await history_fetch.refresh(mock_ib, None, root=root, until=date(2026, 7, 6))

    assert res == {"SPX": 2, "VIX1D": 2, "VIX": 2}          # Jul 2 and Jul 6
    assert [(c["symbol"], c["duration"]) for c in _calls(mock_ib)] == [
        (s, "1 D") for s in history.SERIES for _ in range(2)]
    # every request but the first waits at least 2 s
    assert len(no_sleep) == len(_calls(mock_ib)) - 1 and min(no_sleep) >= 2.0


@pytest.mark.asyncio
async def test_empty_store_needs_since(tmp_path, mock_ib):
    with pytest.raises(ValueError, match="since"):
        await history_fetch.refresh(mock_ib, None, root=tmp_path / "store", until=JUL2)


def test_last_complete_session():
    at = lambda *a: datetime(*a, tzinfo=ET)
    assert history_fetch.last_complete_session(at(2026, 7, 1, 15, 0)) == date(2026, 6, 30)
    assert history_fetch.last_complete_session(at(2026, 7, 1, 16, 30)) == JUL1
    assert history_fetch.last_complete_session(at(2026, 7, 4, 12, 0)) == JUL2


@pytest.mark.parametrize("mode", ["dashboard", "separate"])
def test_cli_refresh_uses_record_client_id(tmp_path, mock_ib, no_sleep, monkeypatch, capsys,
                                           mode):
    monkeypatch.setenv("RECORD_IB_CLIENT_ID", "4242")
    monkeypatch.setenv("RECORD_CONNECTION", mode)
    monkeypatch.setenv("RECORD_IB_HOST", "10.1.2.3")
    monkeypatch.setenv("RECORD_IB_PORT", "4102")
    mock_ib.historical_bars_responder = _responder()
    monkeypatch.setattr(history_fetch, "_make_client", lambda: mock_ib)
    root = tmp_path / "store"

    rc = history.main(["refresh", "--root", str(root), "--since", "2026-07-01",
                       "--until", "2026-07-01"])

    assert rc == 0
    connect = [c for c in mock_ib.call_log if c["method"] == "connect"]
    endpoint = (config.IB_HOST, config.IB_PORT) if mode == "dashboard" else ("10.1.2.3", 4102)
    assert [(c["host"], c["port"], c["client_id"]) for c in connect] == [(*endpoint, 4242)]
    assert mock_ib.call_log[-1]["method"] == "disconnect"
    assert "SPX: 1" in capsys.readouterr().out
    assert history.trading_days(JUL1, JUL1, root=root) == [JUL1]


@pytest.mark.asyncio
async def test_empty_month_is_not_backfilled_day_by_day(tmp_path, mock_ib, no_sleep):
    """A month with no bars at all (before an index existed, say) costs one request, not one
    per session; its days are reported missing."""
    root = tmp_path / "store"
    serve = _responder()
    mock_ib.historical_bars_responder = (
        lambda c, end, dur: [] if c.symbol == "VIX1D" else serve(c, end, dur))

    res = await history_fetch.refresh(mock_ib, JUL1, root=root, until=JUL31)

    assert [c["duration"] for c in _calls(mock_ib, "VIX1D")] == ["1 M"]
    assert res["VIX1D"] == 0 and res["missing"]["VIX1D"][0] == "2026-07-01"
    assert "SPX" not in res["missing"]


# ---- final review: the after-close step heals a session an earlier refresh missed -------

def _store_days(root, days):
    import pandas as pd
    for d in days:
        for series, base in (("SPX", BASES["SPX"]), ("VIX1D", BASES["VIX1D"])):
            bars = _session_bars(d, base)
            df = pd.DataFrame({"ts": [history_fetch.bar_time_et(b.date) for b in bars],
                               "open": [b.open for b in bars], "high": [b.high for b in bars],
                               "low": [b.low for b in bars], "close": [b.close for b in bars]})
            history.import_frame(df, series, root=root, label="open")


def test_catch_up_since_is_bounded_by_the_store_and_the_session_count(tmp_path):
    root = tmp_path / "store"
    assert history_fetch.catch_up_since(JUL31, root) == JUL31          # empty store: the day
    _store_days(root, [JUL1])
    assert history_fetch.catch_up_since(JUL2, root) == JUL1             # the store's first day
    sessions = history_fetch.missing_days(set(), date(2026, 5, 1), JUL31)
    want = sessions[-history_fetch.CATCH_UP_SESSIONS]
    _store_days(root, [date(2026, 5, 1)])
    assert history_fetch.catch_up_since(JUL31, root) == want            # bounded look-back


@pytest.mark.asyncio
async def test_refresh_backfills_an_empty_series_from_the_first_spx_day(tmp_path, monkeypatch):
    """VIX has no rows: a refresh with the default ``since`` (past the other series' last day)
    still fills it from the store's first SPX day. Invented 2030 days, past the exchange
    calendar, so weekdays stand in for sessions."""
    root = tmp_path / "store"
    days = [date(2030, 1, 2), date(2030, 1, 3), date(2030, 1, 4)]
    _store_days(root, days)                                             # SPX + VIX1D, no VIX
    monkeypatch.setattr(history_fetch, "nyse_sessions", lambda a, b: [
        a + timedelta(days=i) for i in range((b - a).days + 1)
        if (a + timedelta(days=i)).weekday() < 5 and a + timedelta(days=i) != date(2030, 1, 1)])
    requests = []

    def served(series, last, n_back):
        out = [d for d in days if last - timedelta(days=n_back) < d <= last]
        frames = [history_fetch._bars_frame(_session_bars(d, BASES[series])) for d in out]
        import pandas as pd
        return pd.concat(frames, ignore_index=True) if frames else history_fetch._bars_frame([])

    async def fake_month(ib, series, month_end_utc):
        last = _end_et(month_end_utc).date()
        requests.append((series, last))
        return served(series, last, 30)

    async def fake_day(ib, series, day):
        requests.append((series, day))
        return served(series, day, 1)

    async def no_wait(s):
        pass

    monkeypatch.setattr(history_fetch, "fetch_month", fake_month)
    monkeypatch.setattr(history_fetch, "fetch_day", fake_day)
    monkeypatch.setattr(history_fetch, "_sleep", no_wait)

    result = await history_fetch.refresh(None, since=None, root=root, until=date(2030, 1, 4))

    vix = [d for s, d in requests if s == "VIX"]
    assert vix and all(d in set(days) for d in vix)
    assert result["VIX"] == 3 and result["SPX"] == 0
    assert [s for s, _ in requests if s != "VIX"] == []                 # the others are current
    assert history.series_days("VIX", days[0], days[-1], root) == days


@pytest.mark.asyncio
async def test_after_close_refills_a_session_a_failed_refresh_left_out(tmp_path, mock_ib,
                                                                       no_sleep, monkeypatch):
    from spx_trade_desk.market import capture as cap
    from spx_trade_desk.sim import library
    root = tmp_path / "store"
    monkeypatch.setattr(history, "HISTORY_DIR", root)
    monkeypatch.setattr(library, "build_and_write", lambda *a, **k: {"days": 0})
    jul28, jul29, jul30 = date(2026, 7, 28), date(2026, 7, 29), date(2026, 7, 30)
    _store_days(root, [date(2026, 7, 27), jul28, jul30])               # Jul 29's step failed
    mock_ib.historical_bars_responder = _responder()
    now = lambda: datetime(2026, 7, 31, 17, 0, tzinfo=ET)
    assert await cap.after_close(mock_ib, JUL31, clock=now, root=tmp_path / "library")
    stored = history.trading_days(date(2026, 7, 27), JUL31, root)
    assert jul29 in stored and JUL31 in stored
