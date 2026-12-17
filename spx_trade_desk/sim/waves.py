"""Entry waves in the simulator (spec 5.3, 5.5).

Each wave is a slot with its own window, size and re-entry allowance. One bar loop runs over
the session; at each bar the slots are visited in wave order and every path is handled by
numpy masks, as ``engine.run_entry`` scans. A slot that enters gets its exit at once from
``engine.trade_exit`` (an exit depends only on the entry and the path), which fixes when its
strikes are free again and when the slot may re-enter.

- **Window:** a wave's start/end map to bars with ``engine.hhmm_to_bar`` (the
  ``window_minutes`` arithmetic), the end clamped to the last bar. A wave whose start bar is
  at or after the session's last bar (the close; half days included) never runs.
- **Release:** wave 1 and waves without ``wait_for_previous`` at their own start. With
  ``wait_for_previous`` (forced by ``carry_surplus``), at the earlier of the bar after wave
  N-1's first fill and the bar after wave N-1's window end, never before its own start.
- **Candidates:** the shared ``engine.bar_quote`` / ``engine.pick_best`` (the richest
  passing credit mid), minus spreads with a leg on a strike another open spread of the
  strategy holds. A spread holds its strikes from its entry bar through its exit bar.
- **Size:** ``strategy.sizing.wave_qty(available_budget(...), width x 100, min_lots,
  max_lots)``; 0 means no entry at that bar.
- **Re-entry:** after a stop at bar e, the slot is idle again from e + 1 while
  ``reentries`` allow and e + 1 is inside its window; any other exit ends the slot.
- **Daily stop cap:** no slot enters at bar t once the stops with exit bar <= t reach the cap
  (a stop on bar t binds entries on that bar, as live counts it the moment it fills).
"""
from typing import List, Optional

import numpy as np

from spx_trade_desk.sim.clock import bar_tau_minutes
from spx_trade_desk.sim.config import SimRunConfig
from spx_trade_desk.sim.engine import (BAR_SECONDS_GET, Costs, TrialResult, WaveTrade,
                                       _ensure_source, bar_quote, candidate_widths,
                                       entry_fill_credit, exit_inputs, extract_conditions,
                                       hhmm_to_bar, pick_best, resolve_costs, trade_exit)
from spx_trade_desk.sim.price_source import PriceSource
from spx_trade_desk.strategy.models import Strategy
from spx_trade_desk.strategy.sizing import available_budget, surplus, wave_qty


