"""Advisory lock around history-store writes: refusal, stale takeover, re-entrancy, release,
and the capture after-close step leaving its day unclaimed when the store is busy.

Every lock file is invented and lives in ``tmp_path``; no test touches the real store.
"""
import asyncio
import json
import os
import pathlib
import time
from datetime import date, datetime, time as clock_time, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

from spx_trade_desk.market import capture as cap
from spx_trade_desk.market.hours import ET
from spx_trade_desk.sim import history, history_fetch, history_lock as lock_mod
from spx_trade_desk.sim.history_lock import HistoryLocked, history_lock
from tests.test_capture_standalone import FakeClock

DAY = date(2026, 10, 5)


def _foreign_lock(root, *, pid=999_999, owner="another process", age_s=0.0):
    """A lock file as another process would leave it."""
    root.mkdir(parents=True, exist_ok=True)
    path = root / ".history.lock"
    path.write_text(json.dumps({"pid": pid, "owner": owner, "ts": time.time() - age_s}),
                    encoding="utf-8")
    return path


def _frame():
    """One invented bar-open row (label='open'); the day is an invented Monday session."""
    return pd.DataFrame({"ts": ["2026-03-02 09:30:00"], "open": [1000.0], "high": [1000.5],
                         "low": [999.5], "close": [1000.25]})


def _csv(tmp_path, name="spx.csv"):
    path = tmp_path / name
    path.write_text("ts,open,high,low,close\n2026-03-02 09:30:00,1000.0,1000.5,999.5,1000.25\n",
                    encoding="utf-8")
    return path


def _bars(symbol, day=date(2026, 7, 1)):
    """A session's invented bar-open bars, epoch-stamped as TWS sends them."""
    base = {"SPX": 1000.0, "VIX1D": 15.0, "VIX": 18.0}[symbol]
    start = datetime.combine(day, clock_time(9, 30), tzinfo=ET)
    return [SimpleNamespace(date=str(int((start + timedelta(minutes=i)).timestamp())),
                            open=base, high=base + 0.1, low=base - 0.1, close=base, volume=0)
            for i in range(history.expected_bars(day))]


# ---------------------------------------------------------------- the lock itself

def test_second_holder_refused(tmp_path):
    path = _foreign_lock(tmp_path)

    with pytest.raises(HistoryLocked, match="the history store is being updated"):
        with history_lock(tmp_path, owner="unit test"):
            pass

    assert json.loads(path.read_text(encoding="utf-8"))["owner"] == "another process"


def test_the_lock_file_records_pid_owner_and_ts(tmp_path):
    path = tmp_path / ".history.lock"
    with history_lock(tmp_path, owner="unit test"):
        holder = json.loads(path.read_text(encoding="utf-8"))
    assert holder["pid"] == os.getpid()
    assert holder["owner"] == "unit test"
    assert isinstance(holder["ts"], float) and abs(holder["ts"] - time.time()) < 60


def test_stale_lock_taken_over(tmp_path):
    path = _foreign_lock(tmp_path, age_s=10_000)

    with history_lock(tmp_path, owner="unit test", stale_after_s=7200):
        holder = json.loads(path.read_text(encoding="utf-8"))
        assert (holder["pid"], holder["owner"]) == (os.getpid(), "unit test")

    assert not path.exists()


@pytest.mark.parametrize("text", ["not json at all",
                                  json.dumps({"pid": 1, "owner": "no ts here"})])
def test_a_corrupt_lock_is_fresh_until_its_mtime_is_old(tmp_path, text):
    """An unparsable lock (or one without ts) must not crash: it counts as fresh until the
    file itself is older than ``stale_after_s``."""
    path = tmp_path / ".history.lock"
    path.write_text(text, encoding="utf-8")

    with pytest.raises(HistoryLocked):
        with history_lock(tmp_path, owner="unit test"):
            pass

    old = time.time() - 10_000
    os.utime(path, (old, old))
    with history_lock(tmp_path, owner="unit test", stale_after_s=7200):
        assert json.loads(path.read_text(encoding="utf-8"))["owner"] == "unit test"
    assert not path.exists()


