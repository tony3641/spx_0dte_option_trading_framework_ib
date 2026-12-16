# tests/test_lab_costs_jobs.py
"""The Lab's fill-calibration and validation jobs, the report and calibration routes, and
the transient statement uploads (invented data only).

The statement is the invented activity statement in ``tests/ledger_activity_fixture.py`` and
the history store is built from made-up bars in a tmp dir; nothing here reads the developer's
history store, chain library or fill calibration.
"""
import json
import logging
import math
import tempfile
import time
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from spx_trade_desk import resources
from spx_trade_desk.sim import fillcal, history, jobs, lab_jobs, replay_report
from spx_trade_desk.web import lab_routes, uploads
from tests.ledger_activity_fixture import ACCOUNT, write_activity_statement
from tests.test_lab_uploads import _file
from tests.test_sim_replay_validate import _cal, _statement_store

TERMINAL = ("done", "error", "cancelled")
NO_CALIBRATION = ("no fill calibration: run 'python -m spx_trade_desk.sim.fillcal build "
                  "--statement ...' first")
FILLCAL_KEYS = {"commission_open", "commission_close", "slippage_ticks", "months_fit",
                "months_held_out"}


@pytest.fixture(scope="module")
def store_root(tmp_path_factory):
    return _statement_store(tmp_path_factory.mktemp("costs_store"))


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path, store_root):
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(scratch))
    monkeypatch.setattr(resources, "LAB_RUNS_DIR", tmp_path / "lab_runs")
    monkeypatch.setattr(resources, "REPORT_OUTPUT_DIR", tmp_path / "reports")
    monkeypatch.setattr(history, "HISTORY_DIR", store_root)
    monkeypatch.setattr(fillcal, "FILL_CALIBRATION_PATH",
                        tmp_path / "cal" / "fill_calibration.json")
    uploads.reset()
    lab_jobs.reset()
    jobs.reset_registry()
    yield
    uploads.reset()
    lab_jobs.reset()
    jobs.reset_registry()


@pytest.fixture()
def api():
    app = FastAPI()
    app.include_router(lab_routes.make_router(
        lambda: SimpleNamespace(strategies={}), lambda: None, lambda: None))
    with TestClient(app) as client:
        yield client


def _wait_terminal(job_id, timeout=30.0):
    deadline = time.time() + timeout
    status = None
    while time.time() < deadline:
        status = lab_jobs.get_status(job_id)
        if status["state"] in TERMINAL:
            return status
        time.sleep(0.01)
    raise AssertionError(f"job never finished: {status}")


def _statement(tmp_path):
    directory = tmp_path / "private"
    directory.mkdir(parents=True, exist_ok=True)
    return write_activity_statement(directory)


def _upload_statements(paths):
    files = [_file(p.name, p.read_bytes()) for p in paths]
    upload_id, _ = uploads.store(files, "statements")
    return upload_id


def _no_statement_left(tmp_path):
    assert list(uploads.store_dir().iterdir()) == []
    assert list((tmp_path / "scratch").glob("lab-job-*")) == []


NO_STATEMENT_TRADES = ("No SPXW option spread trades were found in the uploaded files. "
                       "Drop IBKR Activity Statement CSVs with SPXW option trades.")


def _history_csv_upload():
    """A valid CSV that is not an IBKR Activity Statement (no SPXW option trades)."""
    data = b"ts,open,high,low,close\n2030-06-03 09:30:00,100,101,99,100\n"
    upload_id, _ = uploads.store([_file("prices.csv", data)], "statements")
    return upload_id


def _job_records(caplog):
    return [r for r in caplog.records if r.name == lab_jobs.logger.name]


# ---- the fillcal job --------------------------------------------------------------------

