# tests/test_sim_realism.py
"""Realism fields shared by the Monte Carlo and the replay: commissions, gap-through stop
fills at the mark, in-bar (extreme) stop checks and mid entry fills.

Every case is a hand-built one-path day priced by a scripted PriceSource, so the expected
numbers are exact. All values are invented.
"""
from types import SimpleNamespace

import numpy as np
import pytest

from spx_trade_desk.sim import fillcal
from spx_trade_desk.sim.config import SimRunConfig
from spx_trade_desk.sim.engine import EntryState, resolve_costs, run_entry, run_exits
from spx_trade_desk.sim.paths import SimPaths
from spx_trade_desk.sim.price_source import PriceSource, Quote
from spx_trade_desk.strategy.models import Condition, ExitRules, StopLoss, Strategy

LADDER = np.array([5000.0, 5005.0])     # long 5000 / short 5005 (entry tests, 5 wide)
WIDE = np.array([4980.0, 5005.0])       # exit tests: 25 wide, so the debit cap never binds
LONG_I, SHORT_I = 0, 1
STEPS = 6
LEGACY = dict(commission_per_contract=0.0, stop_fill="trigger", stop_slippage=None,
              stop_check="close", entry_fill="natural")


class ScriptedSource:
    """A PriceSource whose spread mark is a function of (bar, spot); the long leg marks 0."""
    rate = 0.0

    def __init__(self, mark_fn=None, mids=(0.38, 1.00), half_spreads=(0.06, 0.06),
                 deltas=(-0.10, -0.20)):
        self.mark_fn = mark_fn
        self.mids, self.hs, self.deltas = (np.array(x, dtype=float)
                                           for x in (mids, half_spreads, deltas))

    def quote(self, t, spot, ladder, sigma):
        n = spot.shape[0]
        return Quote(mid=np.tile(self.mids, (n, 1)), half_spread=np.tile(self.hs, (n, 1)),
                     delta=np.tile(self.deltas, (n, 1)))

    def mark(self, t, spot, ladder, sigma):
        out = np.zeros(len(ladder))
        out[SHORT_I] = self.mark_fn(t, float(spot))
        return out

    def vix1d(self, t, sigma):
        return np.full(np.asarray(sigma).shape[0], 15.0)        # a flat VIX1D (unused here)


def _strategy(mult=6.0):
    return Strategy(
        name="T", direction="bull_put",
        conditions=[
            Condition(kind="short_delta", params={"min": 0.05, "max": 0.35}),
            Condition(kind="spread_width", params={"min": 5, "max": 5}),
            Condition(kind="entry_window", params={"start": "09:31", "end": "09:33"}),
        ],
        exit_rules=ExitRules(stop_loss=StopLoss(multiplier=mult)), budget=None)


def _cfg(**kw):
    cfg = SimRunConfig(strategy_name="T", bar_size="1m", stop_extra=0.10, tick_size=0.05)
    for k, v in kw.items():
        setattr(cfg, k, v)
    cfg.validate()
    return cfg


def _paths(lows=None):
    spots = np.full((1, STEPS), 6000.0)                 # far above the strikes: OTM at expiry
    return SimPaths(spots=spots, sigmas=np.full((1, STEPS), 0.0005), lows=lows)


def _entry(credit=0.50, qty=1, width=25.0):
    return EntryState(entered=np.array([True]), entry_minute=np.array([0], dtype=np.int32),
                      short_idx=np.array([SHORT_I], dtype=np.int32),
                      long_idx=np.array([LONG_I], dtype=np.int32), width=np.array([width]),
                      qty=np.array([qty], dtype=np.int32), fill_credit=np.array([credit]),
                      theo_credit=np.array([credit]))


def _exit(cfg, mark_fn, paths=None, qty=1, ladder=WIDE):
    res = run_exits(None, cfg, _strategy(), paths if paths is not None else _paths(), ladder,
                    _entry(qty=qty, width=float(ladder[SHORT_I] - ladder[LONG_I])),
                    source=ScriptedSource(mark_fn))
    return res[0]


