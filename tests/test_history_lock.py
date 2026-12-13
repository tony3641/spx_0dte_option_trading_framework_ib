"""Advisory lock around history-store writes: refusal, stale takeover, re-entrancy, release,
and the capture after-close step leaving its day unclaimed when the store is busy.

Every lock file is invented and lives in ``tmp_path``; no test touches the real store.
"""
import json
import os
import time
from datetime import date, datetime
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


def test_lock_removed_after_exception(tmp_path):
    path = tmp_path / ".history.lock"
    with pytest.raises(ValueError, match="boom"):
        with history_lock(tmp_path, owner="unit test"):
            assert path.exists()
            raise ValueError("boom")
    assert not path.exists()
    with history_lock(tmp_path, owner="unit test"):     # free again
        pass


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
