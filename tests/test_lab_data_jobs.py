# tests/test_lab_data_jobs.py
"""Lab data status and the history_import / history_fetch job kinds (invented data only).

Every bar is made up and lives in ``tmp_path``; the IB client is the repo's MockIBClient or a
tiny fake, so nothing here talks to TWS or reads the developer's history store.
"""
import asyncio
import logging
import tempfile
import threading
import time
from datetime import date
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from spx_trade_desk import resources
from spx_trade_desk.sim import history, history_fetch, history_lock, jobs, lab_jobs
from spx_trade_desk.web import lab_routes, uploads
from tests.test_lab_uploads import HEADER, _csv_text, _file
from tests.test_sim_history_fetch import JUL1, JUL2, _responder
from tests.test_sim_replay_validate import _import, _stamps, _write

TERMINAL = ("done", "error", "cancelled")
DAY1, DAY2 = date(2026, 7, 1), date(2026, 7, 2)
IB_DOWN = "IB is not connected, so history cannot be fetched"


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setattr(resources, "LAB_RUNS_DIR", tmp_path / "lab_runs")
    monkeypatch.setattr(history, "HISTORY_DIR", tmp_path / "history")
    uploads.reset()
    lab_jobs.reset()
    jobs.reset_registry()
    yield
    uploads.reset()
    lab_jobs.reset()
    jobs.reset_registry()


@pytest.fixture()
def api():
    box = {"ib": None}
    app = FastAPI()
    app.include_router(lab_routes.make_router(
        lambda: SimpleNamespace(strategies={}), lambda: box["ib"], lambda: None))
    with TestClient(app) as client:
        client.box = box
        yield client


@pytest.fixture()
def bg_loop():
    """The app's event loop, running on its own thread like the server's."""
    loop = asyncio.new_event_loop()
    thread = threading.Thread(target=loop.run_forever, daemon=True)
    thread.start()
    yield loop
    loop.call_soon_threadsafe(loop.stop)
    thread.join(5)
    loop.close()


@pytest.fixture()
def no_sleep(monkeypatch):
    async def fake_sleep(seconds):
        return None

    monkeypatch.setattr(history_fetch, "_sleep", fake_sleep)


def _wait_terminal(job_id, timeout=10.0):
    deadline = time.time() + timeout
    status = None
    while time.time() < deadline:
        status = lab_jobs.get_status(job_id)
        if status["state"] in TERMINAL:
            return status
        time.sleep(0.01)
    raise AssertionError(f"job never finished: {status}")


def _poll(client, job_id, timeout=10.0):
    deadline = time.time() + timeout
    body = None
    while time.time() < deadline:
        body = client.get(f"/api/lab/jobs/{job_id}").json()
        if body["state"] in TERMINAL:
            return body
        time.sleep(0.02)
    raise AssertionError(f"lab job never finished: {body}")


def _mk(path):
    path.mkdir(parents=True, exist_ok=True)
    return path


def _import_job(files, **params):
    """Store ``files`` as one history upload and start a history_import job over it."""
    upload_id, _ = uploads.store(files, "history")
    body = {"upload_id": upload_id, "series": "SPX", "label": "close"}
    body.update(params)
    return lab_jobs.start_job("history_import", body)["job_id"]


# ---- history_import ----------------------------------------------------------------------

def test_history_import_counts():
    day1 = _csv_text(DAY1)
    lines = _csv_text(DAY2).splitlines()
    junk = [
        f"{DAY2} 16:30:00,4000,4001,3999,4000",           # after the close: dropped
        f"{DAY2} 10:00:00,-1,2,3,4",                      # a bad price: dropped
        lines[1 + 29],                                    # the 10:00 bar again: a duplicate
    ]
    day2 = "\n".join(lines + junk) + "\n"

    job_id = _import_job([_file("a_day1.csv", day1.encode()), _file("b_day2.csv", day2.encode())])
    assert _wait_terminal(job_id)["state"] == "done"
    assert lab_jobs.get_result(job_id) == {"added": 780, "dupes": 1, "dropped": 2}
    assert history.trading_days(DAY1, DAY2) == [DAY1, DAY2]

    # The same file again adds nothing: every bar is already stored.
    job_id = _import_job([_file("a_day1.csv", day1.encode())])
    assert _wait_terminal(job_id)["state"] == "done"
    assert lab_jobs.get_result(job_id) == {"added": 0, "dupes": 390, "dropped": 0}


