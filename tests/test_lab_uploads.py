# tests/test_lab_uploads.py
"""Lab uploads: hostile names, type and size limits, the 30-minute temp store, the upload
route, and cleanup after a job (invented data only; no real statement or history file)."""
import io
import logging
import re
import tempfile
import time
from datetime import date
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, UploadFile
from fastapi.testclient import TestClient

from spx_trade_desk import resources
from spx_trade_desk.sim import history, jobs, lab_jobs
from spx_trade_desk.web import lab_routes, uploads
from tests.test_sim_replay_validate import _stamps

TERMINAL = ("done", "error", "cancelled")
DAY = date(2026, 7, 1)
HEADER = "ts,open,high,low,close"


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))      # the upload store and job dirs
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


def _file(name, data=b"ts,open,high,low,close\n1,2,3,4,5\n"):
    return UploadFile(io.BytesIO(data), filename=name)


def _csv_text(day=DAY, base=4000.0):
    """One session of invented 1-minute bars stamped at the bar close (09:31..16:00)."""
    rows = [HEADER]
    for i, s in enumerate(_stamps(day)):
        c = base + 0.01 * i
        rows.append(f"{s:%Y-%m-%d %H:%M:%S},{c - 0.05:.2f},{c + 0.1:.2f},{c - 0.1:.2f},{c:.2f}")
    return "\n".join(rows) + "\n"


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


# ---- save_upload -------------------------------------------------------------------------

def test_save_upload_sanitizes_hostile_names(tmp_path):
    dest = tmp_path / "dest"
    cases = [
        ("../../evil.csv", "evil.csv"),
        ("..\\..\\evil.csv", "evil.csv"),
        ("C:\\x\\y.csv", "y.csv"),
        ("/etc/cron.d/evil.csv", "evil.csv"),
        ("my report (final) \u00e9\u00fc \u4e2d\u6587.csv", "my_report__final_______.csv"),
        ("EVIL\x00.csv", "EVIL_.csv"),
        ("UPPER.CSV", "UPPER.CSV"),
    ]
    saved = []
    for raw, want in cases:
        path = uploads.save_upload(_file(raw), dest)
        saved.append(path)
        assert path.parent == dest, raw
        assert re.fullmatch(r"[0-9a-f]{8}_" + re.escape(want), path.name), (raw, path.name)
        assert uploads.display_name(path) == want
        assert path.read_bytes().startswith(b"ts,open")
    assert len(set(saved)) == len(saved)
    # Nothing escaped the destination (the autouse fixture's own scratch dir aside, and no
    # "../.." name reached the parent either); the same hostile name twice does not collide.
    assert sorted(p.name for p in tmp_path.iterdir() if p.name != "scratch") == ["dest"]
    assert not list(tmp_path.parent.glob("*evil*.csv"))
    assert not list(tmp_path.parent.parent.glob("*evil*.csv"))
    first = uploads.save_upload(_file("../../evil.csv"), dest)
    second = uploads.save_upload(_file("../../evil.csv"), dest)
    assert first != second and first.parent == second.parent == dest


@pytest.mark.parametrize("raw", [None, "", "/", "..\\", "\x00"])
def test_a_name_with_no_usable_file_part_is_refused(tmp_path, raw):
    dest = tmp_path / "dest"
    with pytest.raises(ValueError):
        uploads.save_upload(_file(raw), dest)
    assert not dest.exists() or not list(dest.iterdir())


def test_a_very_long_name_is_shortened_and_keeps_its_extension(tmp_path):
    path = uploads.save_upload(_file("a" * 300 + ".csv"), tmp_path / "dest")
    assert path.name.endswith(".csv") and len(path.name) <= 8 + 1 + uploads.MAX_NAME_CHARS


