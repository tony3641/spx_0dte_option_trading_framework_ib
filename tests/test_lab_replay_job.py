# tests/test_lab_replay_job.py
"""The Lab's ``replay`` job kind over an invented history store (invented data only).

The store holds 60 weekdays of made-up 1-minute bars in a tmp dir. Three of its days sell off
after 11:00, so the strategy stops out there: two in the first 75% of the days and one in the
last 25%. Nothing here reads the developer's history store, chain library or fill calibration
(autouse fixtures in ``conftest.py`` point them at paths that do not exist), and no job touches
IB or the live strategy store.
"""
import json
import logging
import multiprocessing
import threading
import time
from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from spx_trade_desk import resources
from spx_trade_desk.sim import history, holdout, jobs, lab_jobs, replay
from spx_trade_desk.strategy.lab_store import rules_hash
from spx_trade_desk.strategy.models import Strategy
from spx_trade_desk.web import lab_routes
from tests.test_sim_replay import _child, _strategy, _wave_strategy
from tests.test_sim_replay_validate import _import, _stamps

TERMINAL = ("done", "error", "cancelled")
FIRST_DAY = date(2031, 3, 3)            # a Monday; the store runs 60 weekdays from here
N_DAYS = 60
CRASH_DAYS = (10, 20, 50)               # positions in the store (all Mondays); 50 is held out
CRASH_BAR = 89                          # the 11:00 bar (09:31 is bar 0)
SPOT, SELL_TO = 4000.0, 3900.0
NO_HISTORY = ("No price history for that range. Open Data & costs (top right) and fetch or "
              "import SPX and VIX1D history first.")
TOO_FEW = ("Too few days to hold any out ({n} < 40): all days are used and results are not "
           "held out.")
RESULT_KEYS = {"summary_all", "summary_tuned", "summary_held_out", "holdout", "days",
               "waves", "warnings", "caveats", "price_sources"}


def _weekdays(n, start=FIRST_DAY):
    out, day = [], start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


@pytest.fixture(scope="module")
def store_days():
    return _weekdays(N_DAYS)


@pytest.fixture(scope="module")
def store_root(tmp_path_factory, store_days):
    tmp = tmp_path_factory.mktemp("lab_replay_store")
    stamps, spx, vix1d = [], [], []
    for i, day in enumerate(store_days):
        st = _stamps(day)
        close = SPOT + 0.5 * np.sin(np.linspace(0.0, 6.0, len(st))) + (i % 7)
        if i in CRASH_DAYS:
            close[CRASH_BAR:] = SELL_TO
        stamps += st
        spx.append(close)
        vix1d.append(np.full(len(st), 15.0))
    root = tmp / "history"
    _import(tmp, root, "all", stamps, np.concatenate(spx), np.concatenate(vix1d))
    return root


@pytest.fixture(autouse=True)
def _hermetic(monkeypatch, tmp_path, store_root):
    monkeypatch.setattr(resources, "LAB_RUNS_DIR", tmp_path / "lab_runs")
    monkeypatch.setattr(history, "HISTORY_DIR", store_root)
    monkeypatch.setenv("SIM_WORKERS", "1")               # serial: no process pool per test
    lab_jobs.reset()
    jobs.reset_registry()
    yield
    lab_jobs.reset()
    jobs.reset_registry()


@pytest.fixture()
def api():
    app = FastAPI()
    app.include_router(lab_routes.make_router(
        lambda: SimpleNamespace(strategies={}), lambda: None, lambda: None))
    with TestClient(app) as client:
        yield client


def _wait_terminal(job_id, timeout=60.0):
    deadline = time.time() + timeout
    status = None
    while time.time() < deadline:
        status = lab_jobs.get_status(job_id)
        if status["state"] in TERMINAL:
            return status
        time.sleep(0.01)
    raise AssertionError(f"job never finished: {status}")


def _params(rules=None, **over):
    """The job's params: ``rules`` is a ``Strategy`` (default ``MyStrategy``); ``over`` replaces
    any param, ``strategy`` included, with whatever the test wants to send."""
    params = {"strategy": (rules or _strategy()).to_dict(), "children": [],
              "with_children": True, "holdout": True}
    params.update(over)
    return params


def _run(rules=None, **over):
    job_id = lab_jobs.start_job("replay", _params(rules, **over))["job_id"]
    return job_id, _wait_terminal(job_id)


