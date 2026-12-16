"""Risk analytics for simulation results: distribution stats, DD, ruin probability."""
from typing import List, Optional

import numpy as np

from spx_trade_desk.sim.config import SimRunConfig
from spx_trade_desk.sim.engine import TrialResult


def summarize(pnls: np.ndarray) -> dict:
    p = np.asarray(pnls, dtype=float)
    p = p[np.isfinite(p)]
    if len(p) == 0:
        return dict(mean=0.0, median=0.0, std=0.0, win_rate=0.0, cvar5=0.0, cvar1=0.0,
                    worst_day=0.0, n=0, entered=0)
    tail5 = p[p <= np.quantile(p, 0.05)]
    tail1 = p[p <= np.quantile(p, 0.01)]
    return dict(
        mean=float(p.mean()), median=float(np.median(p)), std=float(p.std()),
        win_rate=float((p > 0).mean()), cvar5=float(tail5.mean()) if len(tail5) else float(p.min()),
        cvar1=float(tail1.mean()) if len(tail1) else float(p.min()),
        worst_day=float(p.min()), n=int(len(p)), entered=int(len(p)))


def breakdown(results: List[TrialResult]) -> dict:
    counts = {"expired": 0, "stop": 0, "take_profit": 0, "never": 0}
    for r in results:
        counts[r.exit_reason] = counts.get(r.exit_reason, 0) + 1
    return counts


def wave_table(trials: List[TrialResult], n_waves: int = 0) -> Optional[List[dict]]:
    """Per-wave totals over Monte Carlo paths, the keys of ``replay.wave_summary``:
    ``{"wave", "entries", "stops", "reentries", "net", "avg_credit"}`` for waves
    1..max(``n_waves``, the highest wave traded). Counts and ``net`` are totals over the
    paths; ``reentries`` counts a wave's entries after its first on the same path;
    ``avg_credit`` is the plain mean fill credit of its entries (None without any: the API
    serializes without NaN). None when no trial carries wave trades (``trades`` None: a
    strategy without waves)."""
    if not any(r.trades is not None for r in trials):
        return None
    top = max([int(n_waves)] + [t.wave for r in trials for t in (r.trades or [])])
    rows = [{"wave": w, "entries": 0, "stops": 0, "reentries": 0, "net": 0.0, "credits": []}
            for w in range(1, top + 1)]
    for r in trials:
        per_path = [0] * top
        for t in r.trades or []:
            row = rows[t.wave - 1]
            row["entries"] += 1
            row["stops"] += int(t.exit_reason == "stop")
            row["net"] += float(t.pnl)
            row["credits"].append(float(t.fill_credit))
            per_path[t.wave - 1] += 1
        for w, c in enumerate(per_path):
            rows[w]["reentries"] += max(c - 1, 0)
    for row in rows:
        credits = row.pop("credits")
        row["avg_credit"] = float(np.mean(credits)) if credits else None
    return rows


def cost_breakdown(pnls: np.ndarray, commissions: np.ndarray) -> dict:
    """Gross / commission / net P&L per entered trial (means) and the commission total.
    ``pnls`` are net (the engine charges commission inside ``pnl``)."""
    net = np.asarray(pnls, dtype=float)
    comm = np.asarray(commissions, dtype=float)
    if len(net) == 0:
        return dict(gross_mean=0.0, commission_mean=0.0, net_mean=0.0, commission_total=0.0)
    return dict(gross_mean=float((net + comm).mean()), commission_mean=float(comm.mean()),
                net_mean=float(net.mean()), commission_total=float(comm.sum()))


def intraday_max_dd(mtm: np.ndarray) -> float:
    x = np.asarray(mtm, dtype=float)
    x = x[~np.isnan(x)]
    if len(x) == 0:
        return 0.0
    peak = np.maximum.accumulate(x)
    return float(np.max(peak - x))


def fan_quantiles(mtms: List[np.ndarray]) -> dict:
    if not mtms:
        return dict(minutes=[], q05=[], q25=[], q50=[], q75=[], q95=[])
    mat = np.vstack(mtms)

    def _quantile(q) -> list:
        # A column can be entirely NaN (minutes before an entered path's entry minute /
        # after the latest exit — e.g. an entry window starting after bar 0). Emit None
        # for such columns: np.nan would raise ValueError in the API layer's JSON
        # serialization (allow_nan=False), while JSON null is a Plotly line gap.
        out = []
        for c in range(mat.shape[1]):
            col = mat[:, c]
            out.append(None if np.all(np.isnan(col)) else float(np.nanquantile(col, q)))
        return out

    return dict(minutes=list(range(mat.shape[1])), q05=_quantile(0.05), q25=_quantile(0.25),
                q50=_quantile(0.50), q75=_quantile(0.75), q95=_quantile(0.95))


