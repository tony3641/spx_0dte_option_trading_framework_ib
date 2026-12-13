# tests/test_lab_data_jobs.py
"""Lab data status and the history_import / history_fetch job kinds (invented data only).

Every bar is made up and lives in ``tmp_path``; the IB client is the repo's MockIBClient or a
tiny fake, so nothing here talks to TWS or reads the developer's history store.
"""
import asyncio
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
    cases = [({"series": "VIX"}, "SPX or VIX1D"), ({"series": None}, "SPX or VIX1D"),
             ({"label": "middle"}, "open or close")]
    for override, message in cases:
        job_id = _import_job([_file("a.csv", _csv_text(DAY1).encode())], **override)
        status = _wait_terminal(job_id)
        assert status["state"] == "error" and message in status["message"], override
        assert list(uploads.store_dir().iterdir()) == []    # the upload is consumed anyway
    assert history.trading_days(DAY1, DAY1) == []


def test_history_import_is_refused_while_another_writer_holds_the_store():
    upload_files = [_file("a.csv", _csv_text(DAY1).encode())]
    with history_lock.history_lock(history.HISTORY_DIR, owner="someone else"):
        job_id = _import_job(upload_files)
        status = _wait_terminal(job_id)
    assert status["state"] == "error"
    assert status["message"] == history_lock.MESSAGE
    assert list(uploads.store_dir().iterdir()) == []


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
    assert _wait_terminal(job_id)["state"] == "cancelled"
    assert calls == ["SPX"]                                  # the second file never ran
    assert history.trading_days(DAY1, DAY2) == [DAY1]        # what was written stays
    assert list(uploads.store_dir().iterdir()) == []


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
                     {"date": "2026-07-08", "reason": "spx bars 0/390"}]}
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
                     "excluded": []}
    # The store root is resolved on every call, so a moved HISTORY_DIR is followed.
    other = tmp_path / "other_store"
    monkeypatch.setattr(history, "HISTORY_DIR", other)
    _build_store(tmp_path, other)
    assert api.get("/api/lab/data").json()["history"]["days"] == 6
    monkeypatch.setattr(history, "HISTORY_DIR", tmp_path / "history")
    assert api.get("/api/lab/data").json()["history"]["days"] == 0
