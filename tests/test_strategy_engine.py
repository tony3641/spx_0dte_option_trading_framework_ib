import pytest
from spx_trade_desk.strategy.models import Strategy, Condition
from spx_trade_desk.strategy.engine import generate_candidates, evaluate_conditions


def _rows():
    return {"strikes": [
        {"strike": 5100, "put_bid": 1.0, "put_ask": 1.4, "put_delta": -0.70,
         "call_bid": 9.0, "call_ask": 9.6, "call_delta": 0.60, "call_iv": 20.0, "put_iv": 21.0},
        {"strike": 5200, "put_bid": 3.0, "put_ask": 3.4, "put_delta": -0.30,
         "call_bid": 4.0, "call_ask": 4.6, "call_delta": 0.30, "call_iv": 18.0, "put_iv": 19.0},
        {"strike": 5300, "put_bid": 6.0, "put_ask": 6.6, "put_delta": -0.10,
         "call_bid": 2.0, "call_ask": 2.6, "call_delta": 0.10, "call_iv": 22.0, "put_iv": 23.0},
    ], "spot_price": 5200.0, "annual_vol": 0.2}


def test_bear_call_candidates():
    strat = Strategy(name="bc", direction="bear_call", conditions=[
        Condition(kind="short_delta", params={"min": 0.2, "max": 0.4}),
        Condition(kind="spread_width", params={"min": 50, "max": 150}),
    ])
    state = type("S", (), {"chain_quotes_cache": _rows(), "account_summary": {}})()
    cands = generate_candidates(strat, state)
    assert cands
    c = cands[0]
    assert c.direction == "bear_call"
    assert c.short_strike == 5200 and c.long_strike == 5300
    assert c.width_points == 100 and c.margin == 10000
    assert c.credit_mid > 0
    assert c.credit_mid == pytest.approx((4.3 - 2.3), abs=0.01)


def test_unbounded_max_when_min_only():
    # A present condition with only `min` means the max side is unlimited (n/a),
    # not the old hardcoded 0.35 cap: a 0.70-abs-delta short must be allowed.
    rows = {"strikes": [
        {"strike": 5000, "put_bid": 1.0, "put_ask": 1.4, "put_delta": -0.80},
        {"strike": 5100, "put_bid": 3.0, "put_ask": 3.4, "put_delta": -0.70},
        {"strike": 5200, "put_bid": 6.0, "put_ask": 6.6, "put_delta": -0.30},
    ], "spot_price": 5200.0}
    strat = Strategy(name="t", direction="bull_put", conditions=[
        Condition(kind="spread_width", params={"min": 1, "max": 10000}),  # open the width filter
        Condition(kind="short_delta", params={"min": 0.2}),               # no max -> unbounded upper
    ])
    state = type("S", (), {"chain_quotes_cache": rows, "account_summary": {}})()
    strikes = {c.short_strike for c in generate_candidates(strat, state)}
    assert 5100.0 in strikes   # short put delta -0.70


def test_has_margin_budget_caps():
    from spx_trade_desk.strategy.engine import _has_margin
    state = type("S", (), {"account_summary": {"ExcessLiquidity": 100000.0}})()
    cand = type("C", (), {"margin": 5000.0})()
    assert _has_margin(state, cand, budget=10000.0) is True
    assert _has_margin(state, cand, budget=3000.0) is False   # budget is the binding cap


def test_position_size_budget_sizing():
    from spx_trade_desk.strategy.engine import _position_size
    state = type("S", (), {"account_summary": {"ExcessLiquidity": 100000.0}})()
    assert _position_size(state, 10000, 3000) == 3


def test_position_size_respects_excess_liquidity():
    from spx_trade_desk.strategy.engine import _position_size
    state = type("S", (), {"account_summary": {"ExcessLiquidity": 5000.0}})()
    assert _position_size(state, 10000, 3000) == 1


def test_position_size_zero_when_single_exceeds_capacity():
    from spx_trade_desk.strategy.engine import _position_size
    state = type("S", (), {"account_summary": {"ExcessLiquidity": 100000.0}})()
    assert _position_size(state, 2500, 3000) == 0


def test_position_size_no_budget_returns_one():
    from spx_trade_desk.strategy.engine import _position_size
    state = type("S", (), {"account_summary": {"ExcessLiquidity": 100000.0}})()
    assert _position_size(state, None, 3000) == 1


def test_candidate_view_includes_sizing():
    from spx_trade_desk.strategy.engine import _candidate_view, Candidate
    state = type("S", (), {"account_summary": {"ExcessLiquidity": 100000.0}})()
    cand = Candidate(direction="bear_call", short_strike=5200.0, long_strike=5300.0, width_points=30.0,
                     margin=3000.0, credit_bid=0.35, credit_ask=0.45, credit_mid=0.4,
                     short_delta=0.3, long_delta=0.1, atm_iv=18.0)
    strat = Strategy(name="t", direction="bear_call", conditions=[], budget=10000.0)
    d = _candidate_view(cand, strat, state)
    assert d["size"] == 3
    assert d["total_credit"] == pytest.approx(1.2)
    assert d["total_margin"] == pytest.approx(9000.0)


def _closes():
    return [100.0 + 0.2 * i for i in range(20)]  # gently rising


def _state(vix=15.0, spot=5200.0):
    rows = {"strikes": [
        {"strike": 5100, "put_bid": 1.0, "put_ask": 1.4, "put_delta": -0.70, "put_iv": 21.0,
         "call_bid": 9.0, "call_ask": 9.6, "call_delta": 0.30, "call_iv": 20.0},
        {"strike": 5200, "put_bid": 3.0, "put_ask": 3.4, "put_delta": -0.30, "put_iv": 19.0,
         "call_bid": 4.0, "call_ask": 4.6, "call_delta": 0.30, "call_iv": 18.0},
        {"strike": 5300, "put_bid": 6.0, "put_ask": 6.6, "put_delta": -0.10, "put_iv": 23.0,
         "call_bid": 2.0, "call_ask": 2.6, "call_delta": 0.10, "call_iv": 22.0},
    ], "spot_price": spot}
    class S: pass
    s = S()
    s.chain_quotes_cache = rows
    s.spx_price = spot
    s.vix = vix
    s.price_history = [{"close": c} for c in _closes()]
    s.account_summary = {}
    return s


def _swe(d="bull_put"):
    return Strategy(name="t", direction=d, conditions=[
        Condition(kind="entry_window", params={"start": "09:32", "end": "11:00"}),
        Condition(kind="volatility", params={"vix_enabled": True, "vix_op": "above", "vix_value": 14.0,
                                             "atm_iv_enabled": False}),
        Condition(kind="spread_width", params={"min": 50, "max": 150}),
        Condition(kind="short_delta", params={"min": 0.2, "max": 0.4}),
    ])


def test_fail_window_blocker(monkeypatch):
    import datetime as dt
    from spx_trade_desk.strategy.engine import evaluate_conditions
    now = dt.datetime(2026, 8, 21, 12, 30)
    ev = evaluate_conditions(_swe(), _state(), now=now)
    assert ev.status == "blocked"
    assert ev.blocker == "entry_window"


def test_all_pass_ready():
    import datetime as dt
    now = dt.datetime(2026, 8, 21, 10, 0)
    ev = evaluate_conditions(_swe(), _state(vix=20.0), now=now)
    assert ev.status == "ready"
    assert ev.candidates


def test_vix_blocks_before_candidates():
    import datetime as dt
    now = dt.datetime(2026, 8, 21, 10, 0)
    ev = evaluate_conditions(_swe(), _state(vix=10.0), now=now)
    assert ev.blocker == "volatility"
    assert ev.candidates == []


import pytest, asyncio
from spx_trade_desk.strategy.engine import place_strategy_entry, _build_entry_payload


def _state_t8(spot=5200.0):
    rows = {"strikes": [
        {"strike": 5100, "put_bid": 1.0, "put_ask": 1.4, "put_delta": -0.70, "put_iv": 21.0,
         "call_bid": 9.0, "call_ask": 9.6, "call_delta": 0.30, "call_iv": 20.0},
        {"strike": 5200, "put_bid": 3.0, "put_ask": 3.4, "put_delta": -0.30, "put_iv": 19.0,
         "call_bid": 4.0, "call_ask": 4.6, "call_delta": 0.30, "call_iv": 18.0},
        {"strike": 5300, "put_bid": 6.0, "put_ask": 6.6, "put_delta": -0.10, "put_iv": 23.0,
         "call_bid": 2.0, "call_ask": 2.6, "call_delta": 0.10, "call_iv": 22.0},
    ], "spot_price": spot}
    class S: pass
    s = S()
    s.chain_quotes_cache = rows
    s.spx_price = spot
    s.expiration = "20260821"
    s.positions = []
    return s


def test_build_entry_payload_credit_negative():
    strat = Strategy(name="t", direction="bear_call", conditions=[Condition(kind="short_delta", params={"min": 0.2, "max": 0.4})])
    cand = type("C", (), {"direction": "bear_call", "short_strike": 5200.0, "long_strike": 5300.0,
                          "credit_mid": 2.0})()
    p = _build_entry_payload(strat, cand, _state_t8())
    assert p["comboLmtPrice"] < 0
    assert p["legs"][0]["action"] == "SELL"
    assert p["legs"][1]["action"] == "BUY"


def test_build_entry_payload_stop_loss_multiplier():
    import pytest
    from spx_trade_desk.strategy.models import StopLoss, ExitRules
    from spx_trade_desk.strategy.engine import Candidate, _build_entry_payload
    strat = Strategy(
        name="t", direction="bear_call",
        conditions=[Condition(kind="short_delta", params={"min": 0.2, "max": 0.4})],
        exit_rules=ExitRules(stop_loss=StopLoss(multiplier=5.0)),
    )
    cand = Candidate(direction="bear_call", short_strike=5200.0, long_strike=5300.0, width_points=100.0,
                     margin=10000.0, credit_bid=1.8, credit_ask=2.2, credit_mid=0.30,
                     short_delta=0.3, long_delta=0.1, atm_iv=18.0)
    p = _build_entry_payload(strat, cand, _state_t8())
    assert p["stopLoss"] is not None
    assert p["stopLoss"]["stopPrice"] == pytest.approx(-1.5, abs=0.01)
    # The limit sits a cushion past the trigger (max(0.50, 25% of 1.50) = 0.50) so a gap
    # through the trigger still fills; a limit equal to the trigger would rest unfilled.
    assert p["stopLoss"]["limitPrice"] == pytest.approx(-2.0, abs=0.01)


def _stop_payload(credit, multiplier, width):
    from spx_trade_desk.strategy.models import StopLoss, ExitRules
    from spx_trade_desk.strategy.engine import Candidate
    strat = Strategy(
        name="t", direction="bull_put",
        conditions=[Condition(kind="short_delta", params={"min": 0.03, "max": 0.05})],
        exit_rules=ExitRules(stop_loss=StopLoss(multiplier=multiplier)),
    )
    cand = Candidate(direction="bull_put", short_strike=5100.0, long_strike=5100.0 - width, width_points=width,
                     margin=width * 100.0, credit_bid=credit - 0.05, credit_ask=credit + 0.05, credit_mid=credit,
                     short_delta=0.04, long_delta=0.01, atm_iv=18.0)
    return _build_entry_payload(strat, cand, _state_t8())["stopLoss"]


def test_stop_limit_cushion_scales_with_a_large_trigger():
    # 0.35 credit x 6 = 2.10 trigger; the 25% cushion (0.525) beats the 0.50 floor -> limit ~2.63 -> 2.6 tick
    sl = _stop_payload(credit=0.35, multiplier=6.0, width=55.0)
    assert sl["stopPrice"] == pytest.approx(-2.1, abs=0.001)
    assert sl["limitPrice"] == pytest.approx(-2.6, abs=0.001)
    assert sl["limitPrice"] < sl["stopPrice"]          # a worse (more negative) price than the trigger


def test_stop_limit_never_exceeds_the_spread_width():
    sl = _stop_payload(credit=0.35, multiplier=6.0, width=2.4)   # cushioned limit 2.63 > width 2.4
    assert sl["limitPrice"] == pytest.approx(-2.4, abs=0.001)


def test_stop_limit_is_never_inside_the_trigger():
    sl = _stop_payload(credit=0.60, multiplier=6.0, width=2.0)   # trigger 3.6 is already past the width
    assert sl["limitPrice"] == sl["stopPrice"]


def test_build_entry_payload_includes_trading_class():
    """Legs must carry the strategy's trading_class so monthly SPX fallback
    resolves correctly; default is SPXW."""
    from spx_trade_desk.strategy.engine import _build_entry_payload
    strat = Strategy(name="t", direction="bear_call",
                     conditions=[Condition(kind="short_delta", params={"min": 0.2, "max": 0.4})])
    cand = type("C", (), {"direction": "bear_call", "short_strike": 5200.0, "long_strike": 5300.0,
                          "credit_mid": 2.0})()
    # No trading_class attr -> default SPXW
    p = _build_entry_payload(strat, cand, _state_t8())
    assert p["legs"][0]["trading_class"] == "SPXW"
    assert p["legs"][1]["trading_class"] == "SPXW"
    # state.trading_class -> threads through
    st = _state_t8()
    st.trading_class = "SPX"
    p2 = _build_entry_payload(strat, cand, st)
    assert p2["legs"][0]["trading_class"] == "SPX"
    assert p2["legs"][1]["trading_class"] == "SPX"


def test_build_entry_payload_sizes_qty():
    from spx_trade_desk.strategy.engine import _build_entry_payload
    strat = Strategy(name="t", direction="bear_call", conditions=[Condition(kind="short_delta", params={"min": 0.2, "max": 0.4})])
    cand = type("C", (), {"direction": "bear_call", "short_strike": 5200.0, "long_strike": 5300.0,
                          "credit_mid": 2.0})()
    p = _build_entry_payload(strat, cand, _state_t8(), qty=3)
    assert p["legs"][0]["qty"] == 1   # per-combo leg ratio stays 1
    assert p["legs"][1]["qty"] == 1
    assert p["comboQuantity"] == 3    # sized count lives on the combo


def test_build_entry_payload_gth_sets_gct_and_outside_rth():
    from spx_trade_desk.strategy.engine import _build_entry_payload
    strat = Strategy(name="t", direction="bear_call", gth=True,
                     conditions=[Condition(kind="short_delta", params={"min": 0.2, "max": 0.4})])
    cand = type("C", (), {"direction": "bear_call", "short_strike": 5200.0, "long_strike": 5300.0,
                          "credit_mid": 2.0})()
    p = _build_entry_payload(strat, cand, _state_t8())
    assert p["tif"] == "GTC"
    assert p["outsideRth"] is True