def test_wrong_extension_empty_and_oversize_refused(tmp_path, monkeypatch):
    dest = tmp_path / "dest"
    for name in ("notes.txt", "book.xlsx", "data.csv.exe", "data", ".csv.", "data.csv "):
        with pytest.raises(ValueError, match="csv"):
            uploads.save_upload(_file(name), dest)
    with pytest.raises(ValueError, match="empty"):
        uploads.save_upload(_file("empty.csv", b""), dest)
    with pytest.raises(uploads.UploadTooLarge):
        uploads.save_upload(_file("big.csv", b"a" * 11), dest, max_bytes=10)
    assert uploads.save_upload(_file("edge.csv", b"a" * 10), dest, max_bytes=10).stat().st_size == 10
    # The default limit is 25 MB and is read when the call is made.
    assert uploads.MAX_UPLOAD_BYTES == 25 * 1024 * 1024
    monkeypatch.setattr(uploads, "MAX_UPLOAD_BYTES", 10)
    with pytest.raises(uploads.UploadTooLarge, match="limit"):
        uploads.save_upload(_file("big2.csv", b"a" * 11), dest)
    # A refused file leaves nothing behind: only the accepted one is on disk.
    assert [uploads.display_name(p) for p in dest.iterdir()] == ["edge.csv"]


def test_an_oversize_upload_aborts_at_the_limit_without_reading_the_rest(tmp_path, monkeypatch):
    monkeypatch.setattr(uploads, "_CHUNK", 1024)

    class Endless:                      # an unbounded text stream, produced on demand
        reads = 0

        def read(self, n=-1):
            self.reads += 1
            if self.reads > 50:         # a regression fails here instead of filling the disk
                raise AssertionError("the upload kept reading far past its limit")
            return b"a" * n if n > 0 else b""

    stream = Endless()
    with pytest.raises(uploads.UploadTooLarge):
        uploads.save_upload(UploadFile(stream, filename="huge.csv"), tmp_path / "dest",
                            max_bytes=5000)
    assert stream.reads <= 6            # stopped on the fifth 1 KB chunk, not at the end
    assert list((tmp_path / "dest").iterdir()) == []      # the partial file is removed


def test_binary_content_is_refused(tmp_path):
    with pytest.raises(ValueError, match="text"):
        uploads.save_upload(_file("sheet.csv", b"PK\x03\x04\x00\x00data"), tmp_path / "dest")
    assert list((tmp_path / "dest").iterdir()) == []


# ---- the store ---------------------------------------------------------------------------

def test_store_keeps_uploads_for_thirty_minutes(monkeypatch, tmp_path):
    clock = {"t": 1000.0}
    monkeypatch.setattr(uploads, "_now", lambda: clock["t"])
    upload_id, files = uploads.store([_file("a.csv")], "history")
    assert re.fullmatch(r"[0-9a-f]{32}", upload_id)
    assert files == [{"name": "a.csv", "bytes": len(b"ts,open,high,low,close\n1,2,3,4,5\n")}]
    root = uploads.store_dir()
    assert [p.name for p in root.iterdir()] == [upload_id]

    clock["t"] += uploads.UPLOAD_TTL_S - 1
    assert uploads.purge_expired() == 0 and (root / upload_id).is_dir()
    clock["t"] += 2
    assert uploads.purge_expired() == 1 and not (root / upload_id).exists()
    with pytest.raises(ValueError, match="no longer available"):
        uploads.take(upload_id, "history", tmp_path / "into")


def test_a_new_upload_purges_the_expired_ones(monkeypatch):
    clock = {"t": 1000.0}
    monkeypatch.setattr(uploads, "_now", lambda: clock["t"])
    old_id, _ = uploads.store([_file("a.csv")], "history")
    clock["t"] += uploads.UPLOAD_TTL_S + 1
    new_id, _ = uploads.store([_file("b.csv")], "history")
    assert [p.name for p in uploads.store_dir().iterdir()] == [new_id]
    assert old_id != new_id


def test_take_moves_the_files_out_and_forgets_the_upload(tmp_path):
    upload_id, _ = uploads.store([_file("b.csv"), _file("a.csv")], "history")
    into = tmp_path / "job" / "upload"
    files = uploads.take(upload_id, "history", into)
    assert [uploads.display_name(p) for p in files] == ["a.csv", "b.csv"]    # by name
    assert all(p.parent == into and p.is_file() for p in files)
    assert not (uploads.store_dir() / upload_id).exists()
    with pytest.raises(ValueError, match="no longer available"):              # consumed once
        uploads.take(upload_id, "history", tmp_path / "again")


