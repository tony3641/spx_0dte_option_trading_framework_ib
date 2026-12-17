"""Live wave slots (spec 5.3, 5.6): each wave of a strategy is a slot with its own window,
re-entries, sizing and trade, driven through ``run_strategy_tick`` with an explicit ET clock
and a fake monotonic clock. Entries are a monkeypatched ``place_strategy_entry``; fills and
stops are scripted on order handles and positions, so nothing reaches IB."""
import datetime as dt

import pytest

from spx_trade_desk.strategy.models import (Condition, ExitRules, SlotState, StopLoss,
                                            Strategy, TakeProfit, WaveSpec)
from spx_trade_desk.strategy.engine import Candidate, slot_key
from tests.conftest import MockIBClient


class _Handle:
    """Order handle stand-in: the attributes the pending check and stop watcher read."""
    def __init__(self, status="Submitted", filled=0.0, remaining=0.0):
        self.status = status
        self.filled = filled
        self.remaining = remaining


def _cand(short, long, mid):
    width = abs(short - long)
    return Candidate(direction="bull_put", short_strike=short, long_strike=long,
                     width_points=width, margin=width * 100.0, credit_bid=mid - 0.05,
                     credit_ask=mid + 0.05, credit_mid=mid, short_delta=-0.10,
                     long_delta=-0.07, atm_iv=15.0)


A = _cand(5100.0, 5090.0, 0.50)     # the richest
C = _cand(5090.0, 5080.0, 0.45)     # shares 5090 with A
B = _cand(5095.0, 5085.0, 0.40)     # no strike in common with A


class _WaveRig:
    T0 = 1000.0

    def __init__(self, monkeypatch, app_state, waves, *, budget=None, cap=None,
                 excess=100000.0, cands=None, tp=None, name="WaveTest"):
        import spx_trade_desk.strategy.engine as eng
        self.ib = MockIBClient(connected=True, fill_immediately=False)
        self.state = app_state
        self.state.connected = True
        self.state.account_summary = {"ExcessLiquidity": excess} if excess is not None else {}
        self.state.positions = []
        self.state.positions_complete = True
        self.state.active_trades = {}
        self.name = name
        self.strat = Strategy(name=name, direction="bull_put", conditions=[], armed=True,
                              auto_execute=True, budget=budget, waves=list(waves),
                              daily_stop_cap=cap,
                              exit_rules=ExitRules(stop_loss=StopLoss(3.0), take_profit=tp))
        self.state.strategies = {name: self.strat}
        self.cands = list(cands if cands is not None else [A, C, B])
        self.placed = []                 # {"key", "short", "long", "qty", "oid"}
        self.legs = {}                   # strike -> signed position (puts)
        self.events = []
        self.next_oid = 501

        async def fake_place(ib, state, strategy, candidate, qty=1, key=None):
            oid = self.next_oid
            self.next_oid += 2
            self.placed.append({"key": key, "short": candidate.short_strike,
                                "long": candidate.long_strike, "qty": qty, "oid": oid})
            state.active_trades[oid] = _Handle()
            state.strategy_open_positions[key or strategy.name] = candidate.to_dict()
            return {"type": "order_status",
                    "data": {"status": "Submitted", "orderId": oid, "stopOrderId": oid + 1}}

        def fake_eval(strategy, state, now=None, candidates=None):
            if not self.cands:
                return eng.StrategyEval(status="blocked", blocker="no_candidate")
            return eng.StrategyEval(status="ready", candidates=list(self.cands))

        async def fake_cancel(ib, state, order_id, refresh_fn=None):
            self.cancelled.append(order_id)         # IB has not confirmed yet
            return {"type": "order_status", "data": {"status": "PendingCancel", "orderId": order_id}}

        async def bcast(msg):
            self.events.append(msg)

        self.bcast = bcast
        self.cancelled = []
        monkeypatch.setattr("spx_trade_desk.ib.orders.handle_cancel_order", fake_cancel)
        monkeypatch.setattr("spx_trade_desk.strategy.engine.place_strategy_entry", fake_place)
        monkeypatch.setattr("spx_trade_desk.strategy.engine.evaluate_conditions", fake_eval)
        monkeypatch.setattr("spx_trade_desk.strategy.engine._strategy_should_run_today",
                            lambda strat, s, today=None: True)

    # -- scripted market ------------------------------------------------------
    def _sync_positions(self):
        self.state.positions = [{"contract": {"strike": k, "right": "P"}, "position": v}
                                for k, v in sorted(self.legs.items()) if v != 0]

    def hold(self, short, long, n):
        """Lots appear at the strikes (a fill, or a spread held by hand)."""
        self.legs[short] = self.legs.get(short, 0) - n
        self.legs[long] = self.legs.get(long, 0) + n
        self._sync_positions()

    def order(self, i):
        return self.placed[i]

    def fill(self, i, qty=None):
        o = self.order(i)
        q = o["qty"] if qty is None else qty
        h = self.state.active_trades[o["oid"]]
        h.status, h.filled = "Filled", float(q)
        self.hold(o["short"], o["long"], q)

    def stop(self, i, legs_gone=True):
        """The entry's bracket stop executes; its legs leave positions unless told not to."""
        o = self.order(i)
        self.state.active_trades[o["oid"] + 1] = _Handle("Filled", float(o["qty"]))
        if legs_gone:
            self.legs_gone(i)

    def legs_gone(self, i):
        o = self.order(i)
        self.legs[o["short"]] = 0
        self.legs[o["long"]] = 0
        self._sync_positions()

    @property
    def rt(self):
        from spx_trade_desk.strategy.engine import get_runtime
        return get_runtime(self.state, self.name)

    def slot(self, w) -> SlotState:
        return self.rt.slots[w]

    async def tick(self, hhmm, at, refresh=True):
        from spx_trade_desk.strategy.engine import run_strategy_tick
        if refresh:
            self.state.positions_seq += 1
            self.state.positions_complete = True
        h, m = (int(x) for x in hhmm.split(":"))
        await run_strategy_tick(self.ib, self.state, self.bcast,
                                dt.datetime(2030, 1, 2, h, m), self.T0 + at)