def test_history_import_shifts_bar_open_stamps_and_reads_vix1d():
    """label=open (the default) moves every stamp to the bar close; VIX1D has its own file."""
    stamps = _stamps(DAY1)
    rows = [HEADER]
    for stamp in stamps:
        opened = stamp - (stamps[1] - stamps[0])                 # one minute earlier
        rows.append(f"{opened:%Y-%m-%d %H:%M:%S},15.0,15.1,14.9,15.0")
    upload_id, _ = uploads.store([_file("vix1d.csv", ("\n".join(rows) + "\n").encode())], "history")
    out = lab_jobs.start_job("history_import", {"upload_id": upload_id, "series": "VIX1D"})
    assert _wait_terminal(out["job_id"])["state"] == "done"
    assert lab_jobs.get_result(out["job_id"]) == {"added": 390, "dupes": 0, "dropped": 0}
    assert history.series_days("VIX1D", DAY1, DAY1) == [DAY1]
    assert history.trading_days(DAY1, DAY1) == []           # SPX is a different series


def test_history_import_reads_a_utf8_bom():
    text = "﻿" + _csv_text(DAY1)
    job_id = _import_job([_file("excel.csv", text.encode("utf-8"))])
    assert _wait_terminal(job_id)["state"] == "done"
    assert lab_jobs.get_result(job_id)["added"] == 390


def test_history_import_checks_every_file_before_writing_any():
    good = _file("a_good.csv", _csv_text(DAY1).encode())
    bad = _file("b_bad.csv", b"ts,open\n2026-07-02 09:31:00,1\n")
    job_id = _import_job([good, bad])
    status = _wait_terminal(job_id)
    assert status["state"] == "error"
    assert "b_bad.csv" in status["message"] and "missing column" in status["message"]
    assert history.trading_days(DAY1, DAY2) == []           # the good file was not imported either


def test_history_import_names_the_file_whose_values_cannot_be_read():
    text = f"{HEADER}\nnot-a-time,1,2,3,4\n"
    job_id = _import_job([_file("a_good.csv", _csv_text(DAY1).encode()),
                          _file("b_odd.csv", text.encode())])
    status = _wait_terminal(job_id)
    assert status["state"] == "error"
    assert status["message"].startswith("b_odd.csv:")
    assert "1 earlier file" in status["message"]            # a_good.csv was already imported
    assert history.trading_days(DAY1, DAY1) == [DAY1]


def test_history_import_bad_parameters_end_the_job_plainly():
    """Parameters are checked before the upload is touched, so the files wait for a retry."""
    cases = [({"series": "VIX"}, "SPX or VIX1D"), ({"series": None}, "SPX or VIX1D"),
             ({"label": "middle"}, "open or close")]
    upload_id, _ = uploads.store([_file("a.csv", _csv_text(DAY1).encode())], "history")
    for override, message in cases:
        params = {"upload_id": upload_id, "series": "SPX", "label": "close", **override}
        job_id = lab_jobs.start_job("history_import", params)["job_id"]
        status = _wait_terminal(job_id)
        assert status["state"] == "error" and message in status["message"], override
        assert [p.name for p in uploads.store_dir().iterdir()] == [upload_id]   # still there
    assert history.trading_days(DAY1, DAY1) == []
    # Corrected parameters use the same upload.
    job_id = lab_jobs.start_job("history_import", {
        "upload_id": upload_id, "series": "SPX", "label": "close"})["job_id"]
    assert _wait_terminal(job_id)["state"] == "done"
    assert history.trading_days(DAY1, DAY1) == [DAY1]
    assert list(uploads.store_dir().iterdir()) == []


