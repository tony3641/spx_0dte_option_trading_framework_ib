"""
Order placement, cancellation, and status tracking.

All functions accept `ib` and `state` explicitly for testability.
The `refresh_fn` callback is used to trigger account state refresh after
order actions (injected by the caller, typically account_manager.refresh_account_state).

The module is event-driven over the native ``IBClient`` surface: ``ib.place_order``
returns an ``OrderHandle`` whose ack/fill/terminal events are awaited rather than
polling ``orderStatus``. Contracts/orders are native ibapi objects.
"""

import asyncio
import copy
import json
import logging
import time
from types import SimpleNamespace
from typing import Optional

from ibapi.contract import Contract, ComboLeg
from ibapi.order import Order
from ibapi.tag_value import TagValue

from spx_trade_desk.core import config
from spx_trade_desk.core.config import spx_tick_for_price, round_abs_to_tick, round_signed_to_tick
from spx_trade_desk.core.perf import perf
from spx_trade_desk.ib.client import _PENDING_STATUSES, _TERMINAL_STATUSES
from spx_trade_desk.ib.contracts import ContractRegistry, _exact_match, _option_contract, norm_key
from spx_trade_desk.ib.line_budget import LineBudgetExceeded

logger = logging.getLogger(__name__)

CANCEL_CONFIRM_TIMEOUT_S = 2.0       # how long a cancel waits for IB's confirmation


def _registry_for(state) -> ContractRegistry:
    """The state's shared registry; a throw-away one (no caching) for a state without it."""
    registry = getattr(state, "contracts", None)
    return registry if registry is not None else ContractRegistry()


async def _resolve_legs(ib, state, requested):
    """Exact IB contracts for ``requested`` (SMART route) from the registry, or ``None``.

    The registry key rounds the strike to 0.1 and ``resolve_for_order`` already exact-matches every
    candidate; every result is checked once more here (defence in depth): a bare conId would otherwise
    ship the neighbouring strike for an off-grid request.
    """
    resolved = await _registry_for(state).resolve_for_order(ib, requested)
    if resolved is None:
        return None
    for req, q in zip(requested, resolved):
        if _exact_match([SimpleNamespace(contract=q.contract)], req) is None:
            return None
    return resolved


def _record_place_to_ack(ib, kind: str, t0: float) -> None:
    """Span from sending the order to IB's ack; the first order of a connection is tagged too."""
    ms = (time.perf_counter() - t0) * 1000.0
    perf.record(f"order.place_to_ack.{kind}", ms)
    if not getattr(ib, "_perf_first_order_seen", False):      # IBClient declares it; test doubles may not
        ib._perf_first_order_seen = True
        perf.record("order.first_after_connect", ms)


def _stock_contract(symbol):
    """Build a native ibapi STK Contract."""
    c = Contract()
    c.symbol = symbol
    c.secType = "STK"
    c.exchange = "SMART"
    c.currency = "USD"
    return c


async def watch_and_push_status(ws, handle, timeout: float = 30.0,
                                bracket_child: bool = False) -> None:
    """Background task: push an order_status WS message once the order settles.

    Non-bracket orders push once IB acknowledges the order — ``handle.ack()``
    resolves the moment status leaves the pending set (for combo parents this
    is 'PreSubmitted').

    Bracket children stage at 'PreSubmitted' — their ack already fired there
    (PreSubmitted is not a pending status), so with ``bracket_child=True`` we
    additionally wait through PreSubmitted before pushing.
    """
    try:
        await handle.ack(timeout=timeout)
    except asyncio.TimeoutError:
        pass
    if bracket_child and handle.status == "PreSubmitted":
        # Push when the child activates (PreSubmitted -> Submitted) rather than
        # deferring to fill/cancel or a 30s timeout. ``activated_event`` fires
        # exactly once when the status leaves PreSubmitted.
        try:
            await asyncio.wait_for(handle.activated_event.wait(), timeout=timeout)
        except asyncio.TimeoutError:
            pass
    try:
        st = handle.status or "Unknown"
        filled = handle.filled or 0
        avg_fill = handle.avg_fill_price
        msg = f"Order {st}"
        if filled:
            if avg_fill is not None:
                msg += f" — filled {filled} @ {avg_fill:.2f}"
            else:
                msg += f" — filled {filled}"
        await ws.send_text(json.dumps({
            "type": "order_status",
            "data": {
                "status": st,
                "orderId": handle.order.orderId,
                "message": msg,
                "filled": filled,
                "avgFillPrice": avg_fill,
            },
        }))
    except Exception:
        pass  # WS already closed