def test_slot_key_format():
    assert slot_key("WaveTest", 2) == "WaveTest#w2"


@pytest.mark.asyncio
async def test_overlapping_waves_enter_on_distinct_strikes(monkeypatch, app_state):
    rig = _WaveRig(monkeypatch, app_state,
                   [WaveSpec("10:00", "11:00"), WaveSpec("10:00", "11:00")])
    await rig.tick("09:59", 0)
    assert rig.placed == []                          # before both starts
    await rig.tick("10:00", 3)
    # wave 1 chooses first (A); wave 2 skips A (pending) and C (shares 5090) and takes B
    assert [(o["key"], o["short"]) for o in rig.placed] == [("WaveTest#w1", 5100.0),
                                                            ("WaveTest#w2", 5095.0)]
    assert rig.slot(1).pending is not None and rig.slot(2).pending is not None
    assert rig.state.strategy_open_positions["WaveTest#w1"]["short_strike"] == 5100.0
    assert rig.state.strategy_open_positions["WaveTest#w2"]["short_strike"] == 5095.0
    assert "WaveTest" not in rig.state.strategy_open_positions
    rig.fill(0)
    rig.fill(1)
    await rig.tick("10:01", 6)
    assert rig.slot(1).trade["wave"] == 1 and rig.slot(2).trade["wave"] == 2
    assert rig.slot(1).entries == 1 and rig.slot(2).entries == 1
    await rig.tick("10:02", 9)
    assert len(rig.placed) == 2                      # one spread per slot


