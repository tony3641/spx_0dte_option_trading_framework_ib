"""Where the simulator's option prices come from.

The engine never prices an option itself: it asks a ``PriceSource`` for the put mids,
half-spreads and deltas of the strike ladder at bar ``t``. ``ZModelSource`` is the
synthetic z-model (``pricing_model.PricingModel`` + BSM); other sources (a historical
VIX1D-anchored day, recorded chains) plug in behind the same two calls.

``ZModelSource`` reproduces the engine's former inline pricing bit for bit: the same
expressions, argument shapes and operation order, so the pinned regression baselines
(``tests/fixtures/sim_baseline_z*.npz``) hold under ``np.array_equal``.
"""
from dataclasses import dataclass
from typing import Protocol, runtime_checkable

import numpy as np

from spx_trade_desk.sim.pricing import bar_year_frac, bsm_put, bsm_put_delta
from spx_trade_desk.sim.pricing_model import PricingModel


@dataclass(frozen=True)
class Quote:
    mid: np.ndarray          # (n, M) put mids
    half_spread: np.ndarray  # (n, M)
    delta: np.ndarray        # (n, M) put deltas (negative)


@runtime_checkable
class PriceSource(Protocol):
    rate: float

    def quote(self, t: int, spot: np.ndarray, ladder: np.ndarray, sigma: np.ndarray) -> Quote:
        """Entry-scan quote at bar t; ``spot`` and ``sigma`` are (n, 1) path columns."""
        ...

    def mark(self, t: int, spot: float, ladder: np.ndarray, sigma: float) -> np.ndarray:
        """(M,) put mids of one path at bar t (exit-scan mark)."""
        ...


class ZModelSource:
    """The z-model: smile from ``PricingModel.iv_sim``, BSM on the sim clock."""

    def __init__(self, pricer: PricingModel, steps: int, bar_seconds: int):
        self.pricer = pricer          # kept for run meta (anchor_source, atm_open)
        self.rate = pricer.rate
        self.steps = int(steps)
        self.bar_seconds = int(bar_seconds)

    def _T(self, t: int) -> float:
        """Sim-clock years to expiry after bar t."""
        return (self.steps - 1 - t) * bar_year_frac(self.bar_seconds)

    def quote(self, t: int, spot: np.ndarray, ladder: np.ndarray, sigma: np.ndarray) -> Quote:
        pricer = self.pricer
        T = self._T(t)
        m = np.log(ladder / spot)                                  # (n, M) log-moneyness
        iv_t = pricer.iv_sim(m, t, sigma)
        put = bsm_put(spot, ladder[None, :], T, pricer.rate, iv_t)
        hs = pricer.half_spread(put, t)
        delta = bsm_put_delta(spot, ladder[None, :], T, pricer.rate, iv_t)
        return Quote(mid=put, half_spread=hs, delta=delta)

    def mark(self, t: int, spot: float, ladder: np.ndarray, sigma: float) -> np.ndarray:
        pricer = self.pricer
        T = self._T(t)
        m = np.log(ladder / spot)
        iv_t = pricer.iv_sim(m, t, sigma)
        return bsm_put(spot, ladder, T, pricer.rate, iv_t)
