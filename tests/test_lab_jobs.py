# tests/test_lab_jobs.py
"""Lab job runner: one slot shared with the Monte Carlo, cancel/error states, progress
bridge and the persisted run files (invented data only)."""
import asyncio
import json
import os
import threading
import time
from types import SimpleNamespace

import numpy as np
import pytest

from spx_trade_desk import resources
from spx_trade_desk.sim import jobs, lab_jobs
from spx_trade_desk.strategy.lab_store import rules_hash
from spx_trade_desk.strategy.models import Strategy

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "SPX_1min_10d.csv")
TERMINAL = ("done", "error", "cancelled")


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path):
    monkeypatch.setattr(resources, "LAB_RUNS_DIR", tmp_path / "lab_runs")
    lab_jobs.reset()
    jobs.reset_registry()
    yield
    lab_jobs.reset()
    jobs.reset_registry()


def _wait_terminal(job_id, timeout=10.0):
    deadline = time.time() + timeout
    status = None
    while time.time() < deadline:
        status = lab_jobs.get_status(job_id)
        if status["state"] in TERMINAL:
            return status
        time.sleep(0.01)
    raise AssertionError(f"job never finished: {status}")


def _wait_slot_free(timeout=5.0):
    """Wait until the shared slot can be claimed. The runner releases it BEFORE the terminal
    state is set (pinned by test_a_terminal_state_means_the_slot_is_free_and_the_tmpdir_is_gone),
    so after a terminal state this returns on the first try; the poll is only a safety net."""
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


def _mc_body():
    return {"strategy_name": "T", "source": "csv", "csv_path": FIXTURE, "n_paths": 10}


def _strategy_dict():
    return Strategy(name="MyStrategy", direction="bull_put", conditions=[]).to_dict()


def test_busy_across_kinds(monkeypatch):
    started, release = threading.Event(), threading.Event()

    def slow(params, ctx):
        started.set()
        release.wait(10)
        return {}

    lab_jobs.register("slowkind", slow)
    first = lab_jobs.start_job("slowkind", {})
    assert started.wait(5), "lab job never started"
    # A lab job holding the slot blocks the Monte Carlo, and the message names the kind.
    with pytest.raises(RuntimeError, match="a slowkind job is already running"):
        jobs.start_run(_mc_body())
    assert lab_jobs.cancel(first["job_id"]) is True
    release.set()
    assert _wait_terminal(first["job_id"])["state"] == "cancelled"
    _wait_slot_free()

    # The reverse: a Monte Carlo job holding the slot blocks a lab job, naming the default kind.
    mc_started, mc_release = threading.Event(), threading.Event()

    def mc_slow(cfg, bars, cb, spot0, cancel_check=None, **kw):
        mc_started.set()
        mc_release.wait(10)
        return {"meta": {"strategy": cfg.strategy_name}, "cells": []}

    monkeypatch.setattr(jobs, "execute_pipeline", mc_slow)
    from tests.test_sim_engine import _strategy
    jobs._STRATEGY_CACHE["T"] = _strategy()
    mc = jobs.start_run(_mc_body())
    assert mc_started.wait(10), "Monte Carlo job never started"
    with pytest.raises(RuntimeError, match="a simulation job is already running"):
        lab_jobs.start_job("slowkind", {})
    jobs.cancel(mc["job_id"])
    mc_release.set()
    deadline = time.time() + 10
    while time.time() < deadline:
        if jobs.get_status(mc["job_id"])["state"] in ("done", "cancelled"):
            break
        time.sleep(0.01)
    assert jobs.get_status(mc["job_id"])["state"] in ("done", "cancelled")


def test_cancel_sets_state_and_releases_slot():
    def stopper(params, ctx):
        deadline = time.time() + 10
        while time.time() < deadline:
            if ctx.cancelled():
                return {"stopped": True}
            time.sleep(0.01)
        raise AssertionError("cancel never observed")

    lab_jobs.register("stopper", stopper)
    out = lab_jobs.start_job("stopper", {})
    assert lab_jobs.cancel(out["job_id"]) is True
    status = _wait_terminal(out["job_id"])
    assert status["state"] == "cancelled"
    assert lab_jobs.active_job() is None
    _wait_slot_free()
    # A cancelled run is not persisted.
    with pytest.raises(KeyError):
        lab_jobs.load_run(out["job_id"])


