"""Validate replay's modeled option prices against real IBKR fills (``replay validate``).

``python -m spx_trade_desk.sim.replay validate --statement A.csv [--statement B.csv ...]``
loads the fills (``fillcal.load_fills``) and prices every real SPXW put-spread try on its day
in the local history store with the source replay uses: ``HistoricalModelSource`` with the
fill calibration's per-leg skew correction and stress term, the pricing tables the tier "auto"
selects (``fillcal.Days``). The samples, the bar mapping (the bar containing the second)
and the in/out-of-sample split are fillcal's own (``entry_frame``, ``stop_mask``,
``locate_entry`` / ``locate_exit``, ``is_train`` under the calibration's ``split``): the
held-out months (odd ones by default) were never fitted on.

- **Credit error**, per deduped put entry: (model spread mid - real credit) / real credit.
  Buckets: tau bucket (``pricing_tables.TAU_EDGES``) x VIX1D regime at the entry bar
  (``replay.REGIMES``). Pass: median |error| <= 0.25 for entries before 15:00, <= 0.40 at
  or after. "At or after 15:00" is the last hour to the close (tau <= 60 minutes: the
  buckets 30-60m, 15-30m and <=15m), which is 15:00 on a full day.
- **Stop error**, over fillcal's slippage sample (same-second, not rolled, at a loss):
  (model exit debit - real debit) / real debit at the bar containing the exit second.
  (a) "model + calibrated slippage": min(width, mid + median slippage), what a replay stop
  fills at; (b) "model only": the mid. Pass (judged on (a)): median |error| <= 0.25. In
  sample, (a) is near 0 by construction: the slippage IS the median gap of those exits.
- **Stop incidence and timing** (a diagnostic): every located put try is walked bar by bar
  from the bar after its entry bar to the close, as ``engine.run_exits`` does; a model stop
  fires at the first bar whose spread mid >= k x credit, k = the median real
  exit_debit / credit over the in-sample slippage sample. Compared with what the user did
  (a real stop = an ``early_close`` piece with exit_debit > credit). Three ATM anchors: the
  raw VIX1D and its causal EMA over 15 and 30 minutes (``vix1d_ema_min``), all with the
  calibration fitted on the raw anchor.
- **Entry delta**: the model |delta| of the real short at entry, by regime.
- **P&L by year** (local report only): modeled = real credit, exit at the raw-anchor model
  stop (mid + slippage, capped at the width) or else at expiry intrinsic, calibrated
  commissions; real = the statement rows' P&L. Same tries on both sides.

The result dict and the HTML report hold no input file names, paths or account ids; the
report goes to ``REPORT_OUTPUT_DIR`` (gitignored) because it is built from private fills.
Read-only: nothing here touches IB.
"""
from __future__ import annotations

import math
from datetime import datetime
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Union

import numpy as np
import pandas as pd

from spx_trade_desk.resources import REPORT_OUTPUT_DIR
from spx_trade_desk.sim import fillcal
from spx_trade_desk.sim.fillcal import TICK, FillCalibration
from spx_trade_desk.sim.pricing_tables import tau_bucket

REPORT_NAME = "replay_validation.html"
CREDIT_PASS_EARLY = 0.25          # median |credit error|, entries before 15:00
CREDIT_PASS_LATE = 0.40           # at or after 15:00 (the last hour to the close)
STOP_PASS = 0.25                  # median |stop error|, model + calibrated slippage
LATE_TAU_MIN = 60.0               # tau <= this: "at or after 15:00" on a full day
TAU_LABELS = (">300m", "180-300m", "120-180m", "60-120m", "30-60m", "15-30m", "<=15m")
ANCHORS = (("raw", 0), ("ema15", 15), ("ema30", 30))
SAMPLES = ("in_sample", "out_of_sample")
NO_REGIME = "n/a"


def bucket_label(b: int, regime: Optional[str]) -> str:
    return f"{TAU_LABELS[int(b)]} | VIX1D {regime or NO_REGIME}"


def _regimes() -> List[str]:
    from spx_trade_desk.sim.replay import REGIMES
    return [name for name, _ in REGIMES]


def _regime(v) -> str:
    from spx_trade_desk.sim.replay import vix1d_regime as regime
    return regime(v) or NO_REGIME