async def watch_parent_and_cancel_child(ib, ws, parent, child,
                                        timeout: float = 86400.0) -> None:
    """Background task: cancel a bracket child order if its parent is cancelled.

    Awaits the parent's terminal event.  If the parent reaches a terminal status
    other than 'Filled' (i.e. Cancelled/Inactive), explicitly cancel the child
    order and push a status update over WS.  Self-terminates once the parent is
    terminal.
    """
    try:
        await parent.wait_terminal(timeout=timeout)
    except asyncio.TimeoutError:
        return
    if parent.status != "Filled":
        if not child.is_terminal():
            try:
                ib.cancel_order(child.order_id)
            except Exception:
                pass
        if ws:
            child_st = child.status or "Cancelled"
            try:
                await ws.send_text(json.dumps({
                    "type": "order_status",
                    "data": {
                        "status": child_st,
                        "orderId": child.order_id,
                        "message": f"Stop order cancelled (parent {parent.status})",
                        "filled": 0,
                        "avgFillPrice": 0.0,
                    },
                }))
            except Exception:
                pass


def _valid_quote(v) -> bool:
    try:
        return float(v) > 0
    except Exception:
        return False


async def _quote_mid(ib, state, contract, expiry, strike, right) -> Optional[float]:
    """Unrounded mid of one contract: a fresh two-sided quote from the shared quote book
    (options only), else a short-lived ``order`` market-data line (falling back to last).
    None when neither gives a price."""
    book = getattr(state, "quote_book", None)
    if (strike is not None and book is not None and book.expiry == expiry
            and getattr(state, "trading_class", "") == getattr(contract, "tradingClass", None)):
        # (another trading class means the book holds another series, e.g. SPX monthly on a third Friday)
        hit = book.get(norm_key(strike, right), time.monotonic())
        if hit is not None:
            opt, age = hit
            if age <= config.ORDER_MID_MAX_AGE_S and _valid_quote(opt.bid) and _valid_quote(opt.ask):
                return (float(opt.bid) + float(opt.ask)) / 2.0
    try:
        stream = ib.subscribe_tick(contract, "", share="order")
    except LineBudgetExceeded as e:
        logger.warning(f"Mid-price lookup skipped: {e}")
        return None
    mid = None
    try:
        for _ in range(8):
            if stream.has_quote():
                if _valid_quote(stream.bid) and _valid_quote(stream.ask):
                    mid = (float(stream.bid) + float(stream.ask)) / 2.0
                    break
            await asyncio.sleep(0.05)
        if mid is None and _valid_quote(stream.last):
            mid = float(stream.last)
    finally:
        ib.unsubscribe_tick(stream.req_id)
    return mid


async def _reprice_until_filled(ib, contract, order, handle, reprice_interval, next_price):
    """Dynamic fill: wait ``reprice_interval`` for a fill, then move ``order.lmtPrice`` to
    ``next_price(current)`` (one tick toward the market) by MODIFYING the live order, at most
    10 times. Returns ``(handle, None)``, or ``(handle, status)`` when the order went
    terminal without filling."""
    original_handle = handle
    reprice_deadline = asyncio.get_running_loop().time() + 300.0
    max_reprice_iterations = 10
    reprice_iteration = 0

    def _filled() -> bool:
        return handle.status == "Filled" or (handle.remaining is not None and handle.remaining <= 0)

    while asyncio.get_running_loop().time() < reprice_deadline:
        reprice_iteration += 1
        if _filled():
            break
        if handle.status in _TERMINAL_STATUSES:
            return handle, handle.status
        try:
            await asyncio.wait_for(handle.wait_fill(timeout=reprice_interval),
                                   timeout=reprice_interval)
        except asyncio.TimeoutError:
            pass
        if _filled():
            break
        if handle.status in _TERMINAL_STATUSES:
            return handle, handle.status
        if reprice_iteration >= max_reprice_iterations:
            logger.warning(
                "Dynamic fill reached max iterations (%d); stopping to avoid infinite loop",
                max_reprice_iterations,
            )
            break
        order.lmtPrice = next_price(float(order.lmtPrice))
        # Reprice must MODIFY the live order (same orderId), not submit a new
        # one — otherwise each iteration leaves the prior order live (N+1
        # orders, double exposure).
        handle = ib.place_order(contract, order, order_id=original_handle.order_id)
    return handle, None


