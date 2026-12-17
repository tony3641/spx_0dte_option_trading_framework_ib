# tests/test_sim_engine.py
import numpy as np
import pytest

from spx_trade_desk.sim.calibrate import CalibratedModel, GarchParams, calibrate
from spx_trade_desk.sim.config import SimRunConfig
from spx_trade_desk.sim.engine import EntryState, extract_conditions, run_entry, window_minutes
from spx_trade_desk.sim.paths import SimPaths
from spx_trade_desk.sim.price_source import Quote, ZModelSource
from spx_trade_desk.sim.pricing_model import build_pricing_model
from spx_trade_desk.sim.pricing_tables import load_cold
from spx_trade_desk.strategy.models import Condition, ExitRules, StopLoss, Strategy, TakeProfit


def _strategy(window=("09:35", "10:00")):
    return Strategy(
        name="T", direction="bull_put",
        conditions=[
            Condition(kind="short_delta", params={"min": 0.30, "max": 0.45}),
            Condition(kind="spread_width", params={"min": 40, "max": 65}),
            Condition(kind="credit", params={"min": 3.0}),
            Condition(kind="entry_window", params={"start": window[0], "end": window[1]}),
        ],
        exit_rules=ExitRules(stop_loss=StopLoss(multiplier=6.0)), budget=None)


def _model():
    # omega / (1 - alpha - gamma/2 - beta) = 2.5e-7 = 0.0005^2: the test paths' sigma sits at
    # the unconditional state, so the level link L is exactly 1.
    return CalibratedModel(
        garch=GarchParams(omega=1.25e-8, alpha=0.05, gamma=0.10, beta=0.85, nu=6.0, converged=True),
        ushape=np.ones(390), sigma0=0.0005, pricing=load_cold(), vix0=15.0, source="test")


def _paths(spot=6000.0, n=30, steps=390):
    rng = np.random.default_rng(0)
    spots = np.full((n, steps), spot) + rng.normal(0, 2.0, (n, steps)).cumsum(axis=1) * 0.1
    sigmas = np.full((n, steps), 0.0005)
    return SimPaths(spots=spots, sigmas=sigmas)


def test_window_minutes_maps_bars():
    cfg = SimRunConfig(strategy_name="T", bar_size="1m")
    assert window_minutes(_strategy(), 390, 60) == (4, 29)   # 09:35..10:00 closes = bars 4..29


@pytest.mark.parametrize("bar_size,bar_secs,steps,w0,w1", [
    ("5s", 5, 4680, 59, 359),
    ("15s", 15, 1560, 19, 119),
    ("30s", 30, 780, 9, 59),
])
def test_window_minutes_sub_minute_bar_sizes(bar_size, bar_secs, steps, w0, w1):
    """window_minutes must not divide by zero on sub-minute bars (5s/15s/30s).

    window (09:35, 10:00); w0 = first bar closing at 09:35, w1 = bar closing at 10:00.
    """
    cfg = SimRunConfig(strategy_name="T", bar_size=bar_size)
    assert window_minutes(_strategy(), steps, bar_secs) == (w0, w1)


def test_run_entry_sub_minute_respects_window():
    cfg = SimRunConfig(strategy_name="T", bar_size="30s")
    strat, model, paths = _strategy(), _model(), _paths(n=20, steps=780)
    model.ushape = np.ones(780)          # the pricer's level link needs one weight per 30s bar
    ladder = np.arange(5100.0, 6900.0 + 2.5, 5.0)
    es = run_entry(model, cfg, strat, paths, ladder)
    ent = es.entered.astype(bool)
    assert ent.sum() > 0
    assert (es.entry_minute[ent] >= 9).all() and (es.entry_minute[ent] <= 59).all()


def _strategy_with(*conds):
    s = _strategy()
    s.conditions = list(s.conditions) + [Condition(kind=k, params=p) for k, p in conds]
    return s


def _ladder():
    return np.arange(5100.0, 6900.0 + 2.5, 5.0)


def test_enabled_trend_condition_raises_not_silently_skipped():
    cfg = SimRunConfig(strategy_name="T", bar_size="1m")
    strat = _strategy_with(("trend", {"indicator": "rsi", "period": 14, "op": "below",
                                      "value": 30.0}))
    with pytest.raises(ValueError, match="trend"):
        run_entry(_model(), cfg, strat, _paths(), _ladder())


