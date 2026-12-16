# tests/test_ib_client.py
import asyncio
import logging
import time
from types import SimpleNamespace
import pytest
from unittest import mock
from ibapi.client import EClient

from spx_trade_desk.ib.client import IBClient


@pytest.mark.asyncio
async def test_connect_async_waits_for_next_valid_id(monkeypatch):
    client = IBClient()
    monkeypatch.setattr(EClient, "connect", lambda self, *a, **k: True)
    monkeypatch.setattr(EClient, "run", lambda self: None)
    task = asyncio.create_task(client.connect("127.0.0.1", 7497, 1, timeout=1))
    await asyncio.sleep(0.01)
    client.nextValidId(42)            # simulate the socket-thread callback
    await asyncio.wait_for(task, timeout=2)
    assert client._next_order_id == 42
    assert client.connected


@pytest.mark.asyncio
async def test_connect_async_times_out():
    client = IBClient()
    with pytest.raises(ConnectionError):
        with mock.patch.object(EClient, "connect", return_value=True), \
             mock.patch.object(EClient, "run", lambda self: None):
            await client.connect("127.0.0.1", 7497, 1, timeout=0.05)


def test_disconnect_sets_connected_false(monkeypatch):
    client = IBClient()
    client.connected = True
    disconnect_called = False
    def fake_disconnect(self):
        nonlocal disconnect_called
        disconnect_called = True
    monkeypatch.setattr(EClient, "disconnect", fake_disconnect)
    client.disconnect()
    assert not client.connected
    assert disconnect_called


# Task 3: one-shot requests
from ibapi.contract import Contract, ContractDetails


@pytest.mark.asyncio
async def test_req_contract_details_aggregates_until_end():
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    c = Contract(); c.symbol = "SPX"; c.secType = "IND"
    fut = asyncio.create_task(client.req_contract_details(c))
    await asyncio.sleep(0.01)
    assert len(client._requests) == 1
    req_id = next(iter(client._requests))
    cd = ContractDetails(); cd.contract = c
    client.contractDetails(req_id, cd)      # simulate socket thread
    client.contractDetailsEnd(req_id)
    result = await asyncio.wait_for(fut, timeout=1)
    assert len(result) == 1 and result[0].contract.symbol == "SPX"


@pytest.mark.asyncio
async def test_req_sec_def_opt_params_aggregates_until_end():
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    fut = asyncio.create_task(
        client.req_sec_def_opt_params("SPX", "", "IND", 123)
    )
    await asyncio.sleep(0.01)
    req_id = next(iter(client._requests))
    client.securityDefinitionOptionParameter(
        req_id, "SMART", 123, "SPXW", "100", ["20260821"], [5000.0])
    client.securityDefinitionOptionParameterEnd(req_id)
    result = await asyncio.wait_for(fut, timeout=1)
    assert result[0].tradingClass == "SPXW"
    assert result[0].expirations == ["20260821"]


@pytest.mark.asyncio
async def test_ib_error_resolves_pending_one_shot_request():
    """An IB error for a pending request reqId resolves its future (no hang).

    IB rejects some requests (error 200 contract-not-found, 321 invalid conId)
    with an error but no matching ...End callback. Without resolution the
    request future would never complete and awaiting callers hang forever.
    """
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    c = Contract(); c.symbol = "SPX"; c.secType = "IND"
    fut = asyncio.create_task(client.req_contract_details(c))
    await asyncio.sleep(0.01)
    req_id = next(iter(client._requests))
    client.error(req_id, 1787297870000, 200, "No security definition has been found", "")
    result = await asyncio.wait_for(fut, timeout=1)
    assert result == []                          # empty → caller marks contract unknown
    assert req_id not in client._requests


@pytest.mark.asyncio
async def test_error_signature_accepts_five_positional_args():
    """The ibapi decoder calls wrapper.error(reqId, errorTime, errorCode, errorString, advancedOrderRejectJson)."""
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    calls = []
    client.error_handler = lambda req_id, code, msg, contract: calls.append((req_id, code, msg))
    client.error(1, 1787297870000, 321, "Error validating request", "{}")
    await asyncio.sleep(0)   # error() schedules the handler via call_soon_threadsafe
    assert calls == [(1, 321, "Error validating request")]


# Task 4: historical bars
from datetime import datetime, timedelta
from ibapi.common import BarData


@pytest.mark.asyncio
async def test_req_historical_bars_accumulates_and_converts_dates(monkeypatch):
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    # Mock the request send: the real EClient.reqHistoricalData fires a 504
    # "Not connected" error on an unconnected client, which now resolves the
    # pending request (error-resolution fix) — so the test feeds bars manually.
    monkeypatch.setattr(EClient, "reqHistoricalData", lambda self, *a, **k: None)
    c = Contract(); c.symbol = "SPX"; c.secType = "IND"
    fut = asyncio.create_task(client.req_historical_bars(c))
    await asyncio.sleep(0.01)
    req_id = next(iter(client._requests))
    summer = BarData(); summer.date = 1724176800.0; summer.open = 1.0; summer.high = 2.0
    summer.low = 0.5; summer.close = 1.5; summer.volume = 10
    winter = BarData(); winter.date = 1734176800.0; winter.open = 2.0; winter.high = 3.0
    winter.low = 1.0; winter.close = 2.5; winter.volume = 20
    client.historicalData(req_id, summer)
    client.historicalData(req_id, winter)
    client.historicalDataEnd(req_id, "", "")
    bars = await asyncio.wait_for(fut, timeout=1)
    assert len(bars) == 2
    assert isinstance(bars[0].date, datetime)
    assert bars[0].date.utcoffset() == timedelta(hours=-4)   # 2024-08-20 is EDT
    assert bars[0].close == 1.5
    assert bars[1].date.utcoffset() == timedelta(hours=-5)   # 2024-12-14 is EST
    assert bars[1].close == 2.5