def _done(rules=None, **over):
    """Run the job to ``done`` and return its (scrubbed) result."""
    job_id, status = _run(rules, **over)
    assert status["state"] == "done", status
    return lab_jobs.get_result(job_id)


def _iso(days):
    return [d.isoformat() for d in days]


def _banner(result):
    """The warnings and the caveat the page shows above the numbers: always in the result."""
    assert result["caveats"] == [replay.MODEL_CAVEAT]
    assert any(w.startswith("pricing: no fill calibration") for w in result["warnings"])
    assert any(w.startswith("costs: no fill calibration") for w in result["warnings"])


# ---- the job on the invented store -------------------------------------------------------

def test_replay_job_on_invented_store(store_days):
    job_id, status = _run()
    assert status["state"] == "done", status
    result = lab_jobs.get_result(job_id)
    assert set(result) == RESULT_KEYS
    json.dumps(result, allow_nan=False)                  # plain JSON: no NaN, no numpy

    days = result["days"]
    assert [r["date"] for r in days] == _iso(store_days)          # one row per store day
    assert all(tuple(r) == replay.DAY_COLUMNS for r in days)
    assert sum(r["traded"] for r in days) == 60
    assert sum(r["exit_reason"] == "stop" for r in days) == 3

    block = result["holdout"]
    assert block["active"] is True and block["fraction"] == 0.25 and block["notice"] is None
    tuned, held_out = block["tuned_dates"], block["held_out_dates"]
    assert (len(tuned), len(held_out)) == (45, 15)
    assert tuned + held_out == _iso(store_days)                   # the spans partition the days
    assert tuned == _iso(store_days[:45]) and held_out == _iso(store_days[45:])

    all_, tuned_sum, held_sum = (result["summary_all"], result["summary_tuned"],
                                 result["summary_held_out"])
    net = {r["date"]: r["net"] for r in days}
    assert tuned_sum["total"] == pytest.approx(sum(net[d] for d in tuned))
    assert held_sum["total"] == pytest.approx(sum(net[d] for d in held_out))
    assert all_["total"] == pytest.approx(tuned_sum["total"] + held_sum["total"])
    assert (all_["days"], tuned_sum["days"], held_sum["days"]) == (60, 45, 15)
    assert (all_["stops"], tuned_sum["stops"], held_sum["stops"]) == (3, 2, 1)
    assert all_["traded"] == tuned_sum["traded"] + held_sum["traded"] == 60
    assert tuned_sum["total"] != held_sum["total"]                # each span has its own numbers

    _banner(result)
    assert result["price_sources"] == {"days": {"model": 60, "recorded": 0},
                                       "bars": {"model": 60 * 390, "recorded": 0}}

    run = lab_jobs.load_run(job_id)                      # the run is saved with its hold-out flag
    assert run["kind"] == "replay" and run["holdout_active"] is True
    assert run["strategy_hash"] == rules_hash(_strategy(), [])
    assert run["result"] == result


def test_replay_job_refuses_without_days(monkeypatch, tmp_path):
    monkeypatch.setattr(history, "HISTORY_DIR", tmp_path / "no_such_store")
    job_id, status = _run()
    assert status["state"] == "error"
    assert status["message"] == NO_HISTORY
    with pytest.raises(KeyError):                        # an error run is never saved
        lab_jobs.load_run(job_id)


def test_replay_job_refuses_an_empty_store_directory(monkeypatch, tmp_path):
    (tmp_path / "empty").mkdir()
    monkeypatch.setattr(history, "HISTORY_DIR", tmp_path / "empty")
    assert _run()[1]["message"] == NO_HISTORY


def test_replay_job_refuses_a_range_the_store_does_not_cover(store_days):
    span = f"{store_days[0].isoformat()} to {store_days[-1].isoformat()}"
    for window in ({"from": "2040-01-01", "to": "2040-02-01"}, {"from": "2040-01-01"},
                   {"to": "2020-01-01"}):
        _, status = _run(**window)
        assert status["state"] == "error", window
        assert "No price history for that range" in status["message"], window
        assert span in status["message"] and "Data & costs" in status["message"], window