def _stats(errs: Sequence[float], threshold: Optional[float]) -> dict:
    a = np.asarray(errs, dtype=float)
    if not len(a):
        return {"n": 0, "median_err": math.nan, "median_abs_err": math.nan,
                "iqr": [math.nan, math.nan], "threshold": threshold, "pass": False}
    p25, med, p75 = np.percentile(a, [25, 50, 75])
    mabs = float(np.median(np.abs(a)))
    return {"n": int(len(a)), "median_err": float(med), "median_abs_err": mabs,
            "iqr": [float(p25), float(p75)], "threshold": threshold,
            "pass": bool(threshold is not None and mabs <= threshold)}


def _median(x) -> float:
    return float(np.median(x)) if len(x) else math.nan


def _sample(is_train: bool) -> str:
    return "in_sample" if is_train else "out_of_sample"


# ---------------------------------------------------------------------------- validate

def validate(statement_paths: Sequence[Union[str, Path]], cal: Optional[FillCalibration] = None,
             history_root=None, tables=None) -> dict:
    """Validate against IBKR Activity Statement CSVs. ``cal`` None: the fitted calibration
    (``fillcal.load_calibration``); raises ValueError when there is none."""
    if cal is None:
        cal = fillcal.load_calibration()
    if cal is None:
        raise ValueError("no fill calibration: run 'python -m spx_trade_desk.sim.fillcal "
                         "build --statement ...' first")
    res = validate_fills(fillcal.load_fills(statement_paths), cal, history_root=history_root,
                         tables=tables)
    res["meta"]["statements"] = len(statement_paths)
    return res