def test_enabled_atm_iv_volatility_condition_raises():
    cfg = SimRunConfig(strategy_name="T", bar_size="1m")
    strat = _strategy_with(("volatility", {"atm_iv_enabled": True, "atm_iv_op": "below",
                                           "atm_iv_value": 25.0}))
    with pytest.raises(ValueError, match="atm_iv"):
        run_entry(_model(), cfg, strat, _paths(), _ladder())


def test_vix_only_volatility_condition_still_validates():
    cfg = SimRunConfig(strategy_name="T", bar_size="1m")
    strat = _strategy_with(("volatility", {"vix_enabled": True, "vix_op": "below",
                                           "vix_value": 25.0}))
    es = run_entry(_model(), cfg, strat, _paths(), _ladder())   # must NOT raise
    assert es.entered.shape == (30,)


def test_bear_call_direction_rejected():
    cfg = SimRunConfig(strategy_name="T", bar_size="1m")
    strat = _strategy()
    strat.direction = "bear_call"                    # geometry is bull-put-only; reject loudly
    with pytest.raises(ValueError, match="bull_put"):
        run_entry(_model(), cfg, strat, _paths(), _ladder())


def test_extract_conditions_defaults():
    d = extract_conditions(_strategy())
    assert d["dmin"] == 0.30 and d["dmax"] == 0.45
    assert d["wmin"] == 40 and d["wmax"] == 65
    assert d["cmin"] == 3.0 and d["cmax"] == float("inf")   # credit has only min in JSON
    assert d["vix"] is None and d["trend"] is None


def test_run_entry_enters_in_window_with_valid_geometry():
    cfg = SimRunConfig(strategy_name="T", bar_size="1m")
    strat, model, paths = _strategy(), _model(), _paths()
    ladder = np.arange(5100.0, 6900.0 + 2.5, 5.0)
    es = run_entry(model, cfg, strat, paths, ladder)
    assert es.entered.shape == (30,)
    assert es.entered.sum() > 0
    ent = es.entered.astype(bool)
    assert (es.entry_minute[ent] >= 4).all() and (es.entry_minute[ent] <= 29).all()
    s_idx, l_idx = es.short_idx[ent], es.long_idx[ent]
    spot_at_entry = paths.spots[np.arange(30), es.entry_minute][ent]
    assert (ladder[s_idx] < spot_at_entry).all()              # shorts below spot (puts)
    widths = (s_idx - l_idx) * 5.0
    assert ((widths >= 40) & (widths <= 65)).all()
    assert ((es.theo_credit[ent] >= 0.30)).all()
    assert (es.fill_credit[ent] <= es.theo_credit[ent] + 1e-9).all()
    assert (es.fill_credit[ent] > 0).all()
    assert (es.qty[ent] == 1).all()                            # budget None -> 1


def test_run_entry_dynamic_k_mode():
    cfg = SimRunConfig(strategy_name="T", bar_size="1m", strike_mode="dynamic_k",
                       dynamic_k_values=[0.5], width_points=50.0)
    strat, model, paths = _strategy(), _model(), _paths()
    ladder = np.arange(5100.0, 6900.0 + 2.5, 5.0)
    es = run_entry(model, cfg, strat, paths, ladder, k=0.5)
    ent = es.entered.astype(bool)
    assert ent.all()                                            # dynamic mode: window is the only gate
    assert (es.entry_minute == 4).all()                         # first window minute
    assert ((es.short_idx - es.long_idx) * 5.0 == 50.0).all()


def test_run_entry_respects_per_path_start():
    cfg = SimRunConfig(strategy_name="T", bar_size="1m")
    strat, model, paths = _strategy(), _model(), _paths()
    ladder = np.arange(5100.0, 6900.0 + 2.5, 5.0)
    start = np.full(30, 20)                                     # family-style late start
    es = run_entry(model, cfg, strat, paths, ladder, per_path_start=start)
    ent = es.entered.astype(bool)
    assert ent.sum() > 0 and (es.entry_minute[ent] >= 20).all()


def test_run_entry_engine_mode_budget_gates_qty():
    cfg = SimRunConfig(strategy_name="T", bar_size="1m")
    strat, model, paths = _strategy(), _model(), _paths()
    strat.budget = 100.0                                       # below every spread margin (>= 40*100)
    ladder = np.arange(5100.0, 6900.0 + 2.5, 5.0)
    es = run_entry(model, cfg, strat, paths, ladder)
    assert es.entered.sum() == 0                               # cannot afford -> never marked entered
    assert (es.qty == 0).all()                                 # no qty==0 "entered" records


