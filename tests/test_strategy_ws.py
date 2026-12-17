"""Tests for Task 10: strategy WebSocket handlers + status-loop vix broadcast.

The handlers live in ws_handler.websocket_endpoint and are driven here by
injecting raw message strings (matching the shape a browser would send), then
inspecting the messages the endpoint pushes back. status_push_loop gains a
vix_update broadcast.
"""

import asyncio
import json

import pytest
from fastapi import WebSocketDisconnect

from spx_trade_desk.strategy import store as store
# Aliased: this file uses `ws` throughout for its FakeWS instances, so binding
# the module as `ws` here would shadow it confusingly (ws_handler.asyncio below).
from spx_trade_desk.web import ws as ws_handler
from spx_trade_desk.core.app_state import create_app_state
from spx_trade_desk.strategy.models import Strategy
from spx_trade_desk.web.ws import status_push_loop, websocket_endpoint


class FakeWS:
    """Minimal WebSocket: queues inbound messages, records outbound JSON."""

    def __init__(self, messages):
        self._queue = list(messages)
        self.sent = []
        self.accepted = False

    async def accept(self):
        self.accepted = True

    async def receive_text(self):
        if self._queue:
            return self._queue.pop(0)
        raise WebSocketDisconnect()

    async def send_text(self, text):
        self.sent.append(json.loads(text))

    def sent_by_type(self, msg_type):
        return [m for m in self.sent if m.get("type") == msg_type]


async def _noop_broadcast(message):
    pass


def _body(name="a"):
    return {
        "name": name,
        "direction": "bull_put",
        "conditions": [{"kind": "short_delta", "enabled": True,
                        "params": {"min": 0.1, "max": 0.3}}],
        "exit_rules": {"take_profit": None, "stop_loss": None, "hold_to_expire": False},
        "auto_execute": False,
        "armed": False,
        "target_expiry": "",
    }


@pytest.mark.asyncio
@pytest.mark.parametrize("msg", ["set_tab:lab", "set_tab:sim"])
async def test_set_tab_lab_and_legacy_sim_alias(app_state, msg):
    ws = FakeWS([msg])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert app_state.active_tab == "lab"


