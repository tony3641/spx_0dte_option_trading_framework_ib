# tests/test_sim_tune.py
"""Tests for the strategy-tuning variant runner (tune.py)."""
import copy
import csv
import json
import os

import pytest

from spx_trade_desk.sim import jobs
from spx_trade_desk.sim import tune
from spx_trade_desk.strategy.models import Condition, Strategy

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "SPX_1min_10d.csv")
CONFIG_BYTES = os.path.join(os.path.dirname(__file__), "..", "config", "strategies.json")


def _strategy(name: str = "T") -> Strategy:
    """Minimal simulable bull_put (same shape as tests/test_sim_engine.py's helper)."""
    return Strategy.from_dict({
        "name": name,
        "direction": "bull_put",
        "conditions": [
            {"kind": "short_delta", "params": {"min": 0.30, "max": 0.45}},
            {"kind": "spread_width", "params": {"min": 40, "max": 65}},
            {"kind": "credit", "params": {"min": 3.0}},
            {"kind": "entry_window", "params": {"start": "09:35", "end": "10:00"}},
        ],
        "exit_rules": {"stop_loss": {"multiplier": 6.0}},
        "budget": None,
    })


def _spec(**kw):
    d = dict(
        slug="test-tune",
        strategy="T",
        dataset={"source": "csv", "csv_path": FIXTURE, "bar_size": "1m", "spot0": 7718.36,
                 "lookback_days": 10},
        run={"n_paths": 40, "chunk_size": 20, "bootstrap_seqs": 50, "bootstrap_len": 20},
        stress={},
        variants=[
            {"name": "credit_floor", "knobs": {"credit.min": 99.0}},   # enters nothing
            {"name": "delta_band", "knobs": {"short_delta.min": 0.10,
                                             "short_delta.max": 0.45}},
        ],
    )
    d.update(kw)
    return d


_QUIET = lambda *a, **k: None  # noqa: E731


@pytest.fixture(autouse=True)
def _clean():
    jobs.reset_registry()
    jobs._STRATEGY_CACHE.clear()
    yield
    jobs.reset_registry()
    jobs._STRATEGY_CACHE.clear()


# ---------------------------------------------------------------- knob application

def test_apply_knobs_whitelist_and_unknown_raises():
    s = _strategy()
    tune.apply_knobs(s, {"short_delta.min": 0.05, "entry_window.start": "9:45",
                             "exit.stop_multiplier": 4.0, "take_profit.pct": 0.5})
    by_kind = {c.kind: c for c in s.conditions}
    assert by_kind["short_delta"].params["min"] == 0.05
    assert by_kind["entry_window"].params["start"] == "09:45"   # normalized HH:MM
    assert s.exit_rules.stop_loss.multiplier == 4.0
    assert s.exit_rules.take_profit.mode == "pct_credit"
    assert s.exit_rules.take_profit.value == 0.5
    # None unsets: TP cleared, credit.max param removed (extract_conditions inf bound)
    tune.apply_knobs(s, {"take_profit.pct": None, "credit.max": None,
                             "volatility.vix_enabled": True, "volatility.vix_op": "below",
                             "volatility.vix_value": 13})
    assert s.exit_rules.take_profit is None
    vol = {c.kind: c for c in s.conditions}["volatility"]
    assert vol.params["vix_enabled"] is True and vol.params["vix_op"] == "below"
    with pytest.raises(ValueError, match="allowed knobs"):
        tune.apply_knobs(_strategy(), {"trend.period": 14})
    with pytest.raises(ValueError, match="vix_op"):
        tune.apply_knobs(_strategy(), {"volatility.vix_op": "sideways"})


def test_apply_knobs_does_not_mutate_the_original():
    s = _strategy()
    orig = copy.deepcopy(s)
    tune.apply_knobs(copy.deepcopy(s), {"short_delta.max": 0.50})
    assert s.to_dict() == orig.to_dict()


# ---------------------------------------------------------------- fail-fast guards

def test_unsupported_live_strategy_fails_before_compute(tmp_path):
    trendy = _strategy("TRENDY")
    trendy.conditions.append(Condition(kind="trend",
                                       params={"indicator": "rsi", "period": 14}))
    with pytest.raises(ValueError, match="trend"):
        tune.run_experiment(_spec(strategy="TRENDY"), str(tmp_path / "out"),
                                strategies={"TRENDY": trendy}, log=_QUIET)
    assert not os.path.exists(tmp_path / "out")   # rejected before any artifact/IO