# Task 5: TickStream + Greeks + market-data callbacks
from spx_trade_desk.ib.client import BID, ASK, LAST, BID_SIZE, CALL_OPEN_INTEREST, TickStream


@pytest.mark.asyncio
async def test_tick_stream_maps_tick_price_and_size():
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    c = Contract(); c.symbol = "SPX"; c.secType = "OPT"
    stream = client._streams[1] = TickStream(1, c)

    client.tickPrice(1, BID, 3.40, None)
    client.tickPrice(1, ASK, 3.60, None)
    client.tickPrice(1, LAST, 3.50, None)
    client.tickSize(1, BID_SIZE, 5)
    client.tickSize(1, CALL_OPEN_INTEREST, 120)

    assert stream.bid == 3.40 and stream.ask == 3.60 and stream.last == 3.50
    assert stream.bid_size == 5
    assert stream.call_oi == 120
    assert stream.has_quote() and stream.received_any_tick()


@pytest.mark.asyncio
async def test_tick_option_computation_populates_model_greeks():
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    c = Contract(); c.symbol = "SPX"; c.secType = "OPT"
    stream = client._streams[2] = TickStream(2, c)

    client.tickOptionComputation(2, 13, 0, 0.18, 0.5, 3.5, 0.0, 0.003, 1.2, 0.05, 5200.0)

    assert stream.model_greeks.implied_vol == 0.18
    assert stream.model_greeks.delta == 0.5
    assert stream.model_greeks.gamma == 0.003
    assert stream.model_greeks.vega == 1.2

    client.tickOptionComputation(2, 13, 0, -1.0, -1.0, -1.0, -1.0, -1.0, -1.0, -1.0, -1.0)
    # -1.0 sentinel from IB → None (not the raw -1.0, not stale 0.18)
    assert stream.model_greeks.implied_vol is None
    assert stream.model_greeks.implied_vol != -1.0


# Task 6: subscribe/unsubscribe + fetch_snapshot (first-tick completion)
from unittest import mock
from ibapi.contract import Contract


@pytest.mark.asyncio
async def test_fetch_snapshot_returns_on_first_ticks(monkeypatch):
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    monkeypatch.setattr(EClient, "reqMktData", lambda self, *a, **k: None)
    monkeypatch.setattr(EClient, "cancelMktData", lambda self, *a, **k: None)

    contracts = []
    for i in range(3):
        c = Contract(); c.symbol = "SPX"; c.secType = "OPT"; c.strike = float(i)
        contracts.append(c)

    task = asyncio.create_task(client.fetch_snapshot(contracts, timeout=5.0))
    await asyncio.sleep(0.01)
    # simulate socket thread delivering one tick per contract
    for req_id, stream in list(client._streams.items()):
        client.tickPrice(req_id, 1, 3.50, None)
    streams = await asyncio.wait_for(task, timeout=1)
    assert len(streams) == 3
    assert all(s.bid == 3.50 for s in streams)
    assert len(client._streams) == 0      # cancelled


@pytest.mark.asyncio
async def test_fetch_snapshot_falls_back_to_timeout(monkeypatch):
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    monkeypatch.setattr(EClient, "reqMktData", lambda self, *a, **k: None)
    monkeypatch.setattr(EClient, "cancelMktData", lambda self, *a, **k: None)
    c = Contract(); c.symbol = "SPX"; c.secType = "OPT"
    streams = await client.fetch_snapshot([c], timeout=0.05)   # no ticks arrive
    assert len(streams) == 1
    assert not streams[0].received_any_tick()
    assert len(client._streams) == 0


# Task 7: OrderHandle + place/cancel/open-orders
from ibapi.order import Order
from ibapi.order_state import OrderState


@pytest.mark.asyncio
async def test_place_order_ack_and_fill_events(monkeypatch):
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    client._next_order_id = 100
    monkeypatch.setattr(EClient, "placeOrder", lambda self, *a, **k: None)

    c = Contract(); c.symbol = "SPX"; c.secType = "OPT"
    o = Order(); o.action = "BUY"; o.totalQuantity = 1; o.orderType = "LMT"; o.lmtPrice = 3.50
    handle = client.place_order(c, o)

    ack_task = asyncio.create_task(handle.ack(timeout=1))
    await asyncio.sleep(0.01)
    client.orderStatus(100, "PendingSubmit", 0, 1, 0.0, 1, 0, 0.0, 1, "", 0.0)
    client.orderStatus(100, "Submitted", 0, 1, 0.0, 1, 0, 0.0, 1, "", 0.0)
    await asyncio.wait_for(ack_task, timeout=1)
    assert handle.status == "Submitted"
    assert handle.ack_event.is_set()

    fill_task = asyncio.create_task(handle.wait_fill(timeout=1))
    client.orderStatus(100, "Filled", 1, 0, 3.50, 1, 0, 3.50, 1, "", 0.0)
    await asyncio.wait_for(fill_task, timeout=1)
    assert handle.filled == 1 and handle.avg_fill_price == 3.50