@pytest.mark.asyncio
async def test_wait_for_previous_released_by_fill_and_by_window_end(monkeypatch, app_state):
    # Released by wave 1's first fill.
    rig = _WaveRig(monkeypatch, app_state,
                   [WaveSpec("10:00", "10:30"),
                    WaveSpec("10:00", "11:00", wait_for_previous=True)])
    await rig.tick("10:05", 0)
    assert [o["key"] for o in rig.placed] == ["WaveTest#w1"]
    assert rig.slot(2).released_at is None
    await rig.tick("10:06", 3)                       # wave 1 still working: no release
    assert len(rig.placed) == 1 and rig.slot(2).released_at is None
    rig.fill(0)
    await rig.tick("10:07", 6)
    assert rig.slot(2).released_at == "10:07"
    assert [(o["key"], o["short"]) for o in rig.placed][1] == ("WaveTest#w2", 5095.0)

    # Released by the end of wave 1's window: wave 1 never enters (min_lots out of reach).
    rig = _WaveRig(monkeypatch, app_state,
                   [WaveSpec("10:00", "10:30", budget=1000, min_lots=5),
                    WaveSpec("10:00", "11:00", wait_for_previous=True)], name="WaveTest2")
    await rig.tick("10:05", 0)
    await rig.tick("10:30", 3)                       # the end minute is still wave 1's window
    assert rig.placed == [] and rig.slot(2).released_at is None
    await rig.tick("10:31", 6)
    assert rig.slot(2).released_at == "10:31"
    assert [(o["key"], o["short"]) for o in rig.placed] == [("WaveTest2#w2", 5100.0)]
    assert rig.slot(1).done and rig.slot(1).done_reason == "window_end"


@pytest.mark.asyncio
async def test_reentry_after_stop_waits_for_flat_and_counts(monkeypatch, app_state):
    rig = _WaveRig(monkeypatch, app_state, [WaveSpec("10:00", "11:00", reentries=1)])
    await rig.tick("10:00", 0)
    rig.fill(0)
    await rig.tick("10:01", 3)
    s = rig.slot(1)
    assert s.entries == 1 and s.reentries_used == 0 and s.trade is not None
    rig.stop(0, legs_gone=False)                     # the stop filled; positions still lag
    await rig.tick("10:02", 6)
    assert rig.rt.stops_today == 1                   # counted at the stop's fill
    await rig.tick("10:03", 9)
    assert len(rig.placed) == 1 and s.trade is not None and rig.rt.stops_today == 1
    rig.legs_gone(0)
    await rig.tick("10:04", 12)                      # one flat refresh is not enough
    assert len(rig.placed) == 1
    await rig.tick("10:05", 15, refresh=False)       # the same snapshot read again
    assert len(rig.placed) == 1
    await rig.tick("10:06", 18)                      # second distinct flat refresh
    assert rig.rt.stops_today == 1
    assert len(rig.placed) == 2 and rig.placed[1]["key"] == "WaveTest#w1"
    assert s.reentries_used == 0                     # counted only once the re-entry fills
    rig.fill(1)
    await rig.tick("10:07", 21)
    assert s.entries == 2 and s.reentries_used == 1
    rig.stop(1)
    await rig.tick("10:08", 24)
    await rig.tick("10:09", 27)
    assert rig.rt.stops_today == 2
    assert s.done and s.done_reason == "stop_loss" and s.trade["close_reason"] == "stop_loss"
    await rig.tick("10:10", 30)
    assert len(rig.placed) == 2                      # re-entries used up
    assert "WaveTest#w1" not in rig.state.strategy_open_positions