@pytest.mark.asyncio
async def test_set_tab_strategies_sends_strategy_list(app_state, tmp_path, monkeypatch):
    monkeypatch.setattr(store, "STRATEGIES_PATH", tmp_path / "strategies.json")
    ws = FakeWS(["set_tab:strategies"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert app_state.active_tab == "strategies"
    lists = ws.sent_by_type("strategy_list")
    # One strategy_list is pushed on connect (so a client opening any tab sees
    # strategies) and a second when the client requests the Strategies tab.
    assert len(lists) == 2
    assert all(l["data"]["strategies"] == [] for l in lists)
    assert all(l["data"]["kill_switch"] is False for l in lists)


@pytest.mark.asyncio
async def test_strategy_save_persists_and_sends_strategy_list(app_state, tmp_path, monkeypatch):
    p = tmp_path / "strategies.json"
    monkeypatch.setattr(store, "STRATEGIES_PATH", p)
    ws = FakeWS([f"strategy_save:{json.dumps(_body('a'))}"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert app_state.strategies["a"].direction == "bull_put"
    saved = store.load_strategies()
    assert "a" in saved
    lists = ws.sent_by_type("strategy_list")
    # The connect-time list is empty (nothing saved yet); the save ack carries "a".
    assert len(lists) == 2
    assert lists[0]["data"]["strategies"] == []
    assert lists[-1]["data"]["strategies"][0]["name"] == "a"


@pytest.mark.asyncio
async def test_strategy_save_persists_budget(app_state, tmp_path, monkeypatch):
    p = tmp_path / "strategies.json"
    monkeypatch.setattr(store, "STRATEGIES_PATH", p)
    body = _body("b")
    body["budget"] = 8000.0
    ws = FakeWS([f"strategy_save:{json.dumps(body)}"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert app_state.strategies["b"].budget == 8000.0
    assert store.load_strategies()["b"].budget == 8000.0


@pytest.mark.asyncio
async def test_strategy_save_rejects_budget_above_excess(app_state, monkeypatch):
    app_state.account_summary = {"ExcessLiquidity": 5000.0}
    body = _body("over")
    body["budget"] = 20000.0
    ws = FakeWS([f"strategy_save:{json.dumps(body)}"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    errs = ws.sent_by_type("strategy_error")
    assert len(errs) == 1
    assert "excess" in errs[0]["data"]["message"].lower()
    # Nothing persisted and no strategy entered state.
    assert "over" not in app_state.strategies


@pytest.mark.asyncio
async def test_strategy_save_allows_budget_when_excess_unknown(app_state, monkeypatch, tmp_path):
    # When liquidity is unknown (e.g. disconnected), a budget is not rejected.
    # Isolate STRATEGIES_PATH so the save does not pollute the real config file.
    monkeypatch.setattr(store, "STRATEGIES_PATH", tmp_path / "strategies.json")
    app_state.account_summary = {}
    body = _body("unknown")
    body["budget"] = 20000.0
    ws = FakeWS([f"strategy_save:{json.dumps(body)}"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert app_state.strategies["unknown"].budget == 20000.0
    assert ws.sent_by_type("strategy_error") == []


@pytest.mark.asyncio
async def test_strategy_arm_sets_armed(app_state):
    app_state.strategies["a"] = Strategy(name="a", direction="bull_put", conditions=[])
    ws = FakeWS(["strategy_arm:a"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert app_state.strategies["a"].armed is True


@pytest.mark.asyncio
async def test_strategy_arm_unknown_name_keeps_connection_open(app_state):
    # An unknown strategy name must not raise (and so must not cause the outer
    # handler to discard the client): the connection stays open and a
    # subsequent valid message is still processed.
    app_state.strategies["a"] = Strategy(name="a", direction="bull_put", conditions=[])
    ws = FakeWS(["strategy_arm:nonexistent", "strategy_arm:a"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    # The later message only reached the handler if the client survived the
    # unknown-name arm message (guarded branch) instead of dropping on KeyError.
    assert app_state.strategies["a"].armed is True


@pytest.mark.asyncio
async def test_strategy_disarm_clears_armed(app_state):
    app_state.strategies["a"] = Strategy(name="a", direction="bull_put", conditions=[],
                                         armed=True)
    ws = FakeWS(["strategy_disarm:a"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert app_state.strategies["a"].armed is False


@pytest.mark.asyncio
async def test_strategy_kill_switch_enables(app_state):
    ws = FakeWS(["strategy_kill_switch:true"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert app_state.auto_trade_kill_switch is True


@pytest.mark.asyncio
async def test_strategy_kill_switch_toggles_off(app_state):
    app_state.auto_trade_kill_switch = True
    ws = FakeWS(["strategy_kill_switch:false"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert app_state.auto_trade_kill_switch is False


@pytest.mark.asyncio
async def test_strategy_delete_removes_from_state_and_store(app_state, tmp_path, monkeypatch):
    p = tmp_path / "strategies.json"
    monkeypatch.setattr(store, "STRATEGIES_PATH", p)
    app_state.strategies["a"] = Strategy(name="a", direction="bull_put", conditions=[])
    store.save_strategy(None, app_state.strategies["a"])
    ws = FakeWS(["strategy_delete:a"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert "a" not in app_state.strategies
    assert "a" not in store.load_strategies()


@pytest.mark.asyncio
async def test_strategy_delete_handles_quoted_name(app_state, tmp_path, monkeypatch):
    """Regression: a JSON-stringifying client sends strategy_delete:\"a\"; the
    quoted name must still delete the strategy so it does NOT return on refresh."""
    p = tmp_path / "strategies.json"
    monkeypatch.setattr(store, "STRATEGIES_PATH", p)
    app_state.strategies["a"] = Strategy(name="a", direction="bull_put", conditions=[])
    store.save_strategy(None, app_state.strategies["a"])
    ws = FakeWS(['strategy_delete:"a"'])   # quoted name, as the old client sent

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert "a" not in app_state.strategies
    assert "a" not in store.load_strategies()


@pytest.mark.asyncio
async def test_strategy_arm_handles_quoted_name(app_state):
    app_state.strategies["a"] = Strategy(name="a", direction="bull_put", conditions=[])
    ws = FakeWS(['strategy_arm:"a"'])   # quoted name, as the old client sent

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert app_state.strategies["a"].armed is True


@pytest.mark.asyncio
async def test_status_push_loop_broadcasts_vix_update(monkeypatch):
    state = create_app_state()
    state.vix = 18.5
    messages = []

    async def broadcast_fn(message):
        messages.append(message)

    calls = {"n": 0}

    async def sleep_once_then_cancel(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] > 1:
            raise asyncio.CancelledError()

    monkeypatch.setattr(ws_handler.asyncio, "sleep", sleep_once_then_cancel)

    await status_push_loop(state, broadcast_fn)

    vix_msgs = [m for m in messages if m["type"] == "vix_update"]
    assert len(vix_msgs) >= 1
    assert vix_msgs[0]["data"]["vix"] == 18.5


@pytest.mark.asyncio
async def test_strategy_arm_resets_runtime(app_state):
    from spx_trade_desk.strategy.engine import get_runtime
    app_state.strategies["a"] = Strategy(name="a", direction="bull_put", conditions=[])
    rt = get_runtime(app_state, "a")
    rt.entered = True
    rt.done = True
    ws = FakeWS(["strategy_arm:a"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert app_state.strategies["a"].armed is True
    assert rt.entered is False      # re-arm resets the one-shot latch
    assert rt.trade is None


@pytest.mark.asyncio
async def test_strategy_arm_sends_strategy_list(app_state, tmp_path, monkeypatch):
    """Ack the arm back to the client so the button/status repaint (the missing
    feedback loop that made clicking Arm look like a no-op)."""
    monkeypatch.setattr(store, "STRATEGIES_PATH", tmp_path / "strategies.json")
    app_state.strategies["a"] = Strategy(name="a", direction="bull_put", conditions=[])
    ws = FakeWS(["strategy_arm:a"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert app_state.strategies["a"].armed is True
    lists = ws.sent_by_type("strategy_list")
    # The connect-time list reflects the pre-arm state; the arm ack carries armed=True.
    assert len(lists) == 2
    assert lists[0]["data"]["strategies"][0]["armed"] is False
    assert lists[-1]["data"]["strategies"][0]["armed"] is True


@pytest.mark.asyncio
async def test_strategy_disarm_sends_strategy_list(app_state, tmp_path, monkeypatch):
    """Ack the disarm back so the button returns to "Arm"."""
    monkeypatch.setattr(store, "STRATEGIES_PATH", tmp_path / "strategies.json")
    app_state.strategies["a"] = Strategy(name="a", direction="bull_put", conditions=[], armed=True)
    ws = FakeWS(["strategy_disarm:a"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert app_state.strategies["a"].armed is False
    lists = ws.sent_by_type("strategy_list")
    # The connect-time list reflects the pre-disarm state; the disarm ack carries armed=False.
    assert len(lists) == 2
    assert lists[0]["data"]["strategies"][0]["armed"] is True
    assert lists[-1]["data"]["strategies"][0]["armed"] is False


@pytest.mark.asyncio
async def test_strategy_save_returns_wave_rule_errors(app_state, tmp_path, monkeypatch):
    p = tmp_path / "strategies.json"
    monkeypatch.setattr(store, "STRATEGIES_PATH", p)
    no_stop = _body("WaveTest")
    no_stop["waves"] = [{"start": "13:00", "end": "13:30"}]
    bad_wave = _body("WaveBad")
    bad_wave["waves"] = [{"start": "14:00", "end": "13:30"}]
    ws = FakeWS([f"strategy_save:{json.dumps(no_stop)}", f"strategy_save:{json.dumps(bad_wave)}"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    msgs = [e["data"]["message"] for e in ws.sent_by_type("strategy_error")]
    assert msgs == ["a strategy with waves needs a stop-loss multiplier (and can't hold to expiry)",
                    "wave 1: start must not be after end"]
    assert "WaveTest" not in app_state.strategies and "WaveBad" not in app_state.strategies
    assert not p.exists()


@pytest.mark.asyncio
async def test_strategy_save_refuses_adding_waves_while_a_trade_is_working(app_state, tmp_path,
                                                                         monkeypatch):
    from spx_trade_desk.strategy.engine import get_runtime
    p = tmp_path / "strategies.json"
    monkeypatch.setattr(store, "STRATEGIES_PATH", p)
    app_state.strategies["WaveTest"] = Strategy.from_dict(_body("WaveTest"))
    get_runtime(app_state, "WaveTest").pending = {"order_id": 501, "candidate": {}, "qty": 1}
    body = _body("WaveTest")
    body["waves"] = [{"start": "13:00", "end": "13:30"}]
    body["exit_rules"] = {"stop_loss": {"multiplier": 3.0}}
    ws = FakeWS([f"strategy_save:{json.dumps(body)}"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    msgs = [e["data"]["message"] for e in ws.sent_by_type("strategy_error")]
    assert msgs == ["strategy WaveTest: waves can't be added or removed while it has a working "
                    "entry or an open spread; save again once it is flat"]
    assert app_state.strategies["WaveTest"].waves == []
    assert not p.exists()


# ---------------------------------------------------------------------------
# Per-wave status (piece 2, Task 11)
# ---------------------------------------------------------------------------
def _wave_strategy(name="WaveTest", armed=True):
    from spx_trade_desk.strategy.models import Strategy as _S
    body = _body(name)
    body["armed"] = armed
    body["exit_rules"] = {"stop_loss": {"multiplier": 3.0}}
    body["daily_stop_cap"] = 2
    body["waves"] = [
        {"start": "13:00", "end": "13:30", "reentries": 1},
        {"start": "13:00", "end": "14:00", "wait_for_previous": True},
        {"start": "14:30", "end": "15:00"},
    ]
    return _S.from_dict(body)


def _trade(short=5800.0, long=5790.0, qty=2, close_reason=None):
    return {"candidate": {"short_strike": short, "long_strike": long, "direction": "bull_put",
                          "width_points": short - long},
            "qty": qty, "close_reason": close_reason}


def _at(hh, mm):
    from datetime import datetime
    return datetime(2030, 3, 5, hh, mm)      # an ordinary Tuesday


def _w(wave, state, reason="", strikes=None, qty=None, reentries="0/0"):
    return {"wave": wave, "state": state, "reason": reason, "strikes": strikes, "qty": qty,
            "reentries": reentries}


def test_wave_status_states():
    from spx_trade_desk.strategy.engine import wave_status
    from spx_trade_desk.strategy.models import RuntimeState, SlotState
    strat = _wave_strategy()

    # Nothing has happened yet: every wave waits for its own start.
    assert wave_status(strat, None, _at(12, 30)) == [
        _w(1, "waiting", "before start", reentries="0/1"),
        _w(2, "waiting", "before start"),
        _w(3, "waiting", "before start")]

    # Wave 1's entry is working: wave 2 waits for it, wave 3 is before its start.
    rt = RuntimeState()
    rt.slots[1] = SlotState(wave=1, released_at="13:00",
                            pending={"order_id": 7, "candidate": _trade()["candidate"], "qty": 1})
    assert wave_status(strat, rt, _at(13, 15)) == [
        _w(1, "pending", strikes="5800/5790", qty=1, reentries="0/1"),
        _w(2, "waiting", "waiting for wave 1"),
        _w(3, "waiting", "before start")]

    # Wave 1 filled (releases wave 2, which scans).
    rt.slots[1] = SlotState(wave=1, released_at="13:00", entries=1, trade=_trade(5802.5, 5792.5),
                            first_fill_qty=2, first_fill_margin=1000.0)
    assert wave_status(strat, rt, _at(13, 15)) == [
        _w(1, "open", strikes="5802.5/5792.5", qty=2, reentries="0/1"),
        _w(2, "scanning"),
        _w(3, "waiting", "before start")]

    # Two stops today hit the daily cap: idle waves wait on it.
    rt.slots[1] = SlotState(wave=1, released_at="13:00", entries=1, first_fill_qty=2)
    rt.stops_today = 2
    assert wave_status(strat, rt, _at(13, 15)) == [
        _w(1, "waiting", "daily stop cap", reentries="0/1"),
        _w(2, "waiting", "daily stop cap"),
        _w(3, "waiting", "before start")]

    # Later: wave 1 stopped out after its re-entry, wave 2's window ended unused, wave 3 scans.
    rt.stops_today = 1
    rt.slots[1] = SlotState(wave=1, released_at="13:00", entries=2, reentries_used=1, done=True,
                            done_reason="stop_loss", trade=_trade(close_reason="stop_loss"))
    assert wave_status(strat, rt, _at(14, 45)) == [
        _w(1, "done", "stop_loss", strikes="5800/5790", qty=2, reentries="1/1"),
        _w(2, "done", "window ended"),
        _w(3, "scanning")]

    # The engine's own window_end and daily_cap done reasons read as words.
    rt.slots[2] = SlotState(wave=2, done=True, done_reason="window_end")
    rt.slots[3] = SlotState(wave=3, done=True, done_reason="daily_cap")
    out = wave_status(strat, rt, _at(14, 45))
    assert (out[1]["state"], out[1]["reason"]) == ("done", "window ended")
    assert (out[2]["state"], out[2]["reason"]) == ("done", "daily stop cap")

    # A disarmed strategy never scans.
    assert wave_status(_wave_strategy(armed=False), None, _at(14, 45))[2] == _w(
        3, "waiting", "not armed")


@pytest.mark.asyncio
async def test_ws_strategy_status_includes_waves(app_state):
    app_state.strategies["a"] = Strategy.from_dict(_body("a"))
    app_state.strategies["WaveTest"] = _wave_strategy()
    ws = FakeWS([])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    statuses = ws.sent_by_type("strategy_status")
    assert [m["data"]["name"] for m in statuses] == ["WaveTest"]    # wave strategies only
    waves = statuses[0]["data"]["waves"]
    assert [w["wave"] for w in waves] == [1, 2, 3]
    assert set(waves[0]) == {"wave", "state", "reason", "strikes", "qty", "reentries"}
    listed = {s["name"]: s for s in ws.sent_by_type("strategy_list")[0]["data"]["strategies"]}
    assert listed["a"] == app_state.strategies["a"].to_dict()      # legacy entry unchanged


@pytest.mark.asyncio
async def test_status_push_loop_broadcasts_wave_status(monkeypatch):
    state = create_app_state()
    state.strategies["a"] = Strategy.from_dict(_body("a"))
    state.strategies["WaveTest"] = _wave_strategy()
    messages = []

    async def broadcast_fn(message):
        messages.append(message)

    calls = {"n": 0}

    async def sleep_once_then_cancel(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] > 1:
            raise asyncio.CancelledError()

    monkeypatch.setattr(ws_handler.asyncio, "sleep", sleep_once_then_cancel)
    monkeypatch.setattr(ws_handler, "update_vix", lambda s: None)

    await status_push_loop(state, broadcast_fn)

    statuses = [m for m in messages if m["type"] == "strategy_status"]
    assert [m["data"]["name"] for m in statuses] == ["WaveTest"]


# ---------------------------------------------------------------------------
# Take profit fraction of credit (final review I3)
# ---------------------------------------------------------------------------
TP_MSG = ("take profit: the fraction of credit must be greater than 0 and less than 1 "
          "(0.5 = close at half the credit)")


@pytest.mark.asyncio
async def test_strategy_save_refuses_a_take_profit_fraction_of_1_or_more(app_state, tmp_path,
                                                                         monkeypatch):
    p = tmp_path / "strategies.json"
    monkeypatch.setattr(store, "STRATEGIES_PATH", p)
    body = _body("TpTest")
    body["exit_rules"] = {"take_profit": {"mode": "pct_credit", "value": 50}}
    ws = FakeWS([f"strategy_save:{json.dumps(body)}"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert [e["data"]["message"] for e in ws.sent_by_type("strategy_error")] == [TP_MSG]
    assert "TpTest" not in app_state.strategies and not p.exists()


@pytest.mark.asyncio
async def test_strategy_arm_refuses_a_take_profit_fraction_of_1_or_more(app_state):
    from spx_trade_desk.strategy.models import ExitRules, TakeProfit
    app_state.strategies["TpTest"] = Strategy(
        name="TpTest", direction="bull_put", conditions=[],
        exit_rules=ExitRules(take_profit=TakeProfit(mode="pct_credit", value=1.0)))
    ws = FakeWS(["strategy_arm:TpTest"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert app_state.strategies["TpTest"].armed is False
    assert [e["data"]["message"] for e in ws.sent_by_type("strategy_error")] == [
        f"strategy TpTest: {TP_MSG}"]
    assert ws.sent_by_type("strategy_list")                   # the button repaints as off


def test_discord_arm_refuses_a_take_profit_fraction_of_1_or_more(app_state):
    from spx_trade_desk.discord.bot import arm_strategy
    from spx_trade_desk.strategy.models import ExitRules, TakeProfit
    app_state.strategies["TpTest"] = Strategy(
        name="TpTest", direction="bull_put", conditions=[],
        exit_rules=ExitRules(take_profit=TakeProfit(mode="pct_credit", value=1.0)))
    assert arm_strategy(app_state, "TpTest") == {"ok": False,
                                                 "error": f"strategy TpTest: {TP_MSG}"}
    assert app_state.strategies["TpTest"].armed is False


# ---------------------------------------------------------------------------
# Delete refused while the strategy is busy (final review I4)
# ---------------------------------------------------------------------------
DELETE_MSG = ("strategy WaveTest: can't be deleted while it has a working entry, an open spread "
              "or a working stop; delete it once it is flat")


class _StopHandle:
    def __init__(self, status="PreSubmitted"):
        self.status, self.filled, self.remaining = status, 0.0, 1.0


def _busy_legacy_pending(state):
    from spx_trade_desk.strategy.engine import get_runtime
    get_runtime(state, "WaveTest").pending = {"order_id": 501, "candidate": {}, "qty": 1}


def _busy_legacy_open(state):
    from spx_trade_desk.strategy.engine import get_runtime
    rt = get_runtime(state, "WaveTest")
    rt.entered = True
    rt.trade = _trade()


def _busy_legacy_stop_working(state):
    from spx_trade_desk.strategy.engine import get_runtime
    rt = get_runtime(state, "WaveTest")
    rt.entered = rt.done = True                      # closed by take profit, stop not retired
    rt.trade = dict(_trade(close_reason="take_profit"), stop_order_id=77)
    state.active_trades = {77: _StopHandle()}


def _busy_slot_open(state):
    from spx_trade_desk.strategy.engine import get_runtime
    from spx_trade_desk.strategy.models import SlotState
    get_runtime(state, "WaveTest").slots[1] = SlotState(wave=1, trade=_trade())


def _busy_slot_stop_working(state):
    from spx_trade_desk.strategy.engine import get_runtime
    from spx_trade_desk.strategy.models import SlotState
    trade = dict(_trade(close_reason="take_profit"), stop_order_id=77)
    get_runtime(state, "WaveTest").slots[1] = SlotState(wave=1, trade=trade, done=True)
    state.active_trades = {77: _StopHandle()}


@pytest.mark.asyncio
@pytest.mark.parametrize("busy", [_busy_legacy_pending, _busy_legacy_open,
                                  _busy_legacy_stop_working, _busy_slot_open,
                                  _busy_slot_stop_working])
async def test_strategy_delete_refused_while_busy(app_state, tmp_path, monkeypatch, busy):
    p = tmp_path / "strategies.json"
    monkeypatch.setattr(store, "STRATEGIES_PATH", p)
    app_state.positions = []
    app_state.strategies["WaveTest"] = Strategy.from_dict(_body("WaveTest"))
    store.save_strategy(None, app_state.strategies["WaveTest"])
    busy(app_state)
    ws = FakeWS(["strategy_delete:WaveTest"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert [e["data"]["message"] for e in ws.sent_by_type("strategy_error")] == [DELETE_MSG]
    assert "WaveTest" in app_state.strategies and "WaveTest" in store.load_strategies()
    lists = ws.sent_by_type("strategy_list")
    assert lists and "WaveTest" in [s["name"] for s in lists[-1]["data"]["strategies"]]


@pytest.mark.asyncio
async def test_strategy_delete_allowed_once_flat(app_state, tmp_path, monkeypatch):
    from spx_trade_desk.strategy.engine import get_runtime
    monkeypatch.setattr(store, "STRATEGIES_PATH", tmp_path / "strategies.json")
    app_state.strategies["WaveTest"] = Strategy.from_dict(_body("WaveTest"))
    store.save_strategy(None, app_state.strategies["WaveTest"])
    rt = get_runtime(app_state, "WaveTest")
    rt.entered = rt.done = True
    rt.trade = dict(_trade(close_reason="stop_loss"), stop_order_id=77, stop_retired=True)
    ws = FakeWS(["strategy_delete:WaveTest"])

    await websocket_endpoint(ws, None, app_state, _noop_broadcast)

    assert ws.sent_by_type("strategy_error") == []
    assert "WaveTest" not in app_state.strategies and "WaveTest" not in store.load_strategies()