def _gap(t, spot):
    return 1.00 if t == 0 else 9.00                    # gaps through the 3.00 stop in one bar


def test_scripted_source_is_a_price_source():
    assert isinstance(ScriptedSource(_gap), PriceSource)


def test_gap_through_stop_fills_at_mark():
    r = _exit(_cfg(**dict(LEGACY, stop_fill="mark", stop_slippage=1, stop_check="close")), _gap)
    assert r.exit_reason == "stop" and r.exit_minute == 1
    assert r.exit_debit == pytest.approx(9.05)         # max(3.00, 9.00) + 1 tick
    legacy = _exit(_cfg(**LEGACY), _gap)
    assert legacy.exit_reason == "stop" and legacy.exit_minute == 1
    assert legacy.exit_debit == pytest.approx(3.10)    # trigger + stop_extra


def test_stop_debit_is_capped_at_the_spread_width():
    # 5 wide: max(3.00, 4.98) + 1 tick = 5.03 would cost more than the vertical can be worth
    cfg = _cfg(**dict(LEGACY, stop_fill="mark", stop_slippage=1))
    r = _exit(cfg, lambda t, s: 1.00 if t == 0 else 4.98, ladder=LADDER)
    assert r.exit_reason == "stop" and r.exit_debit == pytest.approx(5.00)
    # the trigger fill is capped the same way: 0.83 x 6 = 4.98 trigger + 0.10 -> 5.00
    trig = run_exits(None, _cfg(**LEGACY), _strategy(), _paths(), LADDER,
                     _entry(credit=0.83, width=5.0),
                     source=ScriptedSource(lambda t, s: 1.00 if t == 0 else 5.00))[0]
    assert trig.exit_reason == "stop" and trig.exit_debit == pytest.approx(5.00)


def test_mark_fill_never_better_than_the_trigger():
    # the mark lands exactly on the trigger: the fill is the trigger + slippage, not less
    r = _exit(_cfg(**dict(LEGACY, stop_fill="mark", stop_slippage=2)),
              lambda t, s: 1.00 if t == 0 else 3.00)
    assert r.exit_reason == "stop" and r.exit_debit == pytest.approx(3.10)


def test_commission_per_leg_entry_and_stop():
    cfg = _cfg(**dict(LEGACY, commission_per_contract=1.00))
    held = _exit(cfg, lambda t, s: 0.20, qty=2)        # never near the stop: expires OTM
    assert held.exit_reason == "expired"
    assert held.commission == pytest.approx(4.00)      # 1.00 x 2 legs x 2 qty, entry only
    assert held.pnl == pytest.approx(0.50 * 2 * 100 - 4.00)
    stopped = _exit(cfg, _gap, qty=2)
    assert stopped.exit_reason == "stop"
    assert stopped.commission == pytest.approx(8.00)   # entry + exit, 2 legs x 2 qty each
    gross = (0.50 - stopped.exit_debit) * 2 * 100
    assert stopped.pnl == pytest.approx(gross - 8.00)


def test_legacy_commission_is_zero_and_pnl_is_gross():
    r = _exit(_cfg(**LEGACY), _gap, qty=2)
    assert r.commission == 0.0
    assert r.pnl == (0.50 - r.exit_debit) * 2 * 100.0


def _low_mark(t, spot):
    return 4.00 if spot < 5950.0 else 2.00             # the bar's low marks the spread higher


