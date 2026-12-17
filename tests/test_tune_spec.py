# tests/test_tune_spec.py
"""Tune spec builder: tries to variants, run counts and the 60-run cap (invented data)."""
import copy

import pytest

from spx_trade_desk.sim import tune, tune_spec


def _tries():
    return [{"knob": "credit.min", "values": [2.0, 3.0, 4.0]},
            {"knob": "exit.stop_multiplier", "values": [4.0, 6.0]}]


def test_count_runs_modes():
    assert tune_spec.count_runs(_tries(), "one_at_a_time") == 5
    assert tune_spec.count_runs(_tries(), "combine") == 6
    assert tune_spec.count_runs([], "one_at_a_time") == 0
    assert tune_spec.count_runs([], "combine") == 0
    assert tune_spec.count_runs([{"knob": "credit.min", "values": []}], "combine") == 0
    with pytest.raises(ValueError, match="mode"):
        tune_spec.count_runs(_tries(), "grid")


def test_build_spec_names_and_variants():
    dataset = {"source": "replay", "from": "2031-03-03", "to": "2031-03-14", "holdout": 0.25}
    stress = {"skew_beta": 0.0}
    run = {"n_paths": 100}
    one = tune_spec.build_spec("MyStrategy", _tries(), "one_at_a_time", dataset,
                               stress=stress, run=run)
    assert one["strategy"] == "MyStrategy"
    assert one["dataset"] == dataset and one["stress"] == stress and one["run"] == run
    assert one["dataset"] is not dataset and one["run"] is not run   # copied, not shared
    assert one["stress"] is not stress
    assert [v["name"] for v in one["variants"]] == [
        "credit.min=2.0", "credit.min=3.0", "credit.min=4.0",
        "exit.stop_multiplier=4.0", "exit.stop_multiplier=6.0"]
    assert one["variants"][0] == {"name": "credit.min=2.0", "knobs": {"credit.min": 2.0}}
    assert one["variants"][-1] == {"name": "exit.stop_multiplier=6.0",
                                   "knobs": {"exit.stop_multiplier": 6.0}}

    both = tune_spec.build_spec("MyStrategy", _tries(), "combine", dataset)
    assert [v["name"] for v in both["variants"]] == [
        "credit.min=2.0 & exit.stop_multiplier=4.0",
        "credit.min=2.0 & exit.stop_multiplier=6.0",
        "credit.min=3.0 & exit.stop_multiplier=4.0",
        "credit.min=3.0 & exit.stop_multiplier=6.0",
        "credit.min=4.0 & exit.stop_multiplier=4.0",
        "credit.min=4.0 & exit.stop_multiplier=6.0"]
    assert both["variants"][0]["knobs"] == {"credit.min": 2.0, "exit.stop_multiplier": 4.0}
    assert both["stress"] == {} and both["run"] == {}
    # values may be strings (a time) or booleans (a VIX gate)
    mixed = tune_spec.build_spec(
        "MyStrategy",
        [{"knob": "entry_window.start", "values": ["09:45"]},
         {"knob": "volatility.vix_enabled", "values": [True]}],
        "combine", {"source": "replay"})
    assert [v["name"] for v in mixed["variants"]] == [
        "entry_window.start=09:45 & volatility.vix_enabled=True"]
    # what build_spec makes is a spec tune itself accepts
    tune.validate_spec(copy.deepcopy(both))


def test_cap_60_message():
    with pytest.raises(ValueError) as err:
        tune_spec.build_spec("MyStrategy",
                             [{"knob": "credit.min", "values": [float(i) for i in range(61)]}],
                             "one_at_a_time", {"source": "replay"})
    assert str(err.value) == "this would run 61 variants; the limit is 60"
    # exactly 60 is allowed
    ok = tune_spec.build_spec("MyStrategy",
                              [{"knob": "credit.min", "values": list(range(60))}],
                              "one_at_a_time", {"source": "replay"})
    assert len(ok["variants"]) == 60
    # combine multiplies the values before the cap
    grid = [{"knob": "credit.min", "values": list(range(10))},
            {"knob": "exit.stop_multiplier", "values": [2, 4, 6, 8, 10, 12, 14]}]
    assert tune_spec.count_runs(grid, "combine") == 70
    with pytest.raises(ValueError) as err:
        tune_spec.build_spec("MyStrategy", grid, "combine", {"source": "replay"})
    assert str(err.value) == "this would run 70 variants; the limit is 60"
    assert tune_spec.MAX_RUNS == 60


def test_unknown_knob_message_lists_allowed():
    with pytest.raises(ValueError) as err:
        tune_spec.build_spec("MyStrategy",
                             [{"knob": "trend.period", "values": [14]}],
                             "one_at_a_time", {"source": "replay"})
    message = str(err.value)
    assert "trend.period" in message
    assert "allowed knobs" in message
    for knob in tune.KNOB_WHITELIST:
        assert knob in message


def test_tune_spec_accepts_wave_knob():
    tries = [{"knob": "wave2.reentries", "values": [0, 1, 2]},
             {"knob": "daily_stop_cap", "values": [1, 2]},
             {"knob": "short_distance.min_sd", "values": [1.0]}]
    spec = tune_spec.build_spec("WaveTest", tries, "one_at_a_time", {"source": "replay"})
    assert [v["name"] for v in spec["variants"]][:3] == [
        "wave2.reentries=0", "wave2.reentries=1", "wave2.reentries=2"]
    assert len(spec["variants"]) == 6
    with pytest.raises(ValueError) as err:
        tune_spec.build_spec("WaveTest", [{"knob": "wave1.colour", "values": [1]}],
                             "one_at_a_time", {"source": "replay"})
    assert "wave1.colour" in str(err.value) and "waveN.start" in str(err.value)


def test_bad_mode_and_empty_values_are_refused():
    with pytest.raises(ValueError, match="mode"):
        tune_spec.build_spec("MyStrategy", _tries(), "grid", {"source": "replay"})
    with pytest.raises(ValueError, match="credit.min"):
        tune_spec.build_spec("MyStrategy", [{"knob": "credit.min", "values": []}],
                             "one_at_a_time", {"source": "replay"})
    with pytest.raises(ValueError, match="tries"):
        tune_spec.build_spec("MyStrategy", "credit.min", "one_at_a_time", {"source": "replay"})