from spx_trade_desk.sim.engine import EntryState, run_cell, run_exits


def _entry_state(paths, short_i, long_i, fill=0.30, entry_min=0):
    n = paths.spots.shape[0]
    return EntryState(
        entered=np.ones(n, dtype=bool),
        entry_minute=np.full(n, entry_min, dtype=np.int32),
        short_idx=np.full(n, short_i, dtype=np.int32),
        long_idx=np.full(n, long_i, dtype=np.int32),
        width=np.full(n, (short_i - long_i) * 5.0),
        qty=np.ones(n, dtype=np.int32),
        fill_credit=np.full(n, fill),
        theo_credit=np.full(n, fill))


def test_stop_fill_is_trigger_plus_extra():
    # legacy stop fill (the realistic default fills a gap-through at the mark; see
    # tests/test_sim_realism.py)
    cfg = SimRunConfig(strategy_name="T", bar_size="1m", stop_extra=0.10,
                       stop_fill="trigger", stop_slippage=None, commission_per_contract=0.0)
    strat, model = _strategy(), _model()
    paths = _paths(n=2)
    paths.spots[:, :4] = 6100.0
    paths.spots[:, 4:] = 5000.0                       # crash between bar 3 and 4
    ladder = np.arange(5100.0, 6900.0 + 2.5, 5.0)
    short_i = int(np.searchsorted(ladder, 5900.0))    # 5900 short
    long_i = int(np.searchsorted(ladder, 5850.0))     # 5850 long (50-wide)
    entry = _entry_state(paths, short_i, long_i, fill=0.30)
    res = run_exits(model, cfg, strat, paths, ladder, entry, sl_multiplier=6.0)
    assert all(r.exit_reason == "stop" for r in res)
    assert all(r.exit_minute == 4 for r in res)       # first bar past the trigger
    assert abs(res[0].exit_debit - (0.30 * 6.0 + 0.10)) < 1e-9   # trigger + 0.10 exactly
    assert abs(res[0].pnl - (0.30 - 1.90) * 1 * 100) < 1e-9


def test_expiry_settles_intrinsic():
    cfg = SimRunConfig(strategy_name="T", bar_size="1m")
    strat, model = _strategy(), _model()
    paths = _paths(n=2)
    paths.spots[:, :] = 6000.0                        # never approaches the strikes
    ladder = np.arange(5100.0, 6900.0 + 2.5, 5.0)
    entry = _entry_state(paths, int(np.searchsorted(ladder, 5900.0)),
                         int(np.searchsorted(ladder, 5850.0)), fill=0.30)
    res = run_exits(model, cfg, strat, paths, ladder, entry, sl_multiplier=float("inf"))
    assert all(r.exit_reason == "expired" for r in res)
    assert all(r.exit_minute == 389 for r in res)
    assert res[0].exit_debit == 0.0                   # OTM at settle
    assert abs(res[0].pnl - 30.0) < 1e-9              # keep the full credit


def test_take_profit_fills_at_limit():
    strat = _strategy()
    strat.exit_rules.take_profit = TakeProfit(mode="pct_credit", value=0.5)
    cfg = SimRunConfig(strategy_name="T", bar_size="1m")
    model = _model()
    paths = _paths(n=2)
    paths.spots[:, :4] = 6000.0
    paths.spots[:, 4:] = 6080.0                       # spread mark decays toward 0
    ladder = np.arange(5100.0, 6900.0 + 2.5, 5.0)
    entry = _entry_state(paths, int(np.searchsorted(ladder, 5900.0)),
                         int(np.searchsorted(ladder, 5850.0)), fill=0.30)
    res = run_exits(model, cfg, strat, paths, ladder, entry, sl_multiplier=float("inf"))
    assert res[0].exit_reason == "take_profit"
    assert abs(res[0].exit_debit - 0.15) < 1e-9       # 50% of credit
    assert (np.isnan(res[0].mtm[res[0].exit_minute + 1:])).all()   # inactive after exit