def test_unknown_strategy_and_bad_spec_fail_clean(tmp_path):
    with pytest.raises(ValueError, match="unknown strategy"):
        tune.run_experiment(_spec(strategy="Nope"), str(tmp_path),
                                strategies={"T": _strategy()}, log=_QUIET)
    with pytest.raises(ValueError, match="spec key"):
        tune.run_experiment(_spec(bogus_key=1), str(tmp_path),
                                strategies={"T": _strategy()}, log=_QUIET)
    with pytest.raises(ValueError, match="reserved"):
        spec = _spec(variants=[{"name": "baseline", "knobs": {}}])
        tune.run_experiment(spec, str(tmp_path),
                                strategies={"T": _strategy()}, log=_QUIET)


# ---------------------------------------------------------------- pipeline runs

def test_runner_crn_identical_market_paths(tmp_path):
    """Same seed + identical cfg => byte-identical spot paths across variants."""
    results = tune.run_experiment(_spec(), str(tmp_path),
                                      strategies={"T": _strategy()}, log=_QUIET)
    assert results["meta"]["crn_ok"] is True
    assert [p["name"] for p in results["variants"]] == \
        ["baseline", "credit_floor", "delta_band"]


def test_runner_is_deterministic_across_invocations(tmp_path):
    out1, out2 = tmp_path / "a", tmp_path / "b"
    for out in (out1, out2):
        tune.run_experiment(_spec(), str(out), strategies={"T": _strategy()},
                                log=_QUIET)
    a = (out1 / "results.csv").read_bytes()
    b = (out2 / "results.csv").read_bytes()
    assert a == b


def test_runner_injects_overridden_strategy_without_touching_config_file(tmp_path):
    with open(CONFIG_BYTES, "rb") as f:
        before = f.read()
    results = tune.run_experiment(_spec(), str(tmp_path),
                                      strategies={"T": _strategy()}, log=_QUIET)
    with open(CONFIG_BYTES, "rb") as f:
        assert f.read() == before                     # live config untouched
    by_name = {p["name"]: p for p in results["variants"]}
    base, floored = by_name["baseline"]["cell"], by_name["credit_floor"]["cell"]
    assert base["stats"]["entered"] > 0               # the strategy trades as-is...
    assert floored["stats"]["never_entered_pct"] == 1.0   # ...and the knob took effect


