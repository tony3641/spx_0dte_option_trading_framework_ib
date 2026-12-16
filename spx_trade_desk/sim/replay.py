"""Replay a strategy minute by minute through every real day in the local history store.

The same engine as the Monte Carlo (``engine.run_cell`` / ``engine.run_family``) runs on
one path per day: the day's real 1-minute SPX closes (``DayPaths.spots``) and lows
(``DayPaths.lows``, for ``stop_check="extreme"``), priced by a historical source:

- ``HistoricalModelSource``: the library smile anchored to the day's real VIX1D, with the
  fill calibration's per-leg skew correction and selloff stress term when a calibration
  exists (``fillcal.load_calibration``), else no correction and no stress (with a warning);
- ``RecordedChainSource``: the day's recorded chain snapshots, model fallback per strike/bar.

``cfg.price_source`` picks it: ``model``, ``recorded`` (whatever the day's library file
holds, model elsewhere) or ``auto`` (recorded when ``recorded_coverage >= AUTO_COVERAGE``).
Pricing tables per day are the tier "auto" selects, chosen exactly as ``fillcal`` does when
it fits the calibration (``fillcal.Days.tables``).

Per day, in order: the strategy's schedule gate (``day_skip_reason``: the live engine's
``_strategy_should_run_today`` order, without the holiday check: a day in the store is a
session), then the store's data exclusion (``history.exclusion_reason``). A strategy with a
VIX gate on a day without 1-minute VIX (the current store has none) runs with that gate off,
counted in ``meta["vix_gate_unavailable_days"]``.

Costs are resolved once in the parent (``engine.resolve_costs(cfg, replay=True)``: the
default ``stop_slippage="auto"`` is the calibrated median here, unlike the Monte Carlo), and
so are the bars, the tables and the calibration: worker processes read no file except the chain library day
(recorded sources). Days run in chunks of ``CHUNK_DAYS`` on a spawn pool and reassemble by
day index, so a parallel run equals the serial one.

``python -m spx_trade_desk.sim.replay run --strategy NAME [--strategies PATH] [--from D]
[--to D] [--out DIR] [--workers N] [--price-source auto|model|recorded]``.

Read-only: nothing here touches IB.
"""
import argparse
import copy
import json
import math
import os
import time as _time
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from spx_trade_desk.sim import fillcal, history, library
from spx_trade_desk.sim.config import SimRunConfig
from spx_trade_desk.sim.engine import (_reject_unsupported_strategy, resolve_costs, run_cell,
                                       run_family)
from spx_trade_desk.sim.historical_source import RecordedChainSource, recorded_coverage
from spx_trade_desk.sim.history import DayBars
from spx_trade_desk.sim.parallel import configured_workers, spawn_pool
from spx_trade_desk.sim.pricing import build_ladder
from spx_trade_desk.strategy.models import Strategy

CHUNK_DAYS = 20                  # days per pool task
AUTO_COVERAGE = 0.80             # price_source="auto": recorded when this share of bars has a snapshot
REGIMES = (("<12", 12.0), ("12-18", 18.0), ("18-25", 25.0), (">=25", math.inf))
WORST_DAYS = 10
DAY_COLUMNS = ("date", "traded", "skip_reason", "entry_time", "short", "long", "width", "qty",
               "fill_credit", "exit_reason", "exit_time", "exit_debit", "gross", "commission",
               "net", "source", "vix1d_entry", "waves_traded")
WAVE_COLUMNS = ("date", "wave", "entry_time", "exit_time", "exit_reason", "short", "long", "qty",
                "fill_credit", "net")
MODEL_CAVEAT = ("model-priced days: entry credits are fill-calibrated, but stops are "
                "under-detected and late and stop debits are underpriced after selloffs, so "
                "stop losses are understated")


@dataclass
class DayPaths:
    """One real day as the engine's ``paths``: a single path of the day's bars."""
    spots: np.ndarray        # (1, steps) SPX closes
    sigmas: np.ndarray       # (1, steps) zeros (historical sources ignore sigma)
    lows: np.ndarray         # (1, steps) SPX lows


@dataclass
class ReplayResult:
    days: pd.DataFrame                   # DAY_COLUMNS, one row per day (family members summed)
    summary: dict
    meta: dict
    days_by_strategy: pd.DataFrame = field(default_factory=pd.DataFrame)   # + "strategy"
    by_wave: Optional[pd.DataFrame] = None   # WAVE_COLUMNS, one row per spread; None: no waves
    n_waves: int = 0                         # the strategy's number of waves