def test_fillcal_job_writes_calibration_and_deletes_upload(api, tmp_path):
    stmt = _statement(tmp_path)
    upload_id = _upload_statements([stmt])
    job_id = lab_jobs.start_job("fillcal", {"upload_id": upload_id,
                                            "holdout": "odd-months"})["job_id"]
    status = _wait_terminal(job_id)
    assert status["state"] == "done", status
    result = lab_jobs.get_result(job_id)
    assert set(result) == FILLCAL_KEYS
    assert result["months_fit"] == 1 and result["months_held_out"] == 0
    assert result["commission_open"] == pytest.approx(1.05)
    assert result["commission_close"] == pytest.approx(0.7875)
    assert result["slippage_ticks"] is None or isinstance(result["slippage_ticks"], float)

    cal_path = fillcal.FILL_CALIBRATION_PATH
    assert cal_path.exists()
    cal = fillcal.load_calibration()
    assert cal is not None and cal.provenance["split"] == "odd-months"
    assert cal.provenance["train_months"] == ["2030-06"]
    assert result["commission_open"] == pytest.approx(cal.commission_open)
    assert result["commission_close"] == pytest.approx(cal.commission_close)
    assert result["months_fit"] == len(cal.provenance["train_months"])

    _no_statement_left(tmp_path)
    run = lab_jobs.load_run(job_id)
    assert run["kind"] == "fillcal" and run["params"] == {"holdout": "odd-months"}
    assert "upload_id" not in json.dumps(run)

    # GET /api/lab/data reports the same summary as the job result.
    body = api.get("/api/lab/data").json()
    assert body["calibration"] == {"present": True, **result}
    assert set(body) == {"history", "calibration", "ib_connected"}


def test_fillcal_bad_holdout_is_refused_before_consuming_the_upload(tmp_path):
    stmt = _statement(tmp_path)
    upload_id = _upload_statements([stmt])
    job_id = lab_jobs.start_job("fillcal", {"upload_id": upload_id,
                                            "holdout": "weekly"})["job_id"]
    status = _wait_terminal(job_id)
    assert status["state"] == "error"
    assert status["message"] == "holdout must be one of: odd-months, none"
    assert not fillcal.FILL_CALIBRATION_PATH.exists()
    assert [p.name for p in uploads.store_dir().iterdir()] == [upload_id]   # waits for a retry

    # The corrected job uses the same upload; omitting holdout defaults to odd-months.
    job_id = lab_jobs.start_job("fillcal", {"upload_id": upload_id})["job_id"]
    assert _wait_terminal(job_id)["state"] == "done"
    assert lab_jobs.load_run(job_id)["params"] == {}
    assert fillcal.load_calibration().provenance["split"] == "odd-months"
    _no_statement_left(tmp_path)


# ---- the validate job -------------------------------------------------------------------

def test_validate_job_returns_pills_and_report_name(tmp_path):
    fillcal.save_calibration(_cal(slip=3.0))
    stmt = _statement(tmp_path)
    expected = replay_report.validate([str(stmt)])
    oos_credit = expected["out_of_sample"]["credit"]
    a_oos = expected["out_of_sample"]["stop"]["model_plus_slippage"]
    stop_err = a_oos["median_err"]
    stop_err = None if math.isnan(stop_err) else stop_err

    upload_id = _upload_statements([stmt])
    job_id = lab_jobs.start_job("validate", {"upload_id": upload_id})["job_id"]
    status = _wait_terminal(job_id)
    assert status["state"] == "done", status
    result = lab_jobs.get_result(job_id)
    assert set(result) == {"pills", "report"}
    assert result["report"] == "replay_validation.html" == replay_report.REPORT_NAME

    pills = result["pills"]
    assert set(pills) == {
        "tries", "tries_in_sample", "tries_held_out", "credit_buckets_passing",
        "credit_buckets_held_out", "stop_error_held_out", "stop_error_held_out_n",
        "stop_error_pass", "slippage_ticks", "stress_beta", "stress_gamma"}
    assert pills["tries"] == expected["meta"]["tries"] > 0
    assert pills["tries_in_sample"] == expected["meta"]["tries_by_sample"]["in_sample"]
    assert pills["tries_held_out"] == expected["meta"]["tries_by_sample"]["out_of_sample"]
    assert pills["tries"] == pills["tries_in_sample"] + pills["tries_held_out"]
    assert pills["credit_buckets_passing"] == sum(1 for b in oos_credit.values() if b["pass"])
    assert pills["credit_buckets_held_out"] == len(oos_credit)
    assert pills["stop_error_held_out"] == stop_err
    assert pills["stop_error_held_out_n"] == a_oos["n"]
    assert pills["stop_error_pass"] is bool(a_oos["pass"])
    assert pills["slippage_ticks"] == pytest.approx(3.0)
    assert pills["stress_beta"] == pytest.approx(0.0)
    assert pills["stress_gamma"] == pytest.approx(0.0)
    json.dumps(result)                                  # JSON-safe: no NaN

    report = resources.REPORT_OUTPUT_DIR / "replay_validation.html"
    assert report.is_file()
    assert "<html" in report.read_text(encoding="utf-8").lower()
    _no_statement_left(tmp_path)
    run = lab_jobs.load_run(job_id)
    assert run["kind"] == "validate" and run["params"] == {}
    assert "upload_id" not in json.dumps(run)


