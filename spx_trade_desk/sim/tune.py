"""Deterministic variant runner for agent-driven strategy tuning.

Executes NAMED KNOB VARIANTS of ONE live strategy (config/strategies.json)
through the MC stress simulator, or through the real days of the local history
store (``dataset.source = "replay"``), without ever writing to the live config.

Design contract (methodology: one knob at a time, judgment-driven, no sweeps):
  - A spec JSON defines GLOBAL dataset / run / stress blocks shared by every
    variant plus a list of named knob variants. Because cfg is identical
    across variants (same seed, bars, n_paths, one sweep cell), the simulator's
    per-cell seed streams (SeedSequence(entropy=cfg.seed, spawn_key=(ci, ch)))
    replay identical spot paths -- free common random numbers, so metric
    differences are attributable to the knobs alone.
  - Overrides are injected in memory via the `state` stub consumed by
    sim_jobs._get_strategy; config/strategies.json is never touched here.
  - A "baseline" variant (the live config, no overrides) is always run first
    so every variant row has a paired comparison.

Usage (from the repo root):
    python sim_tune.py --strategy MyStrategy --spec docs/experiments/<slug>/variants.json
    python sim_tune.py --spec spec.json --out docs/experiments/<slug> --smoke
    python sim_tune.py --spec spec.json --seeds 42,43,44     # robustness gate

Outputs into --out: results.csv (one row per variant x seed) and results.json
(full cell payloads + provenance). See .claude/skills/strategy-tuning/.

Replay (``"dataset": {"source": "replay", "from": "YYYY-MM-DD", "to": "YYYY-MM-DD"}``, both
optional, default the store's first / last day): ``replay.run_replay`` runs the baseline and
then every variant on the same days of the store, so the days themselves are the paired
sample. It is deterministic and has no seed: ``--seed`` / ``--seeds`` and ``--n-paths`` are
refused, and so are ``--bar-size`` / ``--spot0`` and, when a day in the window lacks 1-minute
VIX, a ``volatility.*`` variant or a VIX-gated strategy (replay would run the gate off). It
runs the named strategy without its children (``replay run`` replays the family). results.csv then holds REPLAY_COLUMNS (one ``y<YYYY>`` net column per year traded by
any run), and results.json each run's summary and replay meta. A ``holdout`` key in the replay
dataset (a fraction strictly between 0 and 1) splits each run's replayed days into the tuned
and the held-out span with ``sim.holdout``: every variant then also carries its per-day rows
(``days_rows``), ``summary_tuned`` and ``summary_held_out``, results.csv gains
``tuned_total`` and ``held_out_total``, and the top-level meta gains a ``holdout`` block.
Without the key the output is unchanged.
"""
import argparse
import copy
import csv
import json
import os
import re
import sys
import time
from datetime import date, datetime
from types import SimpleNamespace
from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from spx_trade_desk.resources import EXPERIMENTS_DIR
from spx_trade_desk.sim.config import REMOVED_KEYS, SimRunConfig, removed_key_warnings
from spx_trade_desk.sim.data import load_bars
from spx_trade_desk.sim.engine import _reject_unsupported_strategy
from spx_trade_desk.sim.jobs import execute_pipeline
from spx_trade_desk.strategy.models import (Condition, StopLoss, Strategy, TakeProfit,
                                            _whole_or_raw)
from spx_trade_desk.strategy.rules import wave_problems

# Dotted knob paths the runner knows how to apply. Deliberately a subset of what
# the sim consumes: trend / atm_iv gates and non-pct take-profit modes are NOT
# simulable (sim_engine._reject_unsupported_strategy / run_exits), so they are
# not tunable through this runner. Child triggers/parent fields are reserved for
# family mode (not implemented here yet).
KNOB_WHITELIST = (
    "short_delta.min", "short_delta.max",
    "spread_width.min", "spread_width.max",
    "credit.min", "credit.max",
    "entry_window.start", "entry_window.end",
    "volatility.vix_enabled", "volatility.vix_op", "volatility.vix_value",
    "exit.stop_multiplier",
    "take_profit.pct",
    "budget",
    # piece-2 rules (spec 5.7): VIX1D distance bounds and the daily stop cap
    "short_distance.min_sd", "short_distance.max_sd", "short_distance.min_points",
    "daily_stop_cap",
)
# The piece-2 rule knobs above. A spec that uses none of them records the same knob_whitelist
# in its results meta as before they existed (the meta lists the base knobs plus the rule and
# wave knobs the variants actually use).
_RULE_KNOBS = ("short_distance.min_sd", "short_distance.max_sd", "short_distance.min_points",
               "daily_stop_cap")
# Per-wave knobs "wave{N}.<field>", N = 1..the baseline's number of waves (checked on apply).
WAVE_KNOB_FIELDS = ("start", "end", "budget", "carry_surplus", "min_lots", "max_lots",
                    "reentries", "wait_for_previous")