class ReplayModel:
    """The model argument of the engine in replay. Engine-mode entry needs nothing from it:
    prices come from the day's source and the VIX gate reads ``vix_series``."""

    def sigma_annual(self, cfg):                     # pragma: no cover - guarded up front
        raise ValueError("dynamic_k strike mode is not supported in replay")


# ---------------------------------------------------------------- gating

def _gate_reason(strategy: Strategy, weekday: int, flags: dict) -> Optional[str]:
    if weekday not in strategy.run_days:
        return "run_days"
    if flags.get("half_day") and not strategy.short_day_enabled:
        return "half_day"
    if flags.get("fomc") and not strategy.run_on_fomc:
        return "fomc"
    if flags.get("nfp") and not strategy.run_on_nfp:
        return "nfp"
    return None


def day_skip_reason(strategy: Strategy, day: DayBars) -> Optional[str]:
    """Why ``strategy`` does not run on ``day`` ("run_days" | "half_day" | "fomc" | "nfp"),
    or None. Same order as the live ``_strategy_should_run_today``; its holiday check does
    not apply (a day in the store is a session)."""
    return _gate_reason(strategy, day.day.weekday(), day.flags)


def has_vix_gate(strategy: Strategy) -> bool:
    return any(c.enabled and c.kind == "volatility" and c.params.get("vix_enabled")
               for c in strategy.conditions)


def _without_vix_gate(strategy: Strategy) -> Strategy:
    s = copy.deepcopy(strategy)
    for c in s.conditions:
        if c.kind == "volatility":
            c.params["vix_enabled"] = False
    return s


# ---------------------------------------------------------------- one day

def _hhmm(ts: np.ndarray, t: int) -> Optional[str]:
    if t < 0:
        return None
    return str(ts[t])[11:16]


def _empty_row(d: date, reason: Optional[str]) -> dict:
    row = {c: None for c in DAY_COLUMNS}
    row.update(date=d.isoformat(), traded=False, skip_reason=reason, qty=0, gross=0.0,
               commission=0.0, net=0.0, vix1d_entry=math.nan, waves_traded="")
    return row


def _trial_row(day: DayBars, r, source: str) -> dict:
    row = _empty_row(day.day, None)
    row["source"] = source
    if not r.entered:
        return row
    row.update(traded=True, entry_time=_hhmm(day.ts, r.entry_minute), short=r.short_strike,
               long=r.long_strike, width=r.width, qty=int(r.qty), fill_credit=r.fill_credit,
               exit_reason=r.exit_reason, exit_time=_hhmm(day.ts, r.exit_minute),
               exit_debit=float(r.exit_debit),
               gross=float((r.fill_credit - r.exit_debit) * r.qty * 100.0),
               commission=float(r.commission), net=float(r.pnl),
               vix1d_entry=float(day.vix1d[r.entry_minute]),
               waves_traded=",".join(str(w) for w in sorted({t.wave for t in r.trades or []})))
    return row


def _wave_rows(day: DayBars, r) -> List[dict]:
    """WAVE_COLUMNS rows of a wave trial's spreads, in entry order."""
    return [{"date": day.day.isoformat(), "wave": int(t.wave),
             "entry_time": _hhmm(day.ts, t.entry_minute),
             "exit_time": _hhmm(day.ts, t.exit_minute), "exit_reason": t.exit_reason,
             "short": float(t.short_strike), "long": float(t.long_strike), "qty": int(t.qty),
             "fill_credit": float(t.fill_credit), "net": float(t.pnl)}
            for t in (r.trades or [])]


def _day_source(day: DayBars, tables, cfg: SimRunConfig,
                cal: Optional[fillcal.FillCalibration], library_root):
    model = fillcal.model_source(day, tables, cal)           # the path fillcal fits with
    if cfg.price_source == "model":
        return model, "model"
    path = Path(library_root) / f"{day.day:%Y%m%d}.jsonl.gz"
    records = list(library.iter_records(path)) if path.exists() else []
    coverage = recorded_coverage(records, day) if records else 0.0
    # "recorded" takes any usable snapshot; a day without one is a model day either way
    floor = AUTO_COVERAGE if cfg.price_source == "auto" else 0.0
    if coverage > 0.0 and coverage >= floor:
        return RecordedChainSource(day, records, model), "recorded"
    return model, "model"