@pytest.mark.asyncio
async def test_take_profit_ends_slot_no_reentry(monkeypatch, app_state):
    import spx_trade_desk.strategy.engine as eng
    rig = _WaveRig(monkeypatch, app_state, [WaveSpec("10:00", "11:00", reentries=2)],
                   tp=TakeProfit(mode="pct_credit", value=0.5))
    await rig.tick("10:00", 0)
    rig.fill(0)
    await rig.tick("10:01", 3)
    closes = []

    async def fake_flatten(ib, state, candidate, positions, tp, gth=False, qty=None,
                           fill_credit=None, trade=None):
        closes.append((candidate.short_strike, qty))
        return True

    monkeypatch.setattr(eng, "maybe_flatten_at_take_profit", fake_flatten)
    await eng.take_profit_tick(rig.ib, rig.state, rig.bcast)
    assert closes == [(5100.0, 1)]
    s = rig.slot(1)
    assert s.done and s.done_reason == "take_profit"
    assert s.trade["close_reason"] == "take_profit"
    assert "WaveTest#w1" not in rig.state.strategy_open_positions
    assert any(m["type"] == "strategy_exit" and m["data"].get("event") == "take_profit"
               and m["data"].get("wave") == 1 for m in rig.events)
    rig.legs_gone(0)
    for i, hm in enumerate(("10:02", "10:03", "10:04")):
        await rig.tick(hm, 6 + 3 * i)
    assert len(rig.placed) == 1 and rig.rt.stops_today == 0
    await eng.take_profit_tick(rig.ib, rig.state, rig.bcast)
    assert closes == [(5100.0, 1)]                   # never closed twice


@pytest.mark.asyncio
async def test_daily_stop_cap_across_waves(monkeypatch, app_state):
    rig = _WaveRig(monkeypatch, app_state,
                   [WaveSpec("10:00", "11:00", reentries=3), WaveSpec("10:30", "11:00")],
                   cap=1)
    await rig.tick("10:00", 0)
    rig.fill(0)
    await rig.tick("10:01", 3)
    rig.stop(0)
    await rig.tick("10:02", 6)
    await rig.tick("10:03", 9)
    assert rig.rt.stops_today == 1
    assert rig.slot(1).done and rig.slot(1).done_reason == "daily_cap"
    for i, hm in enumerate(("10:30", "10:31", "10:45")):
        await rig.tick(hm, 12 + 3 * i)
    assert len(rig.placed) == 1                      # wave 2 never opens: the cap is reached
    assert not rig.slot(2).done                      # it waits (Task 11 shows the reason)


@pytest.mark.asyncio
async def test_carry_surplus_live_sizing(monkeypatch, app_state):
    wide = _cand(5100.0, 5050.0, 2.00)               # 50 wide: margin 5000 a spread
    wide2 = _cand(5040.0, 4990.0, 1.50)

    async def run(carry):
        waves = [WaveSpec("10:00", "10:05", budget=15000, max_lots=2),
                 WaveSpec("10:10", "10:20", budget=10000, carry_surplus=carry,
                          wait_for_previous=True)]
        rig = _WaveRig(monkeypatch, app_state, waves, cands=[wide, wide2],
                       name=f"WaveTest{int(carry)}")
        await rig.tick("10:00", 0)
        rig.fill(0)
        await rig.tick("10:10", 3)
        return rig

    rig = await run(True)
    assert [o["qty"] for o in rig.placed] == [2, 3]  # 15000 - 2 x 5000 = 5000 carried
    assert rig.slot(1).first_fill_qty == 2 and rig.slot(1).first_fill_margin == 5000.0
    assert rig.slot(2).budget_avail == 15000.0
    app_state.runtime.clear()
    app_state.strategy_open_positions.clear()
    rig = await run(False)
    assert [o["qty"] for o in rig.placed] == [2, 2]


@pytest.mark.asyncio
async def test_carry_surplus_of_a_wave_that_never_filled_is_its_whole_budget(monkeypatch,
                                                                             app_state):
    wide = _cand(5100.0, 5050.0, 2.00)
    rig = _WaveRig(monkeypatch, app_state,
                   [WaveSpec("10:00", "10:05", budget=15000),
                    WaveSpec("10:10", "10:20", budget=10000, carry_surplus=True,
                             wait_for_previous=True)], cands=[])
    await rig.tick("10:00", 0)
    rig.cands = [wide]
    await rig.tick("10:10", 3)
    assert [(o["key"], o["qty"]) for o in rig.placed] == [("WaveTest#w2", 5)]