async def handle_place_order(ib, state, payload: dict, ws=None,
                             refresh_fn=None) -> dict:
    """Handle a place_order WebSocket message.

    Parameters
    ----------
    ib : IB client (or mock)
    state : AppState
    payload : dict — order payload from frontend
    ws : WebSocket (optional) — for background status push
    refresh_fn : callable (optional) — e.g. account_manager.refresh_account_state

    Returns {"type": "order_status", "data": {...}}.
    """
    if not ib or not ib.isConnected():
        return {"type": "order_status", "data": {"status": "Error", "message": "Not connected to IB"}}

    legs = payload.get("legs", [])
    if not legs:
        return {"type": "order_status", "data": {"status": "Error", "message": "No legs provided"}}

    order_type = payload.get("orderType", "LMT")
    tif = payload.get("tif", "DAY")
    outside_rth: bool = bool(payload.get("outsideRth", False))
    stop_loss_price = payload.get("stopLoss")
    dynamic_fill = bool(payload.get("dynamicFill", False))
    reprice_interval = float(payload.get("repriceIntervalSec", 0.3) or 0.3)

    # Validate limit prices are present for all legs
    for leg in legs:
        if order_type == "LMT":
            if dynamic_fill:
                continue                   # the backend prices it from the mid
            if leg.get("lmtPrice") is None:
                leg_label = f"{leg.get('symbol', '')} {leg.get('strike', '')}{leg.get('right', '')}".strip()
                return {"type": "order_status", "data": {
                    "status": "Error",
                    "message": f"Missing lmtPrice for leg {leg_label or 'unknown'}"
                }}

    def _do_refresh():
        if refresh_fn:
            refresh_fn(ib, state)

    try:
        if len(legs) == 1:
            return await _place_single_leg(ib, state, payload, legs[0],
                                           order_type, tif, outside_rth,
                                           stop_loss_price, dynamic_fill,
                                           reprice_interval, ws, _do_refresh)
        else:
            return await _place_multi_leg(ib, state, payload, legs,
                                          order_type, tif, outside_rth,
                                          stop_loss_price, ws, _do_refresh,
                                          dynamic_fill=dynamic_fill,
                                          reprice_interval=reprice_interval)
    except Exception as e:
        logger.error(f"handle_place_order exception: {e}", exc_info=True)
        return {"type": "order_status", "data": {"status": "Error", "message": str(e) or "Internal error"}}