def run_day(day: DayBars, tables, strategy: Strategy, children: List[Strategy],
            cfg: SimRunConfig, costs: tuple, cal: Optional[fillcal.FillCalibration],
            library_root) -> dict:
    """Run one non-skipped day: {"rows": [(strategy name, row)], "waves": [WAVE_COLUMNS
    row], "source", "bars": {...}, "vix_unavailable": bool}. ``waves`` lists the root's spreads
    when it has waves (families have none), else it is empty."""
    n = len(day.ts)
    paths = DayPaths(spots=np.asarray(day.close, dtype=float)[None, :], sigmas=np.zeros((1, n)),
                     lows=np.asarray(day.low, dtype=float)[None, :])
    ladder = build_ladder(float(day.open[0]), cfg.ladder_range_pct)
    source, label = _day_source(day, tables, cfg, cal, library_root)
    if int(source.steps) != paths.spots.shape[1]:
        raise ValueError(f"replay {day.day.isoformat()}: the price source has {source.steps} "
                         f"steps but the day has {paths.spots.shape[1]} bars")
    # Each family member passes its own schedule gate (the live loop gates every armed
    # strategy, children included); a gated child does not run and keeps its reason.
    gated = {c.name: _gate_reason(c, day.day.weekday(), day.flags) for c in children}
    members = [strategy] + [c for c in children if gated[c.name] is None]
    vix_unavailable = day.vix is None and any(has_vix_gate(s) for s in members)
    if vix_unavailable:
        members = [_without_vix_gate(s) if has_vix_gate(s) else s for s in members]
    root, kids = members[0], members[1:]
    model = ReplayModel()
    if kids:
        results, _ = run_family(model, cfg, root, kids, paths, ladder, source=source,
                                costs=costs, vix_series=day.vix)
    else:
        results = {root.name: run_cell(model, cfg, root, paths, ladder, source=source,
                                       costs=costs, vix_series=day.vix)}
    rows = [(strategy.name, _trial_row(day, results[strategy.name][0], label))]
    for c in children:
        if gated[c.name] is not None:
            rows.append((c.name, _empty_row(day.day, gated[c.name])))
        else:
            rows.append((c.name, _trial_row(day, results[c.name][0], label)))
    # every bar of the day: those quoted or marked from a snapshot are recorded, the rest
    # (fallback bars and bars the engine never priced) count as model
    recorded = int(source.bars_recorded) if label == "recorded" else 0
    bars = {"recorded": recorded, "model": n - recorded}
    return {"rows": rows, "waves": _wave_rows(day, results[strategy.name][0]),
            "source": label, "bars": bars, "vix_unavailable": vix_unavailable}


def compute_days(payload: tuple) -> dict:
    """Worker entry point: one chunk of days. Payload: (cfg, strategy, children, costs,
    cal, items, library_root) with items = [(day index, DayBars, tables)]."""
    cfg, strategy, children, costs, cal, items, library_root = payload
    return {i: run_day(day, tables, strategy, children, cfg, costs, cal, library_root)
            for i, day, tables in items}


# ---------------------------------------------------------------- summary

def vix1d_regime(v) -> Optional[str]:
    if v is None or not math.isfinite(float(v)):
        return None
    for name, hi in REGIMES:
        if float(v) < hi:
            return name
    return None                                                  # pragma: no cover


def _group(net: pd.Series) -> dict:
    return {"trades": int(len(net)), "net": float(net.sum()),
            "win_rate": float((net > 0).mean()) if len(net) else math.nan}


def _member_reasons(by_strategy: Optional[pd.DataFrame]) -> Dict[str, str]:
    """date -> the traded members' exit reasons joined with "+" (root first)."""
    if by_strategy is None or not len(by_strategy):
        return {}
    t = by_strategy[by_strategy["traded"].astype(bool)]
    return {d: "+".join(str(x) for x in g["exit_reason"]) for d, g in t.groupby("date", sort=False)}