def test_error_state_carries_message_and_releases_slot():
    def boom(params, ctx):
        raise ValueError("MyStrategy needs at least one condition")

    lab_jobs.register("boom", boom)
    out = lab_jobs.start_job("boom", {})
    status = _wait_terminal(out["job_id"])
    assert status["state"] == "error"
    assert "at least one condition" in status["message"]
    assert lab_jobs.active_job() is None
    _wait_slot_free()
    # An errored run is not persisted.
    with pytest.raises(KeyError):
        lab_jobs.load_run(out["job_id"])


def test_run_persisted_and_pruned_to_50():
    runs_dir = resources.LAB_RUNS_DIR
    runs_dir.mkdir(parents=True)
    for i in range(50):                       # 50 older runs; the finished job makes 51
        seed = {"run_id": f"seed{i}", "kind": "seed",
                "created": f"2020-01-01T00:00:{i:02d}+00:00",
                "params": {}, "strategy_hash": None,
                "holdout_active": False, "result": {}}
        (runs_dir / f"seed{i}.json").write_text(json.dumps(seed), encoding="utf-8")

    def finish(params, ctx):
        ctx.progress(0.5, "halfway")
        return {"holdout": {"active": True}, "count": np.int64(7),
                "ratio": np.float64(0.25), "bad": float("nan")}

    lab_jobs.register("finish", finish)
    strategy = _strategy_dict()
    out = lab_jobs.start_job("finish", {"strategy": strategy, "children": [], "n_paths": 10})
    assert _wait_terminal(out["job_id"])["state"] == "done"

    files = sorted(p.name for p in runs_dir.glob("*.json"))
    assert len(files) == 50
    assert "seed0.json" not in files        # the oldest run was pruned
    assert f"{out['job_id']}.json" in files

    stored = lab_jobs.load_run(out["job_id"])
    assert stored["run_id"] == out["job_id"]
    assert stored["kind"] == "finish"
    assert stored["created"]
    assert stored["strategy_hash"] == rules_hash(Strategy.from_dict(strategy))
    assert stored["holdout_active"] is True
    assert stored["params"]["strategy"]["name"] == "MyStrategy"
    # numpy / NaN scrubbed to plain JSON
    assert stored["result"]["count"] == 7 and isinstance(stored["result"]["count"], int)
    assert stored["result"]["ratio"] == pytest.approx(0.25)
    assert stored["result"]["bad"] is None

    recent = lab_jobs.recent_runs(limit=3)
    assert recent[0]["run_id"] == out["job_id"]
    assert set(recent[0]) == {"run_id", "kind", "created", "strategy_name", "holdout_active",
                              "headline"}
    assert recent[0]["strategy_name"] == "MyStrategy"
    assert recent[0]["headline"] is None             # not a replay or tune run


def test_recent_runs_headline_for_replay_and_tune():
    """The run list adds a plain headline: replay net/days and tune best tuned total,
    None for kinds that are not reloadable or results without usable numbers."""
    runs_dir = resources.LAB_RUNS_DIR
    runs_dir.mkdir(parents=True)

    def write(run_id, kind, created, result):
        record = {"run_id": run_id, "kind": kind, "created": created, "params": {},
                  "strategy_hash": None, "holdout_active": False, "result": result}
        (runs_dir / f"{run_id}.json").write_text(json.dumps(record), encoding="utf-8")

    write("r1", "replay", "2031-03-03T10:00:00+00:00",
          {"summary_all": {"total": 1234.5, "traded": 12}})
    write("t1", "tune", "2031-03-03T09:00:00+00:00", {"variants": [
        {"name": "baseline", "summary": {"total": 10.0}, "summary_tuned": {"total": 8.0}},
        {"name": "v1", "summary": {"total": 50.0}, "summary_tuned": {"total": 44.25}},
        {"name": "v2", "summary": {"total": 30.0}, "summary_tuned": {"total": 12.5}},
    ]})
    write("t2", "tune", "2031-03-03T08:00:00+00:00", {
        "meta": {"seeds": [42, 43, 44]},
        "holdout": {"active": True, "seeds": [42, 43, 44], "ranking_seed": 42,
                    "held_out_seeds": [43, 44]},
        "variants": [
            {"name": "baseline", "seed": 42, "cell": {"stats": {"mean": 1.0}}},
            {"name": "baseline", "seed": 43, "cell": {"stats": {"mean": 99.0}}},
            {"name": "v1", "seed": 42, "cell": {"stats": {"mean": 7.5}}},
            {"name": "v1", "seed": 43, "cell": {"stats": {"mean": 3.0}}},
        ]})
    write("t3", "tune", "2031-03-03T07:00:00+00:00", {"variants": [
        {"name": "only", "summary": {"total": None}}]})
    write("h1", "history_import", "2031-03-03T06:00:00+00:00", {"added": 10})
    write("r2", "replay", "2031-03-03T05:00:00+00:00",
          {"summary_all": {"total": None, "traded": 3}})

    listed = lab_jobs.recent_runs(limit=20)
    assert [r["run_id"] for r in listed] == ["r1", "t1", "t2", "t3", "h1", "r2"]
    headlines = {r["run_id"]: r["headline"] for r in listed}
    assert headlines["r1"] == "net +1234.50 · 12 days"
    assert headlines["t1"] == "best tuned +44.25 · 3 variants"
    assert headlines["t2"] == "best tuned +7.50 · 2 variants"    # ranking seed only, distinct names
    assert headlines["t3"] == "1 variant"                         # no usable total: count only
    assert headlines["h1"] is None
    assert headlines["r2"] is None
    assert json.loads(json.dumps(listed)) == listed               # plain JSON