@pytest.mark.asyncio
async def test_excess_liquidity_caps_wave_qty(monkeypatch, app_state):
    rig = _WaveRig(monkeypatch, app_state, [WaveSpec("10:00", "11:00", budget=15000)],
                   excess=4500.0)
    await rig.tick("10:00", 0)
    assert [o["qty"] for o in rig.placed] == [4]     # budget allows 15, excess only 4
    # below min_lots after the excess cap: no entry, keeps scanning
    rig2 = _WaveRig(monkeypatch, app_state, [WaveSpec("10:00", "11:00", budget=15000,
                                                      min_lots=5)],
                    excess=4500.0, name="WaveTest2")
    await rig2.tick("10:00", 3)
    assert rig2.placed == []


@pytest.mark.asyncio
async def test_wave_skips_strikes_held_in_account(monkeypatch, app_state):
    rig = _WaveRig(monkeypatch, app_state, [WaveSpec("10:00", "11:00")])
    rig.hold(5100.0, 5050.0, 1)                      # a spread placed by hand shares 5100
    await rig.tick("10:00", 0)
    assert [o["short"] for o in rig.placed] == [5090.0]   # A skipped; C is next best


@pytest.mark.asyncio
async def test_edit_waves_midday_keeps_open_slot(monkeypatch, app_state):
    rig = _WaveRig(monkeypatch, app_state,
                   [WaveSpec("10:00", "11:00"), WaveSpec("10:00", "11:00")])
    await rig.tick("10:00", 0)
    rig.fill(0)
    rig.fill(1)
    await rig.tick("10:01", 3)
    assert set(rig.rt.slots) == {1, 2}
    rig.strat.waves = [WaveSpec("10:00", "11:00", reentries=1)]   # wave 2 deleted
    await rig.tick("10:02", 6)
    assert 2 in rig.rt.slots and rig.slot(2).trade is not None    # still tracked
    assert "WaveTest#w2" in rig.state.strategy_open_positions
    # wave 1 stops and re-enters: it must still avoid the orphan slot's strikes (B)
    rig.cands = [B, A]
    rig.stop(0)
    await rig.tick("10:03", 9)
    await rig.tick("10:04", 12)
    assert rig.placed[-1]["key"] == "WaveTest#w1" and rig.placed[-1]["short"] == 5100.0
    # the orphan's spread closes by hand: classified, then dropped
    rig.legs_gone(1)
    await rig.tick("10:05", 15)
    await rig.tick("10:06", 18)
    assert 2 not in rig.rt.slots
    assert "WaveTest#w2" not in rig.state.strategy_open_positions


@pytest.mark.asyncio
async def test_daily_reset_closes_prior_session_slots_as_expired(monkeypatch, app_state):
    """At the day roll every slot starts fresh: a spread from the previous session is closed
    out as expired (its expired legs may still be listed), the stop count is zeroed and no
    counter, release or first fill carries into the new day."""
    from spx_trade_desk.strategy.engine import _daily_reset
    rig = _WaveRig(monkeypatch, app_state,
                   [WaveSpec("10:00", "11:00", budget=15000, max_lots=2),
                    WaveSpec("10:00", "11:00", carry_surplus=True, wait_for_previous=True)],
                   budget=10000)
    await rig.tick("10:00", 0)
    rig.fill(0)
    await rig.tick("10:01", 3)
    rig.fill(1)
    await rig.tick("10:02", 6)
    rig.stop(1)
    await rig.tick("10:03", 9)
    await rig.tick("10:04", 12)
    assert rig.rt.stops_today == 1 and rig.slot(1).trade is not None
    old_trade = rig.slot(1).trade
    _daily_reset(rig.state)                          # legs of wave 1 still listed
    assert rig.rt.slots == {} and rig.rt.stops_today == 0
    assert old_trade["close_reason"] == "expire"
    assert not any(k.startswith("WaveTest#") for k in rig.state.strategy_open_positions)
    # the new day: wave 2 waits for today's wave 1 and carries nothing from yesterday
    rig.legs.clear()
    rig._sync_positions()
    rig.cands = []
    await rig.tick("10:00", 1000)
    assert rig.slot(2).released_at is None and rig.slot(1).first_fill_qty is None
    assert rig.slot(1).entries == 0