@pytest.mark.asyncio
async def test_order_status_fires_activated_event(monkeypatch):
    """Bracket-child activation: orderStatus fires activated_event exactly on the
    PreSubmitted -> non-PreSubmitted transition (IMPORTANT 1)."""
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    client._next_order_id = 100
    monkeypatch.setattr(EClient, "placeOrder", lambda self, *a, **k: None)

    c = Contract(); c.symbol = "SPX"; c.secType = "OPT"
    o = Order(); o.action = "BUY"; o.totalQuantity = 1; o.orderType = "STP LMT"; o.lmtPrice = 3.50
    handle = client.place_order(c, o)

    # Stage the bracket child at PreSubmitted; status_event fires, not activated.
    client.orderStatus(100, "PreSubmitted", 0, 1, 0.0, 1, 0, 0.0, 1, "", 0.0)
    for _ in range(3):
        await asyncio.sleep(0)
    assert handle.status == "PreSubmitted"
    assert handle.status_event.is_set()
    assert not handle.activated_event.is_set()

    # Parent fills -> child activates (PreSubmitted -> Submitted).
    client.orderStatus(100, "Submitted", 0, 1, 0.0, 1, 0, 0.0, 1, "", 0.0)
    for _ in range(3):
        await asyncio.sleep(0)
    assert handle.status == "Submitted"
    assert handle.activated_event.is_set()


@pytest.mark.asyncio
async def test_cancel_order(monkeypatch):
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    calls = []
    monkeypatch.setattr(EClient, "cancelOrder", lambda self, oid, oc: calls.append(oid))
    client.cancel_order(55)
    assert calls == [55]


# Task 8: account callbacks + execution records
from decimal import Decimal


@pytest.mark.asyncio
async def test_account_callbacks_populate_state_and_mark_dirty(monkeypatch):
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    monkeypatch.setattr(EClient, "reqAccountUpdates", lambda self, *a, **k: None)
    monkeypatch.setattr(EClient, "reqExecutions", lambda self, *a, **k: None)
    dirty = []
    client.on_account_dirty = lambda: dirty.append(True)

    client.req_account_updates(True)
    client.req_executions()
    client.updateAccountValue("NetLiquidation", "100000.0", "USD", "DU123")
    c = Contract(); c.symbol = "SPX"; c.secType = "OPT"
    client.updatePortfolio(c, Decimal(1), 5200.0, 5200.0, 5000.0, 200.0, 0.0, "DU123")
    client.accountDownloadEnd("DU123")

    assert client.account_values[0].tag == "NetLiquidation"
    assert client.portfolio[0].position == 1
    assert client.account_dirty
    # _mark_dirty routes on_account_dirty through call_soon_threadsafe, so flush
    # the loop before asserting the callback ran.
    for _ in range(3):
        await asyncio.sleep(0)
    # each account callback (value / portfolio / download-end) marks dirty
    assert dirty == [True, True, True]

    # execDetails -> commissionAndFeesReport linkage
    exec_stub = SimpleNamespace(execId="E1")
    client.execDetails(99, c, exec_stub)
    assert client.executions[-1].commission is None
    assert client._exec_by_id["E1"] is client.executions[-1]

    report_stub = SimpleNamespace(execId="E1")
    client.commissionAndFeesReport(report_stub)
    assert client.executions[-1].commission is report_stub
    assert client.executions[-1].contract is c
    assert client.executions[-1].execution is exec_stub
    # execDetails + commission report each mark dirty (flush loop again)
    for _ in range(3):
        await asyncio.sleep(0)
    assert dirty == [True, True, True, True, True]


# ---------------------------------------------------------------------------
# Account-value / portfolio upsert (no duplicate positions)
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_account_value_upserts_by_tag_currency():
    """Re-pushed account values replace in place; duplicates never accumulate."""
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    client.updateAccountValue("NetLiquidation", "100000.0", "USD", "DU123")
    client.updateAccountValue("NetLiquidation", "100500.0", "USD", "DU123")
    assert len(client.account_values) == 1
    assert client.account_values[0].value == "100500.0"
    # Different currency is a distinct key
    client.updateAccountValue("NetLiquidation", "1.0", "EUR", "DU123")
    assert len(client.account_values) == 2


@pytest.mark.asyncio
async def test_portfolio_upserts_and_removes_closed():
    """Same contract re-pushed each account cycle updates in place; position=0
    (fully closed) removes the entry."""
    client = IBClient()
    client._loop = asyncio.get_running_loop()

    def make_contract(con_id=0):
        c = Contract()
        c.symbol = "SPX"; c.secType = "OPT"; c.conId = con_id
        c.lastTradeDateOrContractMonth = "20260821"; c.strike = 7680.0; c.right = "P"
        return c

    c = make_contract(con_id=12345)
    client.updatePortfolio(c, Decimal(1), 4.0, 400.0, 3.5, 0.5, 0.0, "DU123")
    client.updatePortfolio(c, Decimal(1), 4.2, 420.0, 3.5, 0.7, 0.0, "DU123")
    assert len(client.portfolio) == 1
    assert client.portfolio[0].marketPrice == 4.2
    assert client.portfolio[0].position == 1

    # Fully closed → removed, not kept as a phantom position
    client.updatePortfolio(c, Decimal(0), 0.0, 0.0, 3.5, 0.0, 0.0, "DU123")
    assert client.portfolio == []


@pytest.mark.asyncio
async def test_portfolio_separates_distinct_contracts():
    """Two different contracts on the same account are distinct positions."""
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    a = Contract(); a.symbol = "SPY"; a.secType = "STK"; a.conId = 1
    b = Contract(); b.symbol = "SPX"; b.secType = "OPT"; b.conId = 2
    b.lastTradeDateOrContractMonth = "20260821"; b.strike = 7680.0; b.right = "P"
    client.updatePortfolio(a, Decimal(-100), 700.0, -70000.0, 710.0, -1000.0, 0.0, "DU123")
    client.updatePortfolio(b, Decimal(1), 4.0, 400.0, 3.5, 0.5, 0.0, "DU123")
    assert len(client.portfolio) == 2
    assert {p.contract.symbol for p in client.portfolio} == {"SPY", "SPX"}