def test_persisted_run_has_no_upload_paths(monkeypatch, tmp_path):
    job_tmp = tmp_path / "jobtmp"

    def fake_mkdtemp(prefix=None):
        job_tmp.mkdir()
        return str(job_tmp)

    monkeypatch.setattr(lab_jobs.tempfile, "mkdtemp", fake_mkdtemp)
    seen = {}

    def capture(params, ctx):
        seen["tmpdir"] = ctx.tmpdir
        return {"ran": True}

    lab_jobs.register("capture", capture)
    out = lab_jobs.start_job("capture", {
        "upload_id": "UPLOAD-TOP",
        "nested": {"upload_id": "UPLOAD-NESTED", "keep": "yes"},
        "csv_path": str(job_tmp / "upload.csv"),
        "other_path": "keep.csv",
        "strategy": _strategy_dict(),
        "children": [],
    })
    assert _wait_terminal(out["job_id"])["state"] == "done"
    assert seen["tmpdir"] == job_tmp
    deadline = time.time() + 5                # removed in the runner thread's finally
    while job_tmp.exists() and time.time() < deadline:
        time.sleep(0.01)
    assert not job_tmp.exists()

    stored = lab_jobs.load_run(out["job_id"])["params"]
    assert "upload_id" not in stored
    assert "upload_id" not in stored["nested"] and stored["nested"]["keep"] == "yes"
    assert "csv_path" not in stored
    assert stored["other_path"] == "keep.csv"
    assert stored["strategy"]["name"] == "MyStrategy"

    def strings(value):
        if isinstance(value, dict):
            for key, item in value.items():
                yield str(key)
                yield from strings(item)
        elif isinstance(value, list):
            for item in value:
                yield from strings(item)
        elif isinstance(value, str):
            yield value

    assert all(str(job_tmp) not in s for s in strings(stored))


def test_load_run_rejects_unsafe_ids():
    for bad in ("../x", "a/b", "a.b", "", "x" * 65, "a b"):
        with pytest.raises(KeyError):
            lab_jobs.load_run(bad)


def test_finished_jobs_pruned_to_the_recent_ten_in_memory():
    lab_jobs.register("quick", lambda params, ctx: {})
    ids = []
    for _ in range(12):
        out = lab_jobs.start_job("quick", {})
        ids.append(out["job_id"])
        assert _wait_terminal(out["job_id"])["state"] == "done"
        _wait_slot_free()                        # already free: it is released before the flip
    assert ids[-1] in lab_jobs._registry
    assert ids[0] not in lab_jobs._registry      # the oldest finished job was dropped
    assert ids[1] in lab_jobs._registry
    assert len(lab_jobs._registry) <= 11         # 10 kept + the newest before the next prune


def test_runner_cannot_change_the_persisted_params():
    def mutate(params, ctx):
        params["strategy"]["name"] = "Changed"
        params["children"].append({"name": "Kid", "direction": "bull_put", "conditions": []})
        params["added"] = True
        return {}

    lab_jobs.register("mutate", mutate)
    out = lab_jobs.start_job("mutate", {"strategy": _strategy_dict(), "children": []})
    assert _wait_terminal(out["job_id"])["state"] == "done"
    stored = lab_jobs.load_run(out["job_id"])["params"]
    assert stored["strategy"]["name"] == "MyStrategy"
    assert stored["children"] == [] and "added" not in stored