def test_extreme_check_uses_low():
    lows = np.full((1, STEPS), 6000.0)
    lows[0, 2] = 5900.0                                # bar 2 dips; its close stays at 6000
    base = dict(LEGACY, stop_fill="mark", stop_slippage=0)
    r = _exit(_cfg(**dict(base, stop_check="extreme")), _low_mark, _paths(lows))
    assert r.exit_reason == "stop" and r.exit_minute == 2
    assert r.exit_debit == pytest.approx(4.00)         # max(3.00, mark at the low) + 0
    assert r.mtm[2] == pytest.approx((0.50 - 2.00) * 100)   # the MTM stays on the close
    closed = _exit(_cfg(**dict(base, stop_check="close")), _low_mark, _paths(lows))
    assert closed.exit_reason == "expired"


def test_extreme_check_without_lows_is_the_close_check():
    """Monte Carlo paths carry no lows: extreme falls back to the bar close."""
    r = _exit(_cfg(**dict(LEGACY, stop_check="extreme")), _low_mark, _paths(lows=None))
    assert r.exit_reason == "expired"


def _enter(**kw):
    paths = SimPaths(spots=np.full((1, STEPS), 6000.0), sigmas=np.full((1, STEPS), 0.0005))
    es = run_entry(None, _cfg(**kw), _strategy(), paths, LADDER, source=ScriptedSource())
    assert es.entered[0] and es.entry_minute[0] == 0
    assert es.theo_credit[0] == pytest.approx(0.62)
    return float(es.fill_credit[0])


def test_mid_entry_fill_with_concession():
    # mid credit 1.00 - 0.38 = 0.62; natural (1.00 - 0.06) - (0.38 + 0.06) = 0.50
    assert _enter(entry_fill="mid", entry_concession=0.0) == pytest.approx(0.60)
    assert _enter(entry_fill="mid", entry_concession=1.0) == pytest.approx(0.55)
    assert _enter(entry_fill="natural") == pytest.approx(0.50)


def test_mid_entry_fill_is_floored_at_one_tick():
    assert _enter(entry_fill="mid", entry_concession=50.0) == pytest.approx(0.05)


def test_calibrated_costs_fall_back_with_warning():
    cfg = SimRunConfig(strategy_name="T", stop_slippage="calibrated")
    assert cfg.commission_per_contract is None
    c_open, c_close, slip, warnings = resolve_costs(cfg)
    assert (c_open, c_close) == (0.0, 0.0)
    assert slip == cfg.stop_extra
    assert len(warnings) == 2
    assert any("commission" in w for w in warnings)
    assert any("slippage" in w for w in warnings)


def test_explicit_costs_never_read_the_calibration(monkeypatch):
    def boom(*a, **k):
        raise AssertionError("explicit values must not load the calibration")
    monkeypatch.setattr(fillcal, "load_calibration", boom)
    cfg = SimRunConfig(strategy_name="T", commission_per_contract=1.25, stop_slippage=2)
    assert resolve_costs(cfg) == (1.25, 1.25, pytest.approx(0.10), [])
    legacy = SimRunConfig(strategy_name="T", commission_per_contract=0.0, stop_slippage=None,
                          stop_extra=0.20)
    assert resolve_costs(legacy) == (0.0, 0.0, 0.20, [])


def test_calibrated_costs_use_the_open_and_close_medians(monkeypatch):
    cal = SimpleNamespace(commission_open=0.60, commission_close=0.45,
                          slippage_ticks={"median": 3.0, "p25": 1.0, "p75": 5.0, "n": 9})
    monkeypatch.setattr(fillcal, "load_calibration", lambda *a, **k: cal)
    c_open, c_close, slip, warnings = resolve_costs(SimRunConfig(strategy_name="T",
                                                                 stop_slippage="calibrated"))
    assert (c_open, c_close) == (0.60, 0.45)
    assert slip == pytest.approx(0.15)                 # 3 ticks x 0.05
    assert warnings == []