def validate_fills(fills: pd.DataFrame, cal: FillCalibration, history_root=None,
                   tables=None) -> dict:
    """The validation of a fills frame (``load_activity_statement.FILLS_COLUMNS``) against
    ``cal``. ``history_root`` / ``tables`` as in ``fillcal.fit``."""
    df = fills.copy()
    df["entry_ts"] = pd.to_datetime(df["entry_ts"])
    df["exit_ts"] = pd.to_datetime(df["exit_ts"])
    split = str(cal.provenance.get("split") or "odd-months")
    train = np.array([fillcal.is_train(d.month, split) for d in df["entry_ts"].dt.date],
                     dtype=bool)
    days = fillcal.Days(history_root, tables)
    beta = float(cal.stress["beta"])
    warnings: List[str] = []
    slip_ticks = float(cal.slippage_ticks.get("median", math.nan))
    if not math.isfinite(slip_ticks):
        warnings.append("the calibration has no slippage sample: stops use slippage 0")
        slip_ticks = 0.0
    slip = slip_ticks * TICK
    c_open, c_close = float(cal.commission_open), float(cal.commission_close)
    if not (math.isfinite(c_open) and math.isfinite(c_close)):
        warnings.append("the calibration has no commission sample: commissions 0")
        c_open = c_open if math.isfinite(c_open) else 0.0
        c_close = c_close if math.isfinite(c_close) else 0.0

    # --- the tries: one per deduped put entry, located on its day
    entries = fillcal.entry_frame(df, train)
    pieces = {k: g for k, g in df.groupby(fillcal.ENTRY_KEY, sort=False)}
    skipped: Dict[str, int] = {}
    tries: List[dict] = []
    for e in entries.itertuples(index=False):
        reason = None
        if e.right != "P":
            reason = "call"
        elif not float(e.credit) > 0.0:
            reason = "no_credit"
        else:
            reason, t = fillcal.locate_entry(days, e)
        if reason is not None:
            skipped[reason] = skipped.get(reason, 0) + 1
            continue
        day = e.entry_ts.date()
        bars = days.bars(day)
        src = days.source(day, cal)
        spot = float(bars.close[t])
        ks, kl, credit = float(e.k_short), float(e.k_long), float(e.credit)
        m = src.mark(t, spot, np.array([ks, kl], dtype=float))
        delta = float(src.quote(t, np.array([spot]), np.array([ks], dtype=float)).delta[0, 0])
        rows = pieces[(e.entry_ts, e.right, e.k_short, e.k_long)]
        real_stop = rows[(rows["exit_kind"] == "early_close") & (rows["exit_debit"] > credit)]
        tau = float(src.tau_min[t])
        tries.append({
            "day": day, "t": t, "entry_ts": e.entry_ts, "ks": ks, "kl": kl, "credit": credit,
            "qty": float(e.qty), "is_train": bool(e.is_train), "tau": tau,
            "bucket": int(tau_bucket(tau)), "regime": _regime(bars.vix1d[t]),
            "err": (float(m[0] - m[1]) - credit) / credit, "delta": abs(delta),
            "real_stop": bool(len(real_stop)),
            "real_minutes": ((real_stop["exit_ts"].min() - e.entry_ts).total_seconds() / 60.0
                             if len(real_stop) else math.nan),
            "real_pnl": float(((rows["credit"] - rows["exit_debit"]) * rows["qty"] * 100.0
                               - rows["open_comm"] - rows["close_comm"]).sum()),
        })

    # --- credit error by tau bucket x regime, per sample
    def credit_buckets(sel) -> dict:
        groups: Dict[tuple, List[float]] = {}
        for x in sel:
            groups.setdefault((x["bucket"], x["regime"]), []).append(x["err"])
        out = {}
        order = {r: i for i, r in enumerate(_regimes() + [NO_REGIME])}
        for (b, reg) in sorted(groups, key=lambda k: (k[0], order.get(k[1], 99))):
            thr = CREDIT_PASS_EARLY if b <= _last_early_bucket() else CREDIT_PASS_LATE
            st = _stats(groups[(b, reg)], thr)
            st.update(label=bucket_label(b, reg), tau_bucket=int(b), regime=reg)
            out[st["label"]] = st
        return out

    def credit_pooled(sel) -> dict:
        early = [x["err"] for x in sel if x["tau"] > LATE_TAU_MIN]
        late = [x["err"] for x in sel if x["tau"] <= LATE_TAU_MIN]
        return {"before_15:00": _stats(early, CREDIT_PASS_EARLY),
                "from_15:00": _stats(late, CREDIT_PASS_LATE)}

    by_sample = {s: [x for x in tries if _sample(x["is_train"]) == s] for s in SAMPLES}

    # --- stop error over fillcal's slippage sample
    stop_skipped: Dict[str, int] = {}
    stops: List[dict] = []
    mask = fillcal.stop_mask(df).to_numpy()
    for r, tr in zip(df[mask].itertuples(index=False), train[mask]):
        reason, t = fillcal.locate_exit(days, r)
        if reason is not None:
            stop_skipped[reason] = stop_skipped.get(reason, 0) + 1
            continue
        day = r.exit_ts.date()
        src = days.source(day, cal)
        ks, kl = float(r.k_short), float(r.k_long)
        m = src.mark(t, float(days.bars(day).close[t]), np.array([ks, kl], dtype=float))
        mid, real = float(m[0] - m[1]), float(r.exit_debit)
        stops.append({"is_train": bool(tr), "a": (min(ks - kl, mid + slip) - real) / real,
                      "b": (mid - real) / real, "ratio": real / float(r.credit)})

    def stop_stats(sel) -> dict:
        b = _stats([x["b"] for x in sel], None)
        b["pass"] = None                                   # judged on (a) only
        return {"model_plus_slippage": _stats([x["a"] for x in sel], STOP_PASS),
                "model_only": b}

    stops_by = {s: [x for x in stops if _sample(x["is_train"]) == s] for s in SAMPLES}
    k_ratios = [x["ratio"] for x in stops_by["in_sample"]]
    k = _median(k_ratios)

    # --- stop incidence and timing: walk the model mid per anchor
    incidence = {"k": k, "k_n": len(k_ratios), "anchors": {}}
    walks: Dict[str, List[tuple]] = {}
    if math.isfinite(k):
        for name, ema in ANCHORS:
            walks[name] = [_walk(days.source(x["day"], cal, ema), x, k * x["credit"])
                           for x in tries]
            per = {}
            for s in SAMPLES:
                idx = [i for i, x in enumerate(tries) if _sample(x["is_train"]) == s]
                per[s] = _confusion([tries[i] for i in idx], [walks[name][i] for i in idx])
            incidence["anchors"][name] = {"ema_min": ema, **per}
    else:
        warnings.append("no in-sample stop exits: k is undefined, stop incidence and the "
                        "modeled P&L are skipped")

    # --- entry delta by regime
    entry_delta = {}
    for reg in _regimes() + [NO_REGIME]:
        d = [x["delta"] for x in tries if x["regime"] == reg]
        if d:
            p25, med, p75 = np.percentile(d, [25, 50, 75])
            entry_delta[reg] = {"n": len(d), "median": float(med), "iqr": [float(p25), float(p75)]}

    # --- P&L by year: modeled (raw-anchor stop, else expiry) vs real, same tries
    pnl_by_year: Dict[str, dict] = {}
    if "raw" in walks:
        for x, (t_stop, mid, _) in zip(tries, walks["raw"]):
            width = x["ks"] - x["kl"]
            if t_stop is not None:
                exit_debit = min(width, mid + slip)
                comm = (c_open + c_close) * 2.0 * x["qty"]
            else:
                bars = days.bars(x["day"])
                s_end = float(bars.close[-1])
                exit_debit = max(x["ks"] - s_end, 0.0) - max(x["kl"] - s_end, 0.0)
                comm = c_open * 2.0 * x["qty"]
            y = pnl_by_year.setdefault(str(x["entry_ts"].year),
                                       {"tries": 0, "modeled": 0.0, "real": 0.0,
                                        "model_stops": 0, "real_stops": 0})
            y["tries"] += 1
            y["modeled"] += (x["credit"] - exit_debit) * x["qty"] * 100.0 - comm
            y["real"] += x["real_pnl"]
            y["model_stops"] += int(t_stop is not None)
            y["real_stops"] += int(x["real_stop"])
        for y in pnl_by_year.values():
            y["ratio"] = y["modeled"] / y["real"] if y["real"] else math.nan
        pnl_by_year = dict(sorted(pnl_by_year.items()))

    entry_months = sorted({f"{d.year:04d}-{d.month:02d}" for d in df["entry_ts"].dt.date})
    p = cal.provenance
    meta = {
        "split": split,
        "months": {s: [m for m in entry_months
                       if fillcal.is_train(int(m[5:]), split) == (s == "in_sample")]
                   for s in SAMPLES},
        "tries": len(tries), "tries_by_sample": {s: len(by_sample[s]) for s in SAMPLES},
        "skipped": dict(sorted(skipped.items())),
        "stop_exits": len(stops), "stop_skipped": dict(sorted(stop_skipped.items())),
        "slippage_ticks": slip_ticks, "slippage_n": cal.slippage_ticks.get("n"),
        "stress": {"var": cal.stress["var"], "beta": beta,
                   "gamma": float(cal.stress.get("gamma", 0.0))},
        "calibration": {"from": p.get("from"), "to": p.get("to"), "built": p.get("built"),
                        "split": p.get("split")},
        "pricing_tiers": dict(sorted(days.tiers.items())) if tables is None else {"fixed": 1},
        "warnings": warnings,
        "generated": datetime.now().isoformat(timespec="seconds"),
    }
    return {
        "credit": credit_buckets(tries),
        "credit_pooled": credit_pooled(tries),
        "stop": stop_stats(stops),
        "in_sample": {"credit": credit_buckets(by_sample["in_sample"]),
                      "credit_pooled": credit_pooled(by_sample["in_sample"]),
                      "stop": stop_stats(stops_by["in_sample"])},
        "out_of_sample": {"credit": credit_buckets(by_sample["out_of_sample"]),
                          "credit_pooled": credit_pooled(by_sample["out_of_sample"]),
                          "stop": stop_stats(stops_by["out_of_sample"])},
        "stop_incidence": incidence,
        "entry_delta": entry_delta,
        "pnl_by_year": pnl_by_year,
        "meta": meta,
    }