def test_build_entry_payload_default_day_rth():
    from spx_trade_desk.strategy.engine import _build_entry_payload
    strat = Strategy(name="t", direction="bear_call",
                     conditions=[Condition(kind="short_delta", params={"min": 0.2, "max": 0.4})])
    cand = type("C", (), {"direction": "bear_call", "short_strike": 5200.0, "long_strike": 5300.0,
                          "credit_mid": 2.0})()
    p = _build_entry_payload(strat, cand, _state_t8())
    assert p["tif"] == "DAY"
    assert p["outsideRth"] is False


def test_build_entry_payload_combo_ratio_is_one():
    from spx_trade_desk.strategy.engine import _build_entry_payload
    strat = Strategy(name="t", direction="bear_call", conditions=[Condition(kind="short_delta", params={"min": 0.2, "max": 0.4})])
    cand = type("C", (), {"direction": "bear_call", "short_strike": 5200.0, "long_strike": 5300.0,
                          "credit_mid": 2.0})()
    ref = _build_entry_payload(strat, cand, _state_t8(), qty=1)   # per-combo net reference
    p = _build_entry_payload(strat, cand, _state_t8(), qty=4)
    assert p["legs"][0]["qty"] == 1   # per-combo leg ratio, NOT the sized count
    assert p["legs"][1]["qty"] == 1
    assert p["comboQuantity"] == 4    # number of spreads
    assert p["comboLmtPrice"] == ref["comboLmtPrice"]   # unchanged, still the per-combo net


def test_option_contract_trading_class_default_and_override():
    """order_manager._option_contract defaults to SPXW but honors an override."""
    from spx_trade_desk.ib.orders import _option_contract
    assert _option_contract("SPX", "20260821", 5200.0, "C", "CBOE").tradingClass == "SPXW"
    assert _option_contract("SPX", "20260821", 5200.0, "C", "CBOE", trading_class="SPX").tradingClass == "SPX"


@pytest.mark.asyncio
async def test_place_strategy_entry_via_mock(mock_ib, app_state):
    from spx_trade_desk.strategy.engine import _build_entry_payload, place_strategy_entry, Candidate
    app_state.expiration = "20260821"
    strat = Strategy(name="t", direction="bear_call", conditions=[Condition(kind="short_delta", params={"min": 0.2, "max": 0.4})])
    cand = Candidate(direction="bear_call", short_strike=5200.0, long_strike=5300.0, width_points=100.0,
                     margin=10000.0, credit_bid=1.8, credit_ask=2.2, credit_mid=2.0,
                     short_delta=0.3, long_delta=0.1, atm_iv=18.0)
    payload = _build_entry_payload(strat, cand, app_state)
    resp = await place_strategy_entry(mock_ib, app_state, strat, cand)
    assert resp is not None
    assert len(app_state.strategy_log) == 1
    assert len(mock_ib.get_placed_orders()) == 1


def test_has_open_position():
    from spx_trade_desk.strategy.engine import _has_open_position
    state = type("S", (), {"positions": [{"contract": {"strike": 5200.0, "right": "C"}}]})()
    sig = {(5200.0, "C"), (5300.0, "C")}
    assert _has_open_position(state, sig) is True
    assert _has_open_position(type("S", (), {"positions": []})(), sig) is False
    other = type("S", (), {"positions": [{"contract": {"strike": 5000.0, "right": "P"}}]})()
    assert _has_open_position(other, sig) is False


@pytest.mark.asyncio
async def test_eval_loop_skips_strategy_with_open_position(monkeypatch, mock_ib, app_state):
    """spec §11: one concurrent position per strategy.

    An armed + auto_execute strategy whose name is already in
    state.strategy_open_positions must NOT place an order through the eval
    loop, while an open strategy still does (positive control).
    """
    import asyncio
    from spx_trade_desk.market.hours import now_et
    from spx_trade_desk.strategy.engine import strategy_evaluation_loop, StrategyEval, Candidate

    app_state.connected = True
    app_state.positions_complete = True    # IB's account download is done: entries may place
    app_state.account_summary = {"ExcessLiquidity": 100000.0}   # margin check passes
    app_state.expirations = [now_et().date().strftime("%Y%m%d")]  # today is tradeable (holiday gate passes)

    def _strat(name):
        # Make the schedule gate deterministic regardless of the real run date.
        return Strategy(name=name, direction="bear_call", auto_execute=True, armed=True,
                        conditions=[Condition(kind="short_delta", params={"min": 0.2, "max": 0.4})],
                        run_days=[now_et().weekday()], short_day_enabled=True,
                        run_on_fomc=True, run_on_nfp=True)

    s_open = _strat("open_strat")
    s_guard = _strat("guard_strat")
    app_state.strategies = {"open_strat": s_open, "guard_strat": s_guard}

    cand = Candidate(direction="bear_call", short_strike=5200.0, long_strike=5300.0, width_points=100.0,
                     margin=10000.0, credit_bid=1.8, credit_ask=2.2, credit_mid=2.0,
                     short_delta=0.3, long_delta=0.1, atm_iv=18.0)
    # Seed an already-open position for guard_strat.
    app_state.strategy_open_positions = {"guard_strat": cand.to_dict()}

    placed = []
    async def fake_place_entry(ib, state, strategy, candidate, qty=1):
        placed.append(strategy.name)
        return {"type": "order_status", "data": {"status": "Filled"}}
    def fake_eval(strategy, state, now=None, candidates=None):
        return StrategyEval(status="ready", candidates=[cand])
    async def fake_broadcast(message):
        pass

    monkeypatch.setattr("spx_trade_desk.strategy.engine.place_strategy_entry", fake_place_entry)
    monkeypatch.setattr("spx_trade_desk.strategy.engine.evaluate_conditions", fake_eval)

    task = asyncio.create_task(strategy_evaluation_loop(mock_ib, app_state, fake_broadcast))
    await asyncio.sleep(3.5)   # one full 3s cadence
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    # Only the unguarded strategy placed; the seeded one was skipped.
    assert placed == ["open_strat"]
    assert "guard_strat" not in placed


@pytest.mark.asyncio
async def test_eval_loop_broadcasts_candidates_for_auto_execute(monkeypatch, mock_ib, app_state):
    """The Live Candidates pane must be fed for auto-execute strategies too.

    Regression: the eval loop only broadcast strategy_candidate in the
    non-auto-execute branch, so an auto-execute strategy's scanner stayed empty
    even though the engine scanned and auto-placed.
    """
    import asyncio
    from spx_trade_desk.market.hours import now_et
    from spx_trade_desk.strategy.engine import strategy_evaluation_loop, StrategyEval, Candidate

    app_state.connected = True
    app_state.positions_complete = True    # IB's account download is done: entries may place
    app_state.account_summary = {"ExcessLiquidity": 100000.0}   # margin check passes
    app_state.expirations = [now_et().date().strftime("%Y%m%d")]  # today is tradeable

    strat = Strategy(name="auto_strat", direction="bear_call", auto_execute=True, armed=True,
                     conditions=[Condition(kind="short_delta", params={"min": 0.2, "max": 0.4})],
                     run_days=[now_et().weekday()], short_day_enabled=True,
                     run_on_fomc=True, run_on_nfp=True)
    strat.budget = 25000   # margin 10000 -> floor(25000/10000) = 2 contracts
    app_state.strategies = {"auto_strat": strat}

    cand = Candidate(direction="bear_call", short_strike=5200.0, long_strike=5300.0, width_points=100.0,
                     margin=10000.0, credit_bid=1.8, credit_ask=2.2, credit_mid=2.0,
                     short_delta=0.3, long_delta=0.1, atm_iv=18.0)

    placed = []
    placed_qty = []
    broadcasts = []
    async def fake_place_entry(ib, state, strategy, candidate, qty=1):
        placed.append(strategy.name)
        placed_qty.append(qty)
        return {"type": "order_status", "data": {"status": "Filled"}}
    def fake_eval(strategy, state, now=None, candidates=None):
        return StrategyEval(status="ready", candidates=[cand])
    async def fake_broadcast(message):
        broadcasts.append(message)

    monkeypatch.setattr("spx_trade_desk.strategy.engine.place_strategy_entry", fake_place_entry)
    monkeypatch.setattr("spx_trade_desk.strategy.engine.evaluate_conditions", fake_eval)

    task = asyncio.create_task(strategy_evaluation_loop(mock_ib, app_state, fake_broadcast))
    await asyncio.sleep(3.5)   # one full 3s cadence
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    # Still auto-places (at the budget-sized qty), AND now feeds the Live Candidates pane.
    assert placed == ["auto_strat"]
    assert placed_qty == [2]   # budget 25000 / margin 10000 -> 2 contracts
    cand_msgs = [m for m in broadcasts if m["type"] == "strategy_candidate"]
    assert len(cand_msgs) >= 1
    assert cand_msgs[0]["data"]["name"] == "auto_strat"
    assert cand_msgs[0]["data"]["candidates"][0]["short_strike"] == 5200.0
    assert cand_msgs[0]["data"]["candidates"][0]["size"] == 2


from spx_trade_desk.strategy.engine import signature_for_candidate, find_strategy_positions
from spx_trade_desk.strategy.models import Strategy, Condition


def test_match_positions():
    state = type("S", (), {
        "positions": [
            {"contract": {"strike": 5200.0, "right": "C"}, "unrealizedPNL": 100.0},
            {"contract": {"strike": 5300.0, "right": "C"}, "unrealizedPNL": 100.0},
            {"contract": {"strike": 5000.0, "right": "P"}, "unrealizedPNL": 50.0},
        ],
        "expiration": "20260821",
    })()
    cand = type("C", (), {"direction": "bear_call", "short_strike": 5200.0, "long_strike": 5300.0})()
    sig = signature_for_candidate(cand, state)
    found = find_strategy_positions(cand, state)
    # both legs present -> matched
    assert len(found) == 2


import asyncio, pytest
from spx_trade_desk.strategy.engine import maybe_flatten_at_take_profit, Candidate
from spx_trade_desk.strategy.models import TakeProfit

# ---------------------------------------------------------------------------
# Schedule gates: _strategy_should_run_today (day-of-week / holiday / half-day / FOMC / NFP)
# ---------------------------------------------------------------------------

def _gate_state(exps=(), monthly=()):
    class S:
        pass
    s = S()
    s.expirations = list(exps)
    s.monthly_expirations = list(monthly)
    return s


def test_gate_skips_non_run_day():
    from datetime import date
    from spx_trade_desk.strategy.engine import _strategy_should_run_today
    s = Strategy(name="t", direction="bull_put", conditions=[], run_days=[0, 1, 2])  # Mon-Wed
    st = _gate_state(["20260821"])   # Friday 0DTE present
    assert _strategy_should_run_today(s, st, today=date(2026, 8, 21)) is False


def test_gate_runs_on_run_day():
    from datetime import date
    from spx_trade_desk.strategy.engine import _strategy_should_run_today
    s = Strategy(name="t", direction="bull_put", conditions=[], run_days=[4])
    st = _gate_state(["20260821"])
    assert _strategy_should_run_today(s, st, today=date(2026, 8, 21)) is True


def test_gate_skips_holiday_no_0dte():
    """Today has no expiring option -> holiday, no trade."""
    from datetime import date
    from spx_trade_desk.strategy.engine import _strategy_should_run_today
    s = Strategy(name="t", direction="bull_put", conditions=[], run_days=[4])
    st = _gate_state(["20260828"])   # today (8/21) not in list
    assert _strategy_should_run_today(s, st, today=date(2026, 8, 21)) is False


def test_gate_skips_half_day_when_disabled():
    from datetime import date
    from spx_trade_desk.strategy.engine import _strategy_should_run_today
    s = Strategy(name="t", direction="bull_put", conditions=[], run_days=[3], short_day_enabled=False)
    st = _gate_state(["20261224"])   # 2026-12-24 is an early-close (half) session
    assert _strategy_should_run_today(s, st, today=date(2026, 12, 24)) is False


def test_gate_runs_half_day_when_enabled():
    from datetime import date
    from spx_trade_desk.strategy.engine import _strategy_should_run_today
    s = Strategy(name="t", direction="bull_put", conditions=[], run_days=[3], short_day_enabled=True)
    st = _gate_state(["20261224"])
    assert _strategy_should_run_today(s, st, today=date(2026, 12, 24)) is True


def test_gate_skips_fomc_when_disabled():
    from datetime import date
    from spx_trade_desk.strategy.engine import _strategy_should_run_today
    s = Strategy(name="t", direction="bull_put", conditions=[], run_days=[2], run_on_fomc=False)
    st = _gate_state(["20260128"])   # 2026-01-28 is a scheduled FOMC meeting day
    assert _strategy_should_run_today(s, st, today=date(2026, 1, 28)) is False


def test_gate_skips_nfp_when_disabled():
    from datetime import date
    from spx_trade_desk.strategy.engine import _strategy_should_run_today
    s = Strategy(name="t", direction="bull_put", conditions=[], run_days=[4], run_on_nfp=False)
    st = _gate_state(["20260102"])   # 2026-01-02 is the first Friday (NFP)
    assert _strategy_should_run_today(s, st, today=date(2026, 1, 2)) is False


def test_gate_permissive_when_expiration_data_unloaded():
    """No expiration data yet is not a holiday — the engine should not over-skip."""
    from datetime import date
    from spx_trade_desk.strategy.engine import _strategy_should_run_today
    s = Strategy(name="t", direction="bull_put", conditions=[], run_days=[4])
    st = _gate_state([], [])
    assert _strategy_should_run_today(s, st, today=date(2026, 8, 21)) is True


@pytest.mark.asyncio
async def test_maybe_flatten_below_target_does_not_place(mock_ib, app_state):
    app_state.chain_quotes_cache = {"strikes": []}   # no quotes -> cannot price a close
    app_state.expiration = "20260821"
    cand = Candidate(direction="bear_call", short_strike=5200.0, long_strike=5300.0, width_points=100.0,
                     margin=10000.0, credit_bid=1.8, credit_ask=2.2, credit_mid=2.0,
                     short_delta=0.3, long_delta=0.1, atm_iv=18.0)
    pos = [{"contract": {"strike": 5200.0, "right": "C"}, "unrealizedPNL": 0.5},
           {"contract": {"strike": 5300.0, "right": "C"}, "unrealizedPNL": 0.2}]
    tp = TakeProfit(mode="pct_credit", value=0.5)   # no quotes -> no mark -> never closes
    closed = await maybe_flatten_at_take_profit(mock_ib, app_state, cand, pos, tp)
    assert closed is False
    assert len(mock_ib.get_placed_orders()) == 0