async def _place_single_leg(ib, state, payload, leg,
                            order_type, tif, outside_rth,
                            stop_loss_price, dynamic_fill,
                            reprice_interval, ws, refresh_fn):
    """Handle single-leg order placement."""
    sec_type = leg.get("secType", "OPT")

    if sec_type == "OPT":
        strike_raw = leg.get("strike")
        if strike_raw is None:
            return {"type": "order_status", "data": {
                "status": "Error", "message": "Missing strike for option leg"
            }}
        try:
            strike_val = float(strike_raw)
        except (TypeError, ValueError):
            return {"type": "order_status", "data": {
                "status": "Error", "message": f"Invalid strike value: {strike_raw}"
            }}
        contract = _option_contract(
            symbol=leg.get("symbol", "SPX"),
            expiry=leg["expiry"],
            strike=strike_val,
            right=leg["right"],
            exchange="SMART",
        )
        log_contract_desc = f"{leg['symbol']} {leg['expiry']} {leg['strike']}{leg['right']}"
        user_contract_desc = f"{leg['symbol']} {leg['strike']}{leg['right']}"
    elif sec_type == "STK":
        if not leg.get("symbol"):
            return {"type": "order_status", "data": {
                "status": "Error", "message": "Missing symbol for stock leg"
            }}
        contract = _stock_contract(leg["symbol"])
        log_contract_desc = f"{leg['symbol']} STK"
        user_contract_desc = f"{leg['symbol']}"
    else:
        return {"type": "order_status", "data": {
            "status": "Error",
            "message": f"Unsupported secType for liquidate/order path: {sec_type}"
        }}

    min_tick = 0.0
    if sec_type == "OPT":
        with perf.timer("order.qualify"):
            resolved = await _resolve_legs(ib, state, [contract])
        if resolved is None:
            return {"type": "order_status", "data": {"status": "Error", "message": "Failed to qualify contract"}}
        contract = resolved[0].contract
        min_tick = resolved[0].min_tick
    else:
        details = await ib.req_contract_details(contract)
        exact = _exact_match(details, contract)
        if exact is None or not getattr(exact, "conId", 0):
            return {"type": "order_status", "data": {"status": "Error", "message": "Failed to qualify contract"}}
        contract = exact
        try:
            if details and getattr(details[0], "minTick", 0):
                min_tick = float(details[0].minTick)
        except Exception:
            pass

    is_spx_opt = (sec_type == "OPT" and leg.get("symbol", "").upper() == "SPX")
    tick_size = 0.05 if is_spx_opt else 0.01
    if min_tick > 0:
        tick_size = max(0.0001, min_tick)

    def _effective_tick_for_price(price: float) -> float:
        if is_spx_opt:
            return spx_tick_for_price(price)
        return tick_size

    def _round_to_tick(price: float) -> float:
        t = _effective_tick_for_price(price)
        ticks = round(float(price) / t)
        rounded = ticks * t
        return max(t, round(rounded, 2))

    async def _get_mid_price() -> Optional[float]:
        mid = await _quote_mid(ib, state, contract, leg.get("expiry"),
                               strike_val if sec_type == "OPT" else None, leg.get("right"))
        return _round_to_tick(mid) if mid is not None else None

    order = Order()
    order.orderType = order_type
    order.action = leg["action"]
    order.totalQuantity = int(leg["qty"])
    order.tif = tif
    order.outsideRth = outside_rth
    order.transmit = (stop_loss_price is None)
    if order_type == "LMT":
        if dynamic_fill:
            mid = await _get_mid_price()
            if mid is None:
                return {"type": "order_status", "data": {
                    "status": "Error",
                    "message": "Unable to derive midpoint for dynamic liquidation"
                }}
            order.lmtPrice = mid
        else:
            try:
                raw_lmt = abs(float(leg["lmtPrice"]))
                if raw_lmt <= 0:
                    raise ValueError("Limit price must be > 0")
                if sec_type == "OPT" and leg.get("symbol", "").upper() == "SPX":
                    order.lmtPrice = round_abs_to_tick(raw_lmt, spx_tick_for_price(raw_lmt))
                else:
                    order.lmtPrice = _round_to_tick(raw_lmt)
            except (TypeError, ValueError):
                return {"type": "order_status", "data": {
                    "status": "Error",
                    "message": f"Invalid lmtPrice: {leg.get('lmtPrice')}"
                }}

    t_place = time.perf_counter()
    handle = ib.place_order(contract, order)
    stop_handle = None

    # Attach stop-limit child BEFORE waiting for acknowledgment
    if stop_loss_price is not None:
        try:
            if isinstance(stop_loss_price, dict):
                stop_trigger = round(abs(float(stop_loss_price["stopPrice"])), 2)
                stop_lmt = round(abs(float(stop_loss_price["limitPrice"])), 2)
            else:
                stop_trigger = round(abs(float(stop_loss_price)), 2)
                stop_lmt = stop_trigger
        except (TypeError, ValueError, KeyError):
            stop_trigger = None
            stop_lmt = None
        if stop_trigger and stop_trigger > 0 and stop_lmt and stop_lmt > 0:
            if sec_type == "OPT" and leg.get("symbol", "").upper() == "SPX":
                stop_trigger = round_abs_to_tick(stop_trigger, spx_tick_for_price(stop_trigger))
                stop_lmt = round_abs_to_tick(stop_lmt, spx_tick_for_price(stop_lmt))
            stop_action = "SELL" if leg["action"] == "BUY" else "BUY"
            stop_order = Order()
            stop_order.orderType = "STP LMT"
            stop_order.action = stop_action
            stop_order.totalQuantity = int(leg["qty"])
            stop_order.auxPrice = stop_trigger
            stop_order.lmtPrice = stop_lmt
            stop_order.parentId = order.orderId
            stop_order.tif = tif
            stop_order.outsideRth = outside_rth
            stop_order.transmit = True
            stop_handle = ib.place_order(contract, stop_order)
            state.active_trades[stop_order.orderId] = stop_handle
            logger.info(
                f"Stop-limit attached: {stop_action} {leg['qty']} "
                f"{log_contract_desc} STP LMT @ stop={stop_trigger} lmt={stop_lmt} — "
                f"parentId={order.orderId} stopOrderId={stop_order.orderId}"
            )

    # Safety: if stop was intended but not created (e.g. zero prices),
    # re-submit parent with transmit=True so it isn't stuck at IB.
    if stop_loss_price is not None and stop_handle is None and not order.transmit:
        order.transmit = True
        handle = ib.place_order(contract, order, order_id=handle.order_id)

    # Wait for IB acknowledgment (event-driven: ack resolves once status leaves
    # the pending set — no reqOpenOrders re-poll).
    try:
        await handle.ack(timeout=3.0 if (dynamic_fill and order_type == "LMT") else 10.0)
        _record_place_to_ack(ib, "single_bracket" if stop_handle else "single", t_place)
    except asyncio.TimeoutError:
        pass
    final_status = handle.status or "PendingSubmit"

    # Dynamic fill reprice loop
    if dynamic_fill and order_type == "LMT":
        direction = 1.0 if leg["action"] == "BUY" else -1.0

        def _next_price(current_price: float) -> float:
            step_tick = _effective_tick_for_price(current_price)
            next_price = _round_to_tick(current_price + direction * step_tick)
            if next_price == current_price:
                next_price = round(current_price + direction * step_tick, 2)
            return max(step_tick, next_price)

        handle, stopped = await _reprice_until_filled(ib, contract, order, handle,
                                                      reprice_interval, _next_price)
        if stopped:
            return {"type": "order_status", "data": {
                "status": "Error",
                "orderId": order.orderId,
                "message": f"Order became {stopped} before fill"
            }}
        final_status = handle.status or "Unknown"

    state.active_trades[order.orderId] = handle
    refresh_fn()

    if ws:
        asyncio.create_task(watch_and_push_status(ws, handle))
        if stop_handle:
            asyncio.create_task(
                watch_and_push_status(ws, stop_handle, bracket_child=True)
            )
            asyncio.create_task(
                watch_parent_and_cancel_child(ib, ws, handle, stop_handle)
            )

    logger.info(
        f"Order placed: {leg['action']} {leg['qty']} "
        f"{log_contract_desc} "
        f"@ {order.lmtPrice if order_type=='LMT' else 'MKT'} — "
        f"outsideRth={outside_rth} "
        f"orderId={order.orderId} status={final_status}"
    )

    stop_msg = ""
    if stop_handle:
        if isinstance(stop_loss_price, dict):
            stop_msg = (
                f" | STP LMT stop={abs(float(stop_loss_price['stopPrice'])):.2f}"
                f" lmt={abs(float(stop_loss_price['limitPrice'])):.2f}"
                f" orderId={stop_handle.order.orderId}"
            )
        else:
            stop_msg = f" | STP LMT stop={stop_loss_price} orderId={stop_handle.order.orderId}"
    data = {
        "status": final_status,
        "orderId": order.orderId,
        "message": f"Order {final_status}: {leg['action']} {leg['qty']} "
                   f"{user_contract_desc}{stop_msg}",
    }
    if stop_handle:
        data["stopOrderId"] = stop_handle.order.orderId   # lets the strategy engine tell a stop fill from a manual close
    return {"type": "order_status", "data": data}