def run_waves(model, cfg: SimRunConfig, strategy: Strategy, paths, ladder: np.ndarray,
              source: Optional[PriceSource] = None, costs: Optional[Costs] = None,
              vix_series: Optional[np.ndarray] = None,
              sl_multiplier: Optional[float] = None) -> List[TrialResult]:
    """One path-aggregate ``TrialResult`` per path, its spreads in ``trades``."""
    n, steps = paths.spots.shape
    source = _ensure_source(model, cfg, source, steps)
    if costs is None:
        costs = resolve_costs(cfg)
    bar_secs = BAR_SECONDS_GET(cfg)
    cond = extract_conditions(strategy)
    step = float(ladder[1] - ladder[0]) if len(ladder) > 1 else 5.0
    widths_all = candidate_widths(cond, step)
    tau_bar = bar_tau_minutes(steps, bar_secs) if cond["distance"] is not None else None
    rules = exit_inputs(cfg, strategy, paths, sl_multiplier, costs)

    waves = list(strategy.waves)
    k = len(waves)
    start_bar = [max(hhmm_to_bar(w.start, bar_secs), 0) for w in waves]
    end_bar = [min(hhmm_to_bar(w.end, bar_secs), steps - 1) for w in waves]
    runs = [start_bar[i] < steps - 1 and start_bar[i] <= end_bar[i] for i in range(k)]
    waits = [i > 0 and (w.wait_for_previous or w.carry_surplus) for i, w in enumerate(waves)]
    carries = [i > 0 and w.carry_surplus for i, w in enumerate(waves)]
    cap = strategy.daily_stop_cap

    done = np.zeros((k, n), dtype=bool)
    for i in range(k):
        done[i] = not runs[i]
    next_free = np.array([[start_bar[i]] * n for i in range(k)], dtype=np.int64).reshape(k, n)
    entries = np.zeros((k, n), dtype=np.int64)
    first_fill = np.full((k, n), -1, dtype=np.int64)
    first_qty = np.zeros((k, n), dtype=np.int64)
    first_margin = np.zeros((k, n))
    open_s = np.full((k, n), -1, dtype=np.int64)       # the slot's latest spread: strikes held
    open_l = np.full((k, n), -1, dtype=np.int64)
    open_from = np.full((k, n), -1, dtype=np.int64)    # ... from its entry bar
    open_to = np.full((k, n), -2, dtype=np.int64)      # ... through its exit bar
    stops_at = np.zeros((n, steps), dtype=np.int64)    # stops by exit bar, all slots
    stops_by = np.zeros(n, dtype=np.int64)            # stops with exit bar <= t
    trades: List[List[WaveTrade]] = [[] for _ in range(n)]
    mtms: List[List[np.ndarray]] = [[] for _ in range(n)]
    never = np.full(n, steps, dtype=np.int64)

    def budget_of(i: int, p: int) -> Optional[float]:
        """Wave i's available budget on path p (its carried surplus fixed by then)."""
        carry = 0.0
        if carries[i]:
            prev = budget_of(i - 1, p)
            filled = first_fill[i - 1, p] >= 0
            carry = surplus(prev, int(first_qty[i - 1, p]) if filled else None,
                            float(first_margin[i - 1, p]) if filled else None)
        return available_budget(waves[i].budget, strategy.budget, carry)

    running = [i for i in range(k) if runs[i]]
    t_lo = min((start_bar[i] for i in running), default=steps)
    t_hi = max((end_bar[i] for i in running), default=-1)
    for t in range(t_lo, t_hi + 1):
        stops_by += stops_at[:, t]       # every spread open at t was entered before t
        cap_ok = stops_by < cap if cap is not None else None
        bq = None
        for i in running:
            if t < start_bar[i] or t > end_bar[i]:
                continue
            elig = ~done[i] & (next_free[i] <= t)
            if waits[i]:
                ff = first_fill[i - 1]
                release = np.minimum(np.where(ff >= 0, ff + 1, never), end_bar[i - 1] + 1)
                elig &= release <= t
            if cap_ok is not None:
                elig &= cap_ok
            if not elig.any():
                continue
            if bq is None:
                bq = bar_quote(model, source, cond, paths, ladder, t, tau_bar, vix_series)
            cand = elig & bq.vok
            if not cand.any():
                continue
            held = None
            others = [j for j in range(k) if j != i]
            if others:
                held = np.zeros(bq.put.shape, dtype=bool)
                for j in others:
                    on = np.nonzero((open_from[j] <= t) & (t <= open_to[j]))[0]
                    held[on, open_s[j, on]] = True
                    held[on, open_l[j, on]] = True
            best_cm, best_cc, best_s, best_w = pick_best(bq, cand, widths_all, step, cond, held)
            for p in np.nonzero(cand & np.isfinite(best_cm))[0]:
                margin = float(best_w[p]) * 100.0
                qty = wave_qty(budget_of(i, p), margin, waves[i].min_lots, waves[i].max_lots)
                if qty <= 0:
                    continue                               # too small: keep scanning
                li = int(best_s[p])
                si = li + int(round(float(best_w[p]) / step))
                fc = entry_fill_credit(cfg, float(best_cm[p]), float(best_cc[p]))
                res = trade_exit(source, paths, ladder, rules, int(p), si, li, fc, qty, t,
                                 float(best_w[p]))
                e = int(res.exit_minute)
                trades[p].append(WaveTrade(
                    wave=i + 1, entry_minute=t, exit_minute=e, exit_reason=res.exit_reason,
                    short_strike=res.short_strike, long_strike=res.long_strike,
                    width=res.width, qty=qty, fill_credit=fc, exit_debit=float(res.exit_debit),
                    pnl=float(res.pnl), commission=float(res.commission)))
                mtms[p].append(res.mtm)
                entries[i, p] += 1
                if first_fill[i, p] < 0:
                    first_fill[i, p], first_qty[i, p], first_margin[i, p] = t, qty, margin
                open_s[i, p], open_l[i, p], open_from[i, p], open_to[i, p] = si, li, t, e
                if res.exit_reason == "stop":
                    stops_at[p, e] += 1
                    if entries[i, p] - 1 < waves[i].reentries and e + 1 <= end_bar[i]:
                        next_free[i, p] = e + 1
                        continue
                done[i, p] = True
    return [_aggregate(trades[p], mtms[p], steps) for p in range(n)]


def _aggregate(trades: List[WaveTrade], mtms: List[np.ndarray], steps: int) -> TrialResult:
    """The path's day: first entry, last exit, "stop" if any spread stopped, summed qty, P&L
    and commission, the qty-weighted fill credit and exit debit, the first spread's strikes,
    and the day's mark-to-market: at bar t the realized P&L of the spreads that exited before
    t plus the mark of the spreads open at t (a spread's own curve through its exit bar, as
    ``trade_exit`` records it); NaN before the first entry and after the last exit, the
    single-trade convention."""
    if not trades:
        return TrialResult(entered=False, entry_minute=-1, exit_minute=-1, exit_reason="never",
                           short_strike=0.0, long_strike=0.0, width=0.0, qty=0,
                           fill_credit=0.0, exit_debit=0.0, pnl=0.0, trades=[])
    order = sorted(range(len(trades)), key=lambda j: (trades[j].entry_minute, trades[j].wave))
    trades = [trades[j] for j in order]
    mtms = [mtms[j] for j in order]
    first = trades[0]
    last = max(trades, key=lambda tr: (tr.exit_minute, tr.entry_minute, tr.wave))
    qty = sum(tr.qty for tr in trades)
    mtm = np.zeros(steps)
    for tr, m in zip(trades, mtms):
        e = tr.exit_minute
        mtm[tr.entry_minute:e + 1] += m[tr.entry_minute:e + 1]
        mtm[e + 1:] += tr.pnl                                  # realized once it has closed
    mtm[:first.entry_minute] = np.nan
    mtm[last.exit_minute + 1:] = np.nan
    return TrialResult(
        entered=True, entry_minute=first.entry_minute, exit_minute=last.exit_minute,
        exit_reason="stop" if any(tr.exit_reason == "stop" for tr in trades) else last.exit_reason,
        short_strike=first.short_strike, long_strike=first.long_strike, width=first.width,
        qty=qty,
        fill_credit=sum(tr.fill_credit * tr.qty for tr in trades) / qty,
        exit_debit=sum(tr.exit_debit * tr.qty for tr in trades) / qty,
        pnl=float(sum(tr.pnl for tr in trades)), mtm=mtm,
        commission=float(sum(tr.commission for tr in trades)), trades=trades)