def test_a_takeover_never_deletes_a_lock_that_became_fresh(tmp_path, monkeypatch):
    """Between the stale check and the takeover, a contender may replace the lock with a fresh
    one; the takeover must notice and refuse rather than delete it."""
    path = _foreign_lock(tmp_path, pid=2, owner="contender")
    states = iter(["stale", "fresh"])
    monkeypatch.setattr(lock_mod, "_lock_state", lambda p, stale_after_s: next(states))

    with pytest.raises(HistoryLocked):
        with history_lock(tmp_path, owner="unit test"):
            pass

    assert json.loads(path.read_text(encoding="utf-8"))["owner"] == "contender"


def test_a_lost_takeover_race_is_retried_once_then_refused(tmp_path, monkeypatch):
    _foreign_lock(tmp_path, age_s=10_000)
    monkeypatch.setattr(lock_mod, "_lock_state", lambda p, stale_after_s: "stale")
    creates = []

    def always_lost(path, payload):
        creates.append(path)
        raise FileExistsError(path)

    monkeypatch.setattr(lock_mod, "_create", always_lost)
    with pytest.raises(HistoryLocked):
        with history_lock(tmp_path, owner="unit test"):
            pass
    # the initial attempt plus the takeover's first try and its one retry
    assert len(creates) == 3


def test_reentrant_in_one_thread(tmp_path):
    path = tmp_path / ".history.lock"
    with history_lock(tmp_path, owner="outer"):
        with history_lock(tmp_path, owner="inner"):
            assert json.loads(path.read_text(encoding="utf-8"))["owner"] == "outer"
        assert path.exists()                # the inner exit does not release the outer lock
    assert not path.exists()


@pytest.mark.asyncio
async def test_a_second_task_on_one_loop_is_refused(tmp_path):
    """A task is part of the re-entrancy key: another task on the same event loop must try the
    lock file and be refused, not slip through the holder's thread."""
    started, release = asyncio.Event(), asyncio.Event()
    outcomes = []

    async def holder():
        with history_lock(tmp_path, owner="holder"):
            started.set()
            await release.wait()

    async def contender():
        await started.wait()
        try:
            with history_lock(tmp_path, owner="contender"):
                outcomes.append("acquired")
        except HistoryLocked as e:
            outcomes.append(str(e))

    task = asyncio.create_task(holder())
    await contender()
    assert outcomes == ["the history store is being updated, try again in a minute"]
    release.set()
    await task
    assert not (tmp_path / ".history.lock").exists()
    with history_lock(tmp_path, owner="after"):     # free again once the holder exited
        pass


def test_a_nested_call_for_a_different_root_is_refused(tmp_path):
    """A nested call for another store is a different key and must take its own lock file."""
    root_a, root_b = tmp_path / "a", tmp_path / "b"
    path_b = _foreign_lock(root_b)
    with history_lock(root_a, owner="outer"):
        with pytest.raises(HistoryLocked):
            with history_lock(root_b, owner="inner"):
                pass
    assert json.loads(path_b.read_text(encoding="utf-8"))["owner"] == "another process"


def test_lock_removed_after_exception(tmp_path):
    path = tmp_path / ".history.lock"
    with pytest.raises(ValueError, match="boom"):
        with history_lock(tmp_path, owner="unit test"):
            assert path.exists()
            raise ValueError("boom")
    assert not path.exists()
    with history_lock(tmp_path, owner="unit test"):     # free again
        pass


def test_release_retries_a_transient_unlink_failure(tmp_path, monkeypatch):
    calls = []
    real_unlink = pathlib.Path.unlink

    def flaky(self, missing_ok=False):
        calls.append(self)
        if len(calls) == 1:
            raise PermissionError("still open")
        return real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(pathlib.Path, "unlink", flaky)
    with history_lock(tmp_path, owner="unit test"):
        pass
    assert len(calls) == 2 and not (tmp_path / ".history.lock").exists()


def test_default_root_is_the_history_module_constant(tmp_path, monkeypatch):
    """``root=None`` follows ``history.HISTORY_DIR`` at call time, like ``history._root``."""
    monkeypatch.setattr(history, "HISTORY_DIR", tmp_path / "store")
    with history_lock(owner="unit test"):
        assert (tmp_path / "store" / ".history.lock").exists()


# ---------------------------------------------------------------- the write entry points