def _last_early_bucket() -> int:
    """The last tau bucket entirely before 15:00 on a full day (tau > LATE_TAU_MIN)."""
    from spx_trade_desk.sim.pricing_tables import TAU_EDGES
    return int(list(TAU_EDGES).index(LATE_TAU_MIN))


def _walk(src, x: dict, level: float) -> tuple:
    """(stop bar, model mid there, minutes from the entry second to the bar's close label)
    of the first bar after the entry bar whose spread mid reaches ``level`` (to the last
    bar, as ``engine.run_exits`` checks), else (None, None, None)."""
    spots = src.day.close
    ladder = np.array([x["ks"], x["kl"]], dtype=float)
    for t in range(x["t"] + 1, src.steps):
        m = src.mark(t, float(spots[t]), ladder)
        mid = float(m[0] - m[1])
        if mid >= level:
            minutes = (pd.Timestamp(src.day.ts[t]) - x["entry_ts"]).total_seconds() / 60.0
            return t, mid, minutes
    return None, None, None


def _confusion(sel: List[dict], walks: List[tuple]) -> dict:
    n = len(sel)
    ms = np.array([w[0] is not None for w in walks], dtype=bool)
    rs = np.array([x["real_stop"] for x in sel], dtype=bool)
    model_min = [w[2] for w in walks if w[0] is not None]
    real_min = [x["real_minutes"] for x in sel if x["real_stop"]]
    return {
        "n": n,
        "model_stops": int(ms.sum()), "real_stops": int(rs.sum()),
        "model_stop_share": float(ms.mean()) if n else math.nan,
        "real_stop_share": float(rs.mean()) if n else math.nan,
        "model_stop_real_stop": int((ms & rs).sum()),
        "model_stop_real_hold": int((ms & ~rs).sum()),
        "model_hold_real_stop": int((~ms & rs).sum()),
        "model_hold_real_hold": int((~ms & ~rs).sum()),
        "model_minutes_median": _median(model_min),
        "real_minutes_median": _median(real_min),
    }