def test_get_result_is_scrubbed():
    def numpy_result(params, ctx):
        return {"count": np.int64(3), "flag": np.bool_(True), "nan": float("nan"),
                "when": np.datetime64("2026-01-02")}

    lab_jobs.register("numpy", numpy_result)
    out = lab_jobs.start_job("numpy", {})
    assert _wait_terminal(out["job_id"])["state"] == "done"
    result = lab_jobs.get_result(out["job_id"])
    assert result["count"] == 3 and isinstance(result["count"], int)
    assert result["flag"] is True and isinstance(result["flag"], bool)
    assert result["nan"] is None
    assert isinstance(result["when"], str)


def test_progress_pushes_lab_progress_through_the_loop():
    sent, scheduled = [], []

    class FakeLoop:
        def call_soon_threadsafe(self, fn):
            scheduled.append(fn)

    async def fake_broadcast(message):
        sent.append(message)

    def talker(params, ctx):
        ctx.progress(0.25, "quarter")
        ctx.progress(1.0, "done")
        return {}

    lab_jobs.register("talker", talker)
    out = lab_jobs.start_job("talker", {}, loop=FakeLoop(), broadcast=fake_broadcast)
    assert _wait_terminal(out["job_id"])["state"] == "done"

    async def drain():
        for fn in scheduled:
            fn()                              # schedule create_task on the running loop
        await asyncio.sleep(0.01)

    asyncio.run(drain())
    assert [m["type"] for m in sent] == ["lab_progress", "lab_progress"]
    assert sent[0]["data"] == {"job_id": out["job_id"], "kind": "talker",
                               "progress": 0.25, "message": "quarter"}


# ---- controller rulings: how a job ends --------------------------------------------------

def test_exception_raised_after_cancel_ends_cancelled():
    """A runner that cancels a future and lets CancelledError (an Exception) escape is a
    cancelled job, not a failed one."""
    import concurrent.futures

    def stopper(params, ctx):
        deadline = time.time() + 10
        while time.time() < deadline:
            if ctx.cancelled():
                raise concurrent.futures.CancelledError()
            time.sleep(0.01)
        raise AssertionError("cancel never observed")

    lab_jobs.register("stopper_raises", stopper)
    out = lab_jobs.start_job("stopper_raises", {})
    assert lab_jobs.cancel(out["job_id"]) is True
    status = _wait_terminal(out["job_id"])
    assert status["state"] == "cancelled"
    _wait_slot_free()
    with pytest.raises(KeyError):
        lab_jobs.load_run(out["job_id"])

    # The same exception without a cancel request is a plain failure.
    def boom(params, ctx):
        raise ValueError("really broken")

    lab_jobs.register("boom_uncancelled", boom)
    out = lab_jobs.start_job("boom_uncancelled", {})
    assert _wait_terminal(out["job_id"])["state"] == "error"


@pytest.mark.filterwarnings("ignore::pytest.PytestUnhandledThreadExceptionWarning")
def test_base_exception_does_not_leave_the_job_running():
    class Stop(BaseException):
        pass

    seen = {}

    def hard_stop(params, ctx):
        seen["tmp"] = ctx.tmpdir
        raise Stop("worker told to stop")

    lab_jobs.register("hard_stop", hard_stop)
    out = lab_jobs.start_job("hard_stop", {})
    status = _wait_terminal(out["job_id"], timeout=3.0)
    assert status["state"] == "error"
    assert "Stop" in status["message"]
    assert not seen["tmp"].exists()
    assert lab_jobs.active_job() is None
    _wait_slot_free()


def test_a_failed_thread_start_cleans_up_before_it_reports_the_error(monkeypatch):
    """When the worker thread cannot start, the job ends in error like any other: its temp
    directory is removed, then the slot is released, then the message is set and only then
    the state, so a poller that sees ``error`` finds the reason and a free slot."""
    events = []

    class Recording(dict):
        def __setitem__(self, key, value):
            if key in ("state", "message"):
                events.append(f"set {key}")
            super().__setitem__(key, value)

    class NoThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("can't start new thread")

    real_rmtree, real_release = lab_jobs.shutil.rmtree, jobs.release_slot

    def rmtree(path, *args, **kwargs):
        events.append("remove tmpdir")
        return real_rmtree(path, *args, **kwargs)

    def release(job_id):
        events.append("release slot")
        return real_release(job_id)

    monkeypatch.setattr(lab_jobs, "dict", Recording, raising=False)    # the job record's type
    monkeypatch.setattr(lab_jobs, "threading", SimpleNamespace(Thread=NoThread))
    monkeypatch.setattr(lab_jobs.shutil, "rmtree", rmtree)
    monkeypatch.setattr(jobs, "release_slot", release)
    lab_jobs.register("never_starts", lambda params, ctx: {})

    out = lab_jobs.start_job("never_starts", Recording())   # (the module's dict is Recording now)

    assert events == ["remove tmpdir", "release slot", "set message", "set state"]
    status = lab_jobs.get_status(out["job_id"])
    assert status["state"] == "error"
    assert status["message"] == "failed to start lab job thread: can't start new thread"
    assert not lab_jobs._registry[out["job_id"]]["tmpdir"].exists()
    assert lab_jobs.active_job() is None
    jobs.claim_slot("next")                       # the slot is free
    jobs.release_slot("next")