@pytest.mark.asyncio
async def test_maybe_flatten_take_profit_gth_sets_gct_and_outside_rth(monkeypatch, mock_ib, app_state):
    from spx_trade_desk.strategy.engine import maybe_flatten_at_take_profit, Candidate
    from spx_trade_desk.strategy.models import TakeProfit
    app_state.expiration = "20260821"
    cand = Candidate(direction="bear_call", short_strike=5200.0, long_strike=5300.0, width_points=100.0,
                     margin=10000.0, credit_bid=1.8, credit_ask=2.2, credit_mid=2.0,
                     short_delta=0.3, long_delta=0.1, atm_iv=18.0)
    pos = [{"contract": {"strike": 5200.0, "right": "C"}, "unrealizedPNL": 0.6},
           {"contract": {"strike": 5300.0, "right": "C"}, "unrealizedPNL": 0.6}]
    tp = TakeProfit(mode="pct_credit", value=0.5)   # both legs quote 1.9/2.1 -> mark 0 <= 0.5 x 2.0
    monkeypatch.setattr("spx_trade_desk.strategy.engine._find_row", lambda rows, strike: {"bid": 1.9, "ask": 2.1})
    monkeypatch.setattr("spx_trade_desk.strategy.engine._side_field", lambda row, right, side: row.get(side))
    captured = {}
    async def fake_place(ib, state, payload, ws=None, refresh_fn=None):
        captured.update(payload)
        return {"data": {"status": "Submitted"}}
    monkeypatch.setattr("spx_trade_desk.ib.orders.handle_place_order", fake_place)
    closed = await maybe_flatten_at_take_profit(mock_ib, app_state, cand, pos, tp, gth=True)
    assert closed is True
    assert captured["tif"] == "GTC"
    assert captured["outsideRth"] is True


import datetime as dt
import time
from spx_trade_desk.strategy.models import TriggerSpec, RuntimeState
from spx_trade_desk.strategy.engine import get_runtime, reset_strategy_runtime, _child_is_eligible


def _parent_rt(entered=True, done=True, credit=0.30, high=1.5, low=-2.5, close_reason="stop_loss"):
    rt = RuntimeState(entered=entered, done=done)
    # Full candidate dict so _child_is_eligible can rebuild Candidate and check
    # find_strategy_positions against it (spec §3 flat-parent gate).
    rt.trade = {"candidate": {"direction": "bull_put", "short_strike": 5100.0, "long_strike": 5000.0,
                              "width_points": 100.0, "margin": 10000.0, "credit_bid": 0.2, "credit_ask": 0.4,
                              "credit_mid": 0.30, "short_delta": 0.3, "long_delta": 0.1, "atm_iv": 18.0},
                "credit": credit, "high_water_mult": high, "low_water_mult": low,
                "close_reason": close_reason}
    return rt


def _populate():
    state = type("S", (), {})()
    state.strategies = {
        "master": Strategy(name="master", direction="bull_put", conditions=[]),
        "recovery": Strategy(
            name="recovery", direction="bull_put", conditions=[],
            parent_name="master",
            subsequent_triggers=[TriggerSpec(kind="parent_exit_reason", params={"reason": "stop_loss"})],
            trigger_logic="any",
        ),
    }
    state.runtime = {"master": _parent_rt(), "recovery": RuntimeState()}
    state.strategy_open_positions = {}   # mirrors AppState (engine pops entries on reset)
    return state


def test_get_runtime_creates_on_demand():
    st = _populate()
    rt = get_runtime(st, "master")
    assert rt is st.runtime["master"]
    assert get_runtime(st, "new").cycle == 0


def test_trigger_exit_reason_fires_when_parent_closed():
    from spx_trade_desk.strategy.engine import _trigger_aggregate
    st = _populate()
    assert _trigger_aggregate(st.strategies["recovery"], st) is True


def test_child_not_eligible_while_parent_open():
    st = _populate()
    st.runtime["master"].done = False           # parent still open
    assert _child_is_eligible(st.strategies["recovery"], st) is False


def test_child_eligible_when_parent_done_and_trigger_fired():
    st = _populate()
    assert _child_is_eligible(st.strategies["recovery"], st) is True


def test_child_not_eligible_after_it_entered():
    st = _populate()
    st.runtime["recovery"].entered = True
    assert _child_is_eligible(st.strategies["recovery"], st) is False


def test_child_not_eligible_while_parent_close_legs_present():
    """A parent marked done (TP close accepted) whose legs are still present in
    state.positions is NOT flat yet — the child must wait (spec §3)."""
    st = _populate()
    st.positions = [{"contract": {"strike": 5100.0, "right": "P"}, "unrealizedPNL": 0.0},
                    {"contract": {"strike": 5000.0, "right": "P"}, "unrealizedPNL": 0.0}]
    assert _child_is_eligible(st.strategies["recovery"], st) is False   # close legs still working
    st.positions = []   # parent now truly flat
    assert _child_is_eligible(st.strategies["recovery"], st) is True


def test_trigger_pnl_gain_multiple():
    from spx_trade_desk.strategy.engine import _trigger_aggregate
    st = _populate()
    st.strategies["recovery"].subsequent_triggers = [
        TriggerSpec(kind="parent_unrealized_pnl", params={"gain_multiple": 1.0, "loss_multiple": 2.0})]
    assert _trigger_aggregate(st.strategies["recovery"], st) is True    # high 1.5 >= 1.0


def test_trigger_time_of_day_window():
    from spx_trade_desk.strategy.engine import _trigger_aggregate
    st = _populate()
    st.strategies["recovery"].subsequent_triggers = [
        TriggerSpec(kind="time_of_day", params={"start": "13:00", "end": "15:00"})]
    now = dt.datetime(2026, 8, 21, 14, 0)
    assert _trigger_aggregate(st.strategies["recovery"], st, now=now) is True
    assert _trigger_aggregate(st.strategies["recovery"], st, now=dt.datetime(2026, 8, 21, 12, 0)) is False


def test_reset_strategy_runtime_increments_cycle():
    st = _populate()
    reset_strategy_runtime(st, "master")
    assert st.runtime["master"].cycle == 1
    assert st.runtime["master"].entered is False
    assert st.runtime["master"].trade is None


def test_reset_strategy_runtime_clears_stale_open_position():
    """A stale strategy_open_positions entry (non-TP close) must not re-block
    a re-armed strategy; re-arm pops it (spec §6)."""
    st = _populate()
    st.strategy_open_positions = {"master": {"whatever": 1}}
    reset_strategy_runtime(st, "master")
    assert "master" not in st.strategy_open_positions


import asyncio
from spx_trade_desk.strategy.engine import (classify_parent_close, _refresh_trade_credit,
                             _update_parent_role, _daily_reset, fire_children)
from spx_trade_desk.strategy.models import ExitRules, StopLoss


def _pos_state(positions=None, executions=None):
    class S:
        pass
    s = S()
    s.positions = positions or []
    s.executions = executions or []
    s.expiration = "20260821"
    return s


def _cand():
    return Candidate(direction="bull_put", short_strike=5100.0, long_strike=5000.0, width_points=100.0,
                     margin=10000.0, credit_bid=0.2, credit_ask=0.4, credit_mid=0.30,
                     short_delta=0.3, long_delta=0.1, atm_iv=18.0)


def _stop_strat():
    return Strategy(name="p", direction="bull_put", conditions=[],
                    exit_rules=ExitRules(stop_loss=StopLoss(multiplier=5.0)))


def _future_expiry(st):
    from datetime import timedelta
    from spx_trade_desk.market.hours import now_et
    st.expiration = (now_et().date() + timedelta(days=1)).strftime("%Y%m%d")
    return st


def test_classify_stop_loss_when_the_stop_order_filled():
    st = _future_expiry(_pos_state(executions=[{"orderId": 77, "side": "BOT", "strike": 5100.0, "right": "P"}]))
    assert classify_parent_close(_stop_strat(), _cand(), st, {"stop_order_id": 77}) == "stop_loss"


def test_classify_stop_loss_when_the_stop_handle_reports_filled():
    st = _future_expiry(_pos_state())   # executions list lags the fill; the order handle already says Filled
    st.active_trades = {77: type("T", (), {"status": "Filled"})()}
    assert classify_parent_close(_stop_strat(), _cand(), st, {"stop_order_id": 77}) == "stop_loss"


def test_classify_manual_close_with_a_stop_configured_is_not_stop_loss():
    """A configured stop is not evidence that it fired: the trader can flatten by hand."""
    st = _future_expiry(_pos_state())
    st.active_trades = {77: type("T", (), {"status": "Cancelled"})()}
    assert classify_parent_close(_stop_strat(), _cand(), st, {"stop_order_id": 77}) == "manual"
    assert classify_parent_close(_stop_strat(), _cand(), st) == "manual"   # no stop id recorded either


def test_classify_other_orders_executions_do_not_count_as_the_stop():
    st = _future_expiry(_pos_state(executions=[{"orderId": 5, "side": "BOT", "strike": 5100.0, "right": "P"}]))
    assert classify_parent_close(_stop_strat(), _cand(), st, {"stop_order_id": 77}) == "manual"


def test_classify_expire_only_after_the_expiry_day_close(monkeypatch):
    import datetime as _dt
    import spx_trade_desk.strategy.engine as eng
    st = _pos_state()
    st.expiration = "20260821"
    strat = Strategy(name="p", direction="bull_put", conditions=[])
    monkeypatch.setattr(eng, "now_et", lambda: _dt.datetime(2026, 8, 21, 15, 59))
    assert classify_parent_close(strat, _cand(), st) == "manual"      # still the live session
    monkeypatch.setattr(eng, "now_et", lambda: _dt.datetime(2026, 8, 21, 16, 5))
    assert classify_parent_close(strat, _cand(), st) == "expire"      # settled


def test_classify_manual_when_no_stop_and_future_expiry():
    from datetime import timedelta
    from spx_trade_desk.market.hours import now_et
    strat = Strategy(name="p", direction="bull_put", conditions=[])
    st = _pos_state()
    st.expiration = (now_et().date() + timedelta(days=1)).strftime("%Y%m%d")  # future -> not expired
    assert classify_parent_close(strat, _cand(), st) == "manual"


def test_classify_expire_when_past_expiry():
    from datetime import timedelta
    from spx_trade_desk.market.hours import now_et
    strat = Strategy(name="p", direction="bull_put", conditions=[])
    st = _pos_state()
    st.expiration = (now_et().date() - timedelta(days=1)).strftime("%Y%m%d")  # past -> expired
    assert classify_parent_close(strat, _cand(), st) == "expire"


def test_refresh_credit_from_executions():
    trade = {"candidate": {"direction": "bull_put", "short_strike": 5100.0, "long_strike": 5000.0,
                           "credit_mid": 0.30}, "credit": 0.30}
    execs = [
        {"strike": 5100.0, "right": "P", "side": "SLD", "price": 0.35},
        {"strike": 5000.0, "right": "P", "side": "BOT", "price": 0.05},
    ]
    _refresh_trade_credit(_pos_state(executions=execs), trade)
    assert trade["credit"] == pytest.approx(0.30, abs=0.001)


@pytest.mark.asyncio
async def test_update_parent_role_marks_done_and_fires_children():
    from spx_trade_desk.strategy.models import ExitRules, StopLoss
    state = type("S", (), {})()
    state.strategies = {
        "master": Strategy(name="master", direction="bull_put", conditions=[],
                           exit_rules=ExitRules(stop_loss=StopLoss(multiplier=5.0))),
        "child": Strategy(name="child", direction="bull_put", conditions=[],
                          parent_name="master",
                          subsequent_triggers=[TriggerSpec(kind="parent_exit_reason", params={"reason": "stop_loss"})]),
    }
    state.positions = []   # no matching positions -> parent is closed
    state.executions = [{"orderId": 91, "side": "BOT", "strike": 5100.0, "right": "P"}]   # the stop executed
    state.expiration = "20260821"
    state.runtime = {"master": RuntimeState(entered=True)}
    state.runtime["master"].trade = {"candidate": _cand().to_dict(), "credit": 0.30, "stop_order_id": 91,
                                     "high_water_mult": 0.0, "low_water_mult": 0.0}
    state.runtime["child"] = RuntimeState()
    fired = []
    async def bcast(m):
        fired.append(m)
    await _update_parent_role("master", state, bcast)
    assert state.runtime["master"].done is True
    assert state.runtime["master"].trade["close_reason"] == "stop_loss"
    assert state.runtime["child"].time_met is False   # no time trigger
    assert any(m.get("type") == "strategy_trigger" and m["data"]["name"] == "child"
               for m in fired)


@pytest.mark.asyncio
async def test_update_parent_role_updates_water_marks_while_open():
    state = type("S", (), {})()
    state.strategies = {"master": Strategy(name="master", direction="bull_put", conditions=[]),
                        "child": Strategy(name="child", direction="bull_put", conditions=[],
                                          parent_name="master")}
    # IB reports whole-position dollar P&L and signed sizes: 2 spreads held, +$60 total.
    state.positions = [{"contract": {"strike": 5100.0, "right": "P"}, "position": -2.0, "unrealizedPNL": 45.0},
                       {"contract": {"strike": 5000.0, "right": "P"}, "position": 2.0, "unrealizedPNL": 15.0}]
    state.executions = []
    state.expiration = "20260821"
    cd = _cand().to_dict()
    state.runtime = {"master": RuntimeState(entered=True)}
    state.runtime["master"].trade = {"candidate": cd, "credit": 0.30,
                                     "high_water_mult": 0.0, "low_water_mult": 0.0}
    state.runtime["child"] = RuntimeState()
    await _update_parent_role("master", state)   # still open -> no close
    assert state.runtime["master"].done is False
    mult = 60.0 / (0.30 * 100.0 * 2)   # +$60 on 2 spreads that collected $60 each = +1.0x credit
    assert state.runtime["master"].trade["high_water_mult"] == pytest.approx(mult)
    assert state.runtime["master"].trade["low_water_mult"] == pytest.approx(0.0)


@pytest.mark.asyncio
async def test_water_marks_scale_dollars_to_credit_multiples_for_a_one_lot():
    """Regression: dollars were divided by the per-share credit, so a -$20 mark on a 1-lot at a
    0.35 credit read as -57x credit and fired a 1.5x loss_multiple trigger."""
    state = type("S", (), {})()
    state.strategies = {"master": Strategy(name="master", direction="bull_put", conditions=[]),
                        "child": Strategy(name="child", direction="bull_put", conditions=[],
                                          parent_name="master",
                                          subsequent_triggers=[TriggerSpec(kind="parent_unrealized_pnl",
                                                                           params={"loss_multiple": 1.5})])}
    state.positions = [{"contract": {"strike": 5100.0, "right": "P"}, "position": -1.0, "unrealizedPNL": -15.0},
                       {"contract": {"strike": 5000.0, "right": "P"}, "position": 1.0, "unrealizedPNL": -5.0}]
    state.executions = []
    state.expiration = "20260821"
    state.runtime = {"master": RuntimeState(entered=True)}
    state.runtime["master"].trade = {"candidate": _cand().to_dict(), "credit": 0.35,
                                     "high_water_mult": 0.0, "low_water_mult": 0.0}
    state.runtime["child"] = RuntimeState()
    await _update_parent_role("master", state)
    assert state.runtime["master"].trade["low_water_mult"] == pytest.approx(-20.0 / 35.0)   # -0.57x, not -57x
    from spx_trade_desk.strategy.engine import _trigger_aggregate
    # the loss trigger only evaluates once the parent is closed; a -0.57x excursion must not satisfy 1.5x
    state.runtime["master"].done = True
    assert _trigger_aggregate(state.strategies["child"], state) is False