def test_history_import_is_refused_while_another_writer_holds_the_store():
    """A busy store is refused before the first file, and before the upload is used up, so
    "try again in a minute" works with the files already uploaded."""
    day1 = _csv_text(DAY1).encode()
    upload_id, _ = uploads.store([_file("a.csv", day1)], "history")
    params = {"upload_id": upload_id, "series": "SPX", "label": "close"}
    with history_lock.history_lock(history.HISTORY_DIR, owner="someone else"):
        job_id = lab_jobs.start_job("history_import", params)["job_id"]
        status = _wait_terminal(job_id)
    assert status["state"] == "error"
    assert status["message"] == history_lock.MESSAGE
    assert [p.name for p in uploads.store_dir().iterdir()] == [upload_id]
    assert history.trading_days(DAY1, DAY1) == []

    job_id = lab_jobs.start_job("history_import", params)["job_id"]       # a minute later
    assert _wait_terminal(job_id)["state"] == "done"
    assert lab_jobs.get_result(job_id) == {"added": 390, "dupes": 0, "dropped": 0}
    assert list(uploads.store_dir().iterdir()) == []


def test_history_import_holds_the_store_for_all_of_its_files(monkeypatch):
    """One hold across the whole upload: between its files no other writer gets in."""
    real = history.import_frame
    others = []

    def import_then_probe(df, series, root=None, label="open", overwrite=False):
        out = real(df, series, root=root, label=label, overwrite=overwrite)

        def another_writer():
            try:
                with history_lock.history_lock(history.HISTORY_DIR, owner="another writer"):
                    others.append("got in")
            except history_lock.HistoryLocked:
                others.append("refused")

        probe = threading.Thread(target=another_writer)
        probe.start()
        probe.join(5)
        return out

    monkeypatch.setattr(history, "import_frame", import_then_probe)
    job_id = _import_job([_file("a.csv", _csv_text(DAY1).encode()),
                          _file("b.csv", _csv_text(DAY2).encode())])
    assert _wait_terminal(job_id)["state"] == "done"
    assert others == ["refused", "refused"]                  # after file 1 and after file 2
    assert not (history.HISTORY_DIR / history_lock.LOCK_NAME).exists()    # released at the end


def test_history_import_reports_how_many_files_went_in_when_the_store_is_lost(monkeypatch):
    real = history.import_frame
    calls = []

    def lose_the_store_on_the_second_file(df, series, root=None, label="open", overwrite=False):
        calls.append(series)
        if len(calls) == 2:
            raise history_lock.HistoryLocked()
        return real(df, series, root=root, label=label, overwrite=overwrite)

    monkeypatch.setattr(history, "import_frame", lose_the_store_on_the_second_file)
    job_id = _import_job([_file("a.csv", _csv_text(DAY1).encode()),
                          _file("b.csv", _csv_text(DAY2).encode())])
    status = _wait_terminal(job_id)
    assert status["state"] == "error"
    assert status["message"] == f"{history_lock.MESSAGE} (1 earlier file was already imported)"
    assert history.trading_days(DAY1, DAY2) == [DAY1]


def test_history_import_cancel_stops_between_files(monkeypatch):
    real = history.import_frame
    calls = []

    def cancel_after_first(df, series, root=None, label="open", overwrite=False):
        calls.append(series)
        out = real(df, series, root=root, label=label, overwrite=overwrite)
        lab_jobs.cancel(lab_jobs.active_job()["job_id"])
        return out

    monkeypatch.setattr(history, "import_frame", cancel_after_first)
    job_id = _import_job([_file("a.csv", _csv_text(DAY1).encode()),
                          _file("b.csv", _csv_text(DAY2).encode())])
    status = _wait_terminal(job_id)
    assert status["state"] == "cancelled"
    assert status["message"] == "Cancelled after 1 of 2 files; what was imported stays in the store"
    assert calls == ["SPX"]                                  # the second file never ran
    assert history.trading_days(DAY1, DAY2) == [DAY1]        # what was written stays
    assert list(uploads.store_dir().iterdir()) == []
    assert not (history.HISTORY_DIR / history_lock.LOCK_NAME).exists()