def test_a_second_taker_is_refused_while_the_first_is_still_moving(tmp_path, monkeypatch):
    """Use-once is decided under the lock, before the files move: two jobs given the same
    upload id cannot both get its files."""
    upload_id, _ = uploads.store([_file("a.csv")], "history")
    real_move, seen = uploads.shutil.move, []

    def move_while_another_job_asks(src, dst):
        try:
            uploads.take(upload_id, "history", tmp_path / "second")
        except ValueError as e:
            seen.append(str(e))
        return real_move(src, dst)

    monkeypatch.setattr(uploads.shutil, "move", move_while_another_job_asks)
    files = uploads.take(upload_id, "history", tmp_path / "first")
    assert len(files) == 1 and files[0].parent == tmp_path / "first"
    assert len(seen) == 1 and "no longer available" in seen[0]
    assert not (tmp_path / "second").exists()


def test_take_checks_the_purpose_and_the_id(tmp_path):
    upload_id, _ = uploads.store([_file("a.csv")], "statements")
    with pytest.raises(ValueError, match="statements"):
        uploads.take(upload_id, "history", tmp_path / "into")
    assert (uploads.store_dir() / upload_id).is_dir()           # still there for its own purpose
    sentinel = uploads.store_dir().parent / "sentinel"
    sentinel.mkdir()
    for bad in ("../sentinel", "sentinel", "z" * 32, "", None, 7, upload_id.upper() + "0"):
        with pytest.raises(ValueError):
            uploads.take(bad, "statements", tmp_path / "into2")
    assert sentinel.is_dir()
    assert len(uploads.take(upload_id, "statements", tmp_path / "into3")) == 1


def test_a_failed_batch_removes_the_whole_upload():
    with pytest.raises(ValueError, match="csv"):
        uploads.store([_file("ok.csv"), _file("notes.txt")], "history")
    assert list(uploads.store_dir().iterdir()) == []
    with pytest.raises(ValueError, match="purpose"):
        uploads.store([_file("ok.csv")], "elsewhere")
    assert list(uploads.store_dir().iterdir()) == []


# ---- the route ---------------------------------------------------------------------------

def test_upload_route_stores_files_and_returns_a_token(api):
    r = api.post("/api/lab/uploads", data={"purpose": "history"},
                 files=[("files", ("../../evil.csv", b"ts,open,high,low,close\n", "text/csv")),
                        ("files", ("b.csv", b"x,y\n1,2\n", "text/csv"))])
    assert r.status_code == 200, r.text
    body = r.json()
    assert set(body) == {"upload_id", "files"}
    assert body["files"] == [{"name": "evil.csv", "bytes": len(b"ts,open,high,low,close\n")},
                             {"name": "b.csv", "bytes": len(b"x,y\n1,2\n")}]
    stored = sorted(p.name for p in (uploads.store_dir() / body["upload_id"]).iterdir())
    assert len(stored) == 2 and all(re.fullmatch(r"[0-9a-f]{8}_(evil|b)\.csv", n) for n in stored)
    ok = api.post("/api/lab/uploads", data={"purpose": "statements"},
                  files=[("files", ("s.csv", b"a,b\n", "text/csv"))])
    assert ok.status_code == 200


def test_upload_route_refusals_leave_nothing_behind(api, monkeypatch):
    good = ("files", ("ok.csv", b"ts,open\n1,2\n", "text/csv"))
    bad = ("files", ("notes.txt", b"hello", "text/plain"))
    r = api.post("/api/lab/uploads", data={"purpose": "history"}, files=[good, bad])
    assert r.status_code == 400 and "csv" in r.json()["detail"]
    r = api.post("/api/lab/uploads", data={"purpose": "elsewhere"}, files=[good])
    assert r.status_code == 400 and "purpose" in r.json()["detail"]
    r = api.post("/api/lab/uploads", data={"purpose": "history"},
                 files=[("files", ("empty.csv", b"", "text/csv"))])
    assert r.status_code == 400 and "empty" in r.json()["detail"]
    monkeypatch.setattr(uploads, "MAX_UPLOAD_BYTES", 5)
    r = api.post("/api/lab/uploads", data={"purpose": "history"},
                 files=[("files", ("big.csv", b"a" * 6, "text/csv"))])
    assert r.status_code == 413 and "limit" in r.json()["detail"]
    assert api.post("/api/lab/uploads", data={"purpose": "history"}).status_code == 422
    assert list(uploads.store_dir().iterdir()) == []         # not even the good file was kept