@pytest.mark.asyncio
async def test_water_marks_fall_back_to_the_recorded_qty_without_position_sizes():
    state = type("S", (), {})()
    state.strategies = {"master": Strategy(name="master", direction="bull_put", conditions=[])}
    state.positions = [{"contract": {"strike": 5100.0, "right": "P"}, "unrealizedPNL": 30.0},
                       {"contract": {"strike": 5000.0, "right": "P"}, "unrealizedPNL": 30.0}]
    state.executions = []
    state.expiration = "20260821"
    state.runtime = {"master": RuntimeState(entered=True)}
    state.runtime["master"].trade = {"candidate": _cand().to_dict(), "credit": 0.30, "qty": 2,
                                     "high_water_mult": 0.0, "low_water_mult": 0.0}
    await _update_parent_role("master", state)
    assert state.runtime["master"].trade["high_water_mult"] == pytest.approx(60.0 / 60.0)


def test_daily_reset_preserves_open_position():
    state = type("S", (), {})()
    state.strategies = {"master": Strategy(name="master", direction="bull_put", conditions=[])}
    state.positions = [{"contract": {"strike": 5100.0, "right": "P"}, "unrealizedPNL": 0.0},
                       {"contract": {"strike": 5000.0, "right": "P"}, "unrealizedPNL": 0.0}]
    state.executions = []
    state.expiration = "20260821"
    cd = _cand().to_dict()
    state.runtime = {"master": RuntimeState(entered=True)}
    state.runtime["master"].trade = {"candidate": cd, "credit": 0.30,
                                     "high_water_mult": 0.0, "low_water_mult": 0.0}
    state.strategy_open_positions = {"master": cd}   # open -> entry stays in the map
    _daily_reset(state)
    assert state.runtime["master"].entered is True       # open -> preserved
    assert state.runtime["master"].trade is not None
    assert "master" in state.strategy_open_positions     # open position still tracked


def test_daily_reset_resets_closed() :
    state = type("S", (), {})()
    state.strategies = {"master": Strategy(name="master", direction="bull_put", conditions=[])}
    state.positions = []   # closed
    state.executions = []
    state.expiration = "20260821"
    cd = _cand().to_dict()
    state.runtime = {"master": RuntimeState(entered=True, done=True)}
    state.runtime["master"].trade = {"candidate": cd, "credit": 0.30,
                                     "high_water_mult": 0.0, "low_water_mult": 0.0}
    state.strategy_open_positions = {"master": cd}   # closed -> stale entry must be popped
    _daily_reset(state)
    assert state.runtime["master"].entered is False
    assert state.runtime["master"].trade is None
    assert "master" not in state.strategy_open_positions


def test_daily_reset_clears_stale_open_position_for_closed():
    """A closed strategy (position gone) with a stale strategy_open_positions
    entry gets it popped by the daily reset (spec §6 lifecycle)."""
    state = type("S", (), {})()
    state.strategies = {"master": Strategy(name="master", direction="bull_put", conditions=[])}
    state.positions = []   # closed
    state.executions = []
    state.expiration = "20260821"
    cd = _cand().to_dict()
    state.runtime = {"master": RuntimeState(entered=True, done=True)}
    state.runtime["master"].trade = {"candidate": cd, "credit": 0.30,
                                     "high_water_mult": 0.0, "low_water_mult": 0.0}
    state.strategy_open_positions = {"master": cd}   # stale map entry
    _daily_reset(state)
    assert state.runtime["master"].entered is False
    assert state.runtime["master"].trade is None
    assert "master" not in state.strategy_open_positions


@pytest.mark.asyncio
async def test_eval_loop_child_enters_once_eligible(monkeypatch):
    import asyncio
    from datetime import date
    from spx_trade_desk.strategy.engine import strategy_evaluation_loop, StrategyEval, Candidate
    from spx_trade_desk.strategy.models import TriggerSpec, RuntimeState

    state = type("S", (), {})()
    state.connected = True
    state.positions_complete = True     # IB's account download is done: entries may place
    state.account_summary = {"ExcessLiquidity": 100000.0}
    state.expirations = [date.today().strftime("%Y%m%d")]
    state.strategy_open_positions = {}
    state.strategy_candidates = {}   # the loop writes candidates here each cadence
    state.strategy_log = []
    state.auto_trade_kill_switch = False
    state.runtime = {}
    state.vix = 20.0
    state.spx_price = 5200.0
    state.chain_quotes_cache = {"strikes": []}

    parent = Strategy(name="master", direction="bull_put", conditions=[], armed=True, auto_execute=True,
                      run_days=[date.today().weekday()], short_day_enabled=True, run_on_fomc=True, run_on_nfp=True)
    child = Strategy(name="child", direction="bull_put", conditions=[], armed=True, auto_execute=True,
                     parent_name="master",
                     subsequent_triggers=[TriggerSpec(kind="parent_exit_reason", params={"reason": "stop_loss"})],
                     run_days=[date.today().weekday()], short_day_enabled=True, run_on_fomc=True, run_on_nfp=True)
    state.strategies = {"master": parent, "child": child}

    # Parent has traded and CLOSED (flat) this cycle; the stop-loss trigger fired.
    # Full candidate dict so the flat-parent gate can rebuild Candidate.
    state.runtime["master"] = RuntimeState(entered=True, done=True)
    state.runtime["master"].trade = {"candidate": {"direction": "bull_put", "short_strike": 5100.0,
                                                   "long_strike": 5000.0, "width_points": 100.0,
                                                   "margin": 10000.0, "credit_bid": 0.2, "credit_ask": 0.4,
                                                   "credit_mid": 0.30, "short_delta": 0.3, "long_delta": 0.1,
                                                   "atm_iv": 18.0},
                                     "credit": 0.30, "high_water_mult": 0.0, "low_water_mult": 0.0,
                                     "close_reason": "stop_loss"}
    state.runtime["child"] = RuntimeState()

    placed = []
    cand = Candidate(direction="bull_put", short_strike=5100.0, long_strike=5000.0, width_points=100.0,
                     margin=10000.0, credit_bid=0.2, credit_ask=0.4, credit_mid=0.30,
                     short_delta=0.3, long_delta=0.1, atm_iv=18.0)
    async def fake_place(ib, s, strat, candidate, qty=1):
        placed.append(strat.name)
        return {"type": "order_status", "data": {"status": "Filled"}}
    def fake_eval(strategy, s, now=None, candidates=None):
        return StrategyEval(status="ready", candidates=[cand])
    async def fake_bcast(message):
        pass
    monkeypatch.setattr("spx_trade_desk.strategy.engine.place_strategy_entry", fake_place)
    monkeypatch.setattr("spx_trade_desk.strategy.engine.evaluate_conditions", fake_eval)

    # The master must NOT enter (already done/entered); the child must NOT be
    # double-entered after entry (one-shot). Each arm/child gate enforced in-loop.
    # We run two cadences: first builds candidates, only the child places.
    # To prove one-shot, we manually mark the child entered after the first run
    # is prevented by the loop guard itself — assert only one placement.

    # First, suppress _strategy_should_run_today so gate is a no-op:
    monkeypatch.setattr("spx_trade_desk.strategy.engine._strategy_should_run_today", lambda strat, s, today=None: True)
    monkeypatch.setattr("spx_trade_desk.strategy.engine._daily_reset", lambda s: None)

    task = asyncio.create_task(strategy_evaluation_loop(None, state, fake_bcast))
    await asyncio.sleep(3.5)
    await asyncio.sleep(3.5)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass

    assert placed == ["child"]   # only the eligible child placed; parent skipped; child once


# ---------------------------------------------------------------------------
# _sort_candidate_views — best-first ranking of candidate-view dicts.
# Order: highest total_credit, then fewer spreads (size asc), then lower
# total_margin (more efficient margin use for equal credit + size).
# ---------------------------------------------------------------------------

def _cand_view(**kw):
    base = {"direction": "bull_put", "short_strike": 5100.0, "long_strike": 5000.0,
            "width_points": 100.0, "margin": 10000.0, "credit_bid": 0.2,
            "credit_ask": 0.4, "credit_mid": 0.30, "short_delta": 0.3,
            "long_delta": 0.1, "atm_iv": 18.0, "size": 1,
            "total_margin": 10000.0, "total_credit": 0.30}
    base.update(kw)
    return base


def test_sort_candidate_views_prefers_highest_total_credit():
    from spx_trade_desk.strategy.engine import _sort_candidate_views
    worse = _cand_view(total_credit=1.2, size=1)
    best = _cand_view(total_credit=2.0, size=1)
    out = _sort_candidate_views([worse, best])
    assert out[0]["total_credit"] == 2.0
    assert out[1]["total_credit"] == 1.2


def test_sort_candidate_views_tie_fewer_spreads_first():
    from spx_trade_desk.strategy.engine import _sort_candidate_views
    big = _cand_view(total_credit=2.0, size=3, total_margin=30000.0)
    small = _cand_view(total_credit=2.0, size=1, total_margin=10000.0)
    out = _sort_candidate_views([big, small])
    assert out[0]["size"] == 1
    assert out[1]["size"] == 3


def test_sort_candidate_views_tie_lower_margin_first():
    from spx_trade_desk.strategy.engine import _sort_candidate_views
    high = _cand_view(total_credit=2.0, size=2, total_margin=24000.0)
    low = _cand_view(total_credit=2.0, size=2, total_margin=16000.0)
    out = _sort_candidate_views([high, low])
    assert out[0]["total_margin"] == 16000.0
    assert out[1]["total_margin"] == 24000.0


def _rows_put():
    return {"strikes": [
        {"strike": 5100, "put_bid": 1.0, "put_ask": 1.4, "put_delta": -0.20,
         "call_bid": 9.0, "call_ask": 9.6, "call_delta": 0.60, "call_iv": 20.0, "put_iv": 21.0},
        {"strike": 5200, "put_bid": 3.0, "put_ask": 3.4, "put_delta": -0.30,
         "call_bid": 4.0, "call_ask": 4.6, "call_delta": 0.30, "call_iv": 18.0, "put_iv": 19.0},
        {"strike": 5300, "put_bid": 6.0, "put_ask": 6.6, "put_delta": -0.80,
         "call_bid": 2.0, "call_ask": 2.6, "call_delta": 0.10, "call_iv": 22.0, "put_iv": 23.0},
    ], "spot_price": 5200.0}


def test_build_candidate_views_size_and_sort():
    from spx_trade_desk.strategy.engine import build_candidate_views
    strat = Strategy(name="bp", direction="bull_put", budget=10000, conditions=[
        Condition(kind="short_delta", params={"min": 0.1, "max": 0.4}),
        Condition(kind="spread_width", params={"min": 50, "max": 200}),
    ])
    state = type("S", (), {"chain_quotes_cache": _rows_put(),
                           "account_summary": {"ExcessLiquidity": 50000.0}})()
    views = build_candidate_views(strat, state)
    assert views, "expected at least one candidate"
    assert all("size" in v and "total_credit" in v and "total_margin" in v for v in views)
    # best-first: total_credit non-increasing
    credits = [v["total_credit"] for v in views]
    assert all(credits[i] >= credits[i + 1] for i in range(len(credits) - 1))
    # sized views: total_credit = credit_mid * size
    for v in views:
        assert v["total_credit"] == round((v["credit_mid"] or 0) * v["size"], 4)


def _bull_put():
    return Strategy(name="bp", direction="bull_put", conditions=[
        Condition(kind="short_delta", params={"min": 0.05, "max": 0.35}),
        Condition(kind="spread_width", params={"min": 50, "max": 150}),
    ])


def _pairs(rows):
    state = type("S", (), {"chain_quotes_cache": rows, "account_summary": {}})()
    return {(c.short_strike, c.long_strike) for c in generate_candidates(_bull_put(), state)}


def test_fresh_or_missing_quote_age_is_kept():
    rows = _rows()
    rows["strikes"][2]["put_age_s"] = 5.0
    assert _pairs(rows) == {(5300, 5200), (5200, 5100)}


def test_stale_short_leg_is_skipped():
    rows = _rows()
    rows["strikes"][2]["put_age_s"] = 500.0          # 5300 put quote is old
    assert _pairs(rows) == {(5200, 5100)}


def test_stale_long_leg_is_skipped():
    rows = _rows()
    rows["strikes"][1]["put_age_s"] = 500.0          # 5200 put is a short and a long leg
    assert _pairs(rows) == set()


def test_a_frozen_cache_ages_with_wall_time_since_it_was_built():
    import time
    rows = _rows()
    rows["strikes"][2]["put_age_s"] = 5.0
    rows["strikes"][1]["put_age_s"] = 5.0
    rows["built_mono"] = time.monotonic() - 400.0      # published 400 s ago, never refreshed
    assert _pairs(rows) == set()


def test_a_just_built_cache_keeps_its_published_ages():
    import time
    rows = _rows()
    rows["strikes"][2]["put_age_s"] = 5.0
    rows["built_mono"] = time.monotonic() - 2.0
    assert _pairs(rows) == {(5300, 5200), (5200, 5100)}


def test_a_cache_without_built_mono_adds_no_age():
    rows = _rows()
    rows["strikes"][2]["put_age_s"] = 170.0
    assert "built_mono" not in rows
    assert _pairs(rows) == {(5300, 5200), (5200, 5100)}


def test_fresh_adds_the_cache_age_to_the_side_age():
    from spx_trade_desk.strategy.engine import _fresh
    row = {"strike": 5300, "put_age_s": 100.0}
    assert _fresh(row, "P", max_age=180.0)
    assert _fresh(row, "P", max_age=180.0, extra_age=79.0)
    assert not _fresh(row, "P", max_age=180.0, extra_age=81.0)
    assert _fresh({"strike": 5300}, "P", max_age=180.0, extra_age=500.0)   # no age: unknown = fresh


# ---- short_distance (VIX1D-implied distance of the short strike) ----