def test_upload_then_import_over_http(api):
    r = api.post("/api/lab/uploads", data={"purpose": "history"},
                 files=[("files", ("spx_day.csv", _csv_text(DAY1).encode(), "text/csv"))])
    upload_id = r.json()["upload_id"]
    r = api.post("/api/lab/jobs", json={"kind": "history_import", "params": {
        "upload_id": upload_id, "series": "SPX", "label": "close"}})
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    assert _poll(api, job_id)["state"] == "done"
    assert api.get(f"/api/lab/jobs/{job_id}/result").json() == {
        "added": 390, "dupes": 0, "dropped": 0}
    assert history.trading_days(DAY1, DAY1) == [DAY1]
    # The persisted run keeps the settings but never the upload token.
    run = api.get(f"/api/lab/runs/{job_id}").json()
    assert run["kind"] == "history_import" and run["params"] == {"series": "SPX", "label": "close"}
    assert list(uploads.store_dir().iterdir()) == []


def test_job_and_data_routes_purge_expired_uploads(api, monkeypatch):
    clock = {"t": 5000.0}
    monkeypatch.setattr(uploads, "_now", lambda: clock["t"])
    lab_jobs.register("quick", lambda params, ctx: {})
    for call in (lambda: api.get("/api/lab/data"),
                 lambda: api.post("/api/lab/jobs", json={"kind": "quick", "params": {}})):
        uploads.store([_file("a.csv")], "history")
        assert len(list(uploads.store_dir().iterdir())) == 1
        clock["t"] += uploads.UPLOAD_TTL_S + 1
        assert call().status_code == 200
        assert list(uploads.store_dir().iterdir()) == []
        deadline = time.time() + 5                           # let the quick job free the slot
        while time.time() < deadline and lab_jobs.active_job() is not None:
            time.sleep(0.01)


# ---- history_fetch -----------------------------------------------------------------------

def test_history_fetch_refused_when_ib_down(bg_loop, mock_ib_disconnected, api):
    for ib in (mock_ib_disconnected, None):
        out = lab_jobs.start_job("history_fetch", {}, ib=ib, loop=bg_loop)
        status = _wait_terminal(out["job_id"])
        assert status["state"] == "error" and status["message"] == IB_DOWN
    assert mock_ib_disconnected.call_log == []              # nothing was asked of TWS

    # Over HTTP the job ends the same way, and /result says why.
    r = api.post("/api/lab/jobs", json={"kind": "history_fetch", "params": {}})
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    assert _poll(api, job_id)["state"] == "error"
    rr = api.get(f"/api/lab/jobs/{job_id}/result")
    assert rr.status_code == 409 and rr.json()["detail"] == f"job failed: {IB_DOWN}"


def test_history_fetch_needs_the_event_loop(mock_ib):
    out = lab_jobs.start_job("history_fetch", {}, ib=mock_ib, loop=None)
    # start_job falls back to the running loop; none runs here, so the kind refuses plainly.
    status = _wait_terminal(out["job_id"])
    assert status["state"] == "error" and "event loop" in status["message"]


def test_history_fetch_checks_its_days(bg_loop, mock_ib, tmp_path):
    def run(params):
        out = lab_jobs.start_job("history_fetch", params, ib=mock_ib, loop=bg_loop)
        return _wait_terminal(out["job_id"])

    status = run({"since": "tomorrow"})
    assert status["state"] == "error" and "since" in status["message"]
    status = run({"until": "2026-13-45"})
    assert status["state"] == "error" and "until" in status["message"]
    status = run({"since": "2026-07-02", "until": "2026-07-01"})
    assert status["state"] == "error" and "since must not be after until" in status["message"]
    status = run({})                                         # nothing stored yet, no first day
    assert status["state"] == "error"
    assert status["message"] == "The history store is empty, so choose the first day to fetch"
    assert "--since" not in status["message"]                # no command-line advice in the Lab
    assert mock_ib.call_log == []