@pytest.mark.asyncio
async def test_req_account_updates_clears_on_subscribe(monkeypatch):
    """(Re)subscribing resets the account lists so reconnects don't double up."""
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    monkeypatch.setattr(EClient, "reqAccountUpdates", lambda self, *a, **k: None)
    client.updateAccountValue("NetLiquidation", "1", "USD", "DU123")
    client.req_account_updates(True)
    assert client.account_values == []
    # Unsubscribe does not clear
    client.updateAccountValue("NetLiquidation", "2", "USD", "DU123")
    client.req_account_updates(False)
    assert len(client.account_values) == 1


@pytest.mark.asyncio
async def test_account_download_flag_and_position_refresh_stamp(monkeypatch, app_state):
    """A (re)subscribe clears the download flag until accountDownloadEnd; each position
    refresh is stamped, and marked complete only when read after the download ended."""
    from spx_trade_desk.ib.account import refresh_account_state
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    monkeypatch.setattr(EClient, "reqAccountUpdates", lambda self, *a, **k: None)
    client.req_account_updates(True)
    assert client.account_download_complete is False
    seq = app_state.positions_seq
    refresh_account_state(client, app_state)
    assert app_state.positions_seq == seq + 1 and app_state.positions_complete is False
    client.accountDownloadEnd("U***12345")
    assert client.account_download_complete is True
    refresh_account_state(client, app_state)
    assert app_state.positions_seq == seq + 2 and app_state.positions_complete is True
    client.req_account_updates(True)                   # a reconnect's re-subscribe
    refresh_account_state(client, app_state)
    assert app_state.positions_complete is False


# ---------------------------------------------------------------------------
# place_order modify (same orderId) — CRITICAL fix
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_place_order_modify_reuses_order_id(monkeypatch):
    """A place_order with an explicit order_id is a true modify: no new id is
    allocated and the existing handle is updated in place."""
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    client._next_order_id = 100
    placed = []
    monkeypatch.setattr(EClient, "placeOrder",
                        lambda self, oid, contract, order: placed.append(oid))

    c = Contract(); c.symbol = "SPX"; c.secType = "OPT"
    o = Order(); o.action = "BUY"; o.totalQuantity = 1; o.orderType = "LMT"; o.lmtPrice = 3.50
    handle = client.place_order(c, o)
    assert handle.order_id == 100
    assert o.orderId == 100

    o.lmtPrice = 3.60
    handle2 = client.place_order(c, o, order_id=handle.order_id)

    assert handle2 is handle
    assert handle.order_id == 100
    assert o.orderId == 100
    assert handle.order.lmtPrice == 3.60
    assert client._next_order_id == 101        # modify did not allocate a fresh id
    assert placed == [100, 100]
    assert len(client._orders) == 1


# ---------------------------------------------------------------------------
# One-shot request timeouts — IMPORTANT 3
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_req_contract_details_times_out_when_no_end(monkeypatch):
    """A one-shot request with no ...End callback resolves empty after the
    per-request timeout instead of hanging forever."""
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    monkeypatch.setattr(EClient, "reqContractDetails", lambda self, *a, **k: None)
    c = Contract(); c.symbol = "SPX"; c.secType = "IND"

    result = await client.req_contract_details(c, timeout=0.05)

    assert result == []
    assert len(client._requests) == 0


@pytest.mark.asyncio
async def test_req_historical_bars_times_out_when_no_end(monkeypatch):
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    monkeypatch.setattr(EClient, "reqHistoricalData", lambda self, *a, **k: None)
    c = Contract(); c.symbol = "SPX"; c.secType = "IND"

    result = await client.req_historical_bars(c, timeout=0.05)

    assert result == []
    assert len(client._requests) == 0


@pytest.mark.asyncio
async def test_req_sec_def_opt_params_times_out_when_no_end(monkeypatch):
    """req_sec_def_opt_params also bounds its wait: no ...End callback and no
    error resolves to [] after the per-request timeout."""
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    monkeypatch.setattr(EClient, "reqSecDefOptParams", lambda self, *a, **k: None)

    result = await client.req_sec_def_opt_params("SPX", "", "IND", 123, timeout=0.05)

    assert result == []
    assert len(client._requests) == 0


# ---------------------------------------------------------------------------
# unsubscribe_all — MINOR
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_unsubscribe_all_clears_all_streams(monkeypatch):
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    monkeypatch.setattr(EClient, "reqMktData", lambda self, *a, **k: None)
    monkeypatch.setattr(EClient, "cancelMktData", lambda self, *a, **k: None)
    c1 = Contract(); c1.symbol = "SPX"; c1.secType = "OPT"
    c2 = Contract(); c2.symbol = "SPX"; c2.secType = "OPT"
    client.subscribe_tick(c1)
    client.subscribe_tick(c2)
    assert len(client._streams) == 2

    client.unsubscribe_all()

    assert len(client._streams) == 0