def test_validate_without_calibration_plain_error(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    with pytest.raises(ValueError) as err:
        replay_report.validate([])
    assert str(err.value) == NO_CALIBRATION            # the job's refusal is the same sentence
    stmt = _statement(tmp_path)
    upload_id = _upload_statements([stmt])
    assert not fillcal.FILL_CALIBRATION_PATH.exists()
    job_id = lab_jobs.start_job("validate", {"upload_id": upload_id})["job_id"]
    status = _wait_terminal(job_id)
    assert status["state"] == "error"
    assert status["message"] == NO_CALIBRATION
    with pytest.raises(KeyError):
        lab_jobs.load_run(job_id)                        # an error run is not saved
    # Refused before the upload was touched, so it waits for a retry after fillcal runs.
    assert [p.name for p in uploads.store_dir().iterdir()] == [upload_id]
    assert list((tmp_path / "scratch").glob("lab-job-*")) == []
    assert not (resources.REPORT_OUTPUT_DIR / "replay_validation.html").exists()
    records = [r for r in caplog.records if r.name == "spx_trade_desk.sim.lab_jobs"]
    assert len(records) == 1
    assert records[0].levelno == logging.WARNING and not records[0].exc_info
    assert NO_CALIBRATION in records[0].getMessage()
    assert "activity_statement" not in caplog.text


def test_uploads_gone_after_failure(tmp_path, caplog):
    fillcal.save_calibration(_cal())                     # so validate reaches the statement
    caplog.set_level(logging.DEBUG)
    corrupt = b"x" * 200_000                             # a CSV that fails to parse (field limit)
    for kind in ("fillcal", "validate"):
        upload_id, _ = uploads.store([_file(f"broken_{kind}.csv", corrupt)], "statements")
        job_id = lab_jobs.start_job(kind, {"upload_id": upload_id})["job_id"]
        status = _wait_terminal(job_id)
        assert status["state"] == "error", (kind, status)
        assert status["message"] == f"{kind} failed (Error)"
        assert list(uploads.store_dir().iterdir()) == []
        assert list((tmp_path / "scratch").glob("lab-job-*")) == []
    for name in ("broken_fillcal.csv", "broken_validate.csv", "broken_fillcal",
                 "broken_validate"):
        assert name not in caplog.text
    job_records = [r for r in caplog.records if r.name == "spx_trade_desk.sim.lab_jobs"]
    assert len(job_records) == 2
    assert all(r.levelno == logging.ERROR and not r.exc_info for r in job_records)


# ---- wrong-type statements and cancel ---------------------------------------------------

def test_wrong_type_statement_csv_is_refused_without_writing(tmp_path, caplog):
    """A history CSV has no SPXW spread trades: both jobs refuse it with a plain message
    instead of fitting a no-sample calibration or writing an empty report."""
    report = resources.REPORT_OUTPUT_DIR / replay_report.REPORT_NAME
    # fillcal with no stored calibration: refused, nothing written.
    caplog.set_level(logging.DEBUG, logger=lab_jobs.logger.name)
    upload_id = _history_csv_upload()
    job_id = lab_jobs.start_job("fillcal", {"upload_id": upload_id})["job_id"]
    status = _wait_terminal(job_id)
    assert status["state"] == "error"
    assert status["message"] == NO_STATEMENT_TRADES
    assert not fillcal.FILL_CALIBRATION_PATH.exists()
    assert not report.exists()
    _no_statement_left(tmp_path)
    records = _job_records(caplog)
    assert [r.levelno for r in records] == [logging.WARNING]
    assert records[0].exc_info is None and NO_STATEMENT_TRADES in records[0].getMessage()
    with pytest.raises(KeyError):
        lab_jobs.load_run(job_id)

    # With an earlier calibration stored: fillcal leaves it untouched, validate writes no report.
    fillcal.save_calibration(_cal(slip=3.0))
    old_bytes = fillcal.FILL_CALIBRATION_PATH.read_bytes()
    caplog.clear()
    upload_id = _history_csv_upload()
    job_id = lab_jobs.start_job("fillcal", {"upload_id": upload_id,
                                            "holdout": "none"})["job_id"]
    status = _wait_terminal(job_id)
    assert status["state"] == "error" and status["message"] == NO_STATEMENT_TRADES
    assert fillcal.FILL_CALIBRATION_PATH.read_bytes() == old_bytes
    _no_statement_left(tmp_path)
    records = _job_records(caplog)
    assert [r.levelno for r in records] == [logging.WARNING]
    assert records[0].exc_info is None

    caplog.clear()
    upload_id = _history_csv_upload()
    job_id = lab_jobs.start_job("validate", {"upload_id": upload_id})["job_id"]
    status = _wait_terminal(job_id)
    assert status["state"] == "error"
    assert status["message"] == NO_STATEMENT_TRADES
    assert not status["message"].startswith("validate failed")
    assert not report.exists()
    assert fillcal.FILL_CALIBRATION_PATH.read_bytes() == old_bytes
    _no_statement_left(tmp_path)
    records = _job_records(caplog)
    assert [r.levelno for r in records] == [logging.WARNING]
    assert records[0].exc_info is None and NO_STATEMENT_TRADES in records[0].getMessage()
    with pytest.raises(KeyError):
        lab_jobs.load_run(job_id)

    # An earlier report is left untouched as well.
    report.parent.mkdir(parents=True, exist_ok=True)
    report.write_text("earlier report", encoding="utf-8")
    upload_id = _history_csv_upload()
    job_id = lab_jobs.start_job("validate", {"upload_id": upload_id})["job_id"]
    assert _wait_terminal(job_id)["message"] == NO_STATEMENT_TRADES
    assert report.read_text(encoding="utf-8") == "earlier report"
    _no_statement_left(tmp_path)


def test_fillcal_cancel_during_fit_keeps_the_stored_calibration(tmp_path, monkeypatch):
    fillcal.save_calibration(_cal(slip=3.0))
    old_bytes = fillcal.FILL_CALIBRATION_PATH.read_bytes()
    stmt = _statement(tmp_path)
    real_build = fillcal.build

    def build_then_cancel(*args, **kwargs):
        cal = real_build(*args, **kwargs)
        lab_jobs.cancel(lab_jobs.active_job()["job_id"])
        return cal

    monkeypatch.setattr(fillcal, "build", build_then_cancel)
    upload_id = _upload_statements([stmt])
    job_id = lab_jobs.start_job("fillcal", {"upload_id": upload_id})["job_id"]
    status = _wait_terminal(job_id)
    assert status["state"] == "cancelled"
    assert fillcal.FILL_CALIBRATION_PATH.read_bytes() == old_bytes
    _no_statement_left(tmp_path)
    with pytest.raises(KeyError):
        lab_jobs.load_run(job_id)


@pytest.mark.parametrize("existing", [None, "earlier report"])
def test_validate_cancel_during_validation_writes_no_report(tmp_path, monkeypatch, existing):
    fillcal.save_calibration(_cal())
    report = resources.REPORT_OUTPUT_DIR / replay_report.REPORT_NAME
    if existing is not None:
        report.parent.mkdir(parents=True, exist_ok=True)
        report.write_text(existing, encoding="utf-8")
    stmt = _statement(tmp_path)
    real_validate = replay_report.validate

    def validate_then_cancel(*args, **kwargs):
        result = real_validate(*args, **kwargs)
        lab_jobs.cancel(lab_jobs.active_job()["job_id"])
        return result

    monkeypatch.setattr(replay_report, "validate", validate_then_cancel)
    upload_id = _upload_statements([stmt])
    job_id = lab_jobs.start_job("validate", {"upload_id": upload_id})["job_id"]
    status = _wait_terminal(job_id)
    assert status["state"] == "cancelled"
    if existing is None:
        assert not report.exists()
    else:
        assert report.read_text(encoding="utf-8") == existing
    _no_statement_left(tmp_path)
    with pytest.raises(KeyError):
        lab_jobs.load_run(job_id)


# ---- the routes -------------------------------------------------------------------------

def test_report_endpoint_rejects_traversal_and_other_extensions(api, tmp_path):
    out_dir = resources.REPORT_OUTPUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "replay_validation.html").write_text("<html><body>report ok</body></html>",
                                                    encoding="utf-8")
    (out_dir / "notes.txt").write_text("not a report", encoding="utf-8")
    (out_dir / "sub").mkdir()
    (out_dir / "sub" / "nested.html").write_text("<html>nested</html>", encoding="utf-8")
    (out_dir / "folder.html").mkdir()
    (tmp_path / "secret.html").write_text("<html>SECRET</html>", encoding="utf-8")

    ok = api.get("/api/lab/reports/replay_validation.html")
    assert ok.status_code == 200
    assert ok.headers["content-type"].startswith("text/html")
    assert "report ok" in ok.text

    bad = [
        "/api/lab/reports/notes.txt",
        "/api/lab/reports/missing.html",
        "/api/lab/reports/secret.html",                      # exists, but outside the dir
        "/api/lab/reports/sub%2Fnested.html",
        "/api/lab/reports/sub/nested.html",
        "/api/lab/reports/..%2Fsecret.html",
        "/api/lab/reports/%2e%2e%2fsecret.html",
        "/api/lab/reports/%2e%2e%5csecret.html",
        "/api/lab/reports/folder.html",                      # a directory, not a file
        "/api/lab/reports/replay_validation.html%0A",        # the regex is a full match
        "/api/lab/reports/replay_validation.HTML",           # lowercase extension only
        "/api/lab/reports/no-extension",
    ]
    for path in bad:
        r = api.get(path)
        assert r.status_code == 404, (path, r.status_code, r.text)
        assert "SECRET" not in r.text and "report ok" not in r.text