def _dist_state(vix1d=15.0, tick_age=0.0, spot=5200.0):
    import time as _t
    rows = {"strikes": [
        {"strike": 5000, "put_bid": 0.10, "put_ask": 0.20, "put_delta": -0.02},
        {"strike": 5050, "put_bid": 0.40, "put_ask": 0.60, "put_delta": -0.06},
        {"strike": 5100, "put_bid": 1.40, "put_ask": 1.60, "put_delta": -0.12},
        {"strike": 5150, "put_bid": 4.40, "put_ask": 4.80, "put_delta": -0.25},
    ], "spot_price": spot}

    class Stream:
        pass
    stream = Stream()
    stream.last = vix1d
    stream.last_tick_mono = _t.monotonic() - tick_age

    class S:
        pass
    s = S()
    s.chain_quotes_cache = rows
    s.spx_price = spot
    s.vix = 15.0
    s.price_history = []
    s.account_summary = {}
    s.vix1d_stream = stream
    return s


def _dist_strat(params):
    return Strategy(name="DistTest", direction="bull_put", conditions=[
        Condition(kind="spread_width", params={"min": 50, "max": 50}),
        Condition(kind="short_distance", params=params),
    ])


def test_short_distance_blocks_when_vix1d_stale():
    import datetime as dt
    now = dt.datetime(2030, 3, 12, 13, 0)
    strat = _dist_strat({"min_sd": 1.0, "max_sd": None, "min_points": None})
    ev = evaluate_conditions(strat, _dist_state(tick_age=500.0), now=now)
    assert ev.status == "blocked"
    assert ev.blocker == "vix1d_stale"
    ev = evaluate_conditions(strat, _dist_state(vix1d=None), now=now)
    assert ev.blocker == "vix1d_stale"


def test_short_distance_filters_candidates():
    import datetime as dt
    from spx_trade_desk.strategy.distance import distance_sd, passes_distance
    from spx_trade_desk.sim.clock import minutes_to_close
    now = dt.datetime(2030, 3, 12, 13, 0)
    params = {"min_sd": 5.0, "max_sd": None, "min_points": 100}
    strat = _dist_strat(params)
    ev = evaluate_conditions(strat, _dist_state(), now=now)
    assert ev.status == "ready"
    tau = minutes_to_close(now)
    expected = {k for k in (5150.0, 5100.0, 5050.0)
                if passes_distance(distance_sd(5200.0, k, 15.0, tau), 5200.0 - k, params)}
    assert expected == {5100.0, 5050.0}
    assert {c.short_strike for c in ev.candidates} == expected
    assert ev.candidates[0].short_strike == 5100.0          # richest passing credit first
    for c in ev.candidates:
        assert c.distance_sd == pytest.approx(distance_sd(5200.0, c.short_strike, 15.0, tau))
        assert c.to_dict()["distance_sd"] == c.distance_sd
    # a points floor alone drops the 100-point short too
    ev = evaluate_conditions(_dist_strat({"min_sd": None, "max_sd": None, "min_points": 120}),
                             _dist_state(), now=now)
    assert [c.short_strike for c in ev.candidates] == [5050.0]
    # nothing passes -> the usual no-candidate blocker
    ev = evaluate_conditions(_dist_strat({"min_sd": 50.0, "max_sd": None, "min_points": None}),
                             _dist_state(), now=now)
    assert ev.blocker == "no_candidate_pass"


def test_no_short_distance_unchanged():
    import datetime as dt
    now = dt.datetime(2030, 3, 12, 13, 0)
    strat = Strategy(name="DistTest", direction="bull_put", conditions=[
        Condition(kind="spread_width", params={"min": 50, "max": 50}),
    ])
    st = _dist_state(tick_age=500.0)          # a stale VIX1D does not matter without the condition
    ev = evaluate_conditions(strat, st, now=now)
    assert ev.status == "ready"
    assert [c.short_strike for c in ev.candidates] == [5150.0, 5100.0, 5050.0]
    assert [c.short_strike for c in generate_candidates(strat, st)] == [5150.0, 5100.0, 5050.0]


# ---------------------------------------------------------------------------
# Live take profit: the sim's mark rule and every spread held (piece 2, task 8)
# ---------------------------------------------------------------------------

def test_tp_pct_waits_for_mark():
    from spx_trade_desk.strategy.engine import tp_should_close
    tp = TakeProfit(mode="pct_credit", value=0.5)
    assert tp_should_close(tp, 0.30, 0.20, 5.0) is False      # $5 of P&L no longer fires it
    assert tp_should_close(tp, 0.30, 0.15, 5.0) is True
    assert tp_should_close(tp, 0.30, None, 500.0) is False     # no mark, no close


def test_tp_dollar_compares_dollars():
    from spx_trade_desk.strategy.engine import tp_should_close
    tp = TakeProfit(mode="dollar", value=100.0)
    assert tp_should_close(tp, 0.30, 0.0, 99.0) is False
    assert tp_should_close(tp, 0.30, 0.0, 100.0) is True


def test_tp_credit_price_compares_the_mark():
    from spx_trade_desk.strategy.engine import tp_should_close
    tp = TakeProfit(mode="credit_price", value=0.10)
    assert tp_should_close(tp, 0.30, 0.11, 1000.0) is False
    assert tp_should_close(tp, 0.30, 0.10, 0.0) is True
    assert tp_should_close(tp, 0.30, None, 1000.0) is False


def _tp_bull_put_state(app_state, short_mid_quotes, long_mid_quotes):
    app_state.expiration = "20300321"
    (sb, sa), (lb, la) = short_mid_quotes, long_mid_quotes
    app_state.chain_quotes_cache = {"strikes": [
        {"strike": 5000.0, "put_bid": sb, "put_ask": sa},
        {"strike": 4990.0, "put_bid": lb, "put_ask": la},
    ]}
    return Candidate(direction="bull_put", short_strike=5000.0, long_strike=4990.0, width_points=10.0,
                     margin=1000.0, credit_bid=0.25, credit_ask=0.35, credit_mid=0.30,
                     short_delta=-0.05, long_delta=-0.03, atm_iv=15.0)


def _tp_positions(n):
    return [{"contract": {"strike": 5000.0, "right": "P"}, "position": -n, "unrealizedPNL": 10.0},
            {"contract": {"strike": 4990.0, "right": "P"}, "position": n, "unrealizedPNL": -2.0}]


@pytest.mark.asyncio
async def test_tp_pct_does_not_close_on_dollar_pnl_alone(monkeypatch, mock_ib, app_state):
    # mark 0.25 - 0.05 = 0.20 > 0.5 x 0.30, though the old rule ($8 >= 0.15) fired here
    cand = _tp_bull_put_state(app_state, (0.24, 0.26), (0.04, 0.06))
    placed = []
    async def fake_place(ib, state, payload, ws=None, refresh_fn=None):
        placed.append(payload)
        return {"data": {"status": "Submitted"}}
    monkeypatch.setattr("spx_trade_desk.ib.orders.handle_place_order", fake_place)
    tp = TakeProfit(mode="pct_credit", value=0.5)
    closed = await maybe_flatten_at_take_profit(mock_ib, app_state, cand, _tp_positions(1), tp,
                                                qty=1, fill_credit=0.30)
    assert closed is False and placed == []


@pytest.mark.asyncio
async def test_tp_closes_all_spreads_held(monkeypatch, mock_ib, app_state):
    from spx_trade_desk.strategy.engine import _spreads_held
    # mark 0.11 - 0.01 = 0.10 <= 0.5 x 0.30
    cand = _tp_bull_put_state(app_state, (0.10, 0.12), (0.00, 0.02))
    positions = _tp_positions(3)
    captured = {}
    async def fake_place(ib, state, payload, ws=None, refresh_fn=None):
        captured.update(payload)
        return {"data": {"status": "Submitted"}}
    monkeypatch.setattr("spx_trade_desk.ib.orders.handle_place_order", fake_place)
    tp = TakeProfit(mode="pct_credit", value=0.5)
    qty = _spreads_held(positions, {"qty": 1})
    closed = await maybe_flatten_at_take_profit(mock_ib, app_state, cand, positions, tp,
                                                qty=qty, fill_credit=0.30)
    assert closed is True
    assert captured["comboQuantity"] == 3
    assert all(leg["qty"] == 1 for leg in captured["legs"])   # per-combo ratio stays 1
    assert len(mock_ib.get_placed_orders()) == 0


@pytest.mark.asyncio
async def test_take_profit_loop_uses_fill_credit_and_spreads_held(monkeypatch, mock_ib, app_state):
    """The loop passes the refreshed fill credit and every spread held."""
    import spx_trade_desk.strategy.engine as eng
    from spx_trade_desk.strategy.models import ExitRules
    # mark 0.18 - 0.01 = 0.17: above 0.5 x 0.30 (entry mid), at or below 0.5 x 0.36 (fills)
    cand = _tp_bull_put_state(app_state, (0.17, 0.19), (0.00, 0.02))
    app_state.connected = True
    strat = Strategy(name="WaveTest", direction="bull_put", conditions=[],
                     exit_rules=ExitRules(take_profit=TakeProfit(mode="pct_credit", value=0.5)))
    app_state.strategies = {"WaveTest": strat}
    app_state.strategy_open_positions = {"WaveTest": cand.to_dict()}
    app_state.positions = _tp_positions(2)
    # fills: short sold at 0.40, long bought at 0.04 -> fill credit 0.36
    app_state.executions = [
        {"strike": 5000.0, "right": "P", "side": "SLD", "price": 0.40, "orderId": 1},
        {"strike": 4990.0, "right": "P", "side": "BOT", "price": 0.04, "orderId": 1},
    ]
    rt = eng.get_runtime(app_state, "WaveTest")
    rt.trade = {"candidate": cand.to_dict(), "credit": 0.30, "qty": 2}
    captured = {}
    async def fake_place(ib, state, payload, ws=None, refresh_fn=None):
        captured.update(payload)
        return {"data": {"status": "Submitted"}}
    monkeypatch.setattr("spx_trade_desk.ib.orders.handle_place_order", fake_place)
    calls = {"n": 0}
    async def fake_sleep(_s):
        calls["n"] += 1
        if calls["n"] > 1:
            raise asyncio.CancelledError
    monkeypatch.setattr(eng.asyncio, "sleep", fake_sleep)
    events = []
    async def bc(msg):
        events.append(msg)
    await eng.take_profit_loop(mock_ib, app_state, bc)
    assert captured.get("comboQuantity") == 2
    assert rt.trade["close_reason"] == "take_profit"
    assert "WaveTest" not in app_state.strategy_open_positions


async def _run_tp_loop_once(monkeypatch, mock_ib, app_state, cand, positions, trade, executions=(),
                            tp=None, done=False):
    """One pass of take_profit_loop over a WaveTest strategy; returns (payloads, runtime)."""
    import spx_trade_desk.strategy.engine as eng
    from spx_trade_desk.strategy.models import ExitRules
    app_state.connected = True
    strat = Strategy(name="WaveTest", direction="bull_put", conditions=[],
                     exit_rules=ExitRules(take_profit=tp or TakeProfit(mode="pct_credit", value=0.5)))
    app_state.strategies = {"WaveTest": strat}
    app_state.strategy_open_positions = {"WaveTest": cand.to_dict()}
    app_state.positions = positions
    app_state.executions = list(executions)
    rt = eng.get_runtime(app_state, "WaveTest")
    rt.trade = trade
    rt.done = done
    placed = []
    async def fake_place(ib, state, payload, ws=None, refresh_fn=None):
        placed.append(payload)
        return {"data": {"status": "Submitted"}}
    monkeypatch.setattr("spx_trade_desk.ib.orders.handle_place_order", fake_place)
    calls = {"n": 0}
    async def fake_sleep(_s):
        calls["n"] += 1
        if calls["n"] > 1:
            raise asyncio.CancelledError
    monkeypatch.setattr(eng.asyncio, "sleep", fake_sleep)
    async def bc(msg):
        pass
    await eng.take_profit_loop(mock_ib, app_state, bc)
    return placed, rt


@pytest.mark.asyncio
async def test_tp_stale_leg_quote_does_not_close(monkeypatch, mock_ib, app_state):
    from spx_trade_desk.core.config import CHAIN_QUOTE_MAX_AGE_S
    # the fresh-looking mark 0.10 <= 0.15 would fire, but the long leg's quote is stale
    cand = _tp_bull_put_state(app_state, (0.10, 0.12), (0.00, 0.02))
    app_state.chain_quotes_cache["strikes"][1]["put_age_s"] = CHAIN_QUOTE_MAX_AGE_S + 1.0
    placed, rt = await _run_tp_loop_once(monkeypatch, mock_ib, app_state, cand, _tp_positions(1),
                                         {"candidate": cand.to_dict(), "credit": 0.30, "qty": 1})
    assert placed == []
    assert rt.done is False and rt.trade.get("close_reason") is None
    assert "WaveTest" in app_state.strategy_open_positions


@pytest.mark.asyncio
async def test_tp_closes_only_the_spreads_the_strategy_opened(monkeypatch, mock_ib, app_state):
    cand = _tp_bull_put_state(app_state, (0.10, 0.12), (0.00, 0.02))   # mark 0.10
    placed, _ = await _run_tp_loop_once(monkeypatch, mock_ib, app_state, cand, _tp_positions(5),
                                        {"candidate": cand.to_dict(), "credit": 0.30, "qty": 3})
    assert [p["comboQuantity"] for p in placed] == [3]


@pytest.mark.asyncio
async def test_tp_closes_nothing_when_the_opened_size_is_unknown(monkeypatch, mock_ib, app_state):
    """Without the trade's size no lot at the strikes can be told to be the strategy's."""
    cand = _tp_bull_put_state(app_state, (0.10, 0.12), (0.00, 0.02))
    placed, _ = await _run_tp_loop_once(monkeypatch, mock_ib, app_state, cand, _tp_positions(5),
                                        {"candidate": cand.to_dict(), "credit": 0.30, "qty": None})
    assert placed == []


@pytest.mark.asyncio
async def test_tp_never_closes_hand_lots_once_the_strategy_is_flat(monkeypatch, mock_ib, app_state):
    """3 spreads held by hand before a 1-lot entry whose stop filled: only the hand lots are
    left at the strikes, so a mark below the target closes nothing."""
    cand = _tp_bull_put_state(app_state, (0.10, 0.12), (0.00, 0.02))   # mark 0.10 <= 0.15
    trade = {"candidate": cand.to_dict(), "credit": 0.30, "qty": 1,
             "leg_baseline": {"5000.0P": -3.0, "4990.0P": 3.0}}
    placed, rt = await _run_tp_loop_once(monkeypatch, mock_ib, app_state, cand, _tp_positions(3),
                                         trade)
    assert placed == []
    assert rt.trade.get("close_reason") is None