def test_replay_job_checks_nothing_when_a_day_is_inside_the_range(store_days):
    # one day inside the store is enough to run
    result = _done(**{"from": store_days[3].isoformat(), "to": "2040-01-01"})
    assert result["days"][0]["date"] == store_days[3].isoformat()
    assert result["days"][-1]["date"] == store_days[-1].isoformat()


# ---- the hold-out split ------------------------------------------------------------------

def test_schedule_skipped_days_do_not_count_as_held_out(monkeypatch, store_days):
    # A Monday-only strategy replays 12 of the 60 days. Lower the minimum so 12 can be split:
    # the held-out quarter is then the last 3 Mondays, not the last 15 calendar days.
    monkeypatch.setattr(holdout, "MIN_DAYS", 8)
    result = _done(_strategy(run_days=[0]))
    mondays = _iso(d for d in store_days if d.weekday() == 0)
    block = result["holdout"]
    assert block["active"] is True and block["notice"] is None
    assert block["tuned_dates"] + block["held_out_dates"] == mondays
    assert (len(block["tuned_dates"]), len(block["held_out_dates"])) == (9, 3)
    assert block["held_out_dates"] == mondays[-3:]

    # the day table keeps every day, with the reason a skipped one did not run ...
    days = result["days"]
    assert len(days) == 60
    skipped = [r["date"] for r in days if r["skip_reason"] == "run_days"]
    assert len(skipped) == 48
    # ... but no skipped day is in either span or in their numbers
    assert not set(skipped) & set(block["tuned_dates"] + block["held_out_dates"])
    assert (result["summary_tuned"]["days"], result["summary_held_out"]["days"]) == (9, 3)
    assert result["summary_all"]["days"] == 12                 # only the replayed days
    assert (result["summary_all"]["days"] == result["summary_tuned"]["days"]
            + result["summary_held_out"]["days"])
    assert result["summary_all"]["total"] == pytest.approx(
        result["summary_tuned"]["total"] + result["summary_held_out"]["total"])
    assert result["summary_tuned"]["stops"] == 2 and result["summary_held_out"]["stops"] == 1
    assert lab_jobs.load_run(_run(_strategy(run_days=[0]))[0])["holdout_active"] is True


def test_schedule_skipped_days_do_not_count_toward_the_minimum():
    # 60 days in the store, but a Monday-only strategy replays 12 of them: below the 40-day
    # minimum, so nothing is held out and the notice counts the replayed days
    result = _done(_strategy(run_days=[0]))
    block = result["holdout"]
    assert block["active"] is False
    assert block["notice"] == TOO_FEW.format(n=12)
    assert len(block["tuned_dates"]) == 12 and block["held_out_dates"] == []
    assert block["fraction"] == 0.25                    # the guard was asked for
    assert result["summary_all"]["days"] == 12          # skipped days are not counted


def test_days_the_data_excludes_do_not_count_either(monkeypatch, store_days, tmp_path):
    # a day with only 100 bars is excluded for its data: a row in the table, not a day to split
    root = tmp_path / "gappy"
    short = date(2031, 3, 3)
    _import(tmp_path, root, "gappy", _stamps(short)[:100], np.full(100, SPOT), np.full(100, 15.0))
    other = date(2031, 3, 4)
    _import(tmp_path, root, "full", _stamps(other), np.full(390, SPOT), np.full(390, 15.0))
    monkeypatch.setattr(history, "HISTORY_DIR", root)
    monkeypatch.setattr(holdout, "MIN_DAYS", 1)
    result = _done()
    rows = {r["date"]: r for r in result["days"]}
    assert rows[short.isoformat()]["skip_reason"] == "excluded"
    assert rows[other.isoformat()]["skip_reason"] is None
    block = result["holdout"]
    assert block["tuned_dates"] == [other.isoformat()] and block["held_out_dates"] == []
    assert block["active"] is False                      # one replayed day cannot be split


def test_replay_job_refuses_when_no_day_was_replayed(monkeypatch, tmp_path, caplog):
    # one session in the store, but it is excluded for its data (100 bars, not a session)
    root = tmp_path / "gappy"
    short = date(2031, 3, 3)
    _import(tmp_path, root, "short", _stamps(short)[:100], np.full(100, SPOT),
            np.full(100, 15.0))
    monkeypatch.setattr(history, "HISTORY_DIR", root)
    caplog.set_level(logging.DEBUG, logger=lab_jobs.logger.name)
    job_id, status = _run()
    assert status["state"] == "error"
    assert "Data & costs" in status["message"] and "replayed" in status["message"]
    records = [r for r in caplog.records if r.name == lab_jobs.logger.name]
    assert [r.levelno for r in records] == [logging.WARNING]      # one line, no traceback
    assert records[0].exc_info is None
    with pytest.raises(KeyError):
        lab_jobs.load_run(job_id)                               # nothing was saved
    assert _slot_is_free()