@pytest.mark.asyncio
async def test_stop_fill_counts_toward_cap_before_flat(monkeypatch, app_state):
    """The cap binds from the stop's fill, not from the later flat reads."""
    rig = _WaveRig(monkeypatch, app_state,
                   [WaveSpec("10:00", "10:29"), WaveSpec("10:30", "11:00")], cap=1)
    await rig.tick("10:00", 0)
    rig.fill(0)
    await rig.tick("10:01", 3)
    rig.stop(0, legs_gone=False)                     # stop filled at 10:29:55, legs still listed
    await rig.tick("10:29", 6)
    assert rig.rt.stops_today == 1
    await rig.tick("10:30", 9)                       # wave 2's window opens
    assert len(rig.placed) == 1
    rig.legs_gone(0)
    await rig.tick("10:31", 12)
    await rig.tick("10:32", 15)                      # flat confirmed: not counted twice
    assert rig.rt.stops_today == 1 and rig.slot(1).trade["close_reason"] == "stop_loss"
    assert len(rig.placed) == 1


def _stop_cancels(rig):
    return [c["orderId"] for c in rig.ib.call_log if c["method"] == "cancel_order"]


@pytest.mark.asyncio
@pytest.mark.parametrize("waves", [True, False])
async def test_handle_fill_before_legs_show_is_not_a_close(monkeypatch, app_state, waves):
    """An entry promoted from its order handle before positions show the legs keeps its stop
    and stays tracked; it closes only after the legs were seen and then vanish twice."""
    rig = _WaveRig(monkeypatch, app_state, [WaveSpec("10:00", "11:00")] if waves else [],
                   tp=TakeProfit(mode="pct_credit", value=0.5))
    await rig.tick("10:00", 0)
    o = rig.order(0)
    h = rig.state.active_trades[o["oid"]]
    h.status, h.filled = "Filled", 1.0               # filled; the portfolio lags
    rig.state.active_trades[o["oid"] + 1] = _Handle("PreSubmitted", 0.0, remaining=1.0)
    key = "WaveTest#w1" if waves else "WaveTest"
    for i in range(4):
        await rig.tick(f"10:0{1 + i}", 3 + 3 * i)
    trade = rig.slot(1).trade if waves else rig.rt.trade
    assert trade is not None and trade["close_reason"] is None
    assert not trade.get("stop_retired") and _stop_cancels(rig) == []
    assert key in rig.state.strategy_open_positions  # take profit still follows it
    rig.hold(o["short"], o["long"], 1)               # the legs appear
    await rig.tick("10:06", 30)
    rig.legs_gone(0)
    await rig.tick("10:07", 33)
    if waves:
        assert trade["close_reason"] is None         # one flat read is not enough
    await rig.tick("10:08", 36)
    assert trade["close_reason"] == "manual"
    assert _stop_cancels(rig) == [o["oid"] + 1]


@pytest.mark.asyncio
@pytest.mark.parametrize("waves", [True, False])
async def test_no_entry_until_positions_complete(monkeypatch, app_state, waves):
    rig = _WaveRig(monkeypatch, app_state, [WaveSpec("10:00", "11:00")] if waves else [])
    rig.hold(5100.0, 5050.0, 1)                      # held by hand, not yet downloaded
    rig.state.positions = []
    rig.state.positions_complete = False             # boot / reconnect
    await rig.tick("10:00", 0, refresh=False)
    await rig.tick("10:01", 3, refresh=False)
    assert rig.placed == []
    rig._sync_positions()
    await rig.tick("10:02", 6)                       # the download completes
    assert [o["short"] for o in rig.placed] == ([5090.0] if waves else [5100.0])