@pytest.mark.asyncio
async def test_tp_closes_only_the_strategys_own_remaining_spreads(monkeypatch, mock_ib, app_state):
    """3 hand spreads before a 2-lot entry whose stop filled 1: 4 at the strikes, 1 the
    strategy's, so the close is for 1 (never min(4, 2))."""
    cand = _tp_bull_put_state(app_state, (0.10, 0.12), (0.00, 0.02))
    trade = {"candidate": cand.to_dict(), "credit": 0.30, "qty": 2,
             "leg_baseline": {"5000.0P": -3.0, "4990.0P": 3.0}}
    placed, _ = await _run_tp_loop_once(monkeypatch, mock_ib, app_state, cand, _tp_positions(4),
                                        trade)
    assert [p["comboQuantity"] for p in placed] == [1]


@pytest.mark.asyncio
@pytest.mark.parametrize("closed", ["close_reason", "done"])
async def test_tp_skips_a_trade_that_already_closed(monkeypatch, mock_ib, app_state, closed):
    cand = _tp_bull_put_state(app_state, (0.10, 0.12), (0.00, 0.02))
    trade = {"candidate": cand.to_dict(), "credit": 0.30, "qty": 1,
             "close_reason": "stop_loss" if closed == "close_reason" else None}
    placed, _ = await _run_tp_loop_once(monkeypatch, mock_ib, app_state, cand, _tp_positions(1),
                                        trade, done=closed == "done")
    assert placed == []


@pytest.mark.asyncio
@pytest.mark.parametrize("value,fires", [(20.0, False), (10.0, True)])
async def test_tp_dollar_uses_the_strategys_own_spreads_not_hand_lots_pnl(monkeypatch, mock_ib,
                                                                          app_state, value, fires):
    """Dollar mode: (fill credit - mark) x 100 x the strategy's spreads, here (0.30 - 0.19) x
    100 x 1 = $11. The $500 of unrealized P&L on the hand lots at the strikes never counts."""
    cand = _tp_bull_put_state(app_state, (0.19, 0.21), (0.00, 0.02))   # mark 0.20 - 0.01 = 0.19
    positions = [{"contract": {"strike": 5000.0, "right": "P"}, "position": -3, "unrealizedPNL": 500.0},
                 {"contract": {"strike": 4990.0, "right": "P"}, "position": 3, "unrealizedPNL": 0.0}]
    trade = {"candidate": cand.to_dict(), "credit": 0.30, "qty": 1,
             "leg_baseline": {"5000.0P": -2.0, "4990.0P": 2.0}}
    placed, _ = await _run_tp_loop_once(monkeypatch, mock_ib, app_state, cand, positions, trade,
                                        tp=TakeProfit(mode="dollar", value=value))
    assert [p["comboQuantity"] for p in placed] == ([1] if fires else [])


@pytest.mark.asyncio
async def test_tp_negative_refreshed_credit_falls_back_to_entry_mid(monkeypatch, mock_ib, app_state):
    # mismatched fills: short sold at 0.02, long bought at 0.10 -> refreshed credit -0.08;
    # with the entry mid 0.30 the mark 0.14 <= 0.15 closes
    cand = _tp_bull_put_state(app_state, (0.14, 0.16), (0.00, 0.02))
    execs = [{"strike": 5000.0, "right": "P", "side": "SLD", "price": 0.02, "orderId": 1},
             {"strike": 4990.0, "right": "P", "side": "BOT", "price": 0.10, "orderId": 1}]
    trade = {"candidate": cand.to_dict(), "credit": 0.30, "qty": 1}
    placed, rt = await _run_tp_loop_once(monkeypatch, mock_ib, app_state, cand, _tp_positions(1),
                                         trade, executions=execs)
    assert trade["credit"] < 0
    assert len(placed) == 1 and rt.trade["close_reason"] == "take_profit"


def test_tp_usable_credit():
    from spx_trade_desk.strategy.engine import _usable_credit
    cand = Candidate(direction="bull_put", short_strike=5000.0, long_strike=4990.0, width_points=10.0,
                     margin=1000.0, credit_bid=0.25, credit_ask=0.35, credit_mid=0.30,
                     short_delta=-0.05, long_delta=-0.03, atm_iv=15.0)
    assert _usable_credit(0.36, cand) == 0.36
    assert _usable_credit(-0.08, cand) == 0.30
    assert _usable_credit(0.0, cand) == 0.30
    assert _usable_credit(None, cand) == 0.30


# ---------------------------------------------------------------------------
# Working entry orders: an unfilled entry waits ENTRY_FILL_TIMEOUT_S, is then
# cancelled and the strategy rescans. A fake monotonic clock is passed in; place
# and cancel are monkeypatched, so nothing reaches IB.
# ---------------------------------------------------------------------------

class _FakeHandle:
    """Order handle stand-in: the two attributes the pending check reads."""
    def __init__(self, status="Submitted", filled=0.0):
        self.status = status
        self.filled = filled


def _wcand(short=5100.0, long=5090.0, mid=0.40):
    return Candidate(direction="bull_put", short_strike=short, long_strike=long, width_points=10.0,
                     margin=1000.0, credit_bid=mid - 0.05, credit_ask=mid + 0.05, credit_mid=mid,
                     short_delta=-0.10, long_delta=-0.07, atm_iv=15.0)


def _legs(cand, n):
    """Positions for ``n`` spreads of a bull put (short leg negative, as IB reports)."""
    return [{"contract": {"strike": cand.short_strike, "right": "P"}, "position": -n},
            {"contract": {"strike": cand.long_strike, "right": "P"}, "position": n}]


def _confirming_ib_class():
    from tests.conftest import MockIBClient

    class _ConfirmingIB(MockIBClient):
        """MockIBClient whose order modifies IB confirms with an orderStatus carrying the new
        size (``remaining``), as TWS does; ``confirm_modifies=False`` models a rejected modify."""
        confirm_modifies = True

        def place_order(self, contract, order, order_id=None):
            modify = order_id is not None and order_id in self.orders
            h = super().place_order(contract, order, order_id)
            if modify and self.confirm_modifies:
                self._apply_status(h, h.status,
                                   remaining=float(order.totalQuantity) - float(h.filled or 0))
            return h
    return _ConfirmingIB


_ConfirmingIB = _confirming_ib_class()


class _WorkingRig:
    """One auto-execute strategy, a scripted best candidate, recorded placements/cancels."""
    T0 = 1000.0

    def __init__(self, monkeypatch, app_state, *, budget=None, conditions=None,
                 place_status="Submitted", order_id=501, register_handle=True, bracket=False):
        import spx_trade_desk.strategy.engine as eng
        self.ib = _ConfirmingIB(connected=True, fill_immediately=False)
        self.state = app_state
        self.state.connected = True
        self.state.account_summary = {"ExcessLiquidity": 100000.0}
        self.state.positions = []
        self.state.active_trades = {}
        self.strat = Strategy(name="WaveTest", direction="bull_put", conditions=conditions or [],
                              armed=True, auto_execute=True, budget=budget)
        self.state.strategies = {"WaveTest": self.strat}
        self.best = _wcand()
        self.placed, self.cancelled, self.events = [], [], []
        self.place_status = place_status
        self.next_order_id = order_id
        self.register_handle = register_handle
        self.handles = {}

        async def fake_place(ib, state, strategy, candidate, qty=1):
            self.placed.append((candidate.short_strike, qty))
            if self.place_status == "Error":
                return {"type": "order_status", "data": {"status": "Error", "message": "rejected"}}
            oid = self.next_order_id
            self.next_order_id += 1
            state.strategy_open_positions[strategy.name] = candidate.to_dict()
            if bracket:                         # a real parent + STP LMT child on the mock
                return self._place_bracket(qty)
            if self.register_handle:
                h = _FakeHandle(self.place_status, float(qty) if self.place_status == "Filled" else 0.0)
                self.handles[oid] = h
                state.active_trades[oid] = h
            return {"type": "order_status",
                    "data": {"status": self.place_status, "orderId": oid, "stopOrderId": oid + 1}}

        async def fake_cancel(ib, state, order_id, refresh_fn=None):
            self.cancelled.append(order_id)         # IB has not confirmed yet
            return {"type": "order_status", "data": {"status": "PendingCancel", "orderId": order_id}}

        def fake_eval(strategy, state, now=None, candidates=None):
            return eng.StrategyEval(status="ready", candidates=[self.best])

        async def bcast(msg):
            self.events.append(msg)

        self.bcast = bcast
        monkeypatch.setattr("spx_trade_desk.strategy.engine.place_strategy_entry", fake_place)
        monkeypatch.setattr("spx_trade_desk.ib.orders.handle_cancel_order", fake_cancel)
        monkeypatch.setattr("spx_trade_desk.strategy.engine.evaluate_conditions", fake_eval)
        monkeypatch.setattr("spx_trade_desk.strategy.engine._strategy_should_run_today",
                            lambda strat, s, today=None: True)

    def _place_bracket(self, qty):
        from ibapi.contract import Contract
        from ibapi.order import Order
        bag, close_bag = Contract(), Contract()
        bag.symbol = close_bag.symbol = "SPX"
        bag.secType = close_bag.secType = "BAG"
        parent = Order()
        parent.orderType, parent.action, parent.totalQuantity = "LMT", "BUY", qty
        parent.lmtPrice, parent.transmit = -0.40, False
        ph = self.ib.place_order(bag, parent)
        stop = Order()
        stop.orderType, stop.action, stop.totalQuantity = "STP LMT", "SELL", qty
        stop.auxPrice, stop.lmtPrice = 1.60, 2.10
        stop.parentId, stop.transmit, stop.tif = parent.orderId, True, "DAY"
        sh = self.ib.place_order(close_bag, stop)
        self.state.active_trades[parent.orderId] = ph
        self.state.active_trades[stop.orderId] = sh
        self.parent, self.stop = ph, sh
        return {"type": "order_status",
                "data": {"status": "Submitted", "orderId": parent.orderId, "stopOrderId": stop.orderId}}

    @property
    def rt(self):
        from spx_trade_desk.strategy.engine import get_runtime
        return get_runtime(self.state, "WaveTest")

    async def tick(self, at, now=None, refresh=True):
        """One evaluation cadence. ``refresh`` models a complete position refresh (after IB's
        account download) since the last tick; False re-reads the same snapshot."""
        import datetime as dt
        from spx_trade_desk.strategy.engine import evaluate_strategy_tick
        if refresh:
            self.state.positions_seq += 1
            self.state.positions_complete = True
        now = now or dt.datetime(2030, 1, 2, 10, 30)
        await evaluate_strategy_tick(self.ib, self.state, "WaveTest", self.strat, self.bcast,
                                     now_mono=self.T0 + at, now=now)


@pytest.mark.asyncio
async def test_unfilled_entry_is_not_a_manual_close(monkeypatch, app_state):
    rig = _WorkingRig(monkeypatch, app_state)
    await rig.tick(0)
    assert rig.placed == [(5100.0, 1)]
    for at in (3, 6, 9):                  # no legs for three ticks
        await rig.tick(at)
    rt = rig.rt
    assert rt.done is False
    assert rt.trade is None               # no trade, so no close reason
    assert rt.pending is not None and rt.pending["order_id"] == 501
    assert rig.placed == [(5100.0, 1)]    # no second order while the first works
    assert rig.cancelled == []


@pytest.mark.asyncio
async def test_unfilled_entry_cancelled_after_120s_and_rescans(monkeypatch, app_state):
    from spx_trade_desk.strategy.engine import ENTRY_FILL_TIMEOUT_S
    assert ENTRY_FILL_TIMEOUT_S == 120
    rig = _WorkingRig(monkeypatch, app_state)
    await rig.tick(0)
    await rig.tick(119)
    assert rig.cancelled == [] and rig.rt.pending is not None
    await rig.tick(121)
    assert rig.cancelled == [501]
    assert rig.rt.pending is not None and rig.rt.pending["cancel_sent"] is True
    await rig.tick(124)                   # not confirmed yet: no second cancel, still pending
    assert rig.cancelled == [501] and rig.rt.pending is not None
    rig.handles[501].status = "Cancelled" # IB confirms
    rig.best = _wcand(short=5095.0, long=5085.0, mid=0.45)
    await rig.tick(127)
    assert rig.rt.pending is None
    assert rig.rt.entered is False and rig.rt.done is False
    assert "WaveTest" not in rig.state.strategy_open_positions
    assert rig.placed == [(5100.0, 1)]
    await rig.tick(130)                   # rescans: the current best candidate, not the old one
    assert rig.placed == [(5100.0, 1), (5095.0, 1)]
    assert rig.rt.pending["order_id"] == 502


@pytest.mark.asyncio
async def test_fill_promotes_pending_to_trade(monkeypatch, app_state):
    # No handle for the order: the fill is read from the leg positions.
    rig = _WorkingRig(monkeypatch, app_state, budget=2000.0, register_handle=False)
    await rig.tick(0)
    assert rig.placed == [(5100.0, 2)] and rig.rt.trade is None
    rig.state.positions = _legs(rig.best, 2)
    await rig.tick(3)
    rt = rig.rt
    assert rt.pending is None and rt.entered is True
    assert rt.trade["qty"] == 2
    assert rt.trade["stop_order_id"] == 502
    assert rt.trade["candidate"]["short_strike"] == 5100.0
    assert rig.cancelled == []
    await rig.tick(6)                     # held: not a close
    assert rt.done is False and rt.trade["close_reason"] is None
    assert any(m["data"].get("event") == "auto_entry" for m in rig.events)


@pytest.mark.asyncio
async def test_partial_fill_cancels_rest(monkeypatch, app_state):
    """A partial fill keeps working until the timeout; then the rest is cancelled and the
    trade is the filled spreads."""
    rig = _WorkingRig(monkeypatch, app_state, budget=3000.0)
    await rig.tick(0)
    assert rig.placed == [(5100.0, 3)]
    rig.state.positions = _legs(rig.best, 2)
    rig.handles[501].filled = 2.0
    for at in (3, 60, 119):
        await rig.tick(at)
    assert rig.cancelled == [] and rig.rt.pending is not None and rig.rt.trade is None
    await rig.tick(121)
    assert rig.cancelled == [501] and rig.rt.pending is not None
    rig.handles[501].status = "Cancelled"
    await rig.tick(124)
    rt = rig.rt
    assert rt.entered is True and rt.pending is None
    assert rt.trade["qty"] == 2
    assert rig.state.strategy_open_positions["WaveTest"]["short_strike"] == 5100.0


@pytest.mark.asyncio
async def test_rejected_entry_backs_off(monkeypatch, app_state):
    rig = _WorkingRig(monkeypatch, app_state, place_status="Error")
    await rig.tick(0)
    assert len(rig.placed) == 1
    assert rig.rt.retry_after_mono == rig.T0 + 120
    rig.place_status = "Submitted"
    for at in (3, 30, 60, 119):
        await rig.tick(at)
    assert len(rig.placed) == 1           # no new placement inside the back-off
    await rig.tick(121)
    assert len(rig.placed) == 2