def test_replay_job_below_the_minimum_runs_on_all_days(store_days):
    result = _done(**{"from": store_days[0].isoformat(), "to": store_days[9].isoformat()})
    block = result["holdout"]
    assert block["active"] is False
    assert block["notice"] == TOO_FEW.format(n=10)
    assert block["tuned_dates"] == _iso(store_days[:10]) and block["held_out_dates"] == []
    assert result["summary_tuned"] == result["summary_all"]
    held = result["summary_held_out"]
    assert (held["days"], held["traded"], held["total"], held["stops"]) == (0, 0, 0.0, 0)
    assert len(result["days"]) == 10
    _banner(result)
    assert lab_jobs.load_run(next(iter(_saved_ids())))["holdout_active"] is False


def _saved_ids():
    return [p.stem for p in resources.LAB_RUNS_DIR.glob("*.json")]


def test_replay_job_without_the_guard_uses_all_days_and_reports_no_split(store_days):
    result = _done(holdout=False)
    block = result["holdout"]
    assert block == {"active": False, "fraction": 0.0, "tuned_dates": _iso(store_days),
                     "held_out_dates": [], "notice": None}
    assert result["summary_tuned"] == result["summary_all"]
    held = result["summary_held_out"]
    assert (held["days"], held["traded"], held["total"], held["stops"]) == (0, 0, 0.0, 0)
    assert held["win_rate"] is None and held["by_year"] == {} and held["worst_days"] == []
    assert result["summary_all"]["days"] == 60 and result["summary_all"]["stops"] == 3
    _banner(result)                                      # the banner does not depend on the guard
    run = lab_jobs.load_run(next(iter(_saved_ids())))
    assert run["holdout_active"] is False and run["params"]["holdout"] is False


def test_the_split_follows_the_tunable_fraction(monkeypatch, store_days):
    # HOLDOUT_FRACTION is read when the job runs, so a changed tunable takes effect at once
    monkeypatch.setattr(holdout, "HOLDOUT_FRACTION", 0.5)
    result = _done(**{"from": store_days[0].isoformat(), "to": store_days[39].isoformat()})
    block = result["holdout"]
    assert block["active"] is True and block["fraction"] == 0.5
    assert block["tuned_dates"] == _iso(store_days[:20])
    assert block["held_out_dates"] == _iso(store_days[20:40])


def test_null_options_mean_their_defaults(store_days):
    result = _done(**{"from": None, "to": None, "price_source": None, "holdout": None,
                      "with_children": None, "children": None})
    assert result["holdout"]["active"] is True
    assert [r["date"] for r in result["days"]] == _iso(store_days)


# ---- families, price source, options -----------------------------------------------------

def test_no_waves_no_wave_keys():
    """A strategy without waves: ``waves`` is None at the root and in every span summary."""
    result = _done()
    assert set(result) == RESULT_KEYS
    assert result["waves"] is None
    for key in ("summary_all", "summary_tuned", "summary_held_out"):
        assert result[key]["waves"] is None
    assert {r["waves_traded"] for r in result["days"]} == {""}


def test_lab_replay_job_includes_waves():
    """Each span the result reports carries its own per-wave table; the crash days (two
    tuned, one held out) stop wave 1 at 11:00 and re-enter it once."""
    result = _done(_wave_strategy())
    json.dumps(result, allow_nan=False)
    waves = result["waves"]
    assert isinstance(waves, list) and [w["wave"] for w in waves] == [1, 2]
    assert set(waves[0]) == {"wave", "entries", "stops", "reentries", "net", "avg_credit"}
    assert waves == result["summary_all"]["waves"]
    tuned, held = result["summary_tuned"]["waves"], result["summary_held_out"]["waves"]
    assert (waves[0]["stops"], tuned[0]["stops"], held[0]["stops"]) == (3, 2, 1)
    assert (waves[0]["reentries"], tuned[0]["reentries"], held[0]["reentries"]) == (3, 2, 1)
    for i in range(2):
        assert waves[i]["entries"] == tuned[i]["entries"] + held[i]["entries"]
        assert waves[i]["net"] == pytest.approx(tuned[i]["net"] + held[i]["net"])
    assert waves[0]["entries"] == 60 + 3 and waves[1]["entries"] == 60
    assert all(r["waves_traded"] == "1,2" for r in result["days"])