# ---------------------------------------------------------------------------
# Snapshot grace window — IMPORTANT 2
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_fetch_snapshot_grace_window_lets_late_oi_greeks_land(monkeypatch):
    """A quote tick completes the batch first, but the grace window lets the
    OI/greeks burst land before cancel so the snapshot keeps call_oi/gamma."""
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    monkeypatch.setattr(EClient, "reqMktData", lambda self, *a, **k: None)
    monkeypatch.setattr(EClient, "cancelMktData", lambda self, *a, **k: None)
    c = Contract(); c.symbol = "SPX"; c.secType = "OPT"; c.strike = 5200.0

    task = asyncio.create_task(
        client.fetch_snapshot([c], generic="101", timeout=5.0, grace=0.2))
    await asyncio.sleep(0.01)
    req_id = next(iter(client._streams))
    client.tickPrice(req_id, BID, 3.50, None)   # quote completes the batch first

    async def late_ticks():
        await asyncio.sleep(0.05)
        client.tickSize(req_id, CALL_OPEN_INTEREST, 120)
        client.tickOptionComputation(req_id, 13, 0, 0.18, 0.5, 3.5, 0.0, 0.003, 1.2, 0.05, 5200.0)
    late = asyncio.create_task(late_ticks())

    streams = await asyncio.wait_for(task, timeout=1)
    await late

    assert len(streams) == 1
    assert streams[0].bid == 3.50
    assert streams[0].call_oi == 120
    assert streams[0].model_greeks.gamma == 0.003
    assert len(client._streams) == 0


@pytest.mark.asyncio
async def test_error_fires_snapshot_done_when_pending_empties(monkeypatch):
    """A stream error (e.g. contract-not-found) drops its reqId from the pending
    batch; when it was the last stream, the batch's done event fires (mirrors _on_stream_tick)."""
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    monkeypatch.setattr(EClient, "reqMktData", lambda self, *a, **k: None)
    monkeypatch.setattr(EClient, "cancelMktData", lambda self, *a, **k: None)
    c = Contract(); c.symbol = "SPX"; c.secType = "OPT"

    task = asyncio.create_task(
        client.fetch_snapshot([c], generic="101", timeout=5.0, grace=0.0))
    await asyncio.sleep(0.01)
    req_id = next(iter(client._streams))
    client.error(req_id, 0, 200, "No security definition has been found", "")

    streams = await asyncio.wait_for(task, timeout=1)

    assert len(streams) == 1
    assert len(client._streams) == 0


# ---------------------------------------------------------------------------
# Line budget + per-call snapshot batches (chain service SP1)
# ---------------------------------------------------------------------------
from spx_trade_desk.core import config as _cfg
from spx_trade_desk.ib.line_budget import LineBudgetExceeded, split_lines


def _opt(k):
    c = Contract(); c.symbol = "SPX"; c.secType = "OPT"; c.strike = float(k)
    return c


def _quiet(monkeypatch, sent=None):
    monkeypatch.setattr(EClient, "reqMktData",
                        lambda self, *a, **k: sent.append(a[0]) if sent is not None else None)
    monkeypatch.setattr(EClient, "cancelMktData", lambda self, *a, **k: None)


def test_default_client_uses_configured_split():
    assert IBClient().line_budget.shares() == split_lines(
        _cfg.MARKET_DATA_LINES, _cfg.CHAIN_STREAM_MAX_LINES_CAP)


def test_a_new_client_has_not_seen_its_first_order():
    """The order path tags the first order of a connection; the flag is declared here, not set from outside."""
    assert IBClient()._perf_first_order_seen is False


def test_subscribe_tick_refuses_past_share_capacity_and_recovers(monkeypatch):
    _quiet(monkeypatch)
    client = IBClient(line_shares={"fixed": 1, "order": 1, "poll": 1, "stream": 2})
    s1 = client.subscribe_tick(_opt(1), "", share="fixed")
    with pytest.raises(LineBudgetExceeded):
        client.subscribe_tick(_opt(2), "", share="fixed")
    client.unsubscribe_tick(s1.req_id)
    client.subscribe_tick(_opt(2), "", share="fixed")
    assert client.line_budget.used("fixed") == 1


def test_refused_subscribe_sends_nothing(monkeypatch):
    sent = []
    _quiet(monkeypatch, sent)
    client = IBClient(line_shares={"fixed": 0, "order": 0, "poll": 0, "stream": 0})
    with pytest.raises(LineBudgetExceeded):
        client.subscribe_tick(_opt(1))
    assert sent == [] and client._streams == {}


@pytest.mark.asyncio
async def test_concurrent_fetch_snapshots_keep_separate_batches(monkeypatch):
    _quiet(monkeypatch)
    client = IBClient(line_shares={"fixed": 4, "order": 4, "poll": 10, "stream": 0})
    client._loop = asyncio.get_running_loop()
    t_a = asyncio.create_task(client.fetch_snapshot([_opt(1), _opt(2)], timeout=5.0, grace=0.0))
    await asyncio.sleep(0.01)
    t_b = asyncio.create_task(client.fetch_snapshot([_opt(3)], timeout=5.0, grace=0.0))
    await asyncio.sleep(0.01)
    ids = sorted(client._streams)            # a's two req ids, then b's
    client.tickPrice(ids[2], BID, 1.0, None)
    b = await asyncio.wait_for(t_b, timeout=1)
    assert [s.bid for s in b] == [1.0]
    assert not t_a.done()                    # a still waits on its own ticks
    client.tickPrice(ids[0], BID, 2.0, None)
    client.tickPrice(ids[1], BID, 3.0, None)
    a = await asyncio.wait_for(t_a, timeout=1)
    assert [s.bid for s in a] == [2.0, 3.0]
    assert client.line_budget.used("poll") == 0


@pytest.mark.asyncio
async def test_fetch_snapshot_larger_than_share_raises(monkeypatch):
    _quiet(monkeypatch)
    client = IBClient(line_shares={"fixed": 0, "order": 0, "poll": 2, "stream": 0})
    with pytest.raises(ValueError):
        await client.fetch_snapshot([_opt(1), _opt(2), _opt(3)], timeout=0.01)