# ---------------------------------------------------------------------------- report

def _fmt(v, dec=2, sign=False) -> str:
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        return "—"
    return f"{v:+.{dec}f}" if sign else f"{v:.{dec}f}"


def _pct(v) -> str:
    if v is None or (isinstance(v, float) and not math.isfinite(v)):
        return "—"
    return f"{100.0 * v:.0f}%"


def _verdict(st: dict) -> str:
    if st.get("pass") is None:
        return '<span class="muted">—</span>'
    if not st["n"]:
        return '<span class="muted">no sample</span>'
    return '<span class="pos">pass</span>' if st["pass"] else '<span class="neg">fail</span>'


def _credit_table(buckets: dict, pooled: dict, caption: str) -> str:
    from spx_trade_desk.tradelog.report.generate_report import esc, table
    rows = [[esc(st["label"]), st["n"], _fmt(st["median_err"], sign=True),
             _fmt(st["median_abs_err"]),
             f'{_fmt(st["iqr"][0], sign=True)} .. {_fmt(st["iqr"][1], sign=True)}',
             f'{st["threshold"]:.2f}', _verdict(st)] for st in buckets.values()]
    for name, st in pooled.items():
        rows.append([f"<b>all, {esc(name.replace('_', ' '))}</b>", st["n"],
                     _fmt(st["median_err"], sign=True), _fmt(st["median_abs_err"]),
                     f'{_fmt(st["iqr"][0], sign=True)} .. {_fmt(st["iqr"][1], sign=True)}',
                     f'{st["threshold"]:.2f}', _verdict(st)])
    return table(["bucket (tau to close | VIX1D at entry)", "n", "median err", "median |err|",
                  "IQR", "pass at", "verdict"], rows, caption=caption)


def _stop_table(result: dict) -> str:
    from spx_trade_desk.tradelog.report.generate_report import table
    rows = []
    for s in SAMPLES:
        for key, name in (("model_plus_slippage", "(a) model + calibrated slippage"),
                          ("model_only", "(b) model only")):
            st = result[s]["stop"][key]
            rows.append([s.replace("_", " "), name, st["n"], _fmt(st["median_err"], sign=True),
                         _fmt(st["median_abs_err"]),
                         f'{_fmt(st["iqr"][0], sign=True)} .. {_fmt(st["iqr"][1], sign=True)}',
                         _verdict(st)])
    return table(["sample", "variant", "n", "median err", "median |err|", "IQR", "verdict"],
                 rows)


def _incidence_table(inc: dict, sample: str) -> str:
    from spx_trade_desk.tradelog.report.generate_report import table
    rows = []
    for name, a in inc["anchors"].items():
        o = a[sample]
        label = "raw VIX1D" if not a["ema_min"] else f"VIX1D EMA {a['ema_min']} min"
        rows.append([label, o["n"], _pct(o["model_stop_share"]), _pct(o["real_stop_share"]),
                     o["model_stop_real_stop"], o["model_stop_real_hold"],
                     o["model_hold_real_stop"], o["model_hold_real_hold"],
                     _fmt(o["model_minutes_median"], 0), _fmt(o["real_minutes_median"], 0)])
    return table(["ATM anchor", "tries", "model stops", "real stops", "both stop",
                  "model stop, real held", "model held, real stop", "both held",
                  "model min to stop", "real min to stop"], rows,
                 caption=f"{sample.replace('_', ' ')}; minutes are medians from entry")