def test_family_replay_with_an_active_split_counts_each_member():
    """The by_strategy frame reaches every span summary: a family's member exit reasons and
    stops come from the per-member rows, not the day's root row."""
    result = _done(children=[_child().to_dict()])
    block = result["holdout"]
    assert block["active"] is True
    assert (len(block["tuned_dates"]), len(block["held_out_dates"])) == (45, 15)
    all_, tuned, held = (result["summary_all"], result["summary_tuned"],
                         result["summary_held_out"])
    assert all_["days"] == tuned["days"] + held["days"] == 60
    assert all_["stops"] == tuned["stops"] + held["stops"]
    assert all_["total"] == pytest.approx(tuned["total"] + held["total"])
    # the crash day's worst-day reason joins the members ("stop+expired"); without the
    # per-member frame it would be the root's "stop" alone
    assert all_["worst_days"][0]["exit_reason"] == "stop+expired"
    assert tuned["worst_days"][0]["exit_reason"] == "stop+expired"
    assert held["worst_days"][0]["exit_reason"] == "stop+expired"


def test_children_are_replayed_only_with_children_on(store_days):
    crash = store_days[10].isoformat()
    window = {"from": store_days[9].isoformat(), "to": store_days[11].isoformat(),
              "holdout": False}
    child = _child().to_dict()
    family = {r["date"]: r for r in _done(children=[child], **window)["days"]}
    parent_only = {r["date"]: r for r in _done(children=[child], with_children=False,
                                               **window)["days"]}
    no_children = {r["date"]: r for r in _done(children=[], **window)["days"]}
    # with_children off: the children list is ignored, whatever it holds
    assert parent_only == no_children
    garbage = _done(children=[{"junk": 1}, "x"], with_children=False, **window)["days"]
    assert {r["date"]: r for r in garbage} == no_children
    # on: the child re-enters after the parent's stop, so the crash day's net is the family's
    assert family[crash]["exit_reason"] == "stop"
    assert family[crash]["net"] != parent_only[crash]["net"]
    assert family[store_days[9].isoformat()] == parent_only[store_days[9].isoformat()]


@pytest.mark.parametrize("source", ["auto", "model", "recorded"])
def test_price_source_reaches_the_replay_and_falls_back_to_model_days(monkeypatch, source,
                                                                       store_days):
    seen = []
    real = replay.run_replay

    def spy(strategy, cfg, *args, **kwargs):
        seen.append(cfg.price_source)
        return real(strategy, cfg, *args, **kwargs)

    monkeypatch.setattr(replay, "run_replay", spy)
    result = _done(price_source=source, **{"from": store_days[0].isoformat(),
                                           "to": store_days[4].isoformat()})
    assert seen == [source]
    # no recorded chains here: every day is priced by the model, exactly as run_replay does
    assert result["price_sources"]["days"] == {"model": 5, "recorded": 0}
    assert result["caveats"] == [replay.MODEL_CAVEAT]


def test_price_source_defaults_to_auto(monkeypatch, store_days):
    seen = []
    real = replay.run_replay
    monkeypatch.setattr(replay, "run_replay", lambda s, cfg, *a, **k: (
        seen.append((cfg.price_source, cfg.mode, cfg.strategy_name)), real(s, cfg, *a, **k))[1])
    _done(**{"from": store_days[0].isoformat(), "to": store_days[1].isoformat()})
    assert seen == [("auto", "single", "MyStrategy")]
    seen.clear()
    _done(children=[_child().to_dict()], **{"from": store_days[0].isoformat(),
                                            "to": store_days[1].isoformat()})
    assert seen == [("auto", "family", "MyStrategy")]


# ---- refusals ----------------------------------------------------------------------------