def wave_summary(by_wave: Optional[pd.DataFrame], n_waves: int = 0) -> Optional[List[dict]]:
    """Per-wave totals of a WAVE_COLUMNS frame: ``{"wave", "entries", "stops", "reentries",
    "net", "avg_credit"}`` for waves 1..max(``n_waves``, the highest wave traded), or None
    without waves (``by_wave`` None). ``reentries`` counts a wave's entries after its first
    on the same day; ``avg_credit`` is the plain mean fill credit of its entries (NaN without
    any)."""
    if by_wave is None:
        return None
    top = max([int(n_waves)] + [int(w) for w in by_wave["wave"]]) if len(by_wave) else n_waves
    out = []
    for w in range(1, int(top) + 1):
        g = by_wave[by_wave["wave"] == w]
        per_day = g.groupby("date").size() if len(g) else pd.Series(dtype=int)
        out.append({"wave": w, "entries": int(len(g)),
                    "stops": int((g["exit_reason"] == "stop").sum()),
                    "reentries": int((per_day - 1).clip(lower=0).sum()),
                    "net": float(g["net"].astype(float).sum()),
                    "avg_credit": (float(g["fill_credit"].astype(float).mean()) if len(g)
                                   else math.nan)})
    return out


def summarize(days: pd.DataFrame, by_strategy: Optional[pd.DataFrame] = None,
              by_wave: Optional[pd.DataFrame] = None, n_waves: int = 0) -> dict:
    """Aggregates over the traded days of a DAY_COLUMNS frame (one row per day, in order).
    With ``by_strategy`` (one row per family member per day), stops count every member's
    stop and a worst day's ``exit_reason`` joins its traded members' reasons. ``waves`` is
    ``wave_summary`` of the ``by_wave`` rows on the frame's days (None without waves)."""
    traded = days[days["traded"].astype(bool)]
    reasons = _member_reasons(by_strategy)
    net = traded["net"].astype(float)
    equity = days["net"].fillna(0.0).astype(float).where(days["traded"].astype(bool), 0.0).cumsum()
    peak = np.maximum.accumulate(np.concatenate(([0.0], equity.to_numpy())))[1:]
    max_dd = float((peak - equity.to_numpy()).max()) if len(equity) else 0.0
    years = traded["date"].astype(str).str[:4]
    worst = traded.assign(_n=net).sort_values("_n", kind="stable").head(WORST_DAYS)
    tail = np.sort(net.to_numpy())[:max(1, math.ceil(0.05 * len(net)))] if len(net) else []
    regimes = traded["vix1d_entry"].map(vix1d_regime)
    return {
        "days": int(len(days)),
        "traded": int(len(traded)),
        "total": float(net.sum()),
        "by_year": {y: _group(net[years == y]) for y in sorted(years.unique())},
        "win_rate": float((net > 0).mean()) if len(net) else math.nan,
        "max_dd": max_dd,
        "worst_days": [{"date": r.date, "net": float(r.net),
                        "exit_reason": reasons.get(r.date, r.exit_reason)}
                       for r in worst.itertuples(index=False)],
        "stops": (int((by_strategy["traded"].astype(bool)
                       & (by_strategy["exit_reason"] == "stop")).sum())
                  if by_strategy is not None and len(by_strategy)
                  else int((traded["exit_reason"] == "stop").sum())),
        "cvar5": float(np.mean(tail)) if len(net) else math.nan,
        "by_regime": {name: _group(net[regimes == name]) for name, _ in REGIMES},
        "waves": (None if by_wave is None else
                  wave_summary(by_wave[by_wave["date"].isin(set(days["date"]))], n_waves)),
    }


# ---------------------------------------------------------------- the run

def _calibration(warnings: List[str]) -> tuple:
    cal = fillcal.load_calibration()                       # path resolved at call time
    if cal is None:
        warnings.append("pricing: no fill calibration; historical model with no skew "
                        "correction and no stress term")
        return None, None
    p = cal.provenance
    info = {"version": fillcal.VERSION, "from": p.get("from"), "to": p.get("to"),
            "split": p.get("split"), "built": p.get("built"),
            "stress_var": cal.stress["var"], "stress_beta": float(cal.stress["beta"]),
            "stress_gamma": float(cal.stress["gamma"])}
    return cal, info


def _workers(cfg: SimRunConfig, n_tasks: int) -> int:
    explicit = cfg.n_workers or configured_workers()
    if explicit > 0:
        return max(1, min(explicit, n_tasks))
    return max(1, min(os.cpu_count() or 1, n_tasks))