_WAVE_KNOB_RE = re.compile(
    r"^wave([1-9][0-9]?)\.(start|end|budget|carry_surplus|min_lots|max_lots|reentries"
    r"|wait_for_previous)$")
NO_ENTRY_WINDOW_KNOB = ("entry_window knobs don't apply to a strategy with waves; "
                        "use waveN.start / waveN.end")


def is_known_knob(name: str) -> bool:
    """True for a ``KNOB_WHITELIST`` knob or a ``wave{N}.<field>`` knob (N = 1..99)."""
    return isinstance(name, str) and (name in KNOB_WHITELIST or bool(_WAVE_KNOB_RE.match(name)))


def allowed_knob_names() -> List[str]:
    """The names an unknown-knob message lists: the whitelist plus the per-wave pattern."""
    return list(KNOB_WHITELIST) + [f"waveN.{f}" for f in WAVE_KNOB_FIELDS]


def _meta_whitelist(spec: dict) -> List[str]:
    used = {k for v in spec.get("variants") or [] for k in (v.get("knobs") or {})}
    base = [k for k in KNOB_WHITELIST if k not in _RULE_KNOBS]
    return base + [k for k in _RULE_KNOBS if k in used] + sorted(
        k for k in used if _WAVE_KNOB_RE.match(k))

_DATASET_KEYS = ("source", "csv_path", "bar_size", "spot0", "lookback_days", "from", "to",
                 "holdout")
_REPLAY_DATASET_KEYS = ("source", "from", "to", "holdout")
# Replay prices from the real day (tables per day by tier "auto"): the path-model and pricer
# dials have nothing to act on, so a replay spec refuses them rather than ignoring them.
_REPLAY_STRESS_KEYS = ("stop_extra", "stop_slippage", "tick_size", "ladder_range_pct")
_SOURCES = ("csv", "yfinance", "auto", "replay")
_RUN_KEYS = ("seed", "n_paths", "chunk_size", "equity", "ruin_threshold_pct",
             "bootstrap_seqs", "bootstrap_len")
# Market/pricing stress dials + fill model, frozen for the whole experiment.
_STRESS_KEYS = ("nu_override", "gamma_mult", "flat_iv", "atm_iv", "vol_cap_mult",
                "skew_beta", "budget_beta", "pricing_tier", "stop_extra", "tick_size",
                "ladder_range_pct",
                # "auto" (default): stop_extra on the Monte Carlo, the calibrated median on a
                # replay; "calibrated" or ticks opt the Monte Carlo in explicitly
                "stop_slippage")

CSV_COLUMNS = ("variant", "seed", "mean", "median", "std", "win_rate", "cvar5",
               "cvar1", "worst_day", "n", "entered", "never_entered_pct",
               "expired", "stop", "take_profit", "never", "ruin_prob",
               "dd_mean", "dd_p95", "dd_worst", "knobs")
# Replay results.csv: the y<YYYY> net columns (one per year any run traded) go after "total".
REPLAY_COLUMNS = ("variant", "total", "win_rate", "max_dd", "worst_day", "stops", "cvar5",
                  "days_traded", "knobs")


def _whitelist_err(kind: str, bad: str, allowed) -> ValueError:
    return ValueError(
        f"unknown {kind}: {bad!r}\nallowed {kind}s:\n  " + "\n  ".join(allowed))


def _as_float(name: str, v: Any, lo: Optional[float] = None,
              hi: Optional[float] = None) -> float:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        raise ValueError(f"{name} must be a number, got {v!r}")
    f = float(v)
    if (lo is not None and f < lo) or (hi is not None and f > hi):
        bound = f">= {lo}" if hi is None else (f"<= {hi}" if lo is None else f"in [{lo}, {hi}]")
        raise ValueError(f"{name} must be {bound}, got {f}")
    return f


_HM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")


def _as_hhmm(name: str, v: Any) -> str:
    if not isinstance(v, str) or not (m := _HM_RE.match(v.strip())):
        raise ValueError(f"{name} must be a 24h 'HH:MM' time, got {v!r}")
    h, minute = int(m.group(1)), int(m.group(2))
    if h > 23 or minute > 59:
        raise ValueError(f"{name} is not a valid time: {v!r}")
    return f"{h:02d}:{minute:02d}"


def _condition(strategy: Strategy, kind: str) -> Condition:
    for c in strategy.conditions:
        if c.kind == kind:
            return c
    c = Condition(kind=kind, enabled=True, params={})
    strategy.conditions.append(c)
    return c


def _set_param(strategy: Strategy, kind: str, key: str, value: Any) -> None:
    """Set a condition param; None unsets it (extract_conditions' unset-bound semantics)."""
    cond = _condition(strategy, kind)
    if value is None:
        cond.params.pop(key, None)
    else:
        cond.params[key] = value


