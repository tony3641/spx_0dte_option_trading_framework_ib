# tests/test_lab_tune_job.py
"""The Lab's ``tune`` job kind over an invented history store and the CSV fixture.

None of this reads the developer's history store, chain library, fill calibration or live
strategy store: the autouse fixtures point them at paths that do not exist, and the 12-day
store below is made-up data in a tmp dir.
"""
import json
import logging
import os
import threading
import time
from datetime import date, timedelta

import numpy as np
import pytest

from spx_trade_desk import resources
from spx_trade_desk.sim import (holdout, jobs, lab_jobs, replay, tune, tune_spec)
from spx_trade_desk.sim import library as sim_library
from spx_trade_desk.strategy import store
from spx_trade_desk.strategy.lab_store import promote_check, rules_hash
from spx_trade_desk.strategy.models import Strategy
from tests.test_sim_replay import _child, _strategy
from tests.test_sim_replay_validate import _import, _stamps

TERMINAL = ("done", "error", "cancelled")
FIRST_DAY = date(2031, 3, 3)             # a Monday; the store runs 12 weekdays from here
N_DAYS = 12
SPOT = 4000.0
FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "SPX_1min_10d.csv")


def _weekdays(n, start=FIRST_DAY):
    out, day = [], start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


STORE_DAYS = _weekdays(N_DAYS)


@pytest.fixture(scope="module")
def store_days():
    return list(STORE_DAYS)


@pytest.fixture(scope="module")
def store_root(tmp_path_factory, store_days):
    tmp = tmp_path_factory.mktemp("lab_tune_store")
    stamps, spx, vix1d = [], [], []
    for i, day in enumerate(store_days):
        st = _stamps(day)
        close = SPOT + 0.5 * np.sin(np.linspace(0.0, 6.0, len(st))) + (i % 7)
        stamps += st
        spx.append(close)
        vix1d.append(np.full(len(st), 15.0))
    root = tmp / "history"
    _import(tmp, root, "tune", stamps, np.concatenate(spx), np.concatenate(vix1d))
    return root


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path, store_root):
    monkeypatch.setattr(resources, "LAB_RUNS_DIR", tmp_path / "lab_runs")
    monkeypatch.setattr(resources, "HISTORY_DIR", store_root)
    monkeypatch.setattr("spx_trade_desk.sim.history.HISTORY_DIR", store_root)
    monkeypatch.setattr(store, "STRATEGIES_PATH", tmp_path / "strategies.json")
    monkeypatch.setenv("SIM_WORKERS", "1")               # serial: no process pool per test
    lab_jobs.reset()
    jobs.reset_registry()
    yield
    lab_jobs.reset()
    jobs.reset_registry()


def _wait_terminal(job_id, timeout=60.0):
    deadline = time.time() + timeout
    status = None
    while time.time() < deadline:
        status = lab_jobs.get_status(job_id)
        if status["state"] in TERMINAL:
            return status
        time.sleep(0.01)
    raise AssertionError(f"job never finished: {status}")


def _slot_is_free():
    try:
        jobs.claim_slot("probe")
    except RuntimeError:
        return False
    jobs.release_slot("probe")
    return True


def _params(**over):
    params = {
        "strategy": _strategy().to_dict(),
        "children": [],
        "evaluate_on": "replay",
        "tries": [{"knob": "credit.min", "values": [99.0]}],
        "mode": "one_at_a_time",
        "from": STORE_DAYS[0].isoformat(),
        "to": STORE_DAYS[-1].isoformat(),
        "holdout": True,
    }
    params.update(over)
    return params


def _run(**over):
    job_id = lab_jobs.start_job("tune", _params(**over))["job_id"]
    return job_id, _wait_terminal(job_id)


def _done(**over):
    job_id, status = _run(**over)
    assert status["state"] == "done", status
    return lab_jobs.get_result(job_id)


# ---- replay tune on the invented store ---------------------------------------------------