def test_history_fetch_runs_refresh_on_the_app_loop(bg_loop, mock_ib, monkeypatch, tmp_path):
    seen = []

    async def fake_refresh(ib, since, root=None, *, until=None):
        seen.append(dict(ib=ib, since=since, until=until, root=root,
                         loop=asyncio.get_running_loop(), thread=threading.current_thread()))
        return {"SPX": 1, "VIX1D": 1, "VIX": 1}

    monkeypatch.setattr(history_fetch, "refresh", fake_refresh)
    out = lab_jobs.start_job("history_fetch", {"since": "2026-07-01", "until": "2026-07-02"},
                             ib=mock_ib, loop=bg_loop)
    assert _wait_terminal(out["job_id"])["state"] == "done"
    assert lab_jobs.get_result(out["job_id"]) == {"SPX": 1, "VIX1D": 1, "VIX": 1}
    first = seen[0]
    assert first["loop"] is bg_loop and first["ib"] is mock_ib and first["root"] is None
    assert first["thread"] is not threading.current_thread()
    assert (first["since"], first["until"]) == (date(2026, 7, 1), date(2026, 7, 2))

    # With a populated store the first day may be left to refresh (the day after the last one).
    _import(_mk(tmp_path / "bars"), history.HISTORY_DIR, "d1", _stamps(DAY1),
            np.full(390, 4100.0), np.full(390, 15.0))
    out = lab_jobs.start_job("history_fetch", {}, ib=mock_ib, loop=bg_loop)
    assert _wait_terminal(out["job_id"])["state"] == "done"
    assert seen[1]["since"] is None and seen[1]["until"] is None


def test_history_fetch_fills_the_store_and_reports_counts(bg_loop, mock_ib, no_sleep):
    mock_ib.historical_bars_responder = _responder()
    out = lab_jobs.start_job("history_fetch", {"since": "2026-07-01", "until": "2026-07-02"},
                             ib=mock_ib, loop=bg_loop)
    assert _wait_terminal(out["job_id"])["state"] == "done"
    assert lab_jobs.get_result(out["job_id"]) == {"SPX": 2, "VIX1D": 2, "VIX": 2}
    assert history.trading_days(JUL1, JUL2) == [JUL1, JUL2]
    assert history.coverage()["usable"] == 2


def test_history_fetch_requests_wait_on_the_data_lane_pacer(bg_loop, mock_ib, no_sleep):
    class CountingPacer:
        acquired = 0

        async def acquire(self, n=1):
            self.acquired += n
            return 0.0

    mock_ib.pacer = CountingPacer()
    mock_ib.historical_bars_responder = _responder()
    out = lab_jobs.start_job("history_fetch", {"since": "2026-07-01", "until": "2026-07-01"},
                             ib=mock_ib, loop=bg_loop)
    assert _wait_terminal(out["job_id"])["state"] == "done"
    requests = [c for c in mock_ib.call_log if c["method"] == "req_historical_bars"]
    assert requests and mock_ib.pacer.acquired == len(requests)