def _apply_wave_knob(strategy: Strategy, name: str, value: Any) -> None:
    m = _WAVE_KNOB_RE.match(name)
    n, field = int(m.group(1)), m.group(2)
    k = len(strategy.waves)
    if n > k:
        raise ValueError(f"wave{n} does not exist (the strategy has {k} waves)")
    wave = strategy.waves[n - 1]
    if field in ("start", "end"):
        setattr(wave, field, _as_hhmm(name, value))
    elif field == "budget":
        wave.budget = None if value is None else _as_float(name, value)
    elif field in ("carry_surplus", "wait_for_previous"):
        flag = bool(value)
        if n == 1 and flag:
            raise ValueError(f"{name} doesn't apply to wave 1 (there is no previous wave)")
        setattr(wave, field, flag)
        if wave.carry_surplus:          # as WaveSpec.from_dict: carrying the surplus waits
            wave.wait_for_previous = True
    elif field == "reentries":
        wave.reentries = _whole_or_raw(value)
    else:                               # min_lots / max_lots; None = unset
        setattr(wave, field, _whole_or_raw(value))


def apply_knobs(strategy: Strategy, knobs: Dict[str, Any]) -> Strategy:
    """Apply whitelist knobs to a strategy copy IN PLACE (caller deep-copies).

    Also takes ``wave{N}.<field>`` knobs for the strategy's own waves. Raises ``ValueError``
    for an unknown knob, a wave the strategy doesn't have, an ``entry_window.*`` knob on a
    strategy with waves, and, after applying, the first ``rules.wave_problems`` message of
    the result (so an invalid variant names its problem)."""
    for name, value in knobs.items():
        if not is_known_knob(name):
            raise _whitelist_err("knob", name, allowed_knob_names())
        if name.startswith("entry_window.") and strategy.waves:
            raise ValueError(NO_ENTRY_WINDOW_KNOB)
        if _WAVE_KNOB_RE.match(name):
            _apply_wave_knob(strategy, name, value)
        elif name in ("short_distance.min_sd", "short_distance.max_sd",
                      "short_distance.min_points"):
            # None = unbounded, kept as null like the Rule editor saves a blank bound
            key = name.split(".", 1)[1]
            _condition(strategy, "short_distance").params[key] = (
                None if value is None else _as_float(name, value, 0.0))
        elif name == "daily_stop_cap":
            strategy.daily_stop_cap = None if value is None else _whole_or_raw(value)
        elif name == "short_delta.min":
            _set_param(strategy, "short_delta", "min", _as_float(name, value, 0.0, 1.0))
        elif name == "short_delta.max":
            _set_param(strategy, "short_delta", "max", _as_float(name, value, 0.0, 1.0))
        elif name == "spread_width.min":
            _set_param(strategy, "spread_width", "min", _as_float(name, value, 0.0))
        elif name == "spread_width.max":
            _set_param(strategy, "spread_width", "max", _as_float(name, value, 0.0))
        elif name == "credit.min":
            _set_param(strategy, "credit", "min", _as_float(name, value, 0.0))
        elif name == "credit.max":
            _set_param(strategy, "credit", "max", None if value is None else _as_float(name, value, 0.0))
        elif name == "entry_window.start":
            _set_param(strategy, "entry_window", "start", _as_hhmm(name, value))
        elif name == "entry_window.end":
            _set_param(strategy, "entry_window", "end", _as_hhmm(name, value))
        elif name == "volatility.vix_enabled":
            _set_param(strategy, "volatility", "vix_enabled", bool(value))
        elif name == "volatility.vix_op":
            if value not in ("above", "below", "range"):
                raise ValueError(f"{name} must be one of ('above', 'below', 'range'), got {value!r}")
            _set_param(strategy, "volatility", "vix_op", value)
        elif name == "volatility.vix_value":
            _set_param(strategy, "volatility", "vix_value", _as_float(name, value, 0.0))
        elif name == "exit.stop_multiplier":
            mult = _as_float(name, value, 0.0)
            if mult <= 0:
                raise ValueError(f"{name} must be > 0 (the stop triggers at credit x mult)")
            if strategy.exit_rules.stop_loss is None:
                strategy.exit_rules.stop_loss = StopLoss(multiplier=mult)
            else:
                strategy.exit_rules.stop_loss.multiplier = mult
        elif name == "take_profit.pct":
            if value is None:
                strategy.exit_rules.take_profit = None
            else:
                pct = _as_float(name, value, 0.0)
                if not 0 < pct < 1:
                    raise ValueError(f"{name} must be greater than 0 and less than 1 "
                                     f"(a fraction of the credit), got {pct}")
                strategy.exit_rules.take_profit = TakeProfit(mode="pct_credit", value=pct)
        elif name == "budget":
            if value is None:
                strategy.budget = None
            else:
                strategy.budget = _as_float(name, value, 0.0)
    problems = wave_problems(strategy)
    if problems:
        raise ValueError(problems[0])
    return strategy