@pytest.mark.asyncio
@pytest.mark.parametrize("to_waves", [True, False])
async def test_mode_switch_refused_while_busy(monkeypatch, app_state, to_waves):
    from spx_trade_desk.strategy.engine import mode_switch_error
    waves = [WaveSpec("10:00", "11:00")]
    rig = _WaveRig(monkeypatch, app_state, [] if to_waves else waves)
    await rig.tick("10:00", 0)                       # a working entry in the current mode
    edited = Strategy.from_dict({**rig.strat.to_dict(),
                                 "waves": [w.to_dict() for w in waves] if to_waves else []})
    err = mode_switch_error(rig.state, rig.strat, edited)
    assert err == ("strategy WaveTest: waves can't be added or removed while it has a working "
                   "entry or an open spread; save again once it is flat")
    # editing the waves while keeping waves stays allowed
    if not to_waves:
        moved = Strategy.from_dict({**rig.strat.to_dict(),
                                    "waves": [WaveSpec("10:00", "11:30").to_dict()]})
        assert mode_switch_error(rig.state, rig.strat, moved) is None
    # once nothing is held, the switch is allowed
    rig.state.runtime.clear()
    rig.state.strategy_open_positions.clear()
    assert mode_switch_error(rig.state, rig.strat, edited) is None


@pytest.mark.asyncio
async def test_legacy_fill_on_top_of_held_lots_keeps_its_stop_while_positions_lag(monkeypatch,
                                                                                 app_state):
    """Lots already held at the strikes are not this trade's legs: they never let a lagging
    flat read cancel its stop."""
    rig = _WaveRig(monkeypatch, app_state, [], tp=TakeProfit(mode="pct_credit", value=0.5))
    rig.hold(5100.0, 5090.0, 1)                      # held by hand at the strikes A picks
    await rig.tick("10:00", 0)
    o = rig.order(0)
    assert o["short"] == 5100.0
    h = rig.state.active_trades[o["oid"]]
    h.status, h.filled = "Filled", 1.0               # filled; the portfolio lags
    rig.state.active_trades[o["oid"] + 1] = _Handle("PreSubmitted", 0.0, remaining=1.0)
    for i in range(4):
        await rig.tick(f"10:0{1 + i}", 3 + 3 * i)
    trade = rig.rt.trade
    assert trade is not None and not trade.get("legs_seen")
    assert not trade.get("stop_retired") and _stop_cancels(rig) == []
    assert not rig.rt.done and "WaveTest" in rig.state.strategy_open_positions
    rig.hold(5100.0, 5090.0, 1)                      # the trade's lot shows
    await rig.tick("10:06", 30)
    assert trade.get("legs_seen")
    rig.hold(5100.0, 5090.0, -1)                     # closed by hand; the old lot stays
    await rig.tick("10:07", 33)
    await rig.tick("10:08", 36)
    assert _stop_cancels(rig) == [o["oid"] + 1]


def test_mode_switch_refused_while_a_done_legacy_trade_has_a_working_stop(app_state):
    from spx_trade_desk.strategy.engine import get_runtime, mode_switch_error
    old = Strategy(name="WaveTest", direction="bull_put", conditions=[],
                   exit_rules=ExitRules(stop_loss=StopLoss(3.0)))
    new = Strategy.from_dict({**old.to_dict(), "waves": [WaveSpec("10:00", "11:00").to_dict()]})
    rt = get_runtime(app_state, "WaveTest")
    rt.entered = rt.done = True                      # take profit accepted, map entry popped
    rt.trade = {"candidate": A.to_dict(), "qty": 1, "stop_order_id": 77,
                "close_reason": "take_profit"}
    app_state.active_trades = {77: _Handle("PreSubmitted", 0.0, remaining=1.0)}
    assert mode_switch_error(app_state, old, new) is not None
    rt.trade["stop_retired"] = True                  # the stop watcher retired it
    assert mode_switch_error(app_state, old, new) is None
    rt.trade.pop("stop_retired")
    app_state.active_trades[77].status = "Filled"    # or the stop itself filled
    assert mode_switch_error(app_state, old, new) is None