def spot_fan_quantiles(spots: np.ndarray) -> dict:
    """Per-step SPX price quantiles for the report's top fan (market paths, strategy-agnostic).

    Quantiles span 0%..95% in 5% steps -> exactly 20 curves including the median (50%).
    p100 (the max) is dropped as single-path noise; p0 (the min) is kept as the worst-path
    envelope. Spots are finite by construction (sim_paths clips to the guard band), so no
    NaN-to-null mapping is needed.
    """
    qs = [5.0 * i for i in range(20)]
    mat = np.asarray(spots, dtype=float)
    if mat.size == 0:
        return dict(minutes=[], quantiles=qs, values=[])
    vals = np.quantile(mat, [q / 100.0 for q in qs], axis=0)
    return dict(minutes=list(range(mat.shape[1])), quantiles=qs,
                values=[[float(v) for v in row] for row in vals])


def histogram(pnls: np.ndarray, bins: int = 40) -> dict:
    """Binned PnL distribution.

    Note: the empty/near-empty-array result (edges/counts for a zero-length input) is
    numpy-version dependent; callers with no entered paths guard on ``stats.entered == 0``
    (the sim-tab UI skips the hist chart in that case) rather than parsing the edges.
    """
    p = np.asarray(pnls, dtype=float)
    p = p[np.isfinite(p)]
    counts, edges = np.histogram(p, bins=bins)
    return dict(edges=edges.tolist(), counts=counts.tolist())


def bootstrap_ruin(pnls: np.ndarray, equity: float, threshold_pct: float,
                   n_seqs: int, seq_len: int, seed: int) -> dict:
    p = np.asarray(pnls, dtype=float)
    p = p[np.isfinite(p)]
    if len(p) == 0:
        return dict(max_dd=np.zeros(0).tolist(), mean_max_dd=0.0, p95_max_dd=0.0, ruin_prob=0.0)
    rng = np.random.default_rng(seed)
    sample = p[rng.integers(0, len(p), size=(n_seqs, seq_len))]
    curves = np.concatenate([np.zeros((n_seqs, 1)), np.cumsum(sample, axis=1)], axis=1)
    peaks = np.maximum.accumulate(curves, axis=1)
    max_dd = (peaks - curves).max(axis=1)
    threshold = equity * threshold_pct
    return dict(max_dd=max_dd.tolist(), mean_max_dd=float(max_dd.mean()),
                p95_max_dd=float(np.quantile(max_dd, 0.95)),
                ruin_prob=float((max_dd >= threshold).mean()))


def build_cell_payload(results: List[TrialResult], cfg: SimRunConfig,
                       sl_multiplier=None, k=None) -> dict:
    entered = [r for r in results if r.entered]
    pnls = np.array([r.pnl for r in results if r.entered]) if entered else np.zeros(0)
    stats = summarize(pnls)
    stats["n"] = len(results)
    stats["entered"] = len(entered)
    stats["never_entered_pct"] = (len(results) - len(entered)) / max(len(results), 1)
    dds = [intraday_max_dd(r.mtm) for r in entered if r.mtm is not None]
    mtms = [r.mtm for r in entered if r.mtm is not None]
    ruin = bootstrap_ruin(pnls, cfg.equity, cfg.ruin_threshold_pct,
                          cfg.bootstrap_seqs, cfg.bootstrap_len, cfg.seed)
    dd_stats = dict(mean=float(np.mean(dds)) if dds else 0.0,
                    p95=float(np.quantile(dds, 0.95)) if dds else 0.0,
                    worst=float(np.max(dds)) if dds else 0.0)
    commissions = np.array([r.commission for r in entered]) if entered else np.zeros(0)
    return dict(sl_multiplier=("inf" if sl_multiplier == float("inf") else sl_multiplier),
                k=k, stats=stats, breakdown=breakdown(results),
                costs=cost_breakdown(pnls, commissions), hist=histogram(pnls),
                dd=dd_stats, ruin_prob=ruin["ruin_prob"], dd_hist=ruin,
                fan=fan_quantiles(mtms))