def test_history_fetch_does_not_stall_the_app_loop(bg_loop, mock_ib, no_sleep, monkeypatch):
    """The Lab fetch runs on the app's event loop, the one that acks orders. Each merge reads
    and rewrites a whole year file, so it must run in a worker thread: a ticker on the same
    loop keeps ticking while a deliberately slow merge is under way."""
    mock_ib.historical_bars_responder = _responder()
    out = lab_jobs.start_job("history_fetch", {"since": "2026-07-01", "until": "2026-07-01"},
                             ib=mock_ib, loop=bg_loop)                 # a warm-up day, unmeasured
    assert _wait_terminal(out["job_id"])["state"] == "done"
    real = history._merge

    def slow(*args, **kwargs):
        time.sleep(0.25)
        return real(*args, **kwargs)

    monkeypatch.setattr(history, "_merge", slow)
    gaps, stop = [], threading.Event()

    async def ticker():
        last = time.perf_counter()
        while not stop.is_set():
            await asyncio.sleep(0.005)
            now = time.perf_counter()
            gaps.append(now - last)
            last = now

    watcher = asyncio.run_coroutine_threadsafe(ticker(), bg_loop)
    time.sleep(0.05)
    out = lab_jobs.start_job("history_fetch", {"since": "2026-07-02", "until": "2026-07-02"},
                             ib=mock_ib, loop=bg_loop)
    status = _wait_terminal(out["job_id"])
    stop.set()
    watcher.result(5)
    assert status["state"] == "done"
    assert lab_jobs.get_result(out["job_id"]) == {"SPX": 1, "VIX1D": 1, "VIX": 1}
    assert max(gaps) < 0.1, f"the app loop stalled for {max(gaps):.2f} s during the fetch"


def test_history_fetch_ib_refusal_is_the_job_error(bg_loop, mock_ib, no_sleep):
    mock_ib.historical_bars_responder = _responder({"VIX1D": (10197, "invented: competing session")})
    out = lab_jobs.start_job("history_fetch", {"since": "2026-07-01", "until": "2026-07-02"},
                             ib=mock_ib, loop=bg_loop)
    status = _wait_terminal(out["job_id"])
    assert status["state"] == "error"
    assert "10197" in status["message"] and "rerun it later" in status["message"]
    assert "SPX 2" in status["message"] and "VIX1D 0" in status["message"]
    assert history.trading_days(JUL1, JUL2) == [JUL1, JUL2]  # what was written stays


def test_history_fetch_is_refused_while_another_writer_holds_the_store(bg_loop, mock_ib, no_sleep):
    mock_ib.historical_bars_responder = _responder()
    with history_lock.history_lock(history.HISTORY_DIR, owner="someone else"):
        out = lab_jobs.start_job("history_fetch", {"since": "2026-07-01", "until": "2026-07-01"},
                                 ib=mock_ib, loop=bg_loop)
        status = _wait_terminal(out["job_id"])
    assert status["state"] == "error" and status["message"] == history_lock.MESSAGE
    assert [c for c in mock_ib.call_log if c["method"] == "req_historical_bars"] == []


def test_expected_refusals_are_logged_without_a_traceback(bg_loop, mock_ib, mock_ib_disconnected,
                                                          caplog):
    """IB down, a bad date and a busy store are ordinary refusals, not crashes: each leaves
    one WARNING line and no traceback, and nothing at ERROR."""
    caplog.set_level(logging.DEBUG)
    out = lab_jobs.start_job("history_fetch", {}, ib=mock_ib_disconnected, loop=bg_loop)
    assert _wait_terminal(out["job_id"])["message"] == IB_DOWN
    out = lab_jobs.start_job("history_fetch", {"since": "tomorrow"}, ib=mock_ib, loop=bg_loop)
    assert "since" in _wait_terminal(out["job_id"])["message"]
    with history_lock.history_lock(history.HISTORY_DIR, owner="someone else"):
        out = lab_jobs.start_job("history_fetch", {"since": "2026-07-01", "until": "2026-07-01"},
                                 ib=mock_ib, loop=bg_loop)
        assert _wait_terminal(out["job_id"])["message"] == history_lock.MESSAGE
        job_id = _import_job([_file("a.csv", _csv_text(DAY1).encode())])
        assert _wait_terminal(job_id)["message"] == history_lock.MESSAGE
    records = [r for r in caplog.records if r.name == "spx_trade_desk.sim.lab_jobs"]
    assert len(records) == 4, [r.getMessage() for r in records]
    assert all(r.levelno == logging.WARNING and not r.exc_info for r in records)