def test_tune_job_replay_with_holdout(monkeypatch):
    monkeypatch.setattr(holdout, "MIN_DAYS", 8)          # 12 days can then be split
    tries = [{"knob": "credit.min", "values": [99.0]},
             {"knob": "exit.stop_multiplier", "values": [4.0]}]
    job_id, status = _run(tries=tries)
    assert status["state"] == "done", status
    result = lab_jobs.get_result(job_id)
    json.dumps(result, allow_nan=False)

    names = [v["name"] for v in result["variants"]]
    assert names == ["baseline", "credit.min=99.0", "exit.stop_multiplier=4.0"]
    for payload in result["variants"]:
        assert "summary_tuned" in payload and "summary_held_out" in payload
        assert len(payload["days_rows"]) == 12
    baseline = result["variants"][0]
    assert baseline["summary_tuned"]["days"] == 9
    assert baseline["summary_held_out"]["days"] == 3
    assert (baseline["summary_tuned"]["total"] + baseline["summary_held_out"]["total"]
            == pytest.approx(baseline["summary"]["total"]))
    assert result["variants"][1]["summary_tuned"]["total"] == 0.0

    block = result["holdout"]
    assert block["active"] is True and block["fraction"] == 0.25 and block["notice"] is None
    assert block["tuned_dates"] == [d.isoformat() for d in STORE_DAYS[:9]]
    assert block["held_out_dates"] == [d.isoformat() for d in STORE_DAYS[9:]]
    assert result["meta"]["holdout"]["held_out_dates"] == block["held_out_dates"]
    assert result["meta"]["dataset"] == {
        "source": "replay", "from": STORE_DAYS[0].isoformat(),
        "to": STORE_DAYS[-1].isoformat(), "holdout": 0.25}
    assert result["parent_only"] is False

    run = lab_jobs.load_run(job_id)
    assert run["kind"] == "tune" and run["holdout_active"] is True
    assert run["strategy_hash"] == rules_hash(_strategy(), [])
    assert run["params"]["evaluate_on"] == "replay"
    assert run["result"] == result
    tmpdir = str(lab_jobs._registry[job_id]["tmpdir"])
    assert tmpdir not in json.dumps(run)


def test_tune_job_guards_off_omits_the_holdout_key(monkeypatch):
    monkeypatch.setattr(holdout, "MIN_DAYS", 8)
    job_id, status = _run(holdout=False)
    assert status["state"] == "done", status
    result = lab_jobs.get_result(job_id)
    assert result["holdout"] == {"active": False, "fraction": 0.0, "tuned_dates": [],
                                 "held_out_dates": [], "notice": None}
    assert "holdout" not in result["meta"]             # no key -> no meta.holdout block
    assert set(result["meta"]["dataset"]) == {"source", "from", "to"}
    assert lab_jobs.load_run(job_id)["holdout_active"] is False


def test_tune_job_family_is_parent_only_flag(monkeypatch):
    monkeypatch.setattr(holdout, "MIN_DAYS", 8)
    child = _child()
    job_id, status = _run(children=[child.to_dict()])
    assert status["state"] == "done", status
    result = lab_jobs.get_result(job_id)
    assert result["parent_only"] is True
    assert result["meta"]["strategy"] == "MyStrategy"
    assert [v["name"] for v in result["variants"]] == ["baseline", "credit.min=99.0"]
    # the stored hash covers the parent AND its children (what the family draft's hash is)
    run = lab_jobs.load_run(job_id)
    assert run["strategy_hash"] == rules_hash(_strategy(), [child])
    assert run["strategy_hash"] != rules_hash(_strategy(), [])
    check = promote_check(run["strategy_hash"], [run])
    assert check["status"] == "warn" and check["held_out_net"] == 0.0


def test_tune_job_refuses_vix_variant_without_vix_with_cli_message(monkeypatch, caplog,
                                                                     tmp_path):
    monkeypatch.setattr(holdout, "MIN_DAYS", 8)
    tries = [{"knob": "volatility.vix_enabled", "values": [True]}]
    spec = tune_spec.build_spec(
        "MyStrategy", tries, "one_at_a_time",
        {"source": "replay", "from": STORE_DAYS[0].isoformat(),
         "to": STORE_DAYS[-1].isoformat(), "holdout": holdout.HOLDOUT_FRACTION})
    with pytest.raises(ValueError) as cli:
        tune.run_experiment(spec, str(tmp_path / "cli"),
                            strategies={"MyStrategy": _strategy()},
                            log=lambda *a, **k: None)
    assert "1-minute VIX" in str(cli.value)

    caplog.set_level(logging.DEBUG, logger=lab_jobs.logger.name)
    job_id, status = _run(tries=tries)
    assert status["state"] == "error"
    assert status["message"] == str(cli.value)         # the command line's own words
    records = [r for r in caplog.records if r.name == lab_jobs.logger.name]
    assert [r.levelno for r in records] == [logging.WARNING]      # one line, no traceback
    assert records[0].exc_info is None
    with pytest.raises(KeyError):
        lab_jobs.load_run(job_id)                      # nothing was saved
    assert _slot_is_free()