def _check_keys(block: dict, allowed, kind: str) -> None:
    for k in block:
        if k not in allowed:
            raise _whitelist_err(f"{kind} key", k, allowed)


def load_spec(path: str) -> dict:
    with open(path, "r", encoding="utf-8") as f:
        spec = json.load(f)
    return validate_spec(spec)


def validate_spec(spec: dict) -> dict:
    if not isinstance(spec, dict):
        raise ValueError("spec must be a JSON object")
    for key in ("strategy", "variants"):
        if key not in spec:
            raise ValueError(f"spec is missing required key {key!r}")
    if not isinstance(spec["strategy"], str) or not spec["strategy"]:
        raise ValueError("spec.strategy must be a non-empty string")
    _check_keys(spec, ("slug", "strategy", "dataset", "run", "stress", "variants"), "spec")
    dataset = dict(spec.get("dataset") or {})
    run = dict(spec.get("run") or {})
    stress = dict(spec.get("stress") or {})
    for w in removed_key_warnings(stress):
        print(f"warning: spec stress {w}", file=sys.stderr)
    stress = {k: v for k, v in stress.items() if k not in REMOVED_KEYS}
    spec["stress"] = stress
    _check_keys(dataset, _DATASET_KEYS, "dataset")
    _check_keys(run, _RUN_KEYS, "run")
    _check_keys(stress, _STRESS_KEYS, "stress")
    if dataset.get("source") not in (None,) + _SOURCES:
        raise ValueError("dataset.source must be 'csv', 'yfinance', 'auto' or 'replay' "
                         "('ib' is not implemented)")
    _check_replay_dataset(dataset)
    if dataset.get("source") == "replay":
        for k in run:
            raise ValueError(f"run.{k} does not apply to source 'replay' (no seed, no paths)")
        for k in stress:
            if k not in _REPLAY_STRESS_KEYS:
                raise ValueError(f"stress.{k} does not apply to source 'replay'; allowed: "
                                 f"{', '.join(_REPLAY_STRESS_KEYS)}")
    variants = spec["variants"]
    if not isinstance(variants, list) or not variants:
        raise ValueError("spec.variants must be a non-empty list")
    names = set()
    for v in variants:
        if not isinstance(v, dict) or not v.get("name"):
            raise ValueError("each variant needs a 'name'")
        _check_keys(v, ("name", "knobs"), "variant")
        if not isinstance(v.get("knobs", {}), dict):
            raise ValueError(f"variant {v['name']!r}: knobs must be an object")
        if v["name"] in names:
            raise ValueError(f"duplicate variant name: {v['name']!r}")
        if v["name"] == "baseline":
            raise ValueError("'baseline' is reserved for the live-config run the runner adds")
        names.add(v["name"])
    return spec


def _iso_date(name: str, v: Any) -> date:
    try:
        if not isinstance(v, str):
            raise ValueError
        return date.fromisoformat(v)
    except ValueError:
        raise ValueError(f"dataset.{name} must be an ISO date 'YYYY-MM-DD', got {v!r}") from None


def _check_replay_dataset(dataset: dict) -> None:
    """``from`` / ``to`` and ``holdout`` belong to the replay source; the replay source takes
    nothing else. ``holdout`` is the held-out fraction: strictly between 0 and 1."""
    if dataset.get("source") != "replay":
        for k in ("from", "to", "holdout"):
            if k in dataset:
                raise ValueError(f"dataset.{k} applies to source 'replay' only")
        return
    for k in dataset:
        if k not in _REPLAY_DATASET_KEYS:
            raise ValueError(f"dataset.{k} does not apply to source 'replay' (it replays the "
                             f"history store's 1-minute days); allowed: "
                             f"{', '.join(_REPLAY_DATASET_KEYS)}")
    fraction = dataset.get("holdout")
    if fraction is not None and (isinstance(fraction, bool)
                                 or not isinstance(fraction, (int, float))
                                 or not 0.0 < fraction < 1.0):
        raise ValueError(f"dataset.holdout must be a number strictly between 0 and 1, "
                         f"got {fraction!r}")
    start = _iso_date("from", dataset["from"]) if dataset.get("from") is not None else None
    end = _iso_date("to", dataset["to"]) if dataset.get("to") is not None else None
    if start is not None and end is not None and start > end:
        raise ValueError(f"dataset.from {start.isoformat()} is after dataset.to {end.isoformat()}")


def _build_cfg(spec: dict, seed: int) -> SimRunConfig:
    kwargs = {}
    kwargs.update(spec.get("dataset") or {})
    kwargs.update(spec.get("run") or {})
    kwargs.update(spec.get("stress") or {})
    kwargs["seed"] = seed
    cfg = SimRunConfig(strategy_name=spec["strategy"], mode="single",
                       strike_mode="engine", **kwargs)
    cfg.validate()
    return cfg