def test_history_fetch_cancel(bg_loop, mock_ib, monkeypatch):
    started, finished = threading.Event(), threading.Event()

    async def forever(ib, since, root=None, *, until=None):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            finished.set()

    monkeypatch.setattr(history_fetch, "refresh", forever)
    out = lab_jobs.start_job("history_fetch", {"since": "2026-07-01"}, ib=mock_ib, loop=bg_loop)
    assert started.wait(5), "the fetch never started on the app loop"
    assert lab_jobs.cancel(out["job_id"]) is True
    assert _wait_terminal(out["job_id"])["state"] == "cancelled"
    assert finished.is_set()                  # the coroutine was cancelled, not abandoned
    with pytest.raises(KeyError):             # a cancelled run is not saved
        lab_jobs.load_run(out["job_id"])
    jobs.claim_slot("next")                   # and the heavy-job slot is free the moment it ends
    jobs.release_slot("next")


def test_history_fetch_cancelled_before_its_coroutine_starts_ends_at_once(bg_loop, mock_ib,
                                                                          no_sleep):
    """A cancel waits for the fetch to unwind and release the store lock. If the app loop is
    too busy to even start the fetch there is nothing to unwind, and waiting out the unwind
    time for a coroutine that never ran would only stall the job."""
    mock_ib.historical_bars_responder = _responder()
    bg_loop.call_soon_threadsafe(time.sleep, 1.5)            # the loop is occupied for a while
    out = lab_jobs.start_job("history_fetch", {"since": "2026-07-01", "until": "2026-07-01"},
                             ib=mock_ib, loop=bg_loop)
    time.sleep(0.4)                                          # the job is polling by now
    began = time.time()
    assert lab_jobs.cancel(out["job_id"]) is True
    assert _wait_terminal(out["job_id"])["state"] == "cancelled"
    assert time.time() - began < 1.0, "the cancel waited for a fetch that had not started"

    asyncio.run_coroutine_threadsafe(asyncio.sleep(0), bg_loop).result(10)   # the loop catches up
    assert [c for c in mock_ib.call_log if c["method"] == "req_historical_bars"] == []
    assert not (history.HISTORY_DIR / history_lock.LOCK_NAME).exists()


def test_history_fetch_reports_elapsed_time_while_it_runs(bg_loop, mock_ib, monkeypatch):
    """A long fetch must not look stuck: the bar creeps forward and the message counts up."""
    monkeypatch.setattr(lab_jobs, "_PROGRESS_EVERY_S", 0.05)

    async def slow(ib, since, root=None, *, until=None):
        await asyncio.sleep(0.8)
        return {"SPX": 0, "VIX1D": 0, "VIX": 0}

    monkeypatch.setattr(history_fetch, "refresh", slow)
    out = lab_jobs.start_job("history_fetch", {"since": "2026-07-01"}, ib=mock_ib, loop=bg_loop)
    seen = []
    deadline = time.time() + 10
    while time.time() < deadline:
        status = lab_jobs.get_status(out["job_id"])
        if status["state"] in TERMINAL:
            break
        seen.append((status["progress"], status["message"]))
        time.sleep(0.01)
    assert status["state"] == "done" and status["progress"] == 1.0
    running = sorted({progress for progress, message in seen if "so far" in message})
    assert len(running) >= 3, seen                          # it moved while the fetch was running
    assert 0.0 < running[0] and running[-1] < 0.5          # ... but never claims to be nearly done
    assert all("so far" in message for progress, message in seen if 0.0 < progress < 1.0)