async def _place_multi_leg(ib, state, payload, legs,
                           order_type, tif, outside_rth,
                           stop_loss_price, ws, refresh_fn,
                           dynamic_fill=False, reprice_interval=0.3):
    """Handle multi-leg BAG order placement.

    ``dynamic_fill`` (LMT only, legs need no lmtPrice): start at the net mid of the legs'
    mids and step the BAG limit one tick toward the market per ``reprice_interval``, as the
    single-leg path does; this is how the Account tab closes a whole spread."""
    dynamic_fill = bool(dynamic_fill) and order_type == "LMT"
    bag_symbol = (legs[0].get("symbol", "SPX") or "SPX").upper()
    requested_outside_rth = bool(outside_rth)
    outside_rth = requested_outside_rth
    use_direct_cboe_combo = bag_symbol == "SPX"
    session_note = ""

    # Qualify each leg contract (native one-shot request per leg)
    individual_contracts = []
    for leg in legs:
        sec_type = leg.get("secType", "OPT")
        if sec_type != "OPT":
            return {"type": "order_status", "data": {
                "status": "Error",
                "message": f"Unsupported secType in combo leg: {sec_type}"
            }}
        strike_raw = leg.get("strike")
        if strike_raw is None:
            return {"type": "order_status", "data": {
                "status": "Error", "message": "Missing strike in combo leg"
            }}
        try:
            strike_val = float(strike_raw)
        except (TypeError, ValueError):
            return {"type": "order_status", "data": {
                "status": "Error",
                "message": f"Invalid strike in combo leg: {strike_raw}"
            }}
        c = _option_contract(
            symbol=leg.get("symbol", "SPX"),
            expiry=leg["expiry"],
            strike=strike_val,
            right=leg["right"],
            exchange="SMART",
            trading_class=leg.get("trading_class", "SPXW"),
        )
        individual_contracts.append(c)

    # Resolve each leg to its exact IB contract in parallel. A mismatch is
    # refused loudly: a ComboLeg is sent to IBKR as a bare conId, so an
    # unresolved leg would ship the wrong strike.
    with perf.timer("order.qualify"):
        resolved = await _resolve_legs(ib, state, individual_contracts)
    qualified = [q.contract for q in resolved] if resolved is not None else None

    if qualified is None or len(qualified) != len(legs):
        return {"type": "order_status", "data": {
            "status": "Error",
            "message": f"Qualified {len(qualified) if qualified is not None else 0}/{len(legs)} legs"
        }}

    # Compute net combo limit price (signed: BUY legs add, SELL legs subtract)
    combo_price = 0.0
    for qc, leg in zip(qualified, legs):
        sign = 1.0 if leg["action"] == "BUY" else -1.0
        if dynamic_fill:
            leg_lmt = await _quote_mid(ib, state, qc, leg["expiry"], float(leg["strike"]), leg["right"])
            if leg_lmt is None:
                return {"type": "order_status", "data": {
                    "status": "Error",
                    "message": f"Unable to derive midpoint for combo leg {leg['strike']}{leg['right']}"
                }}
        else:
            try:
                leg_lmt = float(leg.get("lmtPrice", 0))
            except (TypeError, ValueError):
                return {"type": "order_status", "data": {
                    "status": "Error",
                    "message": f"Invalid lmtPrice in combo leg: {leg.get('lmtPrice')}"
                }}
        try:
            leg_ratio = int(leg.get("qty", 1) or 1)
        except (TypeError, ValueError):
            leg_ratio = 1
        combo_price += sign * leg_lmt * max(1, leg_ratio)

    try:
        combo_quantity = int(payload.get("comboQuantity", 1) or 1)
    except (TypeError, ValueError):
        combo_quantity = 1
    combo_quantity = max(1, combo_quantity)

    bag_action = payload.get("comboAction") or "BUY"
    try:
        if payload.get("comboLmtPrice") is not None and not dynamic_fill:
            bag_lmt = float(payload.get("comboLmtPrice"))
        else:
            bag_lmt = float(combo_price)
    except (TypeError, ValueError):
        return {"type": "order_status", "data": {
            "status": "Error",
            "message": f"Invalid comboLmtPrice: {payload.get('comboLmtPrice')}"
        }}

    # The BAG limit is signed: negative = credit, positive = debit. IBKR rejects
    # a SELL combo priced at a positive net as a "riskless order", so a credit
    # spread must carry its negative net (e.g. SELL @ -0.50).
    if bag_symbol == "SPX":
        bag_lmt = round_signed_to_tick(bag_lmt, spx_tick_for_price(bag_lmt))
    else:
        bag_lmt = round(bag_lmt, 2)

    # Build BAG contract
    combo_legs = []
    for qc, leg in zip(qualified, legs):
        cl = ComboLeg()
        cl.conId = qc.conId
        cl.ratio = int(leg["qty"])
        cl.action = leg["action"]
        cl.exchange = "CBOE" if use_direct_cboe_combo else (getattr(qc, "exchange", "SMART") or "SMART")
        combo_legs.append(cl)

    bag = Contract()
    bag.symbol = legs[0].get("symbol", "SPX")
    bag.secType = "BAG"
    bag.currency = "USD"
    bag.exchange = "CBOE" if use_direct_cboe_combo else (combo_legs[0].exchange if combo_legs else "SMART")
    bag.comboLegs = combo_legs

    logger.info(
        "Submitting BAG order: action=%s qty=%s type=%s tif=%s requestedOutsideRth=%s "
        "effectiveOutsideRth=%s bagExchange=%s",
        bag_action,
        combo_quantity,
        order_type,
        tif,
        requested_outside_rth,
        outside_rth,
        bag.exchange,
    )

    order = Order()
    order.orderType = order_type
    order.action = bag_action
    order.totalQuantity = combo_quantity
    order.tif = tif
    order.outsideRth = outside_rth
    order.transmit = (stop_loss_price is None)
    if not use_direct_cboe_combo:
        order.smartComboRoutingParams = [TagValue("NonGuaranteed", "1")]
    if order_type == "LMT":
        order.lmtPrice = bag_lmt

    t_place = time.perf_counter()
    handle = ib.place_order(bag, order)

    # Attach stop-limit bracket for BAG
    bag_stop_handle = None
    if stop_loss_price is not None:
        try:
            if isinstance(stop_loss_price, dict):
                bag_stop_trigger = round(abs(float(stop_loss_price["stopPrice"])), 2)
                bag_stop_lmt = round(abs(float(stop_loss_price["limitPrice"])), 2)
            else:
                bag_stop_trigger = round(abs(float(stop_loss_price)), 2)
                bag_stop_lmt = bag_stop_trigger
        except (TypeError, ValueError, KeyError):
            bag_stop_trigger = None
            bag_stop_lmt = None
        if bag_stop_trigger and bag_stop_trigger > 0 and bag_stop_lmt and bag_stop_lmt > 0:
            if bag.symbol.upper() == "SPX":
                bag_stop_trigger = round_signed_to_tick(bag_stop_trigger, spx_tick_for_price(bag_stop_trigger))
                bag_stop_lmt = round_signed_to_tick(bag_stop_lmt, spx_tick_for_price(bag_stop_lmt))
            close_combo_legs = []
            for qc, leg in zip(qualified, legs):
                cl = ComboLeg()
                cl.conId = qc.conId
                cl.ratio = int(leg["qty"])
                cl.action = "SELL" if leg["action"] == "BUY" else "BUY"
                cl.exchange = "CBOE" if use_direct_cboe_combo else (getattr(qc, "exchange", "SMART") or "SMART")
                close_combo_legs.append(cl)
            close_bag = Contract()
            close_bag.symbol = legs[0].get("symbol", "SPX")
            close_bag.secType = "BAG"
            close_bag.currency = "USD"
            close_bag.exchange = "CBOE" if use_direct_cboe_combo else (close_combo_legs[0].exchange if close_combo_legs else "SMART")
            close_bag.comboLegs = close_combo_legs
            stop_action = "SELL" if bag_action == "BUY" else "BUY"
            bag_stop_order = Order()
            bag_stop_order.orderType = "STP LMT"
            bag_stop_order.action = stop_action
            bag_stop_order.totalQuantity = combo_quantity
            bag_stop_order.auxPrice = bag_stop_trigger
            bag_stop_order.lmtPrice = bag_stop_lmt
            bag_stop_order.parentId = order.orderId
            bag_stop_order.tif = tif
            bag_stop_order.outsideRth = outside_rth
            bag_stop_order.transmit = True
            if not use_direct_cboe_combo:
                bag_stop_order.smartComboRoutingParams = [TagValue("NonGuaranteed", "1")]
            bag_stop_handle = ib.place_order(close_bag, bag_stop_order)
            state.active_trades[bag_stop_order.orderId] = bag_stop_handle
            logger.info(
                f"BAG stop-limit attached: {stop_action} combo STP LMT @ "
                f"stop={bag_stop_trigger} lmt={bag_stop_lmt} — "
                f"parentId={order.orderId} stopOrderId={bag_stop_order.orderId}"
            )

    # Safety: if stop was intended but not created, re-submit with transmit=True
    if stop_loss_price is not None and bag_stop_handle is None and not order.transmit:
        order.transmit = True
        handle = ib.place_order(bag, order, order_id=handle.order_id)

    # Wait for initial IB ack (event-driven; no reqOpenOrders re-poll)
    try:
        await handle.ack(timeout=3.0 if dynamic_fill else 5.0)
        _record_place_to_ack(ib, "combo_bracket" if bag_stop_handle else "combo", t_place)
    except asyncio.TimeoutError:
        pass
    bag_status = handle.status or "PendingSubmit"

    if dynamic_fill:
        # BUY pays the signed net, so more aggressive is up; a SELL bag steps down.
        direction = 1.0 if bag_action == "BUY" else -1.0

        def _next_price(current_price: float) -> float:
            if bag_symbol != "SPX":
                return round(current_price + direction * 0.01, 2)
            for step in (spx_tick_for_price(current_price), 0.10):
                raw = current_price + direction * step
                nxt = round_signed_to_tick(raw, spx_tick_for_price(raw))
                if (nxt - current_price) * direction > 1e-9:
                    return nxt                 # (2.00 + 0.05 rounds back to 2.00 on the 0.10 grid: take 0.10)
            return nxt

        handle, stopped = await _reprice_until_filled(ib, bag, order, handle,
                                                      reprice_interval, _next_price)
        if stopped:
            return {"type": "order_status", "data": {
                "status": "Error",
                "orderId": order.orderId,
                "message": f"Order became {stopped} before fill"
            }}
        bag_status = handle.status or "Unknown"
        bag_lmt = order.lmtPrice

    state.active_trades[order.orderId] = handle
    refresh_fn()

    if ws:
        asyncio.create_task(
            watch_and_push_status(ws, handle)
        )
        if bag_stop_handle:
            asyncio.create_task(
                watch_and_push_status(ws, bag_stop_handle, bracket_child=True)
            )
            asyncio.create_task(
                watch_parent_and_cancel_child(ib, ws, handle, bag_stop_handle)
            )

    leg_desc = ", ".join(
        f"{l['action']} {l['qty']} {l['strike']}{l['right']}"
        for l in legs
    )
    stop_combo_msg = ""
    if bag_stop_handle:
        if isinstance(stop_loss_price, dict):
            stop_combo_msg = (
                f" | STP LMT stop={abs(float(stop_loss_price['stopPrice'])):.2f}"
                f" lmt={abs(float(stop_loss_price['limitPrice'])):.2f}"
                f" orderId={bag_stop_handle.order.orderId}"
            )
        else:
            stop_combo_msg = f" | STP LMT stop={stop_loss_price} orderId={bag_stop_handle.order.orderId}"
    logger.info(
        f"BAG order {bag_status}: {bag_action} combo @ {bag_lmt} — "
        f"legs=[{leg_desc}] orderId={order.orderId} outsideRth={outside_rth}"
    )

    data = {
        "status": bag_status,
        "orderId": order.orderId,
        "message": f"Combo order {bag_status}: {leg_desc}{stop_combo_msg}{session_note}",
    }
    if bag_stop_handle:
        data["stopOrderId"] = bag_stop_handle.order.orderId   # lets the strategy engine tell a stop fill from a manual close
    return {"type": "order_status", "data": data}