@pytest.mark.asyncio
async def test_cancelled_fetch_snapshot_releases_lines(monkeypatch):
    _quiet(monkeypatch)
    client = IBClient(line_shares={"fixed": 0, "order": 0, "poll": 2, "stream": 0})
    client._loop = asyncio.get_running_loop()
    t = asyncio.create_task(client.fetch_snapshot([_opt(1), _opt(2)], timeout=5.0, grace=0.0))
    await asyncio.sleep(0.01)
    assert client.line_budget.used("poll") == 2
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert client.line_budget.used("poll") == 0 and client._streams == {}


# Final-review fixes: stream freshness and line release on a failed request
def test_tick_stream_records_a_monotonic_last_tick_time():
    s = TickStream(7, None)
    assert s.last_tick_mono == 0.0
    before = time.monotonic()
    s._mark(has_quote=False)
    assert before <= s.last_tick_mono <= time.monotonic()
    first = s.last_tick_mono
    s._mark(has_quote=True)
    assert s.last_tick_mono >= first


def test_subscribe_tick_releases_its_line_if_the_request_raises(monkeypatch):
    client = IBClient()

    def boom(self, *a, **k):
        raise RuntimeError("not connected")

    monkeypatch.setattr(EClient, "reqMktData", boom)
    c = Contract(); c.symbol = "SPX"; c.secType = "OPT"
    used_before = client.line_budget.used("stream")
    with pytest.raises(RuntimeError):
        client.subscribe_tick(c, "101", share="stream")
    assert client.line_budget.used("stream") == used_before
    assert not client._streams and not client._stream_share


@pytest.mark.asyncio
async def test_req_contract_details_records_a_span():
    from spx_trade_desk.core.perf import perf
    perf.reset()
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    c = Contract(); c.symbol = "SPX"; c.secType = "IND"
    fut = asyncio.create_task(client.req_contract_details(c))
    await asyncio.sleep(0.01)
    req_id = next(iter(client._requests))
    cd = ContractDetails(); cd.contract = c
    client.contractDetails(req_id, cd)
    client.contractDetailsEnd(req_id)
    await asyncio.wait_for(fut, timeout=1)
    assert perf.snapshot()["metrics"]["ib.details"]["n"] == 1


# Data-lane pacing (RequestPacer)
class _CountingPacer:
    def __init__(self):
        self.acquired = 0
        self.debited = 0

    async def acquire(self, n=1):
        self.acquired += n
        return 0.0

    def debit(self, n=1):
        self.debited += n


class _GatePacer(_CountingPacer):
    """Lets the first request through and blocks the second until the gate opens."""

    def __init__(self):
        super().__init__()
        self.gate = asyncio.Event()

    async def acquire(self, n=1):
        self.acquired += n
        if self.acquired >= 2:
            await self.gate.wait()
        return 0.0


@pytest.mark.asyncio
async def test_fetch_snapshot_acquires_per_request_and_debits_the_cancels(monkeypatch):
    _quiet(monkeypatch)
    pacer = _CountingPacer()
    client = IBClient(line_shares={"fixed": 0, "order": 0, "poll": 5, "stream": 0}, pacer=pacer)
    client._loop = asyncio.get_running_loop()
    await client.fetch_snapshot([_opt(1), _opt(2), _opt(3)], timeout=0.01, grace=0.0)
    assert pacer.acquired == 3 and pacer.debited == 3


@pytest.mark.asyncio
async def test_cancelled_snapshot_sends_cancels_only_for_requests_that_went_out(monkeypatch):
    sent, cancelled = [], []
    _quiet(monkeypatch, sent)
    monkeypatch.setattr(EClient, "cancelMktData", lambda self, req_id, *a, **k: cancelled.append(req_id))
    pacer = _GatePacer()
    client = IBClient(line_shares={"fixed": 0, "order": 0, "poll": 5, "stream": 0}, pacer=pacer)
    client._loop = asyncio.get_running_loop()
    t = asyncio.create_task(client.fetch_snapshot([_opt(1), _opt(2), _opt(3)], timeout=5.0, grace=0.0))
    await asyncio.sleep(0.01)                    # request 1 is out, request 2 waits at the pacer
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert len(sent) == 1 and cancelled == sent  # no cancel for requests IB never saw
    assert pacer.debited == 1
    assert client.line_budget.used("poll") == 0 and client._streams == {}


@pytest.mark.asyncio
async def test_subscribe_tick_paced_waits_for_the_pacer_then_takes_a_line(monkeypatch):
    _quiet(monkeypatch)
    pacer = _CountingPacer()
    client = IBClient(line_shares={"fixed": 0, "order": 0, "poll": 0, "stream": 2}, pacer=pacer)
    stream = await client.subscribe_tick_paced(_opt(1), "101", share="stream")
    assert pacer.acquired == 1 and stream.req_id in client._streams
    assert client.line_budget.used("stream") == 1


@pytest.mark.asyncio
async def test_a_cancelled_paced_subscribe_leaks_no_line(monkeypatch):
    _quiet(monkeypatch)
    pacer = _GatePacer()
    pacer.acquired = 1                           # the next acquire blocks
    client = IBClient(line_shares={"fixed": 0, "order": 0, "poll": 0, "stream": 2}, pacer=pacer)
    t = asyncio.create_task(client.subscribe_tick_paced(_opt(1), "101", share="stream"))
    await asyncio.sleep(0.01)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert client.line_budget.used("stream") == 0 and client._streams == {}


def test_default_client_gets_a_pacer_from_the_config():
    from spx_trade_desk.core import config
    pacer = IBClient().pacer
    assert pacer.rate == config.IB_REQUEST_RATE and pacer.burst == config.IB_REQUEST_BURST