def test_history_fetch_cancel_releases_the_store_lock(bg_loop, mock_ib, no_sleep):
    requested = threading.Event()

    async def hang(contract, **kwargs):
        requested.set()
        try:
            await asyncio.Event().wait()
        finally:
            await asyncio.sleep(0.4)      # a slow unwind: the store lock is held this much longer

    mock_ib.req_historical_bars_paced = hang
    out = lab_jobs.start_job("history_fetch", {"since": "2026-07-01", "until": "2026-07-02"},
                             ib=mock_ib, loop=bg_loop)
    assert requested.wait(5)
    assert (history.HISTORY_DIR / history_lock.LOCK_NAME).exists()   # the fetch holds the store
    lab_jobs.cancel(out["job_id"])
    assert _wait_terminal(out["job_id"])["state"] == "cancelled"
    # The fetch took 0.4 s to unwind, and the job waited for it: by the time the job reports
    # cancelled the lock is released, so an import can start at once.
    assert not (history.HISTORY_DIR / history_lock.LOCK_NAME).exists()
    with history_lock.history_lock(history.HISTORY_DIR, owner="next writer"):
        pass


# ---- GET /api/lab/data -------------------------------------------------------------------

def _build_store(tmp_path, root):
    """Six sessions: three usable, a short one, one without VIX1D and one never fetched."""
    bars = tmp_path / "bars"
    bars.mkdir(exist_ok=True)
    for day in (date(2026, 7, 1), date(2026, 7, 2), date(2026, 7, 9)):
        stamps = _stamps(day)
        _import(bars, root, str(day), stamps, np.full(len(stamps), 4100.0),
                np.full(len(stamps), 15.0))
    short = _stamps(date(2026, 7, 6))[:100]                  # 100 of 390 SPX bars
    _write(bars / "spx_short.csv", short, np.full(len(short), 4100.0))
    history.import_csvs([str(bars / "spx_short.csv")], "SPX", root=root, label="close")
    novix = _stamps(date(2026, 7, 7))                        # SPX only
    _write(bars / "spx_novix.csv", novix, np.full(len(novix), 4100.0))
    history.import_csvs([str(bars / "spx_novix.csv")], "SPX", root=root, label="close")


def test_data_endpoint_lists_excluded_days(api, tmp_path, mock_ib, mock_ib_disconnected):
    _build_store(tmp_path, history.HISTORY_DIR)
    body = api.get("/api/lab/data").json()
    assert body["history"] == {
        "days": 6, "usable": 3, "missing": 1, "first": "2026-07-01", "last": "2026-07-09",
        "excluded": [{"date": "2026-07-06", "reason": "spx bars 100/390"},
                     {"date": "2026-07-07", "reason": "no vix1d"},
                     {"date": "2026-07-08", "reason": "spx bars 0/390"}],
        "series": {"SPX": {"first": "2026-07-01", "last": "2026-07-09", "days": 5},
                   "VIX1D": {"first": "2026-07-01", "last": "2026-07-09", "days": 3},
                   "VIX": {"first": None, "last": None, "days": 0}}}
    assert body["calibration"] == {"present": False}
    assert body["ib_connected"] is False                      # the dashboard has no IB client yet
    api.box["ib"] = mock_ib
    assert api.get("/api/lab/data").json()["ib_connected"] is True
    api.box["ib"] = mock_ib_disconnected
    assert api.get("/api/lab/data").json()["ib_connected"] is False
    assert set(body) == {"history", "calibration", "ib_connected"}


def test_data_endpoint_with_no_history_and_a_moved_store(api, tmp_path, monkeypatch):
    empty = api.get("/api/lab/data").json()["history"]
    assert empty == {"days": 0, "usable": 0, "missing": 0, "first": None, "last": None,
                     "excluded": [],
                     "series": {s: {"first": None, "last": None, "days": 0}
                                for s in ("SPX", "VIX1D", "VIX")}}
    # The store root is resolved on every call, so a moved HISTORY_DIR is followed.
    other = tmp_path / "other_store"
    monkeypatch.setattr(history, "HISTORY_DIR", other)
    _build_store(tmp_path, other)
    assert api.get("/api/lab/data").json()["history"]["days"] == 6
    monkeypatch.setattr(history, "HISTORY_DIR", tmp_path / "history")
    assert api.get("/api/lab/data").json()["history"]["days"] == 0