def write_report(result: dict, out_dir: Path = REPORT_OUTPUT_DIR) -> Path:
    """Write the self-contained HTML report to ``out_dir / REPORT_NAME``."""
    from spx_trade_desk.tradelog.report.generate_report import (CSS, callout, esc, kpi_cards,
                                                                money, section, table)
    m = result["meta"]
    oos, ins = result["out_of_sample"], result["in_sample"]
    oos_credit = list(oos["credit"].values())
    a_oos = oos["stop"]["model_plus_slippage"]
    kpis = kpi_cards([
        ("Tries priced", str(m["tries"]),
         f"in sample {m['tries_by_sample']['in_sample']}, "
         f"held out {m['tries_by_sample']['out_of_sample']}"),
        ("Credit buckets passing (held out)",
         f"{sum(1 for b in oos_credit if b['pass'])} / {len(oos_credit)}",
         "median |err| within 25% before 15:00, 40% after"),
        ("Stop error (a), held out", _fmt(a_oos["median_err"], sign=True),
         f"n {a_oos['n']}; pass at |err| <= {STOP_PASS:.2f}"),
        ("Calibrated slippage", f"{_fmt(m['slippage_ticks'], 1)} ticks",
         f"stress beta {_fmt(m['stress']['beta'], 3)}, "
         f"gamma {_fmt(m['stress']['gamma'], 3, sign=True)}"),
    ])
    intro = (f"<p>Replay's model prices (the library smile on the day's real VIX1D, with the "
             f"fill calibration's skew correction and stress term) against real fills. "
             f"Split <b>{esc(m['split'])}</b>: the calibration was fitted on the in-sample "
             f"months only; the held-out months are out of sample.</p>")
    skipped = ", ".join(f"{esc(k)} {v}" for k, v in m["skipped"].items()) or "none"
    stop_skipped = ", ".join(f"{esc(k)} {v}" for k, v in m["stop_skipped"].items()) or "none"
    notes = [f"Entries skipped: {skipped}. Stop exits skipped: {stop_skipped}."]
    notes += [esc(w) for w in m["warnings"]]
    body = [f"<h1>Replay pricing validation</h1><div class=\"meta\">generated "
            f"{esc(m['generated'])}</div>", kpis, intro,
            callout("info", "Samples", "<br>".join(notes))]

    body.append(section(1, "Credit error", (
        "<p>(model spread mid &minus; real credit) / real credit at the bar containing the "
        "entry second, per deduped put entry. Negative = the model prices the entry below "
        "the real credit.</p>"
        + _credit_table(oos["credit"], oos["credit_pooled"], "held out (out of sample)")
        + _credit_table(ins["credit"], ins["credit_pooled"], "in sample"))))

    body.append(section(2, "Stop exit error", (
        "<p>(model exit debit &minus; real debit) / real debit over the same-second stop exits "
        "at a loss. (a) is what a replay stop fills at: the model mid + the calibrated median "
        "slippage, capped at the width. <b>In sample, (a) is near 0 by construction</b>: the "
        "slippage is the median gap of these very exits. (b) shows how far the model mid "
        "alone is from the real debit; the slippage mostly absorbs that model error.</p>"
        + _stop_table(result))))

    inc = result["stop_incidence"]
    if inc["anchors"]:
        inc_body = (f"<p>Each real put try walked bar by bar after its entry bar; a model stop "
                    f"fires when the spread mid reaches k &times; credit, k = "
                    f"{_fmt(inc['k'])} (median real exit debit / credit over "
                    f"{inc['k_n']} in-sample stop exits). A real stop is an early close at "
                    f"a loss. Counts and shares only; every anchor uses the calibration "
                    f"fitted on the raw anchor.</p>"
                    + _incidence_table(inc, "out_of_sample")
                    + _incidence_table(inc, "in_sample"))
    else:
        inc_body = "<p class=\"muted\">No in-sample stop exits: k is undefined.</p>"
    body.append(section(3, "Stop incidence and timing", inc_body))

    rows = [[esc(reg), d["n"], _fmt(d["median"], 3),
             f"{_fmt(d['iqr'][0], 3)} .. {_fmt(d['iqr'][1], 3)}"]
            for reg, d in result["entry_delta"].items()]
    body.append(section(4, "Entry delta", (
        "<p>Model |delta| of the real short strike at entry, by VIX1D regime at entry.</p>"
        + table(["VIX1D regime", "n", "median |delta|", "IQR"], rows))))

    rows = [[esc(y), d["tries"], d["model_stops"], d["real_stops"], money(d["modeled"]),
             money(d["real"]), _fmt(d["ratio"])] for y, d in result["pnl_by_year"].items()]
    body.append(section(5, "P&L by year", (
        "<p>Modeled: the real credit, exit at the raw-anchor model stop (mid + slippage) or "
        "else at expiry intrinsic, calibrated commissions. Real: the statement's tries. Same "
        "tries on both sides; puts only.</p>"
        + table(["year", "tries", "model stops", "real stops", "modeled", "real",
                 "modeled / real"], rows))))
    body.append('<div class="foot">Built from private fills: keep this file out of the '
                'repository. No input file names or account ids are included.</div>')

    html = ("<!DOCTYPE html>\n<html lang=\"en\">\n<head>\n<meta charset=\"utf-8\">\n"
            "<meta name=\"viewport\" content=\"width=device-width, initial-scale=1\">\n"
            "<title>Replay pricing validation</title>\n"
            f"<style>{CSS}</style>\n</head>\n<body>\n<div class=\"viz\">\n"
            + "\n".join(body) + "\n</div>\n</body>\n</html>\n")
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    out = out_dir / REPORT_NAME
    out.write_text(html, encoding="utf-8")
    return out