def test_tune_job_does_not_write_live_store(monkeypatch, tmp_path):
    live = tmp_path / "strategies.json"
    live.write_text('{"sentinel": true}', encoding="utf-8")
    monkeypatch.setattr(store, "STRATEGIES_PATH", live)

    def boom(*args, **kwargs):
        raise AssertionError("the tune job must not read the live store")

    monkeypatch.setattr(store, "load_strategies", boom)
    monkeypatch.setattr(holdout, "MIN_DAYS", 8)
    result = _done(tries=[{"knob": "exit.stop_multiplier", "values": [4.0]}])
    assert [v["name"] for v in result["variants"]] == ["baseline", "exit.stop_multiplier=4.0"]
    assert live.read_text(encoding="utf-8") == '{"sentinel": true}'


# ---- Monte Carlo tune --------------------------------------------------------------------

def _mc_strategy():
    return Strategy.from_dict({
        "name": "MyStrategy", "direction": "bull_put",
        "conditions": [
            {"kind": "short_delta", "params": {"min": 0.30, "max": 0.45}},
            {"kind": "spread_width", "params": {"min": 40, "max": 65}},
            {"kind": "credit", "params": {"min": 3.0}},
            {"kind": "entry_window", "params": {"start": "09:35", "end": "10:00"}},
        ],
        "exit_rules": {"stop_loss": {"multiplier": 6.0}}, "budget": None,
    })


def _mc_options():
    return {"csv_path": FIXTURE, "seed": 41, "n_paths": 10, "chunk_size": 10,
            "bootstrap_seqs": 10, "bootstrap_len": 5}


def test_tune_job_mc_guard_runs_three_seeds(monkeypatch):
    # The test conftest has no VIX1D prior close, which keeps the calibration out of the
    # job cache and re-fits ~10 s on every baseline; a fixed prior lets later runs reuse it.
    real_resolve = sim_library.resolve_pricing

    def resolve(tier="auto", now=None):
        tables, info, vix1d_prev, warnings = real_resolve(tier, now)
        return tables, info, vix1d_prev if vix1d_prev is not None else 20.0, warnings

    monkeypatch.setattr(sim_library, "resolve_pricing", resolve)
    strategy = _mc_strategy().to_dict()
    tries = [{"knob": "credit.min", "values": [99.0]}]
    job_id, status = _run(strategy=strategy, evaluate_on="mc", mc=_mc_options(), tries=tries)
    assert status["state"] == "done", status
    result = lab_jobs.get_result(job_id)
    json.dumps(result, allow_nan=False)
    assert result["meta"]["seeds"] == [41, 42, 43]
    assert [v["name"] for v in result["variants"]] == [
        "baseline", "credit.min=99.0"] * 3
    assert [v["seed"] for v in result["variants"]] == [41, 41, 42, 42, 43, 43]
    assert result["holdout"] == {"active": True, "seeds": [41, 42, 43],
                                 "ranking_seed": 41, "held_out_seeds": [42, 43]}
    assert result["parent_only"] is False
    assert "holdout" not in result["meta"]["dataset"]
    assert lab_jobs.load_run(job_id)["holdout_active"] is True

    # guard off: one seed, not held out
    job_id2, status2 = _run(strategy=strategy, evaluate_on="mc", mc=_mc_options(),
                            tries=tries, holdout=False)
    assert status2["state"] == "done", status2
    res2 = lab_jobs.get_result(job_id2)
    assert res2["meta"]["seeds"] == [41]
    assert [v["seed"] for v in res2["variants"]] == [41, 41]
    assert res2["holdout"] == {"active": False, "seeds": [41], "ranking_seed": 41,
                               "held_out_seeds": []}
    assert lab_jobs.load_run(job_id2)["holdout_active"] is False