@pytest.mark.asyncio
async def test_window_end_cancels_working_entry(monkeypatch, app_state):
    import datetime as dt
    window = [Condition(kind="entry_window", params={"start": "09:30", "end": "10:00"})]
    rig = _WorkingRig(monkeypatch, app_state, conditions=window)
    await rig.tick(0, now=dt.datetime(2030, 1, 2, 9, 59))
    assert len(rig.placed) == 1
    await rig.tick(30, now=dt.datetime(2030, 1, 2, 10, 0))     # the end minute is still open
    assert rig.cancelled == []
    await rig.tick(63, now=dt.datetime(2030, 1, 2, 10, 1))     # well inside 120 s, window over
    assert rig.cancelled == [501]
    rig.handles[501].status = "Cancelled"
    await rig.tick(66, now=dt.datetime(2030, 1, 2, 10, 1))
    assert rig.rt.pending is None and rig.rt.entered is False


@pytest.mark.asyncio
@pytest.mark.parametrize("register_handle", [True, False])
async def test_manual_position_at_same_strikes_does_not_look_filled(monkeypatch, app_state,
                                                                    register_handle):
    # The owner already holds one spread by hand at the strikes the strategy picks.
    rig = _WorkingRig(monkeypatch, app_state, budget=2000.0, register_handle=register_handle)
    rig.state.positions = _legs(rig.best, 1)
    await rig.tick(0)
    assert rig.rt.pending["leg_baseline"] == {"5100.0P": -1.0, "5090.0P": 1.0}
    for at in (3, 6, 9):
        await rig.tick(at)
    assert rig.rt.trade is None and rig.rt.entered is False and rig.rt.pending is not None
    await rig.tick(121)
    if not register_handle:
        # No handle: the order's state is unknown, so it is never taken as cancelled.
        assert rig.cancelled == [] and rig.rt.pending is not None and rig.rt.trade is None
        return
    assert rig.cancelled == [501] and rig.rt.pending is not None
    rig.handles[501].status = "Cancelled"
    await rig.tick(124)
    # The manual lots are not the strategy's: the cancel clears the pending entry.
    assert rig.rt.pending is None and rig.rt.trade is None and rig.rt.entered is False


@pytest.mark.asyncio
async def test_fill_on_top_of_manual_position_counts_only_the_increase(monkeypatch, app_state):
    rig = _WorkingRig(monkeypatch, app_state, budget=2000.0, register_handle=False)
    rig.state.positions = _legs(rig.best, 1)
    await rig.tick(0)
    rig.state.positions = _legs(rig.best, 3)   # 1 manual + 2 filled
    await rig.tick(3)
    assert rig.rt.trade["qty"] == 2 and rig.cancelled == []


@pytest.mark.asyncio
async def test_filled_response_promotes_at_once(monkeypatch, app_state):
    rig = _WorkingRig(monkeypatch, app_state, budget=2000.0, place_status="Filled")
    await rig.tick(0)
    assert rig.rt.pending is None and rig.rt.entered is True
    assert rig.rt.trade["qty"] == 2


@pytest.mark.asyncio
async def test_fill_after_cancel_sent_is_promoted(monkeypatch, app_state):
    """The fill can win the race against the timeout cancel."""
    rig = _WorkingRig(monkeypatch, app_state)
    await rig.tick(0)
    await rig.tick(121)
    assert rig.cancelled == [501]
    rig.handles[501].status, rig.handles[501].filled = "Filled", 1.0
    await rig.tick(124)
    assert rig.rt.pending is None and rig.rt.entered is True and rig.rt.trade["qty"] == 1
    assert rig.cancelled == [501]


@pytest.mark.asyncio
async def test_missing_handle_is_never_a_confirmed_cancel(monkeypatch, app_state):
    """Right after a reconnect active_trades is empty until IB resends its open orders: the
    entry stays pending (no second order) and an open-orders sync is requested."""
    rig = _WorkingRig(monkeypatch, app_state)
    await rig.tick(0)
    rig.state.active_trades = {}           # reconnect: the handle is not known yet
    for at in (121, 124, 127, 200):
        await rig.tick(at)
    assert rig.rt.pending is not None and rig.rt.pending["order_id"] == 501
    assert rig.placed == [(5100.0, 1)]
    assert rig.cancelled == []             # nothing to cancel through yet
    assert rig.ib.count_calls("req_open_orders") >= 1
    rig.state.active_trades[501] = rig.handles[501]   # the open orders arrive
    await rig.tick(203)
    assert rig.cancelled == [501] and rig.rt.pending is not None
    rig.handles[501].status = "Cancelled"
    await rig.tick(206)
    assert rig.rt.pending is None


@pytest.mark.asyncio
async def test_inactive_entry_is_cleared_and_backs_off(monkeypatch, app_state):
    rig = _WorkingRig(monkeypatch, app_state)
    await rig.tick(0)
    rig.handles[501].status = "Inactive"
    await rig.tick(3)
    assert rig.rt.pending is None and rig.rt.entered is False
    assert rig.rt.retry_after_mono == rig.T0 + 3 + 120
    assert "WaveTest" not in rig.state.strategy_open_positions
    await rig.tick(60)
    assert rig.placed == [(5100.0, 1)]     # backing off
    await rig.tick(124)
    assert len(rig.placed) == 2


@pytest.mark.asyncio
async def test_inactive_after_cancel_is_cleared(monkeypatch, app_state):
    """A cancel that leaves the order Inactive (not Cancelled) still ends it."""
    rig = _WorkingRig(monkeypatch, app_state)
    await rig.tick(0)
    await rig.tick(121)
    rig.handles[501].status = "Inactive"
    await rig.tick(124)
    assert rig.rt.pending is None and rig.rt.retry_after_mono == rig.T0 + 124 + 120


async def _partial_bracket(monkeypatch, app_state, *, stop_status):
    """3-lot bracket entry, 2 fill, the rest is cancelled at the timeout."""
    rig = _WorkingRig(monkeypatch, app_state, budget=3000.0, bracket=True)
    await rig.tick(0)
    pid, sid = rig.parent.order_id, rig.stop.order_id
    rig.parent.filled = 2.0
    rig.state.positions = _legs(rig.best, 2)
    await rig.tick(121)
    assert rig.cancelled == [pid]
    rig.parent.status = "Cancelled"
    if stop_status is not None:
        rig.stop.status = stop_status
    await rig.tick(124)
    assert rig.rt.trade["qty"] == 2
    return rig, pid, sid


@pytest.mark.asyncio
async def test_partial_fill_resizes_a_live_stop(monkeypatch, app_state):
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status=None)
    assert rig.stop.order.totalQuantity == 2           # modified in place
    assert rig.rt.trade["stop_order_id"] == sid
    assert len(rig.ib.get_placed_orders()) == 2        # no new order
    mods = [c for c in rig.ib.call_log if c["method"] == "place_order" and c["orderId"] == sid]
    assert mods[-1]["totalQuantity"] == 2.0


@pytest.mark.asyncio
async def test_partial_fill_replaces_a_cancelled_stop(monkeypatch, app_state):
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status="Cancelled")
    placed = rig.ib.get_placed_orders()
    assert len(placed) == 3
    new = placed[-1]
    assert new.order.orderType == "STP LMT" and new.order.action == "SELL"
    assert new.order.totalQuantity == 2
    assert (new.order.auxPrice, new.order.lmtPrice) == (1.60, 2.10)
    assert getattr(new.order, "parentId", 0) == 0 and new.order.transmit is True
    assert new.contract is rig.stop.contract
    assert rig.rt.trade["stop_order_id"] == new.order_id
    assert rig.state.active_trades[new.order_id] is new
    assert not rig.rt.trade.get("stop_unprotected")


@pytest.mark.asyncio
async def test_late_fill_raises_trade_qty_and_stop(monkeypatch, app_state):
    """A late fill report after the partial was promoted raises the size and the stop."""
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status=None)
    assert rig.stop.order.totalQuantity == 2
    rig.parent.filled = 3.0
    rig.state.positions = _legs(rig.best, 3)
    await rig.tick(127)
    assert rig.rt.trade["qty"] == 3
    assert rig.stop.order.totalQuantity == 3


@pytest.mark.asyncio
async def test_full_fill_leaves_the_stop_alone(monkeypatch, app_state):
    rig = _WorkingRig(monkeypatch, app_state, budget=3000.0, bracket=True)
    await rig.tick(0)
    rig.ib._apply_status(rig.parent, "Filled", filled=3, remaining=0)
    rig.state.positions = _legs(rig.best, 3)
    n_calls = len(rig.ib.call_log)
    await rig.tick(3)
    await rig.tick(6)
    assert rig.rt.trade["qty"] == 3
    assert rig.rt.trade["stop_order_id"] == rig.stop.order_id
    assert rig.stop.order.totalQuantity == 3
    assert [c for c in rig.ib.call_log[n_calls:] if c["method"] == "place_order"] == []


@pytest.mark.asyncio
async def test_partial_fill_without_a_stop_to_copy_alerts(monkeypatch, app_state):
    rig = _WorkingRig(monkeypatch, app_state, budget=3000.0, bracket=True)
    await rig.tick(0)
    rig.parent.filled = 2.0
    await rig.tick(121)
    rig.parent.status = "Cancelled"
    del rig.state.active_trades[rig.stop.order_id]
    rig.ib.orders.pop(rig.stop.order_id)
    await rig.tick(124)
    assert rig.rt.trade["qty"] == 2 and rig.rt.trade["stop_unprotected"] is True
    assert any(m["type"] == "strategy_error" for m in rig.events)


def _place_calls(rig, since=0):
    return [c for c in rig.ib.call_log[since:] if c["method"] == "place_order"]


@pytest.mark.asyncio
async def test_stop_cancelled_after_promotion_is_replaced_next_tick(monkeypatch, app_state):
    """IB's cascaded cancel of the child stop lands after the resize: the next tick
    replaces it, cancelling the old id first so a revived stop can't sit beside the new."""
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status=None)
    assert rig.stop.order.totalQuantity == 2 and rig.rt.trade["stop_order_id"] == sid
    rig.stop.status = "Cancelled"
    n = len(rig.ib.call_log)
    await rig.tick(127)
    calls = [c for c in rig.ib.call_log[n:] if c["method"] in ("cancel_order", "place_order")]
    assert [c["method"] for c in calls] == ["cancel_order", "place_order"]
    assert calls[0]["orderId"] == sid
    new = rig.ib.get_placed_orders()[-1]
    assert calls[1]["orderId"] == new.order_id != sid
    assert new.order.totalQuantity == 2 and getattr(new.order, "parentId", 0) == 0
    assert rig.rt.trade["stop_order_id"] == new.order_id
    n = len(rig.ib.call_log)
    await rig.tick(130)                      # the replacement is healthy: nothing more
    assert _place_calls(rig, n) == []


@pytest.mark.asyncio
async def test_inactive_stop_is_cancelled_before_it_is_replaced(monkeypatch, app_state):
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status="Inactive")
    methods = [(c["method"], c["orderId"]) for c in rig.ib.call_log
               if c["method"] in ("cancel_order", "place_order") and c["orderId"] != pid]
    new_id = rig.rt.trade["stop_order_id"]
    assert new_id != sid
    assert methods.index(("cancel_order", sid)) < methods.index(("place_order", new_id))


@pytest.mark.asyncio
async def test_rejected_stop_modify_is_seen_and_retried_then_alerted(monkeypatch, app_state):
    """IB rejects the size modify: its reported size (filled + remaining) stays 3, so the
    stop is not taken as resized; it is retried each cadence up to the cap, then alerted."""
    from spx_trade_desk.strategy.engine import STOP_REPAIR_MAX_ATTEMPTS
    rig = _WorkingRig(monkeypatch, app_state, budget=3000.0, bracket=True)
    rig.ib.confirm_modifies = False
    await rig.tick(0)
    sid = rig.stop.order_id
    rig.parent.filled = 2.0
    rig.state.positions = _legs(rig.best, 2)
    await rig.tick(121)
    rig.parent.status = "Cancelled"
    await rig.tick(124)                      # promotion: the first resize is sent
    assert rig.rt.trade["qty"] == 2 and rig.stop.remaining == 3.0
    rig.events.clear()
    at = 127
    for _ in range(STOP_REPAIR_MAX_ATTEMPTS + 2):
        await rig.tick(at)
        at += 3
    mods = [c for c in rig.ib.call_log if c["method"] == "place_order" and c["orderId"] == sid][1:]
    assert len(mods) == 1 + STOP_REPAIR_MAX_ATTEMPTS        # promotion + the capped retries
    assert all(c["totalQuantity"] == 2.0 for c in mods)     # (the first call placed it at 3)
    assert [m["type"] for m in rig.events].count("strategy_error") == 1


@pytest.mark.asyncio
async def test_confirmed_stop_modify_is_not_resent(monkeypatch, app_state):
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status=None)
    assert rig.stop.remaining == 2.0
    n = len(rig.ib.call_log)
    for at in (127, 130, 133):
        await rig.tick(at)
    assert _place_calls(rig, n) == []


@pytest.mark.asyncio
async def test_owner_cancels_stop_then_closes_by_hand(monkeypatch, app_state):
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status=None)
    rig.stop.status = "Cancelled"            # cancelled in TWS ...
    rig.state.positions = []                 # ... and the spreads closed by hand
    n = len(rig.ib.call_log)
    for at in (127, 130, 133, 136):
        await rig.tick(at)
    assert [c for c in rig.ib.call_log[n:] if c["method"] in ("place_order", "cancel_order")] == []
    assert rig.rt.trade["stop_retired"] is True


@pytest.mark.asyncio
async def test_manual_close_cancels_the_still_working_stop(monkeypatch, app_state):
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status=None)
    rig.state.positions = []                 # closed by hand, the stop left working
    n = len(rig.ib.call_log)
    await rig.tick(127)                      # one flat read is not enough
    assert [c for c in rig.ib.call_log[n:] if c["method"] == "cancel_order"] == []
    await rig.tick(130)
    cancels = [c for c in rig.ib.call_log[n:] if c["method"] == "cancel_order"]
    assert [c["orderId"] for c in cancels] == [sid]
    assert rig.rt.trade["stop_retired"] is True
    await rig.tick(133)
    assert [c for c in rig.ib.call_log[n:] if c["method"] in ("place_order", "cancel_order")] == cancels


async def _full_bracket(monkeypatch, app_state, *, manual=0, lots=3):
    rig = _WorkingRig(monkeypatch, app_state, budget=1000.0 * lots, bracket=True)
    rig.state.positions = _legs(rig.best, manual) if manual else []
    await rig.tick(0)
    rig.ib._apply_status(rig.parent, "Filled", filled=lots, remaining=0)
    rig.state.positions = _legs(rig.best, manual + lots)
    await rig.tick(3)
    assert rig.rt.trade["qty"] == lots
    return rig


