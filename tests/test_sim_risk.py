# tests/test_sim_risk.py
import json

import numpy as np

from spx_trade_desk.sim.config import SimRunConfig
from spx_trade_desk.sim.engine import TrialResult
from spx_trade_desk.sim.risk import (bootstrap_ruin, breakdown, build_cell_payload, histogram,
                      intraday_max_dd, spot_fan_quantiles, summarize)


def test_summarize_matches_hand_computed():
    pnls = np.array([100.0, 100.0, -200.0, 50.0, -1000.0, 0.0])
    s = summarize(pnls)
    assert abs(s["mean"] - (-158.3333333)) < 1e-6
    assert abs(s["median"] - 25.0) < 1e-9             # sorted middle pair: (0 + 50) / 2
    assert abs(s["win_rate"] - 0.5) < 1e-9            # >0: 100,100,50
    assert s["worst_day"] == -1000.0
    assert s["cvar5"] <= s["mean"]                    # tail no better than mean


def test_breakdown_counts():
    def r(reason, entered=True):
        return TrialResult(entered=entered, entry_minute=0, exit_minute=1, exit_reason=reason,
                           short_strike=0, long_strike=0, width=50, qty=1,
                           fill_credit=0.3, exit_debit=0, pnl=0)
    b = breakdown([r("expired"), r("stop"), r("stop"), r("never", entered=False)])
    assert b == {"expired": 1, "stop": 2, "take_profit": 0, "never": 1}


def test_intraday_max_dd_nan_aware():
    mtm = np.array([np.nan, 100.0, 50.0, 120.0, -80.0, np.nan, np.nan])
    assert intraday_max_dd(mtm) == 200.0              # peak 120 -> trough -80
    assert intraday_max_dd(np.array([np.nan, np.nan])) == 0.0


def test_bootstrap_ruin_matches_simulated():
    rng = np.random.default_rng(0)
    pnls = np.where(rng.random(5000) < 0.01, -50000.0, 30.0)      # 1% catastrophic days
    out = bootstrap_ruin(pnls, equity=100_000.0, threshold_pct=0.20,
                         n_seqs=400, seq_len=60, seed=7)
    assert 0.0 <= out["ruin_prob"] <= 1.0
    # analytic: P(>=1 catastrophic day in 60) = 1 - 0.99^60 ~= 0.453, and only that
    # day can push DD past the 20k threshold (wins accrue just ~1.8k over 60 days)
    assert 0.3 < out["ruin_prob"] < 0.6
    assert out["p95_max_dd"] >= out["mean_max_dd"]


def test_build_cell_payload_shape():
    def r(reason, pnl):
        return TrialResult(entered=reason != "never", entry_minute=0, exit_minute=1,
                           exit_reason=reason, short_strike=5900, long_strike=5850,
                           width=50, qty=1, fill_credit=0.3, exit_debit=0, pnl=pnl,
                           mtm=np.array([np.nan, 0.0, pnl]))
    payload = build_cell_payload([r("expired", 30.0)] * 10 + [r("stop", -180.0)] * 5
                                 + [r("never", 0.0)] * 5,
                                 SimRunConfig(strategy_name="T"))
    assert payload["sl_multiplier"] is None and payload["k"] is None
    assert payload["stats"]["n"] == 20 and payload["stats"]["entered"] == 15
    assert payload["breakdown"]["stop"] == 5
    assert len(payload["hist"]["edges"]) >= 2
    assert payload["fan"]["q50"][1] == 0.0            # minute 1: every entered path marks 0
    assert 0.0 <= payload["ruin_prob"] <= 1.0


def test_fan_gaps_are_null_not_nan_json_compliant():
    # run_exits fills mtm only on [entry_minute, exit_minute], so minutes before the
    # earliest entry (entry window starting after bar 0, or no entry on bar 0) and after
    # the latest exit are all-NaN fan columns. The API layer serializes results with
    # allow_nan=False, so a NaN there is a 500 on GET /api/sim/result; data-less minutes
    # must cross the wire as null (JSON), which Plotly renders as a line gap.
    def r(entry, exit_):
        mtm = np.full(6, np.nan)
        mtm[entry:exit_ + 1] = [10.0, -5.0]
        return TrialResult(entered=True, entry_minute=entry, exit_minute=exit_,
                           exit_reason="stop", short_strike=5900, long_strike=5850,
                           width=50, qty=1, fill_credit=0.3, exit_debit=0, pnl=-5.0,
                           mtm=mtm)
    payload = build_cell_payload([r(2, 3)] * 4,
                                 SimRunConfig(strategy_name="T"))
    json.dumps(payload, allow_nan=False)              # must not raise
    assert payload["fan"]["q50"][0] is None           # leading gap (no entry yet)
    assert payload["fan"]["q50"][1] is None
    assert payload["fan"]["q50"][2] == 10.0
    assert payload["fan"]["q50"][3] == -5.0
    assert payload["fan"]["q50"][4] is None           # trailing gap (all exited)
    assert payload["fan"]["q50"][5] is None


def test_spot_fan_quantiles_shape_and_order():
    rng = np.random.default_rng(0)
    spots = 6000.0 * np.exp(rng.normal(0.0, 0.01, size=(200, 12)))
    sf = spot_fan_quantiles(spots)
    assert sf["quantiles"] == [5.0 * i for i in range(20)]   # 0 .. 95, median (50) included
    assert sf["minutes"] == list(range(12))
    assert len(sf["values"]) == 20
    assert all(len(row) == 12 for row in sf["values"])
    json.dumps(sf, allow_nan=False)                   # wire-safe: no NaN/inf
    lo, mid, hi = sf["values"][0], sf["values"][10], sf["values"][-1]
    assert all(l <= m <= h for l, m, h in zip(lo, mid, hi))        # curves never cross


def test_spot_fan_quantiles_empty_input():
    sf = spot_fan_quantiles(np.zeros((0, 0)))
    assert len(sf["quantiles"]) == 20
    assert sf["minutes"] == [] and sf["values"] == []


def test_bootstrap_ruin_counts_first_bar_loss():
    # an equity path that OPENS with a loss larger than the threshold must show a drawdown
    out = bootstrap_ruin(np.array([-50_000.0]), equity=100_000.0, threshold_pct=0.20,
                         n_seqs=5, seq_len=1, seed=0)
    assert out["max_dd"] == [50_000.0] * 5          # max_dd is a LIST of per-seq values (5 seqs)
    assert out["ruin_prob"] == 1.0


def test_cost_breakdown_reports_gross_commission_and_net():
    from spx_trade_desk.sim.risk import cost_breakdown
    c = cost_breakdown(np.array([96.0, -320.0]), np.array([4.0, 8.0]))
    assert c == dict(gross_mean=-106.0, commission_mean=6.0, net_mean=-112.0,
                     commission_total=12.0)
    assert cost_breakdown(np.zeros(0), np.zeros(0))["commission_total"] == 0.0