def reported_order_size(handle) -> Optional[int]:
    """An order's size as IB last reported it (``filled + remaining`` from orderStatus),
    else the size on the order object (no status yet), else None. A modify IB rejects sends
    no new orderStatus, so it never shows here as the new size."""
    try:
        size = float(getattr(handle, "filled", 0) or 0) + float(getattr(handle, "remaining", 0) or 0)
        if size > 0:
            return int(round(size))
        order = getattr(handle, "order", None)
        return int(round(float(order.totalQuantity or 0))) if order is not None else None
    except (TypeError, ValueError, AttributeError):
        return None


def reported_order_filled(handle) -> int:
    """How much of an order IB has reported filled (0 when unknown)."""
    try:
        return max(0, int(round(float(getattr(handle, "filled", 0) or 0))))
    except (TypeError, ValueError):
        return 0


def reported_order_remaining(handle) -> Optional[int]:
    """What is still working on an order as IB last reported it: ``remaining`` from
    orderStatus, else (no status yet) the order's size less any reported fill. None when
    the size is unknown. A partly filled stop covers only this much."""
    size = reported_order_size(handle)
    if size is None:
        return None
    return max(0, size - reported_order_filled(handle))


def resize_entry_stop(ib, state, stop_order_id, qty: int) -> Optional[int]:
    """Make the stop that protects a strategy entry cover exactly ``qty`` spreads.

    A stop that is still working (the bracket child or an earlier replacement) is modified
    in place so that ``qty`` remains working: its totalQuantity becomes what it already
    filled plus ``qty`` (setting it to ``qty`` would mark a partly filled stop complete and
    strip the rest). A stop that is gone (cancelled with its parent, inactive) is replaced
    by a standalone STP LMT on the same close combo at the same trigger and limit, for
    ``qty`` and with no parent, after a cancel is sent for the old one. Whether a working
    stop covers ``qty`` is judged from IB's reported ``remaining`` (orderStatus), so a
    modify IB rejects is seen again on the next check. Returns the working stop's order id,
    or None when there is no stop to copy or it already filled."""
    handle = (getattr(state, "active_trades", None) or {}).get(stop_order_id)
    if handle is None:
        handle = (getattr(ib, "orders", None) or {}).get(stop_order_id)
    if handle is None or getattr(handle, "order", None) is None or handle.contract is None:
        return None
    qty = max(1, int(qty))
    status = handle.status or ""
    if status == "Filled":
        return None
    if status not in _TERMINAL_STATUSES:
        if reported_order_remaining(handle) != qty:
            filled = reported_order_filled(handle)
            order = copy.copy(handle.order)
            order.totalQuantity = filled + qty
            order.transmit = True
            ib.place_order(handle.contract, order, order_id=stop_order_id)
            logger.info(f"Entry stop {stop_order_id} resize to {qty} working "
                        f"(total {filled + qty}, {filled} filled) sent")
        return stop_order_id
    try:
        ib.cancel_order(stop_order_id)    # an Inactive stop can revive: never leave two stops
    except Exception as e:
        logger.debug(f"cancel of ended stop {stop_order_id} failed: {e}")
    return _standalone_stop_copy(ib, state, stop_order_id, handle, qty)


