# tests/test_lab_routes_jobs.py
"""Lab job routes over HTTP: validation, cross-kind busy, active-job recovery, runs."""
import os
import threading
import time

import pytest
from fastapi.testclient import TestClient

from spx_trade_desk import resources, server
from spx_trade_desk.sim import jobs, lab_jobs
from spx_trade_desk.strategy.models import Strategy

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "SPX_1min_10d.csv")
TERMINAL = ("done", "error", "cancelled")


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setattr(resources, "LAB_RUNS_DIR", tmp_path / "lab_runs")
    lab_jobs.reset()
    jobs.reset_registry()
    from tests.test_sim_engine import _strategy
    jobs._STRATEGY_CACHE["T"] = _strategy()
    yield TestClient(server.app)
    lab_jobs.reset()
    jobs.reset_registry()


def _mc_body():
    return {"strategy_name": "T", "source": "csv", "csv_path": FIXTURE, "n_paths": 10}


def _poll(client, job_id, timeout=10.0):
    deadline = time.time() + timeout
    body = None
    while time.time() < deadline:
        body = client.get(f"/api/lab/jobs/{job_id}").json()
        if body["state"] in TERMINAL:
            return body
        time.sleep(0.02)
    raise AssertionError(f"lab job never finished: {body}")


def _poll_sim(client, job_id, timeout=10.0):
    deadline = time.time() + timeout
    body = None
    while time.time() < deadline:
        body = client.get(f"/api/sim/status/{job_id}").json()
        if body["state"] in TERMINAL:
            return body
        time.sleep(0.02)
    raise AssertionError(f"sim job never finished: {body}")