def _summary_row(name: str, seed: int, cell: dict, knobs: dict) -> dict:
    s, b, dd = cell["stats"], cell["breakdown"], cell["dd"]
    return {
        "variant": name, "seed": seed,
        "mean": s["mean"], "median": s["median"], "std": s["std"],
        "win_rate": s["win_rate"], "cvar5": s["cvar5"], "cvar1": s["cvar1"],
        "worst_day": s["worst_day"], "n": s["n"], "entered": s["entered"],
        "never_entered_pct": s["never_entered_pct"],
        "expired": b.get("expired", 0), "stop": b.get("stop", 0),
        "take_profit": b.get("take_profit", 0), "never": b.get("never", 0),
        "ruin_prob": cell["ruin_prob"],
        "dd_mean": dd["mean"], "dd_p95": dd["p95"], "dd_worst": dd["worst"],
        "knobs": json.dumps(knobs, sort_keys=True),
    }


def _fan_equal(a: dict, b: dict) -> bool:
    return a.get("values") == b.get("values") and a.get("minutes") == b.get("minutes")


def run_experiment(spec: dict, out_dir: str,
                   strategies: Optional[Dict[str, Strategy]] = None,
                   seeds: Optional[List[int]] = None,
                   n_paths: Optional[int] = None,
                   smoke: bool = False,
                   log=print, history_root=None, library_root=None) -> dict:
    """Run baseline + spec variants per seed; write results.csv/.json into out_dir.

    `strategies` overrides the live store (tests / what-if on unsaved configs);
    defaults to strategy_store.load_strategies(). A replay spec runs once on the store's
    days (``history_root`` / ``library_root`` default to the store and the chain library).
    """
    if strategies is None:
        from spx_trade_desk.strategy.store import load_strategies
        strategies = load_strategies()
    spec = validate_spec(spec)
    name = spec["strategy"]
    if name not in strategies:
        raise ValueError(f"unknown strategy: {name!r} (have: {sorted(strategies)})")
    if (spec.get("dataset") or {}).get("source") == "replay":
        return _run_replay_experiment(spec, out_dir, strategies, seeds=seeds, n_paths=n_paths,
                                      smoke=smoke, log=log, history_root=history_root,
                                      library_root=library_root)

    run = dict(spec.get("run") or {})
    run.pop("seed", None)  # seed comes from the seeds loop, never the spec
    if smoke:               # smoke forces the tiny profile (dry-run discipline)
        run.update(n_paths=400, chunk_size=100, bootstrap_seqs=100, bootstrap_len=30)
    spec = {**spec, "run": run}
    if n_paths is not None:
        spec = {**spec, "run": {**(spec.get("run") or {}), "n_paths": n_paths}}
    if seeds is None:
        seeds = [int((spec.get("run") or {}).get("seed", 42))]

    # Fail BEFORE any compute if the live strategy (or a variant) is not
    # faithfully simulable (non-bull_put, trend gate, atm_iv gate).
    baseline = copy.deepcopy(strategies[name])
    _reject_unsupported_strategy(baseline)
    variants = []
    for v in spec["variants"]:
        s = copy.deepcopy(strategies[name])
        apply_knobs(s, v.get("knobs") or {})
        _reject_unsupported_strategy(s)
        variants.append((v["name"], v.get("knobs") or {}, s))

    runs = [("baseline", {}, baseline)] + variants
    cfg0 = _build_cfg(spec, seed=seeds[0])
    bars = load_bars(cfg0)
    spot0 = float(cfg0.spot0) if cfg0.spot0 else float(bars.closes[-1])
    # The stub must carry the tuned strategy (else _get_strategy falls back to
    # the LIVE cached one and overrides silently vanish) plus the rest of the
    # tree for forward compatibility with family mode.
    state = SimpleNamespace(strategies={**strategies, name: baseline})

    rows: List[dict] = []
    payloads: List[dict] = []
    crn_ok = True
    t_start = time.time()
    for seed in seeds:
        cfg = _build_cfg(spec, seed=seed)
        log(f"seed {seed}: {len(runs)} runs x {cfg.n_paths} paths "
            f"({bars.source}, spot0={spot0:.2f})")
        ref_fan = None
        for i, (vname, knobs, strat) in enumerate(runs):
            state.strategies[name] = strat
            t0 = time.time()
            result = execute_pipeline(cfg, bars, lambda p, m: None, spot0=spot0,
                                      state=state)
            cell = result["cells"][0]
            fan = result["spx_fan"]
            if i == 0:
                ref_fan = fan
            elif not _fan_equal(ref_fan, fan):
                crn_ok = False
                log(f"WARNING: spx_fan differs across variants at seed {seed} "
                    f"({vname}) -- common random numbers broken; treat deltas as noisy")
            rows.append(_summary_row(vname, seed, cell, knobs))
            payloads.append(dict(name=vname, seed=seed, knobs=knobs,
                                 cell=cell, run_meta=result["meta"]))
            log(f"  {vname:<24} mean={cell['stats']['mean']:+9.2f} "
                f"win={cell['stats']['win_rate'] * 100:5.1f}% "
                f"cvar5={cell['stats']['cvar5']:+9.2f} "
                f"ruin={cell['ruin_prob'] * 100:4.1f}% "
                f"never={cell['stats']['never_entered_pct'] * 100:5.1f}% "
                f"({time.time() - t0:.1f}s)")

    os.makedirs(out_dir, exist_ok=True)
    results = dict(
        meta=dict(slug=spec.get("slug", ""), strategy=name,
                  dataset=spec.get("dataset") or {}, run=spec.get("run") or {},
                  stress=spec.get("stress") or {}, seeds=seeds,
                  spot0=spot0, smoke=smoke, crn_ok=crn_ok,
                  knob_whitelist=_meta_whitelist(spec),
                  generated_at=datetime.now().isoformat(timespec="seconds"),
                  total_elapsed_s=round(time.time() - t_start, 1)),
        variants=payloads)
    csv_path = os.path.join(out_dir, "results.csv")
    json_path = os.path.join(out_dir, "results.json")
    with open(csv_path, "w", encoding="utf-8", newline="\n") as f:
        w = csv.DictWriter(f, fieldnames=list(CSV_COLUMNS), lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    with open(json_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(results, f, indent=2)
    log(f"wrote {csv_path}")
    log(f"wrote {json_path}")
    return results


# ---------------------------------------------------------------- replay (real days)

def _replay_window(dataset: dict, history_root) -> tuple:
    """(start, end): the spec's dates, else the store's first / last SPX day."""
    from spx_trade_desk.sim import history
    start = date.fromisoformat(dataset["from"]) if dataset.get("from") else None
    end = date.fromisoformat(dataset["to"]) if dataset.get("to") else None
    if start is None or end is None:
        years = history.years_present("SPX", history_root)
        days = (history.trading_days(date(years[0], 1, 1), date(years[-1], 12, 31),
                                     history_root) if years else [])
        if not days:
            raise ValueError("the history store has no days; import bars with "
                             "'python -m spx_trade_desk.sim.history import'")
        start, end = start or days[0], end or days[-1]
    return start, end


def _check_replay_vix(runs, start: date, end: date, history_root) -> None:
    """Refuse, before any compute, a replay whose VIX gate would be silently off: replay
    skips the gate on a day without 1-minute VIX, so the baseline or any variant that ends
    with an enabled VIX gate would run ungated on those days. ``runs`` is [(name, knobs,
    strategy)] with the baseline first. A ``volatility.*`` knob that leaves the gate off
    (for example ``volatility.vix_enabled=False`` on a strategy without the gate, or
    turning it off) needs no VIX and is allowed."""
    from spx_trade_desk.sim import history, replay
    baseline = runs[0][2]
    gated_baseline = replay.has_vix_gate(baseline)
    gated_variants = [name for name, _knobs, strat in runs[1:] if replay.has_vix_gate(strat)]
    if not gated_baseline and not gated_variants:
        return
    missing = history.days_without("VIX", start, end, history_root)
    if not missing:
        return
    if gated_baseline:
        why = f"strategy {baseline.name!r} has an enabled VIX gate"
    else:
        why = f"variant(s) {', '.join(gated_variants)} enable the VIX gate"
    raise ValueError(
        f"{why}, but {len(missing)} day(s) in {start.isoformat()} .. {end.isoformat()} have "
        f"no 1-minute VIX in the history store (first: {missing[0].isoformat()}), and replay "
        f"runs those days with the VIX gate off. Import 1-minute VIX for the window, narrow "
        f"it to days that have it, or tune the VIX gate on the Monte Carlo.")


def _replay_cfg(spec: dict, name: str) -> SimRunConfig:
    cfg = SimRunConfig(strategy_name=name, mode="single", strike_mode="engine", bar_size="1m",
                       **(spec.get("stress") or {}))
    cfg.validate()
    return cfg


def _replay_row(name: str, summary: dict, knobs: dict, years: List[str],
                span_summaries=None) -> dict:
    worst = summary["worst_days"]
    row = {"variant": name, "total": summary["total"]}
    if span_summaries is not None:                 # (tuned summary, held-out summary)
        row["tuned_total"] = span_summaries[0]["total"]
        row["held_out_total"] = span_summaries[1]["total"]
    row.update({f"y{y}": (summary["by_year"][y]["net"] if y in summary["by_year"] else 0.0)
                for y in years})
    row.update(win_rate=summary["win_rate"], max_dd=summary["max_dd"],
               worst_day=worst[0]["net"] if worst else None, stops=summary["stops"],
               cvar5=summary["cvar5"], days_traded=summary["traded"],
               knobs=json.dumps(knobs, sort_keys=True))
    return row


def _json_safe(v):
    """JSON-safe copy: NaN -> null, numpy scalars -> Python scalars, Timestamps -> ISO."""
    if isinstance(v, dict):
        return {str(k): _json_safe(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_json_safe(x) for x in v]
    if isinstance(v, np.generic):                 # numpy.int64 / bool_ / float64, ...
        return _json_safe(v.item())
    if isinstance(v, pd.Timestamp):
        return v.isoformat()
    if isinstance(v, float) and v != v:          # NaN -> null
        return None
    return v


def _run_replay_experiment(spec: dict, out_dir: str, strategies: Dict[str, Strategy], *,
                           seeds, n_paths, smoke, log, history_root, library_root) -> dict:
    """Baseline first, then every variant, each through ``replay.run_replay`` on the same
    days. Refused before any compute: seeds and n_paths (a replay has neither). With a
    ``dataset.holdout`` fraction every variant additionally gets its per-day rows and the
    tuned / held-out summaries, and the top-level meta gets the split block."""
    from spx_trade_desk.sim import holdout, replay
    if seeds is not None:
        raise ValueError("replay is deterministic and has no seed: drop --seed / --seeds "
                         "(the store's days are the sample)")
    if n_paths is not None:
        raise ValueError("replay has no paths: drop --n-paths")
    name = spec["strategy"]
    baseline = copy.deepcopy(strategies[name])
    if baseline.parent_name:
        raise ValueError(f"strategy {name!r} is a child of {baseline.parent_name!r}; "
                         f"tune its parent")
    _reject_unsupported_strategy(baseline)
    runs = [("baseline", {}, baseline)]
    for v in spec["variants"]:
        s = copy.deepcopy(strategies[name])
        apply_knobs(s, v.get("knobs") or {})
        _reject_unsupported_strategy(s)
        runs.append((v["name"], v.get("knobs") or {}, s))
    cfg = _replay_cfg(spec, name)
    start, end = _replay_window(spec.get("dataset") or {}, history_root)
    _check_replay_vix(runs, start, end, history_root)
    if smoke:
        log("note: --smoke has no effect on replay (it always runs every day in the window)")

    t_start = time.time()
    log(f"replay {start.isoformat()} .. {end.isoformat()}: {len(runs)} runs")
    results = []
    echoed = set()
    for vname, knobs, strat in runs:
        t0 = time.time()
        res = replay.run_replay(strat, cfg, start, end, history_root=history_root,
                                library_root=library_root)
        results.append((vname, knobs, res))
        s = res.summary
        log(f"  {vname:<24} total={s['total']:+10.2f} traded={s['traded']:4d} "
            f"stops={s['stops']:3d} max_dd={s['max_dd']:9.2f} ({time.time() - t0:.1f}s)")
        # each distinct warning / caveat once (the runs share days, so mostly the same ones)
        for kind, notes in (("warning", res.meta["warnings"]), ("caveat", res.meta["caveats"])):
            for note in notes:
                if note not in echoed:
                    echoed.add(note)
                    log(f"  {kind}: {note}")

    days = list(results[0][2].days["date"])
    same_days = all(list(r.days["date"]) == days for _, _, r in results)
    if not same_days:                       # pragma: no cover - one store, one window
        log("WARNING: the runs saw different days; the comparison is not paired")
    # Hold-out spans: split the days the baseline replayed (``replayed_dates``: a
    # schedule-skipped or excluded row is not a day to hold out, and never by row position).
    # Knobs do not change that set, so one split serves every variant. The tunables are read
    # here, not taken from ``split_days``' import-time defaults.
    fraction = (spec.get("dataset") or {}).get("holdout")
    span = None
    holdout_block = None
    if fraction is not None:
        tuned, held_out, notice = holdout.split_days(
            holdout.replayed_dates(results[0][2].days), fraction, min_days=holdout.MIN_DAYS)
        span = (tuned, held_out)
        holdout_block = {"fraction": fraction,
                         "tuned_dates": [d.isoformat() for d in tuned],
                         "held_out_dates": [d.isoformat() for d in held_out],
                         "notice": notice}
    span_summaries = ([None] * len(results) if span is None
                      else [(holdout.summarize_span(r.days, span[0], None, r.by_wave,
                                                    r.n_waves),
                             holdout.summarize_span(r.days, span[1], None, r.by_wave,
                                                    r.n_waves))
                            for _, _, r in results])
    years = sorted({y for _, _, r in results for y in r.summary["by_year"]})
    rows = [_replay_row(v, r.summary, k, years, sums)
            for (v, k, r), sums in zip(results, span_summaries)]
    payloads = []
    for (v, k, r), sums in zip(results, span_summaries):
        payload = dict(name=v, knobs=k, days=list(r.days["date"]),
                       summary=_json_safe(r.summary),
                       replay_meta=_json_safe({key: val for key, val in r.meta.items()
                                               if key != "cfg"}))
        if sums is not None:
            payload.update(
                days_rows=_json_safe(r.days[list(replay.DAY_COLUMNS)].to_dict("records")),
                summary_tuned=_json_safe(sums[0]), summary_held_out=_json_safe(sums[1]))
        payloads.append(payload)

    os.makedirs(out_dir, exist_ok=True)
    out = dict(
        meta=dict(slug=spec.get("slug", ""), strategy=name, source="replay",
                  dataset=spec.get("dataset") or {}, stress=spec.get("stress") or {},
                  requested={"from": start.isoformat(), "to": end.isoformat()},
                  days=days, same_days=same_days, smoke=smoke, cfg=cfg.to_dict(),
                  knob_whitelist=_meta_whitelist(spec),
                  generated_at=datetime.now().isoformat(timespec="seconds"),
                  total_elapsed_s=round(time.time() - t_start, 1)),
        variants=payloads)
    if holdout_block is not None:
        out["meta"]["holdout"] = holdout_block
    columns = [REPLAY_COLUMNS[0], REPLAY_COLUMNS[1]]
    if span is not None:
        columns += ["tuned_total", "held_out_total"]
    columns += [f"y{y}" for y in years] + list(REPLAY_COLUMNS[2:])
    csv_path = os.path.join(out_dir, "results.csv")
    json_path = os.path.join(out_dir, "results.json")
    with open(csv_path, "w", encoding="utf-8", newline="\n") as f:
        w = csv.DictWriter(f, fieldnames=columns, lineterminator="\n")
        w.writeheader()
        w.writerows(rows)
    with open(json_path, "w", encoding="utf-8", newline="\n") as f:
        json.dump(_json_safe(out), f, indent=2, default=str)
    log(f"wrote {csv_path}")
    log(f"wrote {json_path}")
    return out


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(
        description="Run named strategy-knob variants through the MC simulator or, with "
                    "dataset.source 'replay', through the history store's real days "
                    "(deterministic; never writes config/strategies.json).")
    ap.add_argument("--strategy", help="strategy name (default: spec.strategy)")
    ap.add_argument("--spec", required=True, help="variant spec JSON path")
    ap.add_argument("--out", help="output dir (default: docs/experiments/<slug|strategy>)")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("--seed", type=int, help="single seed (default: spec.run.seed or 42)")
    g.add_argument("--seeds", help="comma-separated seeds, e.g. 42,43,44 (robustness gate)")
    ap.add_argument("--n-paths", type=int, help="override run.n_paths")
    ap.add_argument("--csv", help="use this CSV for bars (overrides dataset)")
    ap.add_argument("--yfinance", action="store_true", help="use yfinance bars (overrides dataset)")
    ap.add_argument("--bar-size", help="override dataset.bar_size")
    ap.add_argument("--spot0", type=float, help="override dataset.spot0 (pin it for CRN)")
    ap.add_argument("--smoke", action="store_true",
                    help="tiny run (n_paths=400) for a fast deterministic dry-run")
    args = ap.parse_args(argv)

    spec = load_spec(args.spec)
    if args.strategy:
        spec["strategy"] = args.strategy
    dataset = dict(spec.get("dataset") or {})
    if args.csv:
        dataset.update(source="csv", csv_path=args.csv)
    if args.yfinance:
        dataset.update(source="yfinance")
    if dataset.get("source") == "replay":
        given = [flag for flag, v in (("--bar-size", args.bar_size),
                                      ("--spot0", args.spot0)) if v is not None]
        if given:
            verb = "does" if len(given) == 1 else "do"
            print(f"error: {' and '.join(given)} {verb} not apply to a replay spec (it "
                  f"replays the history store's real 1-minute days from their real open)",
                  file=sys.stderr)
            return 2
    if args.bar_size:
        dataset["bar_size"] = args.bar_size
    if args.spot0 is not None:
        dataset["spot0"] = args.spot0
    spec["dataset"] = dataset
    seeds = None
    if args.seeds:
        seeds = [int(x) for x in args.seeds.split(",") if x.strip()]
    elif args.seed is not None:
        seeds = [args.seed]

    out_dir = args.out or str(
        EXPERIMENTS_DIR / (spec.get("slug") or spec["strategy"].lower().replace(" ", "-")))
    try:
        run_experiment(spec, out_dir, seeds=seeds, n_paths=args.n_paths,
                       smoke=args.smoke)
    except (ValueError, FileNotFoundError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