def test_runner_writes_csv_and_json_schemas(tmp_path):
    tune.run_experiment(_spec(), str(tmp_path), strategies={"T": _strategy()},
                            log=_QUIET)
    with open(tmp_path / "results.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
        assert rows[0].keys() == dict.fromkeys(tune.CSV_COLUMNS).keys()
    assert len(rows) == 3                             # baseline + 2 variants, 1 seed
    data = json.loads((tmp_path / "results.json").read_text(encoding="utf-8"))
    assert set(data) == {"meta", "variants"}
    m = data["meta"]
    assert m["strategy"] == "T" and m["crn_ok"] is True and m["seeds"] == [42]
    for p in data["variants"]:
        assert set(p) == {"name", "seed", "knobs", "cell", "run_meta"}
        assert set(p["cell"]) >= {"stats", "breakdown", "dd", "ruin_prob", "fan"}


def test_runner_multi_seed_rows(tmp_path):
    results = tune.run_experiment(_spec(), str(tmp_path), seeds=[42, 43],
                                      strategies={"T": _strategy()}, log=_QUIET)
    assert results["meta"]["seeds"] == [42, 43]
    names = [p["name"] for p in results["variants"]]
    assert names == ["baseline", "credit_floor", "delta_band"] * 2
    with open(tmp_path / "results.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert [r["seed"] for r in rows] == ["42", "42", "42", "43", "43", "43"]


def test_main_cli_smoke_end_to_end(tmp_path, monkeypatch):
    # Hermetic store: main() reads the live store, so patch it (run_experiment
    # imports load_strategies at call time).
    monkeypatch.setattr("spx_trade_desk.strategy.store.load_strategies",
                        lambda path=None: {"T": _strategy()})
    spec_path = tmp_path / "variants.json"
    spec_path.write_text(json.dumps(_spec()), encoding="utf-8")
    rc = tune.main(["--spec", str(spec_path), "--out", str(tmp_path / "out"),
                        "--smoke", "--n-paths", "100", "--seed", "42"])
    assert rc == 0
    assert (tmp_path / "out" / "results.csv").exists()
    data = json.loads((tmp_path / "out" / "results.json").read_text(encoding="utf-8"))
    assert data["meta"]["smoke"] is True
    assert data["meta"]["run"]["n_paths"] == 100   # explicit --n-paths beats smoke default


def test_removed_stress_keys_are_dropped_with_a_warning(capsys):
    spec = tune.validate_spec(_spec(stress={"vol_beta": 0.75, "skew_t_gamma": 0.4,
                                            "skew_beta": 1.0}))
    assert spec["stress"] == {"skew_beta": 1.0}
    err = capsys.readouterr().err
    assert "vol_beta" in err and "skew_t_gamma" in err


def test_pricing_tier_is_a_stress_key():
    assert tune.validate_spec(_spec(stress={"pricing_tier": "cold"}))["stress"] == {"pricing_tier": "cold"}


# ---------------------------------------------------------------- replay (real days)
# An invented history store in tmp_path: four quiet sessions in a week of 2027 that has no
# FOMC, NFP or half day. Nothing reads the developer's store or fill calibration.

REPLAY_DAYS = ("2027-11-15", "2027-11-16", "2027-11-17", "2027-11-18")


def _write_history(root) -> None:
    import numpy as np
    import pandas as pd
    spx, vix1d = [], []
    for d in REPLAY_DAYS:
        ts = pd.date_range(f"{d} 09:31", f"{d} 16:00", freq="1min")
        close = 4000.0 + 0.5 * np.sin(np.linspace(0.0, 6.0, len(ts)))
        stamps = ts.strftime("%Y-%m-%d %H:%M:%S")
        spx.append(pd.DataFrame({"ts": stamps, "open": close, "high": close + 0.5,
                                 "low": close - 0.5, "close": close}))
        vix1d.append(pd.DataFrame({"ts": stamps, "open": 15.0, "high": 15.0,
                                   "low": 15.0, "close": 15.0}))
    root.mkdir(parents=True, exist_ok=True)
    pd.concat(spx).to_csv(root / "SPX_1m_2027.csv", index=False)
    pd.concat(vix1d).to_csv(root / "VIX1D_1m_2027.csv", index=False)


def _replay_strategy(name: str = "MyStrategy") -> Strategy:
    return Strategy.from_dict({
        "name": name,
        "direction": "bull_put",
        "conditions": [
            {"kind": "short_delta", "params": {"min": 0.10, "max": 0.30}},
            {"kind": "spread_width", "params": {"min": 10, "max": 20}},
            {"kind": "credit", "params": {"min": 0.10}},
            {"kind": "entry_window", "params": {"start": "10:00", "end": "10:30"}},
        ],
        "exit_rules": {"stop_loss": {"multiplier": 2.0}},
        "budget": None,
    })


def _replay_spec(**dataset):
    ds = {"source": "replay", "from": REPLAY_DAYS[0], "to": REPLAY_DAYS[-1]}
    ds.update(dataset)
    return dict(slug="test-replay", strategy="MyStrategy", dataset=ds,
                stress={},
                variants=[{"name": "credit_floor", "knobs": {"credit.min": 99.0}},
                          {"name": "stop_wide", "knobs": {"exit.stop_multiplier": 4.0}}])


def test_replay_spec_runs_baseline_first_on_identical_days(tmp_path):
    root = tmp_path / "history"
    _write_history(root)
    results = tune.run_experiment(_replay_spec(), str(tmp_path / "out"),
                                  strategies={"MyStrategy": _replay_strategy()}, log=_QUIET,
                                  history_root=root, library_root=tmp_path / "no_library")
    names = [p["name"] for p in results["variants"]]
    assert names == ["baseline", "credit_floor", "stop_wide"]
    assert results["meta"]["source"] == "replay"
    assert results["meta"]["days"] == list(REPLAY_DAYS)
    assert results["meta"]["same_days"] is True
    for p in results["variants"]:
        assert p["days"] == list(REPLAY_DAYS)            # every variant saw the same days
    by_name = {p["name"]: p["summary"] for p in results["variants"]}
    assert by_name["baseline"]["traded"] > 0             # the strategy trades as-is...
    assert by_name["credit_floor"]["traded"] == 0        # ...and the knob took effect

    with open(tmp_path / "out" / "results.csv", newline="", encoding="utf-8") as f:
        rows = list(csv.DictReader(f))
    assert [r["variant"] for r in rows] == names
    assert list(rows[0].keys()) == ["variant", "total", "y2027", "win_rate", "max_dd",
                                    "worst_day", "stops", "cvar5", "days_traded", "knobs"]
    assert rows[1]["days_traded"] == "0" and float(rows[1]["y2027"]) == 0.0
    assert json.loads(rows[2]["knobs"]) == {"exit.stop_multiplier": 4.0}
    data = json.loads((tmp_path / "out" / "results.json").read_text(encoding="utf-8"))
    assert data["meta"]["days"] == list(REPLAY_DAYS)


def test_replay_rejects_seeds(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("spx_trade_desk.strategy.store.load_strategies",
                        lambda path=None: {"MyStrategy": _replay_strategy()})
    root = tmp_path / "history"
    _write_history(root)
    with pytest.raises(ValueError, match="seed"):
        tune.run_experiment(_replay_spec(), str(tmp_path / "out"), seeds=[42, 43],
                            strategies={"MyStrategy": _replay_strategy()}, log=_QUIET,
                            history_root=root)
    assert not os.path.exists(tmp_path / "out")          # refused before any compute
    spec_path = tmp_path / "variants.json"
    spec_path.write_text(json.dumps(_replay_spec()), encoding="utf-8")
    assert tune.main(["--spec", str(spec_path), "--out", str(tmp_path / "cli"),
                      "--seeds", "42,43"]) == 2
    assert "no seed" in capsys.readouterr().err
    assert not os.path.exists(tmp_path / "cli")


def test_replay_dataset_keys_validated():
    assert tune.validate_spec(_replay_spec())["dataset"]["from"] == REPLAY_DAYS[0]
    with pytest.raises(ValueError, match="ISO date"):
        tune.validate_spec(_replay_spec(**{"from": "11/15/2027"}))
    with pytest.raises(ValueError, match="from .* after .*to"):
        tune.validate_spec(_replay_spec(**{"from": "2027-11-18", "to": "2027-11-15"}))
    with pytest.raises(ValueError, match="replay"):        # bar-file keys do not apply
        tune.validate_spec(_replay_spec(csv_path="bars.csv"))
    with pytest.raises(ValueError, match="run.seed"):      # no seed, no paths
        tune.validate_spec({**_replay_spec(), "run": {"seed": 42}})
    with pytest.raises(ValueError, match="stress.atm_iv"):  # path dials have no path here
        tune.validate_spec({**_replay_spec(), "stress": {"atm_iv": 0.2}})
    with pytest.raises(ValueError, match="replay"):        # from/to need the replay source
        tune.validate_spec(_spec(dataset={"source": "csv", "csv_path": FIXTURE,
                                          "from": "2027-11-15"}))


# ---------------------------------------------------------------- final review fixes

def test_stop_slippage_is_a_stress_key_for_monte_carlo_and_replay():
    """The Monte Carlo opts in to the calibrated stop slippage (or ticks) only explicitly."""
    spec = tune.validate_spec(_spec(stress={"stop_slippage": "calibrated"}))
    assert tune._build_cfg(spec, seed=42).stop_slippage == "calibrated"
    assert tune._build_cfg(tune.validate_spec(_spec()), seed=42).stop_slippage == "auto"
    replay_spec = tune.validate_spec({**_replay_spec(), "stress": {"stop_slippage": 2}})
    assert tune._replay_cfg(replay_spec, "MyStrategy").stop_slippage == 2


def _write_vix(root, days=REPLAY_DAYS) -> None:
    import pandas as pd
    frames = []
    for d in days:
        ts = pd.date_range(f"{d} 09:31", f"{d} 16:00", freq="1min").strftime("%Y-%m-%d %H:%M:%S")
        frames.append(pd.DataFrame({"ts": ts, "open": 16.0, "high": 16.0, "low": 16.0,
                                    "close": 16.0}))
    pd.concat(frames).to_csv(root / "VIX_1m_2027.csv", index=False)


def test_replay_echoes_each_distinct_warning_and_caveat_once(tmp_path):
    root = tmp_path / "history"
    _write_history(root)
    lines = []
    results = tune.run_experiment(_replay_spec(), str(tmp_path / "out"),
                                  strategies={"MyStrategy": _replay_strategy()},
                                  log=lines.append, history_root=root,
                                  library_root=tmp_path / "no_library")
    metas = [p["replay_meta"] for p in results["variants"]]
    notes = {w for m in metas for w in m["warnings"]} | {c for m in metas for c in m["caveats"]}
    assert any("no fill calibration" in n for n in notes)       # the invented store has none
    assert any(m["caveats"] for m in metas)                      # model-priced days
    for n in notes:
        assert sum(n in line for line in lines) == 1, n          # three runs, echoed once


def _vix_variant_spec():
    spec = _replay_spec()
    spec["variants"] = [{"name": "calm_only", "knobs": {"volatility.vix_enabled": True,
                                                        "volatility.vix_op": "below",
                                                        "volatility.vix_value": 20.0}}]
    return spec


def test_replay_refuses_vix_knob_variants_without_minute_vix(tmp_path, capsys):
    root = tmp_path / "history"
    _write_history(root)                                         # SPX and VIX1D, no VIX
    with pytest.raises(ValueError, match="1-minute VIX"):
        tune.run_experiment(_vix_variant_spec(), str(tmp_path / "out"),
                            strategies={"MyStrategy": _replay_strategy()}, log=_QUIET,
                            history_root=root, library_root=tmp_path / "no_library")
    assert not os.path.exists(tmp_path / "out")                  # refused before any compute


def test_replay_refuses_a_vix_gated_strategy_without_minute_vix(tmp_path):
    root = tmp_path / "history"
    _write_history(root)
    gated = _replay_strategy()
    gated.conditions.append(type(gated.conditions[0])(
        kind="volatility", enabled=True,
        params={"vix_enabled": True, "vix_op": "below", "vix_value": 20.0}))
    with pytest.raises(ValueError, match="1-minute VIX"):
        tune.run_experiment(_replay_spec(), str(tmp_path / "out"),
                            strategies={"MyStrategy": gated}, log=_QUIET,
                            history_root=root, library_root=tmp_path / "no_library")
    assert not os.path.exists(tmp_path / "out")
    _write_vix(root)                                             # every day has 1-minute VIX
    res = tune.run_experiment(_vix_variant_spec(), str(tmp_path / "out"),
                              strategies={"MyStrategy": gated}, log=_QUIET,
                              history_root=root, library_root=tmp_path / "no_library")
    assert all(p["replay_meta"]["vix_gate_unavailable_days"] == 0 for p in res["variants"])


def test_replay_vix_refusal_is_exit_code_2(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr("spx_trade_desk.strategy.store.load_strategies",
                        lambda path=None: {"MyStrategy": _replay_strategy()})
    root = tmp_path / "history"
    _write_history(root)
    monkeypatch.setattr("spx_trade_desk.sim.history.HISTORY_DIR", root)
    spec_path = tmp_path / "variants.json"
    spec_path.write_text(json.dumps(_vix_variant_spec()), encoding="utf-8")
    assert tune.main(["--spec", str(spec_path), "--out", str(tmp_path / "cli")]) == 2
    assert "1-minute VIX" in capsys.readouterr().err
    assert not os.path.exists(tmp_path / "cli")


@pytest.mark.parametrize("flag", [["--bar-size", "5m"], ["--spot0", "4000"]])
def test_replay_refuses_bar_size_and_spot0_cli_overrides(tmp_path, monkeypatch, capsys, flag):
    monkeypatch.setattr("spx_trade_desk.strategy.store.load_strategies",
                        lambda path=None: {"MyStrategy": _replay_strategy()})
    root = tmp_path / "history"
    _write_history(root)
    monkeypatch.setattr("spx_trade_desk.sim.history.HISTORY_DIR", root)
    spec_path = tmp_path / "variants.json"
    spec_path.write_text(json.dumps(_replay_spec()), encoding="utf-8")
    assert tune.main(["--spec", str(spec_path), "--out", str(tmp_path / "cli")] + flag) == 2
    assert flag[0] in capsys.readouterr().err                     # names the flag, not a key
    assert not os.path.exists(tmp_path / "cli")