def _check(strategy: Strategy, children: List[Strategy], cfg: SimRunConfig) -> None:
    cfg.validate()
    if cfg.bar_size != "1m":
        raise ValueError("replay runs on the store's 1-minute bars; bar_size must be '1m'")
    if cfg.strike_mode != "engine":
        raise ValueError("replay supports strike_mode='engine' only")
    if cfg.sl_multipliers or cfg.dynamic_k_values:
        raise ValueError("replay runs the strategy's own stop; leave sl_multipliers and "
                         "dynamic_k_values empty")
    for s in [strategy] + list(children):
        _reject_unsupported_strategy(s)
    for c in children:
        if c.parent_name != strategy.name:
            raise ValueError(f"child '{c.name}' has parent '{c.parent_name}', "
                             f"not '{strategy.name}'")


def run_replay(strategy: Strategy, cfg: SimRunConfig, start: date, end: date,
               children: Optional[List[Strategy]] = None,
               progress_cb: Optional[Callable[[float, str], None]] = None,
               history_root=None, library_root=None) -> ReplayResult:
    """Replay ``strategy`` (and its ``children`` as a family) over the store's days in
    ``[start, end]``. ``history_root`` / ``library_root`` default to the store and the chain
    library, resolved at call time."""
    children = list(children or [])
    _check(strategy, children, cfg)
    progress_cb = progress_cb or (lambda p, m: None)
    library_root = Path(library_root) if library_root is not None else library.CHAIN_LIBRARY_DIR
    warnings: List[str] = []
    costs = resolve_costs(cfg, replay=True)       # once, in the parent
    warnings.extend(costs[3])
    cal, cal_info = _calibration(warnings)
    store = fillcal.Days(history_root)           # the tables fillcal fits against

    stored = history.trading_days(start, end, history_root)
    # a session with no SPX row at all is a day too (excluded as "spx bars 0/N"), not a gap
    missing = (history.missing_sessions(stored[0], stored[-1], history_root) if stored else [])
    all_days = sorted(set(stored) | set(missing))
    if missing:
        shown = ", ".join(d.isoformat() for d in missing[:10]) + (" ..." if len(missing) > 10
                                                                 else "")
        warnings.append(f"history: {len(missing)} session(s) have no SPX bars in the store and "
                        f"are excluded ({shown}); fill them with 'python -m "
                        f"spx_trade_desk.sim.history refresh --since {missing[0].isoformat()}'")
    members = [strategy] + children
    rows: List[Optional[List[tuple]]] = [None] * len(all_days)
    wave_rows: List[List[dict]] = [[] for _ in all_days]
    excluded: Dict[str, str] = {}
    items = []
    for i, d in enumerate(all_days):
        flags = history.day_flags(d)
        reason = _gate_reason(strategy, d.weekday(), flags)
        if reason is None:
            why = history.exclusion_reason(d, history_root)
            if why is not None:
                excluded[d.isoformat()] = why
                reason = "excluded"
        if reason is not None:
            rows[i] = [(s.name, _empty_row(d, reason)) for s in members]
            continue
        items.append((i, store.bars(d), store.tables(d)))

    chunks = [items[k:k + CHUNK_DAYS] for k in range(0, len(items), CHUNK_DAYS)]
    payloads = [(cfg, strategy, children, costs, cal, ch, library_root) for ch in chunks]
    workers = _workers(cfg, len(payloads))
    out: Dict[int, dict] = {}
    done = 0

    def consume(res: dict) -> None:
        nonlocal done
        out.update(res)
        done += 1
        progress_cb(done / max(len(payloads), 1), f"chunk {done}/{len(payloads)}")

    if workers <= 1:
        for p in payloads:
            consume(compute_days(p))
    else:
        pool = spawn_pool(workers)
        clean = False
        try:
            for res in pool.imap_unordered(compute_days, payloads, chunksize=1):
                consume(res)
            clean = True
        finally:
            if clean:
                pool.close()
            else:
                pool.terminate()
            pool.join()

    source_days = {"model": 0, "recorded": 0}
    source_bars = {"model": 0, "recorded": 0}
    vix_unavailable = 0
    for i, res in out.items():
        rows[i] = res["rows"]
        wave_rows[i] = res["waves"]
        source_days[res["source"]] += 1
        for k in source_bars:
            source_bars[k] += int(res["bars"][k])
        vix_unavailable += int(res["vix_unavailable"])
    if vix_unavailable:
        warnings.append(f"VIX gate not applied on {vix_unavailable} day(s): the history store "
                        f"has no 1-minute VIX for them")

    by_strategy = pd.DataFrame(
        [dict(r, strategy=name) for day_rows in rows for name, r in day_rows],
        columns=list(DAY_COLUMNS) + ["strategy"])
    days = pd.DataFrame([_family_row(day_rows) for day_rows in rows], columns=list(DAY_COLUMNS))
    n_waves = len(strategy.waves)
    by_wave = (pd.DataFrame([r for day in wave_rows for r in day], columns=list(WAVE_COLUMNS))
               if n_waves else None)
    skipped: Dict[str, int] = {}
    for r in days["skip_reason"]:
        if isinstance(r, str):                    # an all-None column reads back as NaN
            skipped[r] = skipped.get(r, 0) + 1
    meta = {
        "strategy": strategy.name, "children": [c.name for c in children],
        "from": all_days[0].isoformat() if all_days else None,
        "to": all_days[-1].isoformat() if all_days else None,
        "requested": {"from": start.isoformat(), "to": end.isoformat()},
        "days_total": len(all_days), "days_run": len(items),
        "days_traded": int(days["traded"].sum()),
        "skipped_by_reason": dict(sorted(skipped.items())), "excluded": excluded,
        "source_days": source_days, "source_bars": source_bars,
        "pricing_tiers": dict(sorted(store.tiers.items())),
        "calibration": cal_info,
        "costs": {"commission_open": costs[0], "commission_close": costs[1],
                  "stop_slippage": costs[2], "stop_fill": cfg.stop_fill,
                  "stop_check": cfg.stop_check, "entry_fill": cfg.entry_fill,
                  "entry_concession": cfg.entry_concession},
        "vix_gate_unavailable_days": vix_unavailable,
        "warnings": warnings + list(cfg.load_warnings),
        "caveats": [MODEL_CAVEAT] if source_bars["model"] > 0 else [],
        "cfg": cfg.to_dict(), "workers": workers,
    }
    progress_cb(1.0, "done")
    return ReplayResult(days=days, summary=summarize(days, by_strategy, by_wave, n_waves),
                        meta=meta, days_by_strategy=by_strategy, by_wave=by_wave,
                        n_waves=n_waves)