def _wait_slot_free(timeout=5.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            jobs.claim_slot("probe")
        except RuntimeError:
            time.sleep(0.01)
        else:
            jobs.release_slot("probe")
            return
    raise AssertionError("the shared job slot was never released")


def test_unknown_kind_and_bad_params_400(client):
    lab_jobs.register("echo", lambda params, ctx: params)
    r = client.post("/api/lab/jobs", json={"kind": "nope", "params": {}})
    assert r.status_code == 400 and "nope" in r.json()["detail"]
    r = client.post("/api/lab/jobs", json={"kind": "echo", "params": [1, 2]})
    assert r.status_code == 400 and "params" in r.json()["detail"]
    r = client.post("/api/lab/jobs", json={"kind": ["replay"], "params": {}})
    assert r.status_code == 400 and "unknown job kind" in r.json()["detail"]
    assert client.post("/api/lab/jobs", json={"params": {}}).status_code == 400
    assert client.get("/api/lab/jobs/unknown").status_code == 404
    assert client.get("/api/lab/jobs/unknown/result").status_code == 404
    assert client.post("/api/lab/jobs/unknown/cancel").json() == {"cancelled": False}

    # The happy path: a job runs, its status carries the kind, and the result is served.
    r = client.post("/api/lab/jobs", json={"kind": "echo", "params": {"x": 1}})
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    body = _poll(client, job_id)
    assert body["state"] == "done" and body["kind"] == "echo"
    assert client.get(f"/api/lab/jobs/{job_id}/result").json() == {"x": 1}


def test_busy_across_kinds(client, monkeypatch):
    started, release = threading.Event(), threading.Event()

    def slow(params, ctx):
        started.set()
        release.wait(10)
        return {}

    lab_jobs.register("slowkind", slow)
    r1 = client.post("/api/lab/jobs", json={"kind": "slowkind", "params": {}})
    assert r1.status_code == 200
    job_id = r1.json()["job_id"]
    assert started.wait(5), "lab job never started"

    # /api/sim/run already maps RuntimeError to 409; the message names the running kind.
    r2 = client.post("/api/sim/run", json=_mc_body())
    assert r2.status_code == 409
    assert "slowkind" in r2.json()["detail"]

    assert client.post(f"/api/lab/jobs/{job_id}/cancel").json() == {"cancelled": True}
    release.set()
    assert _poll(client, job_id)["state"] == "cancelled"
    _wait_slot_free()

    # The reverse: a Monte Carlo job blocks a lab job, and names the simulation.
    mc_started, mc_release = threading.Event(), threading.Event()

    def mc_slow(cfg, bars, cb, spot0, cancel_check=None, **kw):
        mc_started.set()
        mc_release.wait(10)
        return {"meta": {"strategy": cfg.strategy_name}, "cells": []}

    monkeypatch.setattr(jobs, "execute_pipeline", mc_slow)
    r3 = client.post("/api/sim/run", json=_mc_body())
    assert r3.status_code == 200
    mc_id = r3.json()["job_id"]
    assert mc_started.wait(10), "Monte Carlo job never started"
    r4 = client.post("/api/lab/jobs", json={"kind": "slowkind", "params": {}})
    assert r4.status_code == 409
    assert "simulation" in r4.json()["detail"]

    assert client.post(f"/api/sim/cancel/{mc_id}").json()["cancelled"] is True
    mc_release.set()
    assert _poll_sim(client, mc_id)["state"] == "cancelled"


def test_active_job_recoverable_after_reload(client):
    started, release = threading.Event(), threading.Event()

    def slow(params, ctx):
        ctx.progress(0.1, "warming up")
        started.set()
        release.wait(10)
        return {"ok": True}

    lab_jobs.register("slowkind", slow)
    r = client.post("/api/lab/jobs", json={"kind": "slowkind", "params": {}})
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    assert started.wait(5)

    # A reloaded page asks for the active job and gets it back.
    active = client.get("/api/lab/jobs/active").json()
    assert active["job_id"] == job_id
    assert active["kind"] == "slowkind"
    assert active["state"] in ("queued", "running")
    assert active["progress"] == pytest.approx(0.1)
    # A running job has no result yet: /result is 409, not 200 with a half-built payload.
    rr = client.get(f"/api/lab/jobs/{job_id}/result")
    assert rr.status_code == 409 and rr.json()["detail"] == "job not finished"

    release.set()
    assert _poll(client, job_id)["state"] == "done"
    assert client.get(f"/api/lab/jobs/{job_id}/result").json() == {"ok": True}
    assert client.get("/api/lab/jobs/active").json() is None


def test_runs_routes_list_and_reload(client):
    strategy = Strategy(name="MyStrategy", direction="bull_put", conditions=[]).to_dict()
    lab_jobs.register("echo", lambda params, ctx: {"holdout": {"active": False}, "n": 1})
    r = client.post("/api/lab/jobs", json={"kind": "echo", "params": {"strategy": strategy}})
    assert r.status_code == 200
    job_id = r.json()["job_id"]
    assert _poll(client, job_id)["state"] == "done"

    listing = client.get("/api/lab/runs").json()["runs"]
    assert listing[0]["run_id"] == job_id
    assert listing[0]["strategy_name"] == "MyStrategy"
    assert listing[0]["holdout_active"] is False
    stored = client.get(f"/api/lab/runs/{job_id}").json()
    assert stored["run_id"] == job_id and stored["result"]["n"] == 1
    assert client.get("/api/lab/runs/bad.id").status_code == 404
    assert client.get("/api/lab/runs/unknown").status_code == 404


def test_result_route_says_why_there_is_no_result(client):
    def boom(params, ctx):
        raise ValueError("MyStrategy needs at least one condition")

    lab_jobs.register("boom", boom)
    job_id = client.post("/api/lab/jobs", json={"kind": "boom", "params": {}}).json()["job_id"]
    assert _poll(client, job_id)["state"] == "error"
    r = client.get(f"/api/lab/jobs/{job_id}/result")
    assert r.status_code == 409
    assert r.json()["detail"] == "job failed: MyStrategy needs at least one condition"

    started = threading.Event()

    def waits(params, ctx):
        started.set()
        deadline = time.time() + 10
        while not ctx.cancelled() and time.time() < deadline:
            time.sleep(0.01)
        return {"partial": True}

    lab_jobs.register("waits", waits)
    job_id = client.post("/api/lab/jobs", json={"kind": "waits", "params": {}}).json()["job_id"]
    assert started.wait(5)
    r = client.get(f"/api/lab/jobs/{job_id}/result")
    assert r.status_code == 409 and r.json()["detail"] == "job not finished"
    assert client.post(f"/api/lab/jobs/{job_id}/cancel").json() == {"cancelled": True}
    assert _poll(client, job_id)["state"] == "cancelled"
    r = client.get(f"/api/lab/jobs/{job_id}/result")
    assert r.status_code == 409 and r.json()["detail"] == "job cancelled"


def test_result_route_serves_the_scrubbed_result_when_done(client):
    import numpy as np

    lab_jobs.register("scrubbed", lambda params, ctx: {"n": np.int64(2), "x": float("nan")})
    job_id = client.post("/api/lab/jobs", json={"kind": "scrubbed", "params": {}}).json()["job_id"]
    assert _poll(client, job_id)["state"] == "done"
    r = client.get(f"/api/lab/jobs/{job_id}/result")
    assert r.status_code == 200 and r.json() == {"n": 2, "x": None}


def test_the_next_job_starts_the_moment_one_is_done(client):
    """Done implies the shared slot is free, so a UI that starts the next job on seeing done
    is never answered 409."""
    lab_jobs.register("quick_chain", lambda params, ctx: {"n": 1})
    for _ in range(8):
        r = client.post("/api/lab/jobs", json={"kind": "quick_chain", "params": {}})
        assert r.status_code == 200, r.json()
        assert _poll(client, r.json()["job_id"])["state"] == "done"