@pytest.mark.asyncio
async def test_positions_loading_blocker_is_logged_once(monkeypatch, app_state, caplog):
    import logging
    rig = _WaveRig(monkeypatch, app_state, [WaveSpec("10:00", "11:00")])
    rig.state.positions_complete = False
    with caplog.at_level(logging.INFO, logger="spx_trade_desk.strategy.engine"):
        await rig.tick("10:00", 0, refresh=False)
        await rig.tick("10:01", 3, refresh=False)
    msgs = [r.getMessage() for r in caplog.records if "positions_loading" in r.getMessage()]
    assert len(msgs) == 1 and msgs[0].startswith("WaveTest:")
    assert rig.state.strategy_entry_blockers == {"WaveTest": "positions_loading"}
    await rig.tick("10:02", 6)
    assert rig.state.strategy_entry_blockers == {} and len(rig.placed) == 1


@pytest.mark.asyncio
async def test_legacy_strategy_unchanged_through_run_strategy_tick(monkeypatch, app_state):
    rig = _WaveRig(monkeypatch, app_state, [], budget=2000.0)
    rig.strat.conditions = [Condition(kind="entry_window",
                                      params={"start": "10:00", "end": "11:00"})]
    await rig.tick("10:00", 0)
    assert [(o["key"], o["short"], o["qty"]) for o in rig.placed] == [(None, 5100.0, 2)]
    rt = rig.rt
    assert rt.slots == {} and rt.pending is not None
    assert "WaveTest" in rig.state.strategy_open_positions
    rig.fill(0)
    await rig.tick("10:01", 3)
    assert rt.entered and rt.trade["qty"] == 2 and "wave" not in rt.trade
    await rig.tick("10:02", 6)
    assert len(rig.placed) == 1                      # one trade per cycle, as before


@pytest.mark.asyncio
@pytest.mark.parametrize("waves", [True, False])
async def test_take_profit_never_closes_hand_lots_after_a_stop(monkeypatch, app_state, waves):
    """The strategy's spread is stopped out, then the owner opens lots by hand at the same
    strikes: with the mark below the target the take profit closes nothing."""
    import spx_trade_desk.strategy.engine as eng
    rig = _WaveRig(monkeypatch, app_state, [WaveSpec("10:00", "11:00")] if waves else [],
                   tp=TakeProfit(mode="pct_credit", value=0.5))
    await rig.tick("10:00", 0)
    rig.fill(0)
    await rig.tick("10:01", 3)
    rig.stop(0)
    await rig.tick("10:02", 6)
    await rig.tick("10:03", 9)
    trade = rig.slot(1).trade if waves else rig.rt.trade
    assert trade["close_reason"] == "stop_loss"
    assert rig.state.strategy_open_positions == {}   # the legacy key goes with the close too
    o = rig.order(0)
    rig.hold(o["short"], o["long"], 3)               # hand lots at the strikes
    closes = []

    async def fake_flatten(*a, **k):
        closes.append(k.get("qty"))
        return True

    monkeypatch.setattr(eng, "maybe_flatten_at_take_profit", fake_flatten)
    key = "WaveTest#w1" if waves else "WaveTest"
    rig.state.strategy_open_positions[key] = A.to_dict()   # even if a key lingered
    await eng.take_profit_tick(rig.ib, rig.state, rig.bcast)
    assert closes == []