def summary_lines(result: dict) -> List[str]:
    """A terminal summary: errors, counts, shares and P&L ratios (never dollar amounts)."""
    lines = []
    for s in ("out_of_sample", "in_sample"):
        lines.append(f"credit error, {s.replace('_', ' ')} (median err, n, verdict):")
        pooled = [dict(st, label=f"all, {k.replace('_', ' ')}")
                  for k, st in result[s]["credit_pooled"].items()]
        for st in list(result[s]["credit"].values()) + pooled:
            label = st["label"]
            lines.append(f"  {label:<32} {_fmt(st['median_err'], sign=True):>7}  n {st['n']:<4} "
                         f"{'pass' if st['pass'] else 'FAIL' if st['n'] else '-'}")
    lines.append("stop error (median err, n): (a) model + slippage / (b) model only")
    for s in SAMPLES:
        a, b = result[s]["stop"]["model_plus_slippage"], result[s]["stop"]["model_only"]
        lines.append(f"  {s:<14} (a) {_fmt(a['median_err'], sign=True)} "
                     f"[{'pass' if a['pass'] else 'FAIL' if a['n'] else '-'}]  "
                     f"(b) {_fmt(b['median_err'], sign=True)}  n {a['n']}")
    inc = result["stop_incidence"]
    if inc["anchors"]:
        lines.append(f"stop incidence, out of sample (k {_fmt(inc['k'])}): model share / real "
                     f"share, MS&RS MS&RH MH&RS MH&RH, median min model / real")
        for name, a in inc["anchors"].items():
            o = a["out_of_sample"]
            lines.append(f"  {name:<6} n {o['n']:<4} {_pct(o['model_stop_share']):>4} / "
                         f"{_pct(o['real_stop_share']):>4}  {o['model_stop_real_stop']} "
                         f"{o['model_stop_real_hold']} {o['model_hold_real_stop']} "
                         f"{o['model_hold_real_hold']}  {_fmt(o['model_minutes_median'], 0)} / "
                         f"{_fmt(o['real_minutes_median'], 0)}")
    if result["pnl_by_year"]:
        lines.append("P&L modeled / real by year: " + ", ".join(
            f"{y} {_fmt(d['ratio'])}" for y, d in result["pnl_by_year"].items()))
    for w in result["meta"]["warnings"]:
        lines.append(f"warning: {w}")
    return lines
