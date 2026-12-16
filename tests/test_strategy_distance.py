import math

import numpy as np
import pytest

from spx_trade_desk.strategy.distance import (
    VIX1D_MAX_AGE_S, distance_sd, live_vix1d, passes_distance,
)


def test_distance_known_value():
    # S=5000, K=4950, VIX1D=16, tau=120 min
    d = distance_sd(5000.0, 4950.0, 16.0, 120.0)
    assert d == pytest.approx(math.log(5000 / 4950) / (0.16 * math.sqrt(120 / 525600)), rel=1e-12)


def test_distance_nan_when_closed_or_no_vix():
    assert math.isnan(distance_sd(5000, 4950, 16.0, 0.0))
    assert math.isnan(distance_sd(5000, 4950, 0.0, 60.0))
    assert math.isnan(distance_sd(5000, 4950, float("nan"), 60.0))
    assert math.isnan(distance_sd(5000, 4950, 16.0, -5.0))


def test_distance_vectorized_matches_scalar():
    ks = np.array([4900.0, 4950.0])
    out = distance_sd(5000.0, ks, 16.0, 90.0)
    assert out[1] == pytest.approx(distance_sd(5000.0, 4950.0, 16.0, 90.0))
    assert out[0] > out[1]


def test_distance_vectorized_nan_per_element():
    out = distance_sd(5000.0, 4950.0, np.array([16.0, 0.0, np.nan]), 90.0)
    assert out[0] > 0 and math.isnan(out[1]) and math.isnan(out[2])


def test_bear_call_distance_positive_out_of_the_money():
    assert distance_sd(5000.0, 5050.0, 16.0, 90.0, "bear_call") > 0
    assert distance_sd(5000.0, 5050.0, 16.0, 90.0) < 0


def test_passes_distance_bounds():
    p = {"min_sd": 1.5, "max_sd": None, "min_points": 30}
    assert passes_distance(1.6, 31.0, p) and not passes_distance(1.4, 31.0, p) and not passes_distance(1.6, 29.0, p)
    assert not passes_distance(float("nan"), 50.0, p)


def test_passes_distance_blank_and_max():
    assert passes_distance(0.1, 1.0, {"min_sd": "", "max_sd": "", "min_points": ""})
    assert not passes_distance(3.1, 50.0, {"min_sd": 1.0, "max_sd": 3.0, "min_points": None})
    assert not passes_distance(float("nan"), 50.0, {})


def test_passes_distance_vectorized():
    out = passes_distance(np.array([1.0, 2.0, np.nan]), np.array([40.0, 40.0, 40.0]),
                          {"min_sd": 1.5, "max_sd": None, "min_points": 30})
    assert out.tolist() == [False, True, False]


class _Stream:
    def __init__(self, last, mono):
        self.last = last
        self.last_tick_mono = mono


class _State:
    def __init__(self, stream):
        self.vix1d_stream = stream


def test_live_vix1d_stale_and_missing():
    assert VIX1D_MAX_AGE_S == 120.0
    st = _State(_Stream(15.0, 100.0))
    assert live_vix1d(st, 219.0) == 15.0
    assert live_vix1d(st, 221.0) is None
    assert live_vix1d(_State(_Stream(None, 100.0)), 101.0) is None
    assert live_vix1d(_State(_Stream(0.0, 100.0)), 101.0) is None
    assert live_vix1d(_State(None), 101.0) is None
    assert live_vix1d(object(), 101.0) is None