BAD_PARAMS = [
    ({"strategy": "MyStrategy"}, "strategy must be an object"),
    ({"strategy": None}, "strategy must be an object"),
    ({"strategy": [{"name": "MyStrategy"}]}, "strategy must be an object"),
    ({"strategy": {"name": "MyStrategy"}}, "strategy is missing the field 'direction'"),
    ({"strategy": {"direction": "bull_put"}}, "strategy is missing the field 'name'"),
    ({"strategy": {"name": "MyStrategy", "direction": "sideways"}},
     "strategy is not valid: Invalid direction: sideways"),
    ({"strategy": {"name": "MyStrategy", "direction": "bull_put", "conditions": ["x"]}},
     "strategy is not valid"),
    ({"strategy": {"name": "MyStrategy", "direction": "bull_put", "run_days": [7]}},
     "strategy is not valid: Invalid run_days"),
    ({"from": "2031-13-45"}, "from must be a date like 2026-07-01"),
    ({"to": "soon"}, "to must be a date like 2026-07-01"),
    ({"from": "2031-05-01", "to": "2031-04-01"}, "from must not be after to"),
    ({"price_source": "magic"}, "price_source must be auto, model or recorded"),
    ({"price_source": ["auto"]}, "price_source must be auto, model or recorded"),
    ({"holdout": "yes"}, "holdout must be true or false"),
    ({"holdout": 1}, "holdout must be true or false"),
    ({"with_children": "no"}, "with_children must be true or false"),
    ({"children": "MyChild"}, "children must be a list"),
    ({"children": {"name": "MyChild"}}, "children must be a list"),
    ({"children": ["MyChild"]}, "child 1 must be an object"),
    ({"children": [{"name": "MyChild"}]}, "child 1 is missing the field 'direction'"),
]


@pytest.mark.parametrize("override, message", BAD_PARAMS)
def test_bad_parameters_end_the_job_with_a_plain_message(override, message):
    job_id, status = _run(**override)
    assert status["state"] == "error"
    assert message in status["message"], status["message"]
    assert "Traceback" not in status["message"]
    with pytest.raises(KeyError):
        lab_jobs.load_run(job_id)
    assert _slot_is_free()


def test_a_missing_strategy_is_refused_plainly():
    params = _params()
    del params["strategy"]
    job_id = lab_jobs.start_job("replay", params)["job_id"]
    status = _wait_terminal(job_id)
    assert status["state"] == "error" and "strategy must be an object" in status["message"]


def test_a_child_of_another_parent_is_refused_plainly():
    child = _child()
    child.parent_name = "SomeoneElse"
    _, status = _run(children=[child.to_dict()])
    assert status["state"] == "error"
    assert status["message"] == "child 'MyChild' has parent 'SomeoneElse', not 'MyStrategy'"


@pytest.mark.parametrize("with_children", [True, False])
def test_a_child_is_not_replayed_on_its_own(monkeypatch, caplog, tmp_path, with_children):
    """A child's entries depend on its parent. The replay command and tune refuse a child named on
    its own; the Lab's picker lists child drafts, so the job refuses it too, in the command line's
    own words, as a plain refusal before any replay starts."""
    path = tmp_path / "strategies.json"
    path.write_text(json.dumps({"MyStrategy": _strategy().to_dict(),
                                "MyChild": _child().to_dict()}), encoding="utf-8")
    with pytest.raises(SystemExit) as cli:
        replay.main(["run", "--strategy", "MyChild", "--strategies", str(path)])

    def not_called(*args, **kwargs):
        raise AssertionError("the replay must not start for a child named on its own")

    monkeypatch.setattr(replay, "run_replay", not_called)
    caplog.set_level(logging.DEBUG, logger=lab_jobs.logger.name)
    job_id, status = _run(_child(), with_children=with_children)
    assert status["state"] == "error"
    assert status["message"] == ("strategy 'MyChild' is a child of 'MyStrategy'; "
                                 "replay its parent, which runs the whole family")
    assert status["message"] == str(cli.value)               # the same words as the command line
    records = [r for r in caplog.records if r.name == lab_jobs.logger.name]
    assert [r.levelno for r in records] == [logging.WARNING]      # one line, no traceback
    assert records[0].exc_info is None
    with pytest.raises(KeyError):
        lab_jobs.load_run(job_id)                            # nothing was saved
    assert _slot_is_free()


def _bear_call():
    strategy = _strategy().to_dict()
    strategy["direction"] = "bear_call"
    return strategy


def _trend_gated():
    return _strategy(extra=[("trend", {"enabled": True})]).to_dict()