def test_delete_calibration(api):
    cal_path = fillcal.FILL_CALIBRATION_PATH
    assert api.delete("/api/lab/calibration").json() == {"removed": False}
    assert api.get("/api/lab/data").json()["calibration"] == {"present": False}

    cal = _cal(slip=2.5)
    cal.commission_open, cal.commission_close = 0.52, 0.61
    cal.provenance.update(train_months=["2030-06"], holdout_months=["2030-05"])
    fillcal.save_calibration(cal)
    assert cal_path.exists()
    body = api.get("/api/lab/data").json()
    assert body["calibration"] == {
        "present": True, "commission_open": 0.52, "commission_close": 0.61,
        "slippage_ticks": 2.5, "months_fit": 1, "months_held_out": 1}
    assert set(body) == {"history", "calibration", "ib_connected"}

    assert api.delete("/api/lab/calibration").json() == {"removed": True}
    assert not cal_path.exists()
    assert api.get("/api/lab/data").json()["calibration"] == {"present": False}
    assert api.delete("/api/lab/calibration").json() == {"removed": False}   # idempotent

    # A calibration without samples reports nulls, never NaN.
    cal.commission_open = math.nan
    cal.slippage_ticks = {"median": math.nan, "p25": math.nan, "p75": math.nan,
                          "p90": math.nan, "n": 0}
    fillcal.save_calibration(cal)
    c = api.get("/api/lab/data").json()["calibration"]
    assert c["present"] is True
    assert c["commission_open"] is None and c["slippage_ticks"] is None


# ---- privacy ----------------------------------------------------------------------------

def test_no_statement_text_in_persisted_run_or_logs(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)
    stmt = _statement(tmp_path)
    secrets = ["activity_statement", ACCOUNT, "12345", "SPXW", "5000 P", "4950 P", "ACME",
               "2030-06-03", "2030-06-04", "13:30:15", "1,411.05"]

    upload_id = _upload_statements([stmt])
    job_id = lab_jobs.start_job("fillcal", {"upload_id": upload_id})["job_id"]
    assert _wait_terminal(job_id)["state"] == "done"
    upload_id = _upload_statements([stmt])
    job_id = lab_jobs.start_job("validate", {"upload_id": upload_id})["job_id"]
    assert _wait_terminal(job_id)["state"] == "done"

    files = sorted(resources.LAB_RUNS_DIR.glob("*.json"))
    assert len(files) == 2
    stored = "\n".join(p.read_text(encoding="utf-8") for p in files)
    logged = caplog.text
    for secret in secrets:
        assert secret not in stored, secret
        assert secret not in logged, secret
    for token in ("upload_id", str(tmp_path), "lab-job-", "activity_statement"):
        assert token not in stored, token