@pytest.mark.asyncio
async def test_req_chain_contract_details_sends_one_partial_contract(monkeypatch):
    from ibapi.const import UNSET_DOUBLE
    from spx_trade_desk.core.perf import perf
    perf.reset()
    sent = []
    monkeypatch.setattr(EClient, "reqContractDetails", lambda self, req_id, contract: sent.append(contract))
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    t = asyncio.create_task(client.req_chain_contract_details("SPX", "20261005", "SPXW"))
    await asyncio.sleep(0.01)
    (c,) = sent
    assert (c.symbol, c.secType, c.exchange, c.currency) == ("SPX", "OPT", "SMART", "USD")
    assert (c.lastTradeDateOrContractMonth, c.tradingClass) == ("20261005", "SPXW")
    assert c.right == "" and c.strike == UNSET_DOUBLE       # partial: no strike, no right
    client.contractDetailsEnd(next(iter(client._requests)))
    assert await asyncio.wait_for(t, timeout=1) == []
    assert perf.snapshot()["metrics"]["ib.chain_details"]["n"] == 1


# Error 101 (max number of tickers): release the refused line and cap the budget
@pytest.mark.asyncio
async def test_error_101_on_a_stream_releases_its_line_marks_it_failed_and_caps_the_budget(monkeypatch, caplog):
    from spx_trade_desk.core.perf import perf
    perf.reset()
    _quiet(monkeypatch)
    client = IBClient()                                    # default split: fixed 4, order 4, poll 12, stream 78
    client._loop = asyncio.get_running_loop()
    for i in range(4):
        client.subscribe_tick(_opt(i), "", share="fixed")
    for i in range(70):
        client.subscribe_tick(_opt(100 + i), "101", share="stream")
    refused = client.subscribe_tick(_opt(999), "101", share="stream")          # IB says no
    with caplog.at_level(logging.WARNING):
        client.error(refused.req_id, 0, 101, "Max number of tickers has been reached", "")
        await asyncio.sleep(0)                             # the socket-thread callback hops onto the loop
    assert refused.failed_code == 101
    assert refused.req_id not in client._streams and refused.req_id not in client._stream_share
    assert client.line_budget.used("stream") == 70
    assert client.line_budget.capacity("stream") == 54     # 98 planned lines shrunk to the 74 in use
    assert client.line_budget.capacity("fixed") == 4 and client.line_budget.capacity("order") == 4
    assert perf.counter("ib.error_101") == 1
    assert "capping the budget at 74" in caplog.text


@pytest.mark.asyncio
async def test_the_101_advice_names_the_lines_to_configure_when_they_are_above_the_minimum(monkeypatch, caplog):
    _quiet(monkeypatch)
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    for i in range(4):
        client.subscribe_tick(_opt(i), "", share="fixed")
    for i in range(70):
        client.subscribe_tick(_opt(100 + i), "101", share="stream")
    refused = client.subscribe_tick(_opt(999), "101", share="stream")
    with caplog.at_level(logging.WARNING):
        client.error(refused.req_id, 0, 101, "Max number of tickers has been reached", "")
        await asyncio.sleep(0)
    assert "set MARKET_DATA_LINES <= 74" in caplog.text


@pytest.mark.asyncio
async def test_the_101_advice_never_recommends_less_than_the_minimum_the_app_can_run_on(monkeypatch, caplog):
    from spx_trade_desk.ib import line_budget
    _quiet(monkeypatch)
    client = IBClient(line_shares={"fixed": 10, "order": 0, "poll": 0, "stream": 10})
    client._loop = asyncio.get_running_loop()
    for i in range(3):
        client.subscribe_tick(_opt(i), "", share="fixed")
    refused = client.subscribe_tick(_opt(999), "101", share="stream")          # IB granted only 3 lines
    with caplog.at_level(logging.WARNING):
        client.error(refused.req_id, 0, 101, "Max number of tickers has been reached", "")
        await asyncio.sleep(0)
    assert "MARKET_DATA_LINES <= 3" not in caplog.text
    assert "below the minimum of 24" in caplog.text and "MARKET_DATA_LINES = 24" in caplog.text
    assert line_budget.MIN_MARKET_DATA_LINES == 24


@pytest.mark.asyncio
async def test_a_burst_of_101_refusals_converges_on_the_lines_actually_granted(monkeypatch):
    _quiet(monkeypatch)
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    for i in range(4):
        client.subscribe_tick(_opt(i), "", share="fixed")
    for i in range(70):
        client.subscribe_tick(_opt(100 + i), "101", share="stream")
    refused = [client.subscribe_tick(_opt(900 + i), "101", share="stream") for i in range(3)]
    for s in refused:
        client.error(s.req_id, 0, 101, "Max number of tickers has been reached", "")
    await asyncio.sleep(0)
    assert all(s.failed_code == 101 for s in refused)
    assert client.line_budget.used("stream") == 70
    assert client.line_budget.capacity("stream") == 54     # never below what IB actually granted


@pytest.mark.asyncio
async def test_error_101_for_an_untracked_request_changes_nothing(monkeypatch):
    _quiet(monkeypatch)
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    before = client.line_budget.shares()
    client.error(424242, 0, 101, "Max number of tickers has been reached", "")
    await asyncio.sleep(0)
    assert client.line_budget.shares() == before