@pytest.mark.parametrize("median", [None, float("nan")])
def test_calibration_without_slippage_sample_falls_back_to_stop_extra(monkeypatch, median):
    cal = SimpleNamespace(commission_open=0.60, commission_close=0.45,
                          slippage_ticks={"median": median, "p25": None, "p75": None,
                                          "p90": None, "n": 0})
    monkeypatch.setattr(fillcal, "load_calibration", lambda *a, **k: cal)
    cfg = SimRunConfig(strategy_name="T", stop_extra=0.20, stop_slippage="calibrated")
    c_open, c_close, slip, warnings = resolve_costs(cfg)
    assert (c_open, c_close) == (0.60, 0.45)           # the commissions still apply
    assert slip == 0.20
    assert len(warnings) == 1 and "slippage" in warnings[0]


@pytest.mark.parametrize("c_open, c_close, want_open, want_close, n_warn", [
    (float("nan"), 0.45, 0.0, 0.45, 1),
    (0.60, float("nan"), 0.60, 0.0, 1),
    (None, 0.45, 0.0, 0.45, 1),
    (float("nan"), float("inf"), 0.0, 0.0, 2),
])
def test_calibration_without_commission_sample_falls_back_to_zero(monkeypatch, c_open, c_close,
                                                                  want_open, want_close, n_warn):
    cal = SimpleNamespace(commission_open=c_open, commission_close=c_close,
                          slippage_ticks={"median": 2.0, "n": 9})
    monkeypatch.setattr(fillcal, "load_calibration", lambda *a, **k: cal)
    got_open, got_close, slip, warnings = resolve_costs(SimRunConfig(strategy_name="T"),
                                                        replay=True)
    assert (got_open, got_close) == (want_open, want_close)
    assert slip == pytest.approx(0.10)                 # the slippage still applies
    assert len(warnings) == n_warn and all("commission" in w for w in warnings)


def test_calibrated_commission_charges_open_and_close_separately(monkeypatch):
    cal = SimpleNamespace(commission_open=0.60, commission_close=0.45,
                          slippage_ticks={"median": 0.0})
    monkeypatch.setattr(fillcal, "load_calibration", lambda *a, **k: cal)
    cfg = _cfg(stop_fill="trigger", stop_check="close", entry_fill="natural",
               stop_slippage="calibrated")
    r = _exit(cfg, _gap, qty=1)
    assert r.exit_reason == "stop"
    assert r.commission == pytest.approx(0.60 * 2 + 0.45 * 2)
    assert r.exit_debit == pytest.approx(3.00)         # trigger + 0 calibrated ticks


def test_calibration_paths_resolve_at_call_time(monkeypatch, tmp_path):
    target = tmp_path / "elsewhere.json"
    target.write_text('{"marker": 1}', encoding="utf-8")
    monkeypatch.setattr(fillcal, "FILL_CALIBRATION_PATH", target)
    calls = []
    monkeypatch.setattr(fillcal, "from_dict", lambda d: calls.append(d))
    fillcal.load_calibration()
    assert calls == [{"marker": 1}]                    # the repointed file was the one read
    saved = {}
    monkeypatch.setattr(fillcal, "fit", lambda *a, **k: SimpleNamespace(provenance={}))
    monkeypatch.setattr(fillcal, "load_fills", lambda paths: None)
    monkeypatch.setattr(fillcal, "save_calibration", lambda cal, out: saved.setdefault("out", out))
    fillcal.build([])
    assert saved["out"] == target


def test_the_test_session_never_sees_a_calibration_file():
    from spx_trade_desk import resources
    assert not resources.FILL_CALIBRATION_PATH.exists()
    assert not fillcal.FILL_CALIBRATION_PATH.exists()
    assert fillcal.load_calibration(fillcal.FILL_CALIBRATION_PATH) is None


def test_realism_defaults():
    cfg = SimRunConfig(strategy_name="T")
    assert cfg.commission_per_contract is None
    assert (cfg.stop_fill, cfg.stop_slippage, cfg.stop_check) == ("mark", "auto", "extreme")
    assert (cfg.entry_fill, cfg.entry_concession, cfg.price_source) == ("mid", 0.0, "auto")