def _family_row(day_rows: List[tuple]) -> dict:
    """The day's row: the root's trade, with gross, commission and net summed over the
    family and ``traded`` when any member traded."""
    row = dict(day_rows[0][1])
    if len(day_rows) > 1:
        row["traded"] = any(r["traded"] for _, r in day_rows)
        for k in ("gross", "commission", "net"):
            row[k] = float(sum(r[k] for _, r in day_rows))
    return row


# ---------------------------------------------------------------- CLI

def _json_default(o):
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return None if not math.isfinite(float(o)) else float(o)
    if isinstance(o, (date, Path)):
        return str(o)
    return str(o)


def _clean(v):
    if isinstance(v, dict):
        return {str(k): _clean(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_clean(x) for x in v]
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


def write_outputs(res: ReplayResult, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    res.days.to_csv(out / "days.csv", index=False, lineterminator="\n")
    res.days_by_strategy.to_csv(out / "days_by_strategy.csv", index=False, lineterminator="\n")
    if res.by_wave is not None:
        res.by_wave.to_csv(out / "by_wave.csv", index=False, lineterminator="\n")
    for name, obj in (("summary.json", res.summary), ("meta.json", res.meta)):
        (out / name).write_text(json.dumps(_clean(obj), indent=1, default=_json_default) + "\n",
                                encoding="utf-8")


def _load_family(name: str, path: Optional[str]):
    from spx_trade_desk.strategy.store import load_strategies   # the loader sim.tune uses
    strategies = load_strategies(path)
    if name not in strategies:
        where = path or "config/strategies.json"
        raise SystemExit(f"unknown strategy {name!r} in {where} (have: {sorted(strategies)})")
    if strategies[name].parent_name:
        raise SystemExit(f"strategy {name!r} is a child of {strategies[name].parent_name!r}; "
                         f"replay its parent, which runs the whole family")
    children = [s for s in strategies.values() if s.parent_name == name]
    return strategies[name], children


def _print_run(res: ReplayResult, out: Path, seconds: float) -> None:
    m, s = res.meta, res.summary

    def fmt(x):
        return "n/a" if x is None or not math.isfinite(x) else f"{x:,.2f}"
    print(f"replay {m['strategy']}{' + ' + ', '.join(m['children']) if m['children'] else ''}: "
          f"{m['from']} .. {m['to']}  ({seconds:.1f}s, {m['workers']} workers)")
    print(f"  days {m['days_total']}, run {m['days_run']}, days traded {m['days_traded']}, "
          f"skipped {m['skipped_by_reason']}")
    print(f"  source days {m['source_days']}, bars {m['source_bars']}")
    print(f"  net {fmt(s['total'])}  win rate {fmt(s['win_rate'])}  max dd {fmt(s['max_dd'])}  "
          f"cvar5 {fmt(s['cvar5'])}  stops {s['stops']}")
    for w in m["warnings"]:
        print(f"  warning: {w}")
    for c in m["caveats"]:
        print(f"  caveat: {c}")
    print(f"  written to {out}")


def _validate(args) -> int:
    from spx_trade_desk.resources import REPORT_OUTPUT_DIR
    from spx_trade_desk.sim import replay_report
    cal = fillcal.load_calibration()                       # path resolved at call time
    if cal is None:
        print("no fill calibration: run 'python -m spx_trade_desk.sim.fillcal build "
              "--statement ...' first")
        return 1
    res = replay_report.validate(args.statement, cal=cal, history_root=args.history_root)
    out = replay_report.write_report(res, Path(args.out) if args.out else REPORT_OUTPUT_DIR)
    for line in replay_report.summary_lines(res):
        print(line)
    print(f"report written to {out}")
    return 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="python -m spx_trade_desk.sim.replay",
                                 description="Replay a strategy through the real days of the "
                                             "local history store.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run = sub.add_parser("run", help="replay a strategy (and its children) day by day")
    run.add_argument("--strategy", required=True)
    run.add_argument("--strategies", default=None,
                     help="strategies JSON (default: config/strategies.json)")
    run.add_argument("--from", dest="start", default=None, help="YYYY-MM-DD (default: first day)")
    run.add_argument("--to", dest="end", default=None, help="YYYY-MM-DD (default: last day)")
    run.add_argument("--out", default=None, help="output directory")
    run.add_argument("--workers", type=int, default=0, help="0 = auto, 1 = serial")
    run.add_argument("--price-source", default="auto", choices=("auto", "model", "recorded"))
    run.add_argument("--history-root", default=None, help=argparse.SUPPRESS)
    run.add_argument("--library-root", default=None, help=argparse.SUPPRESS)
    val = sub.add_parser("validate", help="score the model's prices against real fills "
                                          "(IBKR Activity Statement CSVs)")
    val.add_argument("--statement", action="append", required=True,
                     help="an IBKR Activity Statement CSV (repeatable)")
    val.add_argument("--out", default=None, help="report directory (default: reports/output)")
    val.add_argument("--history-root", default=None, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if args.cmd == "validate":
        return _validate(args)
    strategy, children = _load_family(args.strategy, args.strategies)
    years = history.years_present("SPX", args.history_root)
    cov_days = (history.trading_days(date(years[0], 1, 1), date(years[-1], 12, 31),
                                     args.history_root) if years else [])
    if not cov_days:
        print("the history store has no days; import bars with "
              "'python -m spx_trade_desk.sim.history import'")
        return 1
    start = date.fromisoformat(args.start) if args.start else cov_days[0]
    end = date.fromisoformat(args.end) if args.end else cov_days[-1]
    cfg = SimRunConfig(strategy_name=strategy.name, mode="family" if children else "single",
                       n_workers=args.workers, price_source=args.price_source)
    from spx_trade_desk.resources import REPORT_OUTPUT_DIR
    out = Path(args.out) if args.out else REPORT_OUTPUT_DIR / "replay" / strategy.name
    t0 = _time.perf_counter()
    res = run_replay(strategy, cfg, start, end, children=children,
                     history_root=args.history_root, library_root=args.library_root)
    seconds = _time.perf_counter() - t0
    res.meta["seconds"] = round(seconds, 2)
    write_outputs(res, out)
    _print_run(res, out, seconds)
    return 0


if __name__ == "__main__":                          # pragma: no cover
    raise SystemExit(main())