def replace_filled_stop(ib, state, stop_order_id, qty: int) -> Optional[int]:
    """Place a standalone copy (same close combo, trigger and limit, no parent) of a stop that
    IB reports Filled, for ``qty`` spreads: the stop watcher's repair when a stop ended filled
    while the strategy still holds spreads. Returns the new order id, or None when there is no
    stop to copy."""
    handle = (getattr(state, "active_trades", None) or {}).get(stop_order_id)
    if handle is None:
        handle = (getattr(ib, "orders", None) or {}).get(stop_order_id)
    if handle is None or getattr(handle, "order", None) is None or handle.contract is None:
        return None
    return _standalone_stop_copy(ib, state, stop_order_id, handle, max(1, int(qty)))


def _standalone_stop_copy(ib, state, stop_order_id, handle, qty: int) -> int:
    status = handle.status or ""
    old = handle.order
    new = Order()
    new.orderType = old.orderType
    new.action = old.action
    new.totalQuantity = qty
    new.auxPrice = old.auxPrice
    new.lmtPrice = old.lmtPrice
    new.tif = old.tif
    new.outsideRth = old.outsideRth
    new.transmit = True
    if getattr(old, "smartComboRoutingParams", None):
        new.smartComboRoutingParams = list(old.smartComboRoutingParams)
    new_handle = ib.place_order(handle.contract, new)
    state.active_trades[new.orderId] = new_handle
    logger.info(f"Entry stop {stop_order_id} was {status}: standalone {new.orderType} "
                f"orderId={new.orderId} qty={qty} stop={new.auxPrice} lmt={new.lmtPrice}")
    return new.orderId