# ---- refusals, progress and cancel -------------------------------------------------------

def test_tune_job_bad_params_are_plain_refusals(caplog):
    _, status = _run(evaluate_on="magic")
    assert status["state"] == "error" and "evaluate_on" in status["message"]
    _, status = _run(tries=[{"knob": "trend.period", "values": [14]}])
    assert status["state"] == "error" and "trend.period" in status["message"]
    _, status = _run(**{"from": "bad"})
    assert status["state"] == "error" and "from must be a date" in status["message"]

    caplog.clear()
    caplog.set_level(logging.DEBUG, logger=lab_jobs.logger.name)
    _, status = _run(strategy=_child().to_dict())
    assert status["state"] == "error"
    assert status["message"] == "strategy 'MyChild' is a child of 'MyStrategy'; tune its parent"
    records = [r for r in caplog.records if r.name == lab_jobs.logger.name]
    assert [r.levelno for r in records] == [logging.WARNING]
    assert records[0].exc_info is None
    assert _slot_is_free()


@pytest.mark.parametrize("evaluate_on", ["replay", "mc"])
def test_tune_job_refuses_a_child_root_for_every_evaluation(monkeypatch, caplog,
                                                           evaluate_on):
    """A child's entries depend on its parent; the tune job must refuse a child root on
    Monte Carlo as well as on replay, before any compute, in the command line's words."""
    called = []
    monkeypatch.setattr(tune, "run_experiment", lambda *a, **k: called.append(1))
    caplog.clear()
    caplog.set_level(logging.DEBUG, logger=lab_jobs.logger.name)
    job_id, status = _run(evaluate_on=evaluate_on, strategy=_child().to_dict(), mc={})
    assert status["state"] == "error"
    assert status["message"] == "strategy 'MyChild' is a child of 'MyStrategy'; tune its parent"
    assert called == []
    records = [r for r in caplog.records if r.name == lab_jobs.logger.name]
    assert [r.levelno for r in records] == [logging.WARNING]
    assert records[0].exc_info is None
    with pytest.raises(KeyError):
        lab_jobs.load_run(job_id)                    # nothing was saved
    assert _slot_is_free()


def test_tune_job_reports_progress_from_zero_to_one(monkeypatch, tmp_path):
    monkeypatch.setattr(holdout, "MIN_DAYS", 8)
    seen = []
    ctx = lab_jobs.JobContext(progress=lambda f, m: seen.append((f, m)),
                              cancelled=lambda: False, state=None, ib=None, loop=None,
                              tmpdir=tmp_path)
    result = lab_jobs._run_tune(_params(), ctx)
    json.dumps(result, allow_nan=False)
    fractions = [f for f, _ in seen]
    assert fractions == sorted(fractions)
    assert fractions[0] == 0.0 and fractions[-1] == 1.0
    assert all(isinstance(f, float) and 0.0 <= f <= 1.0 for f in fractions)
    assert any("2" in m and "runs" in m for _, m in seen)


def test_tune_job_cancel_between_variants_ends_cancelled_and_frees_slot(monkeypatch):
    monkeypatch.setattr(holdout, "MIN_DAYS", 8)
    real = replay.run_replay
    entered, proceed = threading.Event(), threading.Event()
    calls = []

    def slow_first(*args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            assert proceed.wait(30)
        return real(*args, **kwargs)

    monkeypatch.setattr(replay, "run_replay", slow_first)
    job_id = lab_jobs.start_job("tune", _params(
        tries=[{"knob": "credit.min", "values": [99.0]},
               {"knob": "exit.stop_multiplier", "values": [4.0]}]))["job_id"]
    assert entered.wait(30), "the tune never started"
    assert lab_jobs.cancel(job_id) is True
    proceed.set()
    status = _wait_terminal(job_id)
    assert status["state"] == "cancelled"
    assert len(calls) == 1                              # no later variant started
    assert lab_jobs.get_result(job_id) is None
    with pytest.raises(KeyError):                       # a cancelled run is not saved
        lab_jobs.load_run(job_id)
    assert _slot_is_free()