@pytest.mark.parametrize("strategy, message", [
    (_bear_call, "only implements bull_put"),
    (_trend_gated, "cannot faithfully evaluate"),
])
def test_unsupported_rules_are_refused_before_the_replay_with_a_warning_only(
        monkeypatch, caplog, strategy, message):
    def not_called(*args, **kwargs):
        raise AssertionError("the replay must not start for a strategy it refuses")

    monkeypatch.setattr(replay, "run_replay", not_called)
    caplog.set_level(logging.DEBUG, logger=lab_jobs.logger.name)
    _, status = _run(Strategy.from_dict(strategy()))
    assert status["state"] == "error" and message in status["message"]
    records = [r for r in caplog.records if r.name == lab_jobs.logger.name]
    assert [r.levelno for r in records] == [logging.WARNING]      # one line, no traceback
    assert records[0].exc_info is None


def test_a_refused_replay_does_not_touch_the_store_or_leave_files(store_root):
    before = sorted(p.name for p in store_root.rglob("*"))
    _run(**{"price_source": "magic"})
    _run(**{"from": "2040-01-01"})
    assert sorted(p.name for p in store_root.rglob("*")) == before
    assert not resources.LAB_RUNS_DIR.exists() or not list(resources.LAB_RUNS_DIR.iterdir())


def _slot_is_free():
    try:
        jobs.claim_slot("probe")
    except RuntimeError:
        return False
    jobs.release_slot("probe")
    return True


# ---- progress and cancel -----------------------------------------------------------------

def test_progress_runs_from_zero_to_one_and_names_the_batches(monkeypatch, tmp_path, store_days):
    monkeypatch.setattr(replay, "CHUNK_DAYS", 10)                # four batches over 40 days
    seen = []
    ctx = lab_jobs.JobContext(progress=lambda fraction, message: seen.append((fraction, message)),
                              cancelled=lambda: False, state=None, ib=None, loop=None,
                              tmpdir=tmp_path)
    result = lab_jobs._run_replay(
        _params(**{"from": store_days[0].isoformat(), "to": store_days[39].isoformat()}), ctx)
    json.dumps(result, allow_nan=False)                  # the runner's own return is plain JSON
    fractions = [f for f, _ in seen]
    assert fractions == sorted(fractions) and fractions[0] == 0.0 and fractions[-1] == 1.0
    assert all(isinstance(f, float) and 0.0 <= f <= 1.0 for f in fractions)
    assert seen[0][1].startswith("Loading days")
    messages = [m for _, m in seen]
    assert any("1/4" in m for m in messages) and any("4/4" in m for m in messages)
    assert result["holdout"]["active"] is True            # 40 days: exactly the minimum


def test_cancel_stops_the_replay_between_batches_and_ends_cancelled(monkeypatch):
    monkeypatch.setattr(replay, "CHUNK_DAYS", 2)                 # 30 batches over 60 days
    real = replay.compute_days
    calls, entered, proceed = [], threading.Event(), threading.Event()

    def slow_first(payload):
        calls.append(1)
        if len(calls) == 1:
            entered.set()
            assert proceed.wait(30)
        return real(payload)

    monkeypatch.setattr(replay, "compute_days", slow_first)
    crashes = []                                         # an exception that escapes the worker
    monkeypatch.setattr(threading, "excepthook", lambda args: crashes.append(args.exc_type))
    before = set(threading.enumerate())
    job_id = lab_jobs.start_job("replay", _params())["job_id"]
    assert entered.wait(30), "the replay never started"
    active = lab_jobs.active_job()                       # a reloaded page finds the running job
    assert (active["job_id"], active["kind"], active["state"]) == (job_id, "replay", "running")
    with pytest.raises(RuntimeError, match="a replay job is already running"):
        lab_jobs.start_job("replay", _params())          # one heavy job at a time
    assert lab_jobs.cancel(job_id) is True
    proceed.set()
    status = _wait_terminal(job_id)
    assert status["state"] == "cancelled"
    for worker in set(threading.enumerate()) - before:   # let the worker thread end, then see
        worker.join(30)                                  # that the cancel left it quietly
    assert crashes == []
    assert len(calls) == 1                               # the batch in flight finished, no more
    assert lab_jobs.get_result(job_id) is None
    assert _slot_is_free() and lab_jobs.active_job() is None
    with pytest.raises(KeyError):                        # a cancelled run is not saved
        lab_jobs.load_run(job_id)