@pytest.mark.asyncio
async def test_error_101_mid_snapshot_settles_the_batch_and_releases_each_line_once(monkeypatch):
    _quiet(monkeypatch)
    client = IBClient(line_shares={"fixed": 0, "order": 0, "poll": 3, "stream": 0},
                      pacer=_CountingPacer())
    client._loop = asyncio.get_running_loop()
    releases = []
    original_release = client.line_budget.release
    client.line_budget.release = lambda share, n=1: (releases.append((share, n)), original_release(share, n))[1]
    t = asyncio.create_task(client.fetch_snapshot([_opt(1), _opt(2), _opt(3)], timeout=5.0, grace=0.0))
    await asyncio.sleep(0.01)
    ids = sorted(client._streams)
    client.tickPrice(ids[0], BID, 1.0, None)
    client.tickPrice(ids[1], BID, 2.0, None)
    client.error(ids[2], 0, 101, "Max number of tickers has been reached", "")   # the third line is refused
    streams = await asyncio.wait_for(t, timeout=1)                               # the batch must not hang
    assert [s.bid for s in streams] == [1.0, 2.0, None]
    assert streams[2].failed_code == 101
    assert len(releases) == 3                                  # one release per line: no double release
    assert client.line_budget.used("poll") == 0 and client._streams == {}


@pytest.mark.asyncio
async def test_req_historical_bars_reports_the_error_that_ended_it(monkeypatch):
    """``on_error`` hears the IB error that resolved a one-shot bar request early (162, 10197:
    another session holds the data); the bars delivered before it are still returned."""
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    monkeypatch.setattr(EClient, "reqHistoricalData", lambda self, *a, **k: None)
    c = Contract(); c.symbol = "SPX"; c.secType = "IND"
    heard = []
    fut = asyncio.create_task(client.req_historical_bars(c, on_error=lambda *e: heard.append(e)))
    await asyncio.sleep(0.01)
    req_id = next(iter(client._requests))
    bar = BarData(); bar.date = 1724176800.0; bar.open = bar.high = bar.low = bar.close = 1.0
    client.historicalData(req_id, bar)
    client.error(req_id, 0, 10197, "invented: competing session")
    bars = await asyncio.wait_for(fut, timeout=1)
    assert len(bars) == 1
    assert heard == [(10197, "invented: competing session")]


@pytest.mark.asyncio
async def test_req_historical_bars_without_error_does_not_call_on_error(monkeypatch):
    client = IBClient()
    client._loop = asyncio.get_running_loop()
    monkeypatch.setattr(EClient, "reqHistoricalData", lambda self, *a, **k: None)
    c = Contract(); c.symbol = "SPX"; c.secType = "IND"
    heard = []
    fut = asyncio.create_task(client.req_historical_bars(c, on_error=lambda *e: heard.append(e)))
    await asyncio.sleep(0.01)
    client.historicalDataEnd(next(iter(client._requests)), "", "")
    assert await asyncio.wait_for(fut, timeout=1) == []
    assert heard == []


# History requests for the Lab take the data lane; the chart's own bars and orders never do.
def _index_contract():
    c = Contract(); c.symbol = "SPX"; c.secType = "IND"
    return c


@pytest.mark.asyncio
async def test_paced_historical_request_waits_for_the_pacer_before_anything_is_sent(monkeypatch):
    sent = []
    monkeypatch.setattr(EClient, "reqHistoricalData", lambda self, req_id, *a, **k: sent.append(req_id))
    pacer = _GatePacer()
    pacer.acquired = 1                           # the next acquire blocks until the gate opens
    client = IBClient(pacer=pacer)
    client._loop = asyncio.get_running_loop()
    t = asyncio.create_task(client.req_historical_bars_paced(
        _index_contract(), end_date_time="20260702-00:00:00", duration="1 D"))
    await asyncio.sleep(0.01)
    assert sent == [] and client._requests == {}          # held at the pacer: nothing reached TWS
    pacer.gate.set()
    await asyncio.sleep(0.01)
    assert len(sent) == 1
    bar = BarData(); bar.date = 1724176800.0; bar.open = bar.high = bar.low = bar.close = 1.0
    client.historicalData(sent[0], bar)
    client.historicalDataEnd(sent[0], "", "")
    bars = await asyncio.wait_for(t, timeout=1)
    assert len(bars) == 1 and pacer.acquired == 2         # one pacer token per request


@pytest.mark.asyncio
async def test_a_cancelled_paced_historical_request_sends_nothing(monkeypatch):
    sent = []
    monkeypatch.setattr(EClient, "reqHistoricalData", lambda self, req_id, *a, **k: sent.append(req_id))
    pacer = _GatePacer()
    pacer.acquired = 1
    client = IBClient(pacer=pacer)
    client._loop = asyncio.get_running_loop()
    t = asyncio.create_task(client.req_historical_bars_paced(_index_contract()))
    await asyncio.sleep(0.01)
    t.cancel()
    with pytest.raises(asyncio.CancelledError):
        await t
    assert sent == [] and client._requests == {}


@pytest.mark.asyncio
async def test_the_one_shot_request_for_the_fixed_underlyings_stays_off_the_pacer(monkeypatch):
    """The dashboard's own bars (SPX, ES) are fixed underlyings: never paced, as before."""
    monkeypatch.setattr(EClient, "reqHistoricalData", lambda self, *a, **k: None)
    pacer = _CountingPacer()
    client = IBClient(pacer=pacer)
    client._loop = asyncio.get_running_loop()
    t = asyncio.create_task(client.req_historical_bars(_index_contract()))
    await asyncio.sleep(0.01)
    client.historicalDataEnd(next(iter(client._requests)), "", "")
    assert await asyncio.wait_for(t, timeout=1) == []
    assert pacer.acquired == 0


def test_only_data_lane_methods_touch_the_pacer():
    """Orders, cancels and account traffic must never wait on the pacer: pin which methods
    of the client may reference it."""
    import inspect
    users = {name for name, fn in inspect.getmembers(IBClient, inspect.isfunction)
             if "self.pacer" in inspect.getsource(fn)}
    assert users == {"__init__", "fetch_snapshot", "subscribe_tick_paced",
                     "req_historical_bars_live", "cancel_historical_bars",
                     "req_historical_bars_paced"}