# ---- cleanup after a job -----------------------------------------------------------------

def test_upload_dir_removed_after_job_success_and_failure(tmp_path):
    scratch = tmp_path / "scratch"

    # Success: the bars are imported and every copy of the upload is gone.
    upload_id, _ = uploads.store([_file("spx.csv", _csv_text().encode())], "history")
    out = lab_jobs.start_job("history_import",
                             {"upload_id": upload_id, "series": "SPX", "label": "close"})
    assert _wait_terminal(out["job_id"])["state"] == "done"
    assert list(uploads.store_dir().iterdir()) == []
    assert list(scratch.rglob("*.csv")) == []                 # nothing left in a job temp dir either

    # Failure: the wrong columns end the job with a plain message, and the upload is still gone.
    upload_id, _ = uploads.store([_file("wrong.csv", b"a,b\n1,2\n")], "history")
    out = lab_jobs.start_job("history_import",
                             {"upload_id": upload_id, "series": "SPX", "label": "close"})
    status = _wait_terminal(out["job_id"])
    assert status["state"] == "error"
    assert "wrong.csv" in status["message"] and "missing column" in status["message"]
    assert list(uploads.store_dir().iterdir()) == []
    assert list(scratch.rglob("*.csv")) == []

    # A job that cannot find its upload fails plainly too (nothing to delete, nothing raised).
    out = lab_jobs.start_job("history_import",
                             {"upload_id": "0" * 32, "series": "SPX", "label": "close"})
    status = _wait_terminal(out["job_id"])
    assert status["state"] == "error" and "no longer available" in status["message"]


def test_nothing_from_an_upload_is_logged(api, caplog):
    caplog.set_level(logging.DEBUG)
    secret_name, secret_cell = "SECRETNAME_ACME", "SECRETCELL"
    body = f"{HEADER}\n{secret_cell},1,2,3,4\n".encode()
    r = api.post("/api/lab/uploads", data={"purpose": "history"},
                 files=[("files", (f"{secret_name}.csv", body, "text/csv"))])
    assert r.status_code == 200
    upload_id = r.json()["upload_id"]
    r = api.post("/api/lab/jobs", json={"kind": "history_import", "params": {
        "upload_id": upload_id, "series": "SPX", "label": "close"}})
    assert r.status_code == 200
    status = _poll(api, r.json()["job_id"])
    assert status["state"] == "error"
    assert secret_name in status["message"]          # the user is told which file failed ...
    logged = caplog.text
    # ... but the log carries only counts: no name, no cell, no upload token.
    assert secret_name not in logged and secret_cell not in logged and upload_id not in logged


def test_an_unexpected_error_on_an_upload_logs_its_type_and_frames_only(api, caplog, monkeypatch):
    """A bug or a disk error while a job reads someone's file can carry the file's path in its
    message; the log gets the exception type and the call frames, never the message."""
    caplog.set_level(logging.DEBUG)
    secret_name = "SECRETNAME_ACME"
    upload_id, _ = uploads.store([_file(f"{secret_name}.csv", _csv_text().encode())], "history")

    reason, where = "Permission denied", f"/tmp/lab-job/upload/{secret_name}.csv"

    def broken(frame, series, root=None, label="open", overwrite=False):
        raise PermissionError(13, reason, where)    # (a frame prints this line, not its values)

    monkeypatch.setattr(history, "import_frame", broken)
    r = api.post("/api/lab/jobs", json={"kind": "history_import", "params": {
        "upload_id": upload_id, "series": "SPX", "label": "close"}})
    assert r.status_code == 200
    status = _poll(api, r.json()["job_id"])
    assert status["state"] == "error"
    assert secret_name in status["message"]                 # the local UI still gets the reason
    logged = caplog.text
    assert secret_name not in logged and upload_id not in logged and "Permission denied" not in logged
    assert "PermissionError" in logged and "history_import" in logged
    assert "_run_history_import" in logged                  # the frames still say where it broke
