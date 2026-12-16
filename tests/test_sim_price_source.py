# tests/test_sim_price_source.py
"""The engine prices options through a PriceSource; ZModelSource is the z-model behind it.

ZModelSource must reproduce the direct z-model calls bit for bit (np.array_equal), so the
refactor cannot move the pinned regression baselines.
"""
import os

import numpy as np
import pytest

from spx_trade_desk.sim.calibrate import calibrate
from spx_trade_desk.sim.config import BAR_SECONDS, SimRunConfig
from spx_trade_desk.sim.data import load_bars
from spx_trade_desk.sim.paths import simulate_chunk
from spx_trade_desk.sim.price_source import PriceSource, Quote, ZModelSource
from spx_trade_desk.sim.pricing import bar_year_frac, build_ladder, bsm_put, bsm_put_delta
from spx_trade_desk.sim.pricing_model import build_pricing_model

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "SPX_1min_10d.csv")


@pytest.fixture(scope="module")
def setup():
    cfg = SimRunConfig(strategy_name="T", source="csv", csv_path=FIXTURE, bar_size="1m",
                       lookback_days=10, n_paths=3, seed=42, pricing_tier="cold")
    cfg.validate()
    bars = load_bars(cfg)
    model = calibrate(bars, cfg)
    spot0 = float(bars.closes[-1])
    ladder = build_ladder(spot0, cfg.ladder_range_pct)
    paths = simulate_chunk(model, cfg, spot0, 3, np.random.SeedSequence(entropy=cfg.seed))
    pricer = build_pricing_model(model, cfg)
    steps, bar_secs = cfg.steps_per_day(), BAR_SECONDS[cfg.bar_size]
    return pricer, ZModelSource(pricer, steps, bar_secs), paths, ladder, steps, bar_secs


@pytest.mark.parametrize("t", [0, 100, 389])
def test_zmodel_source_matches_direct_pricing(setup, t):
    pricer, source, paths, ladder, steps, bar_secs = setup
    T = (steps - 1 - t) * bar_year_frac(bar_secs)

    spot, sigma = paths.spots[:, t:t + 1], paths.sigmas[:, t:t + 1]
    iv = pricer.iv_sim(np.log(ladder / spot), t, sigma)
    put = bsm_put(spot, ladder[None, :], T, pricer.rate, iv)
    hs = pricer.half_spread(put, t)
    delta = bsm_put_delta(spot, ladder[None, :], T, pricer.rate, iv)

    q = source.quote(t, spot, ladder, sigma)
    assert isinstance(q, Quote)
    assert q.mid.shape == (3, len(ladder))
    assert np.array_equal(q.mid, put)
    assert np.array_equal(q.half_spread, hs)
    assert np.array_equal(q.delta, delta)

    for p in range(3):
        s, sg = paths.spots[p, t], paths.sigmas[p, t]
        direct = bsm_put(s, ladder, T, pricer.rate, pricer.iv_sim(np.log(ladder / s), t, sg))
        marked = source.mark(t, s, ladder, sg)
        assert marked.shape == (len(ladder),)
        assert np.array_equal(marked, direct)


def test_zmodel_source_exposes_rate_and_pricer(setup):
    pricer, source, *_ = setup
    assert source.rate == pricer.rate
    assert source.pricer is pricer
    assert isinstance(source, PriceSource)