async def handle_cancel_order(ib, state, order_id: int,
                              refresh_fn=None) -> dict:
    """Cancel an open order by orderId."""
    if not ib or not ib.isConnected():
        return {"type": "order_status", "data": {"status": "Error", "message": "Not connected to IB"}}

    try:
        handle = state.active_trades.get(order_id)
        if handle is None:
            # Fall back to the bridge's order registry (public `orders` dict on
            # the mock; the real IBClient exposes it from Task 15).
            for h in getattr(ib, "orders", {}).values():
                if h.order_id == order_id:
                    handle = h
                    break

        if handle is None:
            logger.debug(f"Cancel order {order_id}: not found in open trades")
            return {"type": "order_status", "data": {
                "status": "Error",
                "message": f"Order {order_id} not found in open trades"
            }}

        was_terminal = handle.is_terminal()      # a cancel of a finished order waits for nothing: no sample
        t0 = time.perf_counter()
        ib.cancel_order(order_id)
        try:
            await asyncio.wait_for(handle.terminal_event.wait(), timeout=CANCEL_CONFIRM_TIMEOUT_S)
        except asyncio.TimeoutError:
            pass
        if handle.is_terminal() and not was_terminal:
            perf.record("order.cancel_to_terminal", (time.perf_counter() - t0) * 1000.0)
        if refresh_fn:
            refresh_fn(ib, state)

        final = handle.status
        if final in ("Cancelled", "ApiCancelled"):
            status, message = "Cancelled", f"Cancel request sent for order {order_id}"
        elif handle.is_terminal():
            status, message = final, f"Order {order_id} is already {final}"      # e.g. the fill won the race
        else:
            status, message = "PendingCancel", "Cancel requested; IB has not confirmed yet"
        logger.debug(f"Order {order_id} cancel result: {status}")
        return {"type": "order_status", "data": {
            "status": status,
            "orderId": order_id,
            "message": message,
        }}
    except Exception as e:
        logger.debug(f"Cancel order {order_id} failed: {e}")
        logger.error(f"handle_cancel_order exception: {e}", exc_info=True)
        return {"type": "order_status", "data": {"status": "Error", "message": str(e)}}