def test_never_entered_paths_report_never():
    cfg = SimRunConfig(strategy_name="T", bar_size="1m")
    strat, model = _strategy(), _model()
    ladder = np.arange(5100.0, 6900.0 + 2.5, 5.0)
    n = 4
    entry = EntryState(entered=np.zeros(n, dtype=bool),
                       entry_minute=np.full(n, -1, dtype=np.int32),
                       short_idx=np.full(n, -1, dtype=np.int32),
                       long_idx=np.full(n, -1, dtype=np.int32),
                       width=np.zeros(n), qty=np.zeros(n, dtype=np.int32),
                       fill_credit=np.zeros(n), theo_credit=np.zeros(n))
    res = run_exits(model, cfg, strat, _paths(n=n), ladder, entry, sl_multiplier=6.0)
    assert all(r.exit_reason == "never" and r.pnl == 0.0 and not r.entered for r in res)


def test_run_cell_end_to_end_small():
    cfg = SimRunConfig(strategy_name="T", bar_size="1m")
    strat, model = _strategy(), _model()
    paths = _paths(n=8)
    ladder = np.arange(5100.0, 6900.0 + 2.5, 5.0)
    res = run_cell(model, cfg, strat, paths, ladder, sl_multiplier=6.0)
    assert len(res) == 8
    reasons = {r.exit_reason for r in res}
    assert reasons <= {"never", "expired", "stop", "take_profit"}
    for r in res:
        if r.entered:
            assert r.mtm is not None and np.isnan(r.mtm[: r.entry_minute]).all()


def test_explicit_source_matches_lazy_build():
    model, cfg = _model(), SimRunConfig(strategy_name="T", bar_size="1m")
    es_lazy = run_entry(model, cfg, _strategy(), _paths(), _ladder())
    es_explicit = run_entry(model, cfg, _strategy(), _paths(), _ladder(),
                            source=ZModelSource(build_pricing_model(model, cfg), 390, 60))
    assert es_lazy.entered.any()
    assert np.array_equal(es_lazy.entered, es_explicit.entered)
    assert np.array_equal(es_lazy.fill_credit, es_explicit.fill_credit)


def test_entry_delta_and_price_share_one_sigma():
    """The short's |delta| gate and the credit come from the same z-model vol."""
    from spx_trade_desk.sim.pricing import bar_year_frac, bsm_put, bsm_put_delta
    model, cfg = _model(), SimRunConfig(strategy_name="T", bar_size="1m")
    paths, ladder = _paths(), _ladder()
    pricer = build_pricing_model(model, cfg)
    es = run_entry(model, cfg, _strategy(), paths, ladder,
                   source=ZModelSource(pricer, 390, 60))
    for p in np.nonzero(es.entered)[0][:5]:
        t, spot = int(es.entry_minute[p]), float(paths.spots[p, es.entry_minute[p]])
        T = (389 - t) * bar_year_frac(60)
        iv = pricer.iv_sim(np.log(ladder / spot), t, paths.sigmas[p, t])
        put = bsm_put(spot, ladder, T, pricer.rate, iv)
        d = abs(float(bsm_put_delta(spot, ladder, T, pricer.rate, iv)[es.short_idx[p]]))
        assert 0.30 <= d <= 0.45
        assert put[es.short_idx[p]] - put[es.long_idx[p]] == pytest.approx(es.theo_credit[p], abs=1e-9)


# ---------------------------------------------------------------- short_distance

class _FixedSource:
    """Scripted PriceSource: put mids rise with the strike (the highest short is the richest
    credit), every |delta| = 0.20, a flat 0.05 half-spread and a per-bar VIX1D script."""
    rate = 0.0

    def __init__(self, vix1d_of_bar, steps=390, spot=6000.0):
        self.vix1d_of_bar = vix1d_of_bar
        self.steps = steps
        self.spot = spot

    def quote(self, t, spot, ladder, sigma):
        n = spot.shape[0]
        mid = np.broadcast_to(np.exp((ladder - self.spot) / 50.0), (n, len(ladder))).copy()
        return Quote(mid=mid, half_spread=np.full_like(mid, 0.05), delta=np.full_like(mid, -0.20))

    def mark(self, t, spot, ladder, sigma):
        return np.exp((ladder - self.spot) / 50.0)

    def vix1d(self, t, sigma):
        return np.full(np.asarray(sigma).shape[0], float(self.vix1d_of_bar(t)))


def _distance_strategy(params, window=("09:35", "10:00")):
    return Strategy(
        name="DistTest", direction="bull_put",
        conditions=[Condition(kind="spread_width", params={"min": 5, "max": 5}),
                    Condition(kind="entry_window", params={"start": window[0], "end": window[1]}),
                    Condition(kind="short_distance", params=params)],
        exit_rules=ExitRules(stop_loss=StopLoss(multiplier=6.0)), budget=None)