def test_cancel_before_the_replay_starts_runs_nothing(monkeypatch):
    started = threading.Event()
    release = threading.Event()
    real_window = lab_jobs._replay_window

    def held_window(start, end):
        started.set()
        assert release.wait(30)
        return real_window(start, end)

    started_replays = []                                 # recorded, not raised: a raise after
    monkeypatch.setattr(lab_jobs, "_replay_window", held_window)     # Cancel reads as the cancel
    monkeypatch.setattr(replay, "run_replay", lambda *args, **kwargs: started_replays.append(1))
    job_id = lab_jobs.start_job("replay", _params())["job_id"]
    assert started.wait(30)
    lab_jobs.cancel(job_id)
    release.set()
    assert _wait_terminal(job_id)["state"] == "cancelled"
    assert started_replays == []                         # a cancelled job never starts the replay
    assert _slot_is_free()


def test_cancel_terminates_the_process_pool(monkeypatch):
    monkeypatch.setenv("SIM_WORKERS", "2")
    monkeypatch.setattr(replay, "CHUNK_DAYS", 10)                # six batches for two workers
    ended = []                                           # how the replay ended its pool
    real_spawn = replay.spawn_pool

    def spy_spawn(workers):
        pool = real_spawn(workers)
        for how in ("close", "terminate"):
            setattr(pool, how, lambda real=getattr(pool, how), how=how: (
                ended.append(how), real())[1])
        return pool

    monkeypatch.setattr(replay, "spawn_pool", spy_spawn)
    before = set(multiprocessing.active_children())
    job_id = lab_jobs.start_job("replay", _params())["job_id"]
    deadline = time.time() + 30
    while not lab_jobs.get_status(job_id)["message"].startswith("Loading days"):
        assert time.time() < deadline, "the replay never reached its loading step"
        time.sleep(0.002)
    lab_jobs.cancel(job_id)                              # the pool is still starting up
    assert _wait_terminal(job_id, timeout=120)["state"] == "cancelled"
    assert ended == ["terminate"]                        # cut short, not closed after the last batch
    assert set(multiprocessing.active_children()) <= before      # no worker left behind
    assert _slot_is_free()


# ---- over HTTP ---------------------------------------------------------------------------

def _poll(client, job_id, timeout=60.0):
    deadline = time.time() + timeout
    body = None
    while time.time() < deadline:
        body = client.get(f"/api/lab/jobs/{job_id}").json()
        if body["state"] in TERMINAL:
            return body
        time.sleep(0.02)
    raise AssertionError(f"lab job never finished: {body}")


def test_replay_runs_through_the_job_routes(api, store_days):
    window = {"from": store_days[0].isoformat(), "to": store_days[39].isoformat()}
    body = {"kind": "replay", "params": _params(**window)}
    job_id = api.post("/api/lab/jobs", json=body).json()["job_id"]
    status = _poll(api, job_id)
    assert status["state"] == "done" and status["kind"] == "replay"
    result = api.get(f"/api/lab/jobs/{job_id}/result").json()
    assert set(result) == RESULT_KEYS
    assert result["holdout"]["active"] is True                    # 40 days: 30 tuned, 10 held out
    assert len(result["holdout"]["tuned_dates"]) == 30
    assert len(result["holdout"]["held_out_dates"]) == 10
    assert result["caveats"] == [replay.MODEL_CAVEAT]
    runs = api.get("/api/lab/runs").json()["runs"]
    assert (runs[0]["kind"], runs[0]["strategy_name"], runs[0]["holdout_active"]) == (
        "replay", "MyStrategy", True)


def test_a_refused_replay_reads_as_a_plain_failure_over_http(api, monkeypatch, tmp_path):
    monkeypatch.setattr(history, "HISTORY_DIR", tmp_path / "no_such_store")
    job_id = api.post("/api/lab/jobs", json={"kind": "replay", "params": _params()}).json()["job_id"]
    status = _poll(api, job_id)
    assert status["state"] == "error" and status["message"] == NO_HISTORY
    answer = api.get(f"/api/lab/jobs/{job_id}/result")
    assert answer.status_code == 409
    assert answer.json()["detail"] == f"job failed: {NO_HISTORY}"