def test_import_frame_refuses_when_locked(tmp_path):
    root = tmp_path / "store"
    _foreign_lock(root)

    with pytest.raises(HistoryLocked):
        history.import_frame(_frame(), "SPX", root=root)

    assert not list(root.glob("*.csv"))


def test_import_frame_writes_when_the_lock_is_free(tmp_path):
    root = tmp_path / "store"
    res = history.import_frame(_frame(), "SPX", root=root)

    assert res["added"] == 1 and not (root / ".history.lock").exists()


def test_import_frame_locked_merges_without_taking_the_lock(tmp_path):
    """The entry point for a caller that already holds the store lock (history_fetch merges in
    a worker thread on behalf of the task that does): same checks and merge as import_frame,
    but it neither takes nor looks at the lock file."""
    root, plain = tmp_path / "store", tmp_path / "plain"
    _foreign_lock(root)                                   # someone else holds it: not our concern

    res = history.import_frame_locked(_frame(), "SPX", root=root)

    assert res == history.import_frame(_frame(), "SPX", root=plain)
    assert res["added"] == 1 and (root / ".history.lock").exists()     # their lock is left alone
    assert (root / "SPX_1m_2026.csv").read_bytes() == (plain / "SPX_1m_2026.csv").read_bytes()
    assert history.import_frame_locked(_frame(), "SPX", root=root)["dupes"] == 1
    with pytest.raises(ValueError, match="series"):
        history.import_frame_locked(_frame(), "VIX9", root=root)
    with pytest.raises(ValueError, match="label"):
        history.import_frame_locked(_frame(), "SPX", root=root, label="middle")


def test_import_csvs_refuses_when_locked(tmp_path):
    root = tmp_path / "store"
    _foreign_lock(root)

    with pytest.raises(HistoryLocked):
        history.import_csvs([str(_csv(tmp_path))], "SPX", root=root)

    assert not list(root.glob("*.csv"))


@pytest.mark.asyncio
async def test_refresh_reenters_a_lock_held_by_the_same_task(tmp_path, mock_ib, monkeypatch):
    """refresh nests inside the caller's lock on the same task (the real after-close shape: the
    capture step holds the lock and awaits the refresh), so re-entrancy must let it through
    and write the store; its worker-thread merges then run under that hold."""
    async def no_sleep(s):
        pass

    monkeypatch.setattr(history_fetch, "_sleep", no_sleep)
    mock_ib.historical_bars_responder = lambda contract, end, duration: _bars(contract.symbol)
    root = tmp_path / "store"

    with history_lock(root, owner="outer"):
        res = await history_fetch.refresh(mock_ib, date(2026, 7, 1), root=root,
                                          until=date(2026, 7, 1))

    assert res == {"SPX": 1, "VIX1D": 1, "VIX": 1}
    assert (root / "SPX_1m_2026.csv").exists() and not (root / ".history.lock").exists()


@pytest.mark.asyncio
async def test_refresh_refuses_when_locked(tmp_path, mock_ib):
    root = tmp_path / "store"
    _foreign_lock(root)

    with pytest.raises(HistoryLocked):
        await history_fetch.refresh(mock_ib, date(2026, 7, 1), root=root,
                                    until=date(2026, 7, 1))

    assert mock_ib.call_log == [] and not list(root.glob("*.csv"))


# ---------------------------------------------------------------- the capture after-close step

@pytest.mark.asyncio
async def test_capture_after_close_leaves_marker_unclaimed_on_lock(tmp_path, monkeypatch):
    clock = FakeClock(datetime(2026, 10, 5, 16, 20, tzinfo=ET))     # bars settled at 16:15
    store = tmp_path / "store"
    path = _foreign_lock(store)
    monkeypatch.setattr(history, "HISTORY_DIR", store)              # the lock's default root
    started = []

    async def refresh(*a, **k):
        started.append(1)
        return {}

    monkeypatch.setattr(history_fetch, "refresh", refresh)
    library_root = tmp_path / "library"

    ran = await cap.after_close(SimpleNamespace(connected=True), clock.t.date(),
                                clock=clock.now, sleep=clock.sleep, root=library_root)

    assert ran is False
    assert started == []                                    # refused before any fetch or write
    assert not (library_root / ".after-close-20261005").exists()
    assert json.loads(path.read_text(encoding="utf-8"))["pid"] == 999_999