@pytest.mark.parametrize("field,value", [
    ("stop_fill", "limit"), ("stop_check", "high"), ("entry_fill", "ask"),
    ("price_source", "vendor"), ("stop_slippage", "median"), ("stop_slippage", -1),
    ("commission_per_contract", -0.5), ("entry_concession", -1.0),
])
def test_validate_rejects_bad_realism_values(field, value):
    with pytest.raises(ValueError, match=field):
        SimRunConfig(strategy_name="T", **{field: value}).validate()


def test_realism_fields_round_trip():
    cfg = SimRunConfig(strategy_name="T", commission_per_contract=0.75, stop_fill="trigger",
                       stop_slippage=2, stop_check="close", entry_fill="natural",
                       entry_concession=1.5, price_source="model")
    back = SimRunConfig.from_dict(cfg.to_dict())
    assert back == cfg
    back.validate()
    legacy = SimRunConfig.from_dict(SimRunConfig(strategy_name="T", **LEGACY).to_dict())
    assert legacy.stop_slippage is None and legacy.commission_per_contract == 0.0
    defaults = SimRunConfig.from_dict(SimRunConfig(strategy_name="T").to_dict())
    assert defaults.stop_slippage == "auto" and defaults.commission_per_contract is None


# ---------------------------------------------------------------- final review: MC vs replay slippage

_CAL9 = SimpleNamespace(commission_open=0.60, commission_close=0.45,
                         slippage_ticks={"median": 9.0, "p25": 4.0, "p75": 14.0, "n": 9})


def test_monte_carlo_default_ignores_a_calibrated_slippage(monkeypatch):
    """The calibrated median measures the replay model's stop error: the Monte Carlo default
    (stop_slippage "auto") fills stops at stop_extra even with a calibration on disk."""
    monkeypatch.setattr(fillcal, "load_calibration", lambda *a, **k: _CAL9)
    cfg = SimRunConfig(strategy_name="T", stop_extra=0.15)
    c_open, c_close, slip, warnings = resolve_costs(cfg)
    assert slip == pytest.approx(0.15)                 # stop_extra, not 9 ticks
    assert (c_open, c_close) == (0.60, 0.45)           # the commissions stay calibrated
    assert warnings == []


def test_replay_default_uses_the_calibrated_slippage(monkeypatch):
    monkeypatch.setattr(fillcal, "load_calibration", lambda *a, **k: _CAL9)
    _, _, slip, warnings = resolve_costs(SimRunConfig(strategy_name="T"), replay=True)
    assert slip == pytest.approx(0.45)                 # 9 ticks x 0.05
    assert warnings == []


def test_monte_carlo_opts_in_to_the_calibrated_slippage_explicitly(monkeypatch):
    monkeypatch.setattr(fillcal, "load_calibration", lambda *a, **k: _CAL9)
    _, _, slip, _ = resolve_costs(SimRunConfig(strategy_name="T", stop_slippage="calibrated"))
    assert slip == pytest.approx(0.45)
    _, _, slip, _ = resolve_costs(SimRunConfig(strategy_name="T", stop_slippage=3))
    assert slip == pytest.approx(0.15)


def test_sim_tab_request_sets_the_monte_carlo_stop_slippage(monkeypatch):
    """The Sim tab posts its "Stop slippage (pts)" field as stop_extra (static/js/sim-tab.js);
    on the server that is the Monte Carlo stop slippage, calibration file or not."""
    monkeypatch.setattr(fillcal, "load_calibration", lambda *a, **k: _CAL9)
    body = {"strategy_name": "T", "mode": "single", "source": "csv", "csv_path": "x.csv",
            "bar_size": "1m", "stop_extra": 0.35}
    cfg = SimRunConfig.from_dict(body)
    cfg.validate()
    assert resolve_costs(cfg)[2] == pytest.approx(0.35)