def _flat_paths(n=2, spot=6000.0, steps=390):
    return SimPaths(spots=np.full((n, steps), spot), sigmas=np.full((n, steps), 0.0005))


def test_extract_conditions_carries_the_distance_params():
    params = {"min_sd": 1.0, "max_sd": None, "min_points": 20}
    assert extract_conditions(_distance_strategy(params))["distance"] == params
    assert extract_conditions(_strategy())["distance"] is None


def test_run_entry_distance_mask_matches_live_math():
    from spx_trade_desk.sim.clock import bar_tau_minutes
    from spx_trade_desk.strategy.distance import distance_sd, passes_distance
    cfg = SimRunConfig(strategy_name="DistTest", bar_size="1m")
    ladder, paths, params = _ladder(), _flat_paths(), {"min_sd": 1.0}
    source = _FixedSource(lambda t: 15.0)
    free = run_entry(_model(), cfg, _distance_strategy({}), paths, ladder, source=source)
    es = run_entry(_model(), cfg, _distance_strategy(params), paths, ladder, source=source)
    assert es.entered.all()
    tau = bar_tau_minutes(390, 60)
    for p in range(2):
        t, si = int(es.entry_minute[p]), int(es.short_idx[p])
        assert t == 4                                     # first window bar (09:35)
        assert ladder[si] < ladder[free.short_idx[p]]     # the mask moved the short down
        d = distance_sd(6000.0, ladder[si], 15.0, tau[t])
        assert passes_distance(d, 6000.0 - ladder[si], params)
        up = distance_sd(6000.0, ladder[si + 1], 15.0, tau[t])
        assert not passes_distance(up, 6000.0 - ladder[si + 1], params)
        assert es.long_idx[p] == si - 1                   # width 5


def test_run_entry_no_entry_on_nan_vix1d_bar():
    cfg = SimRunConfig(strategy_name="DistTest", bar_size="1m")
    source = _FixedSource(lambda t: float("nan") if t < 10 else 15.0)
    es = run_entry(_model(), cfg, _distance_strategy({"min_sd": 1.0}, window=("09:31", "10:00")),
                   _flat_paths(), _ladder(), source=source)
    assert es.entered.all()
    assert (es.entry_minute >= 10).all()


def _zsource(ratio):
    model, cfg = _model(), SimRunConfig(strategy_name="T", bar_size="1m")
    pricer = build_pricing_model(model, cfg)
    return pricer, ZModelSource(pricer, 390, 60, atm_vix1d_ratio=ratio)


@pytest.mark.parametrize("t", [0, 120, 388])
def test_zmodel_vix1d_inverts_atm(t):
    pricer, source = _zsource(0.85)
    sigma = np.array([0.0003, 0.0005, 0.0011])            # L below, at and above 1
    atm_pct = pricer.atm_base[t] * pricer.link(t, sigma) * 100.0
    v = source.vix1d(t, sigma)
    assert v.shape == (3,)
    np.testing.assert_allclose(v * 0.85, atm_pct, rtol=0, atol=1e-12)
    assert source.vix1d_warning is None


def test_zmodel_vix1d_without_ratio_warns():
    pricer, source = _zsource(float("nan"))
    sigma = np.array([0.0005, 0.0009])
    np.testing.assert_allclose(source.vix1d(50, sigma),
                               pricer.atm_base[50] * pricer.link(50, sigma) * 100.0,
                               rtol=0, atol=1e-12)
    assert source.atm_vix1d_ratio == 1.0
    assert source.vix1d_warning == "distance measured against ATM IV; no ATM/VIX1D ratio available"


@pytest.mark.parametrize("tag", ["z", "z_real"])
def test_no_distance_condition_baseline_unchanged(tag, monkeypatch):
    """Without short_distance the engine never asks a source for VIX1D, and the pinned
    regression baselines still match bit for bit."""
    from tests.test_sim_regression import CASES, _assert_cell_matches, _cell, _npz

    def boom(self, t, sigma):
        raise AssertionError("vix1d() called without a short_distance condition")
    monkeypatch.setattr(ZModelSource, "vix1d", boom)
    _assert_cell_matches(_npz(tag), *_cell(CASES[tag]))