@pytest.mark.parametrize("how", ["done", "error", "cancelled"])
def test_a_terminal_state_means_the_slot_is_free_and_the_tmpdir_is_gone(monkeypatch, how):
    """The state flips LAST: a UI that starts the next job the moment it sees a terminal
    state must never be refused as busy. A slow release exposes any earlier flip."""
    real_release = jobs.release_slot

    def slow_release(job_id):
        time.sleep(0.15)
        real_release(job_id)

    monkeypatch.setattr(lab_jobs.jobs, "release_slot", slow_release)
    seen = {}

    def runner(params, ctx):
        seen["tmp"] = ctx.tmpdir
        if how == "error":
            raise ValueError("nope")
        if how == "cancelled":
            deadline = time.time() + 10
            while not ctx.cancelled() and time.time() < deadline:
                time.sleep(0.005)
        return {"n": 1}

    lab_jobs.register("ordered", runner)
    out = lab_jobs.start_job("ordered", {})
    if how == "cancelled":
        lab_jobs.cancel(out["job_id"])
    status = _wait_terminal(out["job_id"])
    assert status["state"] == how
    jobs.claim_slot("next")                       # the very moment the state was seen
    jobs.release_slot("next")
    assert not seen["tmp"].exists()
    run_file = resources.LAB_RUNS_DIR / f"{out['job_id']}.json"
    assert run_file.exists() == (how == "done")   # done implies the run file exists


@pytest.mark.parametrize("returned", [None, [1, 2], "text", 3])
def test_a_runner_that_returns_no_dict_ends_in_error(returned):
    lab_jobs.register("no_dict", lambda params, ctx: returned)
    out = lab_jobs.start_job("no_dict", {})
    status = _wait_terminal(out["job_id"])
    assert status["state"] == "error" and status["message"] == "runner returned no result"
    assert lab_jobs.get_result(out["job_id"]) is None
    with pytest.raises(KeyError):
        lab_jobs.load_run(out["job_id"])


def test_reset_mid_run_leaves_the_new_slot_holder_alone(monkeypatch):
    started, release = threading.Event(), threading.Event()
    seen, errors = {}, []

    def slow(params, ctx):
        seen["tmp"] = ctx.tmpdir
        started.set()
        release.wait(10)
        return {"n": 1}

    lab_jobs.register("slow_after_reset", slow)
    monkeypatch.setattr(threading, "excepthook", lambda args: errors.append(args))
    before = set(threading.enumerate())
    out = lab_jobs.start_job("slow_after_reset", {})
    assert started.wait(5)
    workers = [t for t in threading.enumerate() if t not in before]
    assert workers

    lab_jobs.reset()                              # clears the registry and frees the slot
    jobs.claim_slot("other", label="other")       # another id takes the slot meanwhile
    release.set()
    for worker in workers:
        worker.join(5)
    assert not any(worker.is_alive() for worker in workers)
    assert not seen["tmp"].exists()               # the job still removed its own temp dir ...
    with pytest.raises(RuntimeError, match="other"):
        jobs.claim_slot("third")                  # ... without freeing the other holder's slot
    assert errors == []                           # and the worker thread died of nothing
    with pytest.raises(KeyError):
        lab_jobs.get_status(out["job_id"])        # the registry was cleared, not resurrected
    jobs.release_slot("other")


def test_persisted_run_result_equals_the_served_result():
    def numpy_result(params, ctx):
        return {"count": np.int64(3), "ratio": np.float64(0.25), "nan": float("nan"),
                "when": np.datetime64("2026-01-02"), "nested": {"arr": np.arange(3)},
                "flag": np.bool_(False)}

    lab_jobs.register("numpy_both", numpy_result)
    out = lab_jobs.start_job("numpy_both", {"strategy": _strategy_dict(), "children": []})
    assert _wait_terminal(out["job_id"])["state"] == "done"
    served = lab_jobs.get_result(out["job_id"])
    stored = lab_jobs.load_run(out["job_id"])["result"]
    assert served == stored
    assert json.loads(json.dumps(served)) == served        # plain JSON all the way down