@pytest.mark.asyncio
async def test_partial_manual_close_resizes_stop_down_never_up(monkeypatch, app_state):
    rig = await _full_bracket(monkeypatch, app_state)
    sid = rig.stop.order_id
    rig.state.positions = _legs(rig.best, 2)            # the owner closes one spread
    n = len(rig.ib.call_log)
    await rig.tick(6)                                    # one read: may be the stop's own fill
    assert _place_calls(rig, n) == []
    await rig.tick(7)                                    # settled on a second refresh
    assert [(c["orderId"], c["totalQuantity"]) for c in _place_calls(rig, n)] == [(sid, 2.0)]
    rig.state.positions = _legs(rig.best, 3)            # a hand-placed lot at the same strikes
    n = len(rig.ib.call_log)
    await rig.tick(9)
    await rig.tick(12)
    assert _place_calls(rig, n) == []
    assert rig.stop.remaining == 2.0


@pytest.mark.asyncio
async def test_preexisting_manual_lots_do_not_count_toward_strategy_held(monkeypatch, app_state):
    rig = await _full_bracket(monkeypatch, app_state, manual=1)
    sid = rig.stop.order_id
    n = len(rig.ib.call_log)
    await rig.tick(6)                                    # 4 held, 3 the strategy's: healthy
    assert _place_calls(rig, n) == []
    rig.state.positions = _legs(rig.best, 1)            # the strategy's 3 closed by hand
    await rig.tick(9)
    await rig.tick(12)
    calls = [c for c in rig.ib.call_log[n:] if c["method"] in ("place_order", "cancel_order")]
    assert [(c["method"], c["orderId"]) for c in calls] == [("cancel_order", sid)]
    assert rig.rt.trade["stop_retired"] is True


def _stop_calls(rig, since=0):
    return [(c["method"], c["orderId"], c.get("totalQuantity"))
            for c in rig.ib.call_log[since:] if c["method"] in ("place_order", "cancel_order")]


@pytest.mark.asyncio
async def test_partly_filled_stop_still_covering_the_held_spread_is_left_alone(monkeypatch, app_state):
    """2 held, the stop fills 1 (1 remaining): its remaining covers the last spread, so no
    modify, before or after positions catch up (setting it to 1 would end the stop)."""
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status=None)
    assert rig.stop.remaining == 2.0
    rig.ib._apply_status(rig.stop, "Submitted", filled=1, remaining=1)
    n = len(rig.ib.call_log)
    await rig.tick(127)                                 # positions still show 2
    rig.state.positions = _legs(rig.best, 1)
    await rig.tick(130)
    await rig.tick(133)
    assert _stop_calls(rig, n) == []
    assert rig.rt.trade["stop_qty"] == 1 and not rig.rt.trade.get("stop_retired")


@pytest.mark.asyncio
async def test_partly_filled_stop_is_cancelled_when_the_strategy_goes_flat(monkeypatch, app_state):
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status=None)
    rig.ib._apply_status(rig.stop, "Submitted", filled=1, remaining=1)
    rig.state.positions = []                            # the last spread closed by hand
    n = len(rig.ib.call_log)
    await rig.tick(127)
    await rig.tick(130)
    assert _stop_calls(rig, n) == [("cancel_order", sid, None)]
    assert rig.rt.trade["stop_retired"] is True


@pytest.mark.asyncio
async def test_partly_filled_stop_is_resized_to_filled_plus_held(monkeypatch, app_state):
    """3 held, the stop fills 1 (2 remaining), then the owner closes 1 by hand: 1 held, so the
    stop's total becomes filled + 1 = 2, leaving 1 working."""
    rig = await _full_bracket(monkeypatch, app_state)
    sid = rig.stop.order_id
    rig.ib._apply_status(rig.stop, "Submitted", filled=1, remaining=2)
    rig.state.positions = _legs(rig.best, 2)
    n = len(rig.ib.call_log)
    await rig.tick(6)
    assert _stop_calls(rig, n) == []                    # 2 remaining for 2 held
    rig.state.positions = _legs(rig.best, 1)
    await rig.tick(9)
    assert _stop_calls(rig, n) == []                    # one read is not settled
    await rig.tick(10)
    assert _stop_calls(rig, n) == [("place_order", sid, 2.0)]
    assert rig.stop.remaining == 1.0
    await rig.tick(12)
    assert _stop_calls(rig, n) == [("place_order", sid, 2.0)]


def _stop_reports(rig, filled):
    """The stop's orderStatus after IB filled ``filled`` of it (``remaining`` from its size)."""
    rig.ib._apply_status(rig.stop, "Filled" if filled >= rig.stop.order.totalQuantity else "Submitted",
                         filled=filled, remaining=float(rig.stop.order.totalQuantity) - filled)


@pytest.mark.asyncio
@pytest.mark.parametrize("ordering", ["positions_first", "status_first"])
async def test_stop_partial_fill_keeps_covering_the_held_spreads_in_either_order(monkeypatch,
                                                                                app_state, ordering):
    """3 held, the stop fills 1. Whether positions or the stop's orderStatus show it first,
    the stop is never shrunk on top of its own fill: 2 stay working for the 2 held."""
    rig = await _full_bracket(monkeypatch, app_state)
    n = len(rig.ib.call_log)
    if ordering == "positions_first":
        rig.state.positions = _legs(rig.best, 2)        # the fill shows; orderStatus not yet
        await rig.tick(6)
        _stop_reports(rig, 1)
    else:
        _stop_reports(rig, 1)
        await rig.tick(6)
        rig.state.positions = _legs(rig.best, 2)
    for at in (9, 12, 15, 18):
        await rig.tick(at)
    assert _stop_calls(rig, n) == []
    assert rig.stop.remaining == 2.0 and rig.rt.trade["stop_qty"] == 2


@pytest.mark.asyncio
async def test_a_stop_fill_reported_long_after_positions_is_not_counted_twice(monkeypatch,
                                                                             app_state):
    """The stop's orderStatus lags positions across two refreshes, so the drop is read as a
    manual close and the stop is resized; when the fill report comes, the inferred close is
    undone and the stop is raised back to the 2 spreads still held."""
    rig = await _full_bracket(monkeypatch, app_state)
    sid = rig.stop.order_id
    rig.state.positions = _legs(rig.best, 2)            # the stop filled 1, unreported
    n = len(rig.ib.call_log)
    await rig.tick(6)
    await rig.tick(9)
    assert _stop_calls(rig, n) == [("place_order", sid, 2.0)]   # read as a manual close
    _stop_reports(rig, 1)                               # IB: 1 of the (now) 2 filled
    assert rig.stop.remaining == 1.0
    for at in (12, 15, 18):
        await rig.tick(at)
    assert _stop_calls(rig, n) == [("place_order", sid, 2.0), ("place_order", sid, 3.0)]
    assert rig.stop.remaining == 2.0 and rig.rt.trade["stop_qty"] == 2


@pytest.mark.asyncio
async def test_a_filled_stop_while_the_strategy_still_holds_is_replaced_and_alerted(monkeypatch,
                                                                                   app_state):
    """2 held; the stop's fill of 1 shows in positions long before its orderStatus, the resize
    to 1 completes the stop (IB already filled 1). The strategy still holds 1 on settled
    reads: a standalone stop is placed for it and a strategy_error raised."""
    rig = await _full_bracket(monkeypatch, app_state, lots=2)
    sid = rig.stop.order_id
    rig.state.positions = _legs(rig.best, 1)
    n = len(rig.ib.call_log)
    await rig.tick(6)
    await rig.tick(9)
    assert _stop_calls(rig, n) == [("place_order", sid, 1.0)]
    _stop_reports(rig, 1)                               # the modify left it complete: Filled
    assert rig.stop.status == "Filled"
    rig.events.clear()
    for at in (12, 15, 18, 21):
        await rig.tick(at)
    new = rig.ib.get_placed_orders()[-1]
    assert new.order_id != sid and new.order.totalQuantity == 1
    assert new.order.orderType == "STP LMT" and getattr(new.order, "parentId", 0) == 0
    assert rig.rt.trade["stop_order_id"] == new.order_id
    assert _stop_calls(rig, n)[1:] == [("place_order", new.order_id, 1)]
    msgs = [m["data"]["message"] for m in rig.events if m["type"] == "strategy_error"]
    assert msgs == ["strategy WaveTest: its stop filled while the strategy still held 1 "
                    "spread(s); a standalone stop was placed for them, check it by hand"]


@pytest.mark.asyncio
async def test_a_fully_filled_stop_with_lagging_positions_is_not_replaced(monkeypatch, app_state):
    rig = await _full_bracket(monkeypatch, app_state)
    _stop_reports(rig, 3)                               # Filled; positions still show 3
    n = len(rig.ib.call_log)
    for at in (6, 9, 12, 15):
        await rig.tick(at)
    assert _stop_calls(rig, n) == []
    assert not [m for m in rig.events if m["type"] == "strategy_error"]


@pytest.mark.asyncio
async def test_empty_positions_after_a_reconnect_do_not_cancel_the_stop(monkeypatch, app_state):
    """A re-subscribe clears the portfolio; until IB's accountDownloadEnd the empty position
    list is not a flat read, however many refreshes and ticks pass."""
    from spx_trade_desk.ib.account import refresh_account_state
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status=None)
    rig.ib.req_account_updates(True, "")               # the reconnect's re-subscribe
    rig.ib.portfolio = []
    n = len(rig.ib.call_log)
    for at in (127, 130, 133, 136):
        refresh_account_state(rig.ib, rig.state)
        assert rig.state.positions == [] and rig.state.positions_complete is False
        await rig.tick(at, refresh=False)
    assert _stop_calls(rig, n) == []
    assert not rig.rt.trade.get("stop_retired")
    rig.ib.accountDownloadEnd("U***12345")             # the snapshot really is empty
    for at in (139, 142):
        refresh_account_state(rig.ib, rig.state)
        await rig.tick(at, refresh=False)
    assert _stop_calls(rig, n) == [("cancel_order", sid, None)]


@pytest.mark.asyncio
async def test_the_same_flat_snapshot_read_twice_counts_once(monkeypatch, app_state, caplog):
    import logging
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status=None)
    rig.state.positions = []
    n = len(rig.ib.call_log)
    await rig.tick(127)                                 # one refresh ...
    await rig.tick(130, refresh=False)                  # ... read again on later cadences
    await rig.tick(133, refresh=False)
    assert _stop_calls(rig, n) == []
    with caplog.at_level(logging.WARNING, logger="spx_trade_desk.strategy.engine"):
        await rig.tick(136)                             # a second, distinct flat refresh
    assert _stop_calls(rig, n) == [("cancel_order", sid, None)]
    assert any(r.levelno == logging.WARNING and "cancelling its stop" in r.getMessage()
               for r in caplog.records)


@pytest.mark.asyncio
async def test_flat_stop_is_not_retired_while_its_handle_is_unknown(monkeypatch, app_state):
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status=None)
    stop = rig.state.active_trades.pop(sid)
    rig.ib.orders.pop(sid)                              # open orders not back yet
    rig.state.positions = []
    n = len(rig.ib.call_log)
    for at in (127, 130, 133):
        await rig.tick(at)
    assert _stop_calls(rig, n) == [] and not rig.rt.trade.get("stop_retired")
    rig.state.active_trades[sid] = stop                 # the handle arrives
    rig.ib.orders[sid] = stop
    await rig.tick(136)
    assert _stop_calls(rig, n) == [("cancel_order", sid, None)]
    assert rig.rt.trade["stop_retired"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["Filled", "Submitted", "PreSubmitted"])
async def test_healthy_or_filled_stop_needs_no_action(monkeypatch, app_state, status):
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status=None)
    rig.stop.status = status
    n = len(rig.ib.call_log)
    await rig.tick(127)
    await rig.tick(130)
    assert [c for c in rig.ib.call_log[n:] if c["method"] in ("place_order", "cancel_order")] == []


@pytest.mark.asyncio
async def test_stop_repairs_are_capped_then_alerted(monkeypatch, app_state):
    from spx_trade_desk.strategy.engine import STOP_REPAIR_MAX_ATTEMPTS
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status=None)
    rig.events.clear()
    placed_before = len(rig.ib.get_placed_orders())
    at = 127
    for _ in range(STOP_REPAIR_MAX_ATTEMPTS + 3):
        rig.state.active_trades[rig.rt.trade["stop_order_id"]].status = "Inactive"   # IB rejects it
        await rig.tick(at)
        at += 3
    assert len(rig.ib.get_placed_orders()) - placed_before == STOP_REPAIR_MAX_ATTEMPTS
    errors = [m for m in rig.events if m["type"] == "strategy_error"]
    assert len(errors) == 1 and rig.rt.trade["stop_unprotected"] is True


@pytest.mark.asyncio
async def test_stop_is_not_repaired_once_the_spreads_are_gone(monkeypatch, app_state):
    rig, pid, sid = await _partial_bracket(monkeypatch, app_state, stop_status=None)
    rig.stop.status = "Cancelled"
    rig.state.positions = []
    n = len(rig.ib.call_log)
    await rig.tick(127)
    assert _place_calls(rig, n) == []


@pytest.mark.asyncio
async def test_open_orders_sync_is_throttled(monkeypatch, app_state):
    from spx_trade_desk.strategy.engine import OPEN_ORDERS_SYNC_INTERVAL_S
    assert OPEN_ORDERS_SYNC_INTERVAL_S == 30
    rig = _WorkingRig(monkeypatch, app_state)
    await rig.tick(0)
    rig.state.active_trades = {}
    for at in range(121, 151, 3):            # 121 .. 148
        await rig.tick(at)
    assert rig.ib.count_calls("req_open_orders") == 1
    await rig.tick(151)
    assert rig.ib.count_calls("req_open_orders") == 2


@pytest.mark.asyncio
async def test_take_profit_skips_a_pending_entry(monkeypatch, app_state):
    """A working entry is not a position: the TP loop must not close lots at its strikes."""
    import asyncio
    from spx_trade_desk.strategy.engine import take_profit_loop
    from spx_trade_desk.strategy.models import TakeProfit
    rig = _WorkingRig(monkeypatch, app_state)
    rig.strat.exit_rules.take_profit = TakeProfit(mode="dollar", value=1.0)
    await rig.tick(0)
    rig.state.positions = [dict(p, unrealizedPNL=500.0) for p in _legs(rig.best, 1)]
    rig.rt.pending["placed_mono"] = 1e18   # keep it working whatever the clock
    calls = []

    async def fake_flatten(*a, **k):
        calls.append(1)
        return True
    monkeypatch.setattr("spx_trade_desk.strategy.engine.maybe_flatten_at_take_profit", fake_flatten)
    task = asyncio.create_task(take_profit_loop(None, rig.state, rig.bcast))
    await asyncio.sleep(3.5)
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    assert calls == []
