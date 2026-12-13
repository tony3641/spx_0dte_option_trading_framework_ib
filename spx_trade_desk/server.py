"""
SPX 0DTE Dashboard Server — Thin Entrypoint

All functional logic lives in dedicated modules:
  config, app_state, ib_connection, account_manager, order_manager,
  price_bars, chain_manager, ws_handler

This file wires them together via FastAPI lifespan, HTTP routes,
and the WebSocket endpoint.
"""

import asyncio
import logging
import os
import signal
import sys
from typing import Optional

import uvicorn
from contextlib import asynccontextmanager
from fastapi import Body, FastAPI, WebSocket, HTTPException, Request
from pydantic import BaseModel
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from spx_trade_desk.ib.client import IBClient
from spx_trade_desk.ib.session import boot_session, start_background_loops

from spx_trade_desk.core import config
from spx_trade_desk.resources import CHAIN_LIBRARY_DIR, STATIC_DIR
from spx_trade_desk.core.app_state import AppState
from spx_trade_desk.core.loop import loop_factory
from spx_trade_desk.core.perf import perf
from spx_trade_desk.ib.account import (
    refresh_account_state, build_account_payload,
)
from spx_trade_desk.market import record_settings
from spx_trade_desk.market.capture import InProcessCapture
from spx_trade_desk.market.chain_recorder import ChainRecorder
from spx_trade_desk.web.ws import (
    broadcast, drain_detached_tasks, make_broadcast_fn, make_ib_error_handler,
    websocket_endpoint as ws_endpoint,
)
from spx_trade_desk.market.hours import market_status, get_expiration_display
from spx_trade_desk.core.log_buffer import LogStoreHandler
from spx_trade_desk.discord.settings import (
    DiscordSettings, DiscordSettingsManager, load_initial_settings,
)
from spx_trade_desk.core.env_store import update_env
from spx_trade_desk.sim import jobs
from spx_trade_desk.web import lab_routes
from spx_trade_desk.sim import parallel

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
    datefmt="%H:%M:%S",
)
# ibapi 10.45 logs every protobuf callback at INFO ("ANSWER tickPriceProtoBuf ..."): thousands of
# records a second flood the Log tab ring buffer and push our own warnings out of it.
logging.getLogger("ibapi").setLevel(logging.WARNING)
logger = logging.getLogger("server")

# ---------------------------------------------------------------------------
# Module-level wiring (created in lifespan, used by routes)
# ---------------------------------------------------------------------------
ib: Optional[IBClient] = None
state = AppState()
broadcast_fn = None  # set in lifespan
chain_recorder = ChainRecorder(CHAIN_LIBRARY_DIR, source="dashboard")
discord_manager: Optional[DiscordSettingsManager] = None
# Separate-login chain capture: owned here like the Discord bot, outside state.background_tasks.
capture_manager: Optional[InProcessCapture] = None


async def apply_recording(settings: record_settings.RecordSettings) -> None:
    """Point the chain recorder at the configured connection.

    dashboard: the quote-book recorder writes (unchanged behaviour). separate: the quote-book
    recorder is inert and the in-process capture records over the data login. RECORD_CHAINS
    off: neither records.
    """
    chain_recorder.active = bool(settings.enabled and settings.connection == "dashboard")
    if capture_manager is not None:
        await capture_manager.restart(settings)


# ---------------------------------------------------------------------------
# FastAPI lifespan
# ---------------------------------------------------------------------------
@asynccontextmanager
async def lifespan(_app):
    """Startup and shutdown logic."""
    global ib, broadcast_fn
    logger.info("Starting SPX 0DTE GEX Dashboard...")

    # Capture every framework log record into the Log console's ring buffer.
    logging.getLogger().addHandler(LogStoreHandler(state))

    ib = IBClient()
    broadcast_fn = make_broadcast_fn(state)

    # Discord bot (in-process, on the same loop). Owned by the manager so
    # IB reconnects (which cancel state.background_tasks) never kill it.
    # Constructed OUTSIDE the IB setup try: Discord startup/config must not
    # depend on IB health, and the settings endpoints need the manager to
    # exist even when IB boot fails.
    global discord_manager
    discord_manager = DiscordSettingsManager(ib, state)
    try:
        # persist=False: config-derived boot never writes back to .env — only
        # UI-authored applies persist (otherwise empty DISCORD_* keys would
        # shadow params.yaml on later boots).
        result = await discord_manager.apply(load_initial_settings(),
                                             persist=False)
        if result.get("ok"):
            logger.info("Discord bot started" if result["running"]
                        else "Discord disabled (no token)")
        else:
            logger.warning(f"Discord not started: {result.get('error')}")
    except Exception as e:
        logger.error(f"Failed to start Discord bot: {e}", exc_info=True)

    # Chain recorder: in separate mode its capture runs on its own IB login, so it starts
    # whether or not the dashboard's IB boot below succeeds.
    global capture_manager
    capture_manager = InProcessCapture()
    try:
        await apply_recording(record_settings.load_settings())
    except Exception as e:
        logger.error(f"Failed to start the chain recorder: {e}", exc_info=True)

    try:
        await boot_session(ib, state, first_boot=True,
                           error_handler=make_ib_error_handler(state, broadcast_fn))
        start_background_loops(ib, state, broadcast_fn, recorder=chain_recorder)
        logger.info("All background tasks started")

    except Exception as e:
        logger.error(f"Startup failed: {e}", exc_info=True)

    yield  # App is running

    # Shutdown
    logger.info("Shutting down...")
    for task in state.background_tasks:
        task.cancel()
    await asyncio.gather(*state.background_tasks, return_exceptions=True)
    try:
        await drain_detached_tasks()          # cancel replies and socket closes started by connections
    except Exception as e:
        logger.warning(f"Error draining detached tasks: {e}")
    if capture_manager is not None:
        try:
            await capture_manager.stop()
        except Exception as e:
            logger.warning(f"Error stopping the chain capture: {e}")
    if discord_manager is not None:
        try:
            await discord_manager.stop()
        except Exception as e:
            logger.warning(f"Error stopping Discord bot: {e}")
    if getattr(ib, "connected", False):
        ib.disconnect()
        logger.info("Disconnected from IB")


# ---------------------------------------------------------------------------
# Create app & HTTP routes
# ---------------------------------------------------------------------------
app = FastAPI(title="SPX 0DTE Option Dashboard", lifespan=lifespan)


@app.get("/")
async def serve_index():
    return FileResponse(STATIC_DIR / "index.html")


@app.get("/api/state")
async def get_state():
    """Return current full state (for initial page load / reconnection)."""
    return {
        "connected": state.connected,
        "market_status": market_status(),
        "expiration": get_expiration_display(state.expiration) if state.expiration else "N/A",
        "spot_price": round(state.spx_price, 2),
        "price_history": list(state.price_history),
        "gex": state.latest_gex,
        "last_chain_update": state.last_chain_update or "Never",
        "data_mode": state.data_mode,
        "historical_date": state.historical_date,
        "es_derived": state.es_derived,
        "es_price": round(state.es_price, 2) if state.es_price > 0 else None,
        "gex_mode": state.gex_mode,
        "monthly_gex": state.monthly_latest_gex,
        "monthly_expiration": get_expiration_display(state.monthly_expiration) if state.monthly_expiration else "N/A",
    }


@app.get("/api/perf")
async def get_perf(request: Request):
    """IB-layer timing spans and counters (localhost only)."""
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Localhost only")
    return perf.snapshot()


async def reconnect_ib_on(port: int) -> dict:
    """Reconnect IB on `port` (validated by callers). Same teardown/reconnect/
    restart behavior the /api/reconnect_ib endpoint had."""
    global ib
    logger.info(f"Reconnecting to IB on port {port}")
    state.connected = False

    # Stop the old background loops up front. If the reconnect fails below, we
    # must not leave them running against the (soon to be disconnected) old
    # client — cancel and clear them now so a failure is atomic: no loops, but
    # a consistent fresh client, and a retry recovers cleanly.
    for task in state.background_tasks:
        task.cancel()
    await asyncio.gather(*state.background_tasks, return_exceptions=True)
    state.background_tasks.clear()

    # Tear down every active market-data stream on the old client (the native
    # bridge tracks subscriptions by reqId, not per-contract).
    try:
        ib.unsubscribe_all()
    except Exception:
        pass
    state.chain_stream_tickers.clear()
    state.chain_stream_contracts.clear()
    state.contracts.clear()
    state.quote_book.reset("")
    state.chain_quotes_cache = None     # the engine must not score against the old session's quotes

    # Disconnect the old client, then swap in a fresh IBClient — the native
    # bridge does not support re-connecting a disconnected instance.
    try:
        ib.disconnect()
        logger.info("Disconnected IB before reconnecting")
    except Exception as e:
        logger.warning(f"Error disconnecting IB before reconnect: {e}")
    ib = IBClient()
    if discord_manager is not None:
        discord_manager.ib = ib   # keep the manager on the live client

    try:
        await boot_session(ib, state, first_boot=False, port=port,
                           error_handler=make_ib_error_handler(state, broadcast_fn))
        # The loops include the strategy engine and take-profit so a manual reconnect does NOT
        # silently stop auto-trading or position management.
        start_background_loops(ib, state, broadcast_fn, recorder=chain_recorder)
        if state.force_chain_fetch_event is not None:
            state.force_chain_fetch_event.set()
        await broadcast(state, {"type": "status", "data": {
            "connected": state.connected,
            "market_status": market_status(),
            "expiration": get_expiration_display(state.expiration) if state.expiration else "N/A",
            "chain_fetching": state.chain_fetching,
            "last_chain_update": state.last_chain_update or "Never",
            "spot_price": round(state.spx_price, 2),
            "price_history_len": len(state.price_history),
            "data_mode": state.data_mode,
            "historical_date": state.historical_date,
            "es_derived": state.es_derived,
            "es_price": round(state.es_price, 2) if state.es_price > 0 else None,
        }})
    except Exception as e:
        logger.error(f"Reconnect IB failed: {e}")
        raise HTTPException(status_code=500, detail=str(e))

    return {"status": "ok", "port": port}


# ---------------------------------------------------------------------------
# Settings endpoints (localhost-only)
# ---------------------------------------------------------------------------
def _is_localhost(request: Request) -> bool:
    client = request.client
    return client is not None and client.host in ("127.0.0.1", "::1")


class DiscordSettingsIn(BaseModel):
    token: Optional[str] = None   # None = keep existing, "" = clear, str = set
    guild_id: str = ""
    channel_id: str = ""
    allowed_user_ids: str = ""
    allowed_role: str = ""


class IbSettingsIn(BaseModel):
    port: int


class SimSettingsIn(BaseModel):
    workers: int


class DealerSettingsIn(BaseModel):
    model: str


class RecordingSettingsIn(BaseModel):
    enabled: bool
    connection: str
    host: str = "127.0.0.1"
    port: int
    client_id: int


class RecordingScheduleIn(BaseModel):
    action: str


@app.get("/api/settings/discord")
async def get_discord_settings(request: Request):
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Localhost only")
    if discord_manager is None:
        raise HTTPException(status_code=503,
                            detail="Discord settings unavailable (server startup incomplete)")
    s = discord_manager.settings
    return {
        "token_set": bool(s.token),
        "token_hint": ("…" + s.token[-4:]) if s.token else None,
        "guild_id": s.guild_id,
        "channel_id": s.channel_id,
        "allowed_user_ids": list(s.allowed_user_ids),
        "allowed_role": s.allowed_role,
        "running": discord_manager.running,
    }


@app.post("/api/settings/discord")
async def post_discord_settings(body: DiscordSettingsIn, request: Request):
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Localhost only")
    if discord_manager is None:
        raise HTTPException(status_code=503,
                            detail="Discord settings unavailable (server startup incomplete)")
    cur = discord_manager.settings
    ids = config.parse_user_ids(body.allowed_user_ids)
    if body.allowed_user_ids.strip() and not ids:
        raise HTTPException(status_code=400,
                            detail="No valid user IDs (comma-separated digits)")
    if body.guild_id.strip() and not body.guild_id.strip().isdigit():
        raise HTTPException(status_code=400, detail="Guild ID must be numeric")
    if body.channel_id.strip() and not body.channel_id.strip().isdigit():
        raise HTTPException(status_code=400, detail="Channel ID must be numeric")
    new = DiscordSettings(
        token=body.token if body.token is not None else cur.token,
        guild_id=body.guild_id.strip(),
        channel_id=body.channel_id.strip(),
        allowed_user_ids=ids,
        allowed_role=body.allowed_role.strip(),
    )
    result = await discord_manager.apply(new)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "Apply failed"))
    return result


@app.get("/api/settings/ib")
async def get_ib_settings(request: Request):
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Localhost only")
    return {"port": state.ib_port, "connected": state.connected}


@app.post("/api/settings/ib")
async def post_ib_settings(body: IbSettingsIn, request: Request):
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Localhost only")
    if body.port <= 0 or body.port > 65535:
        raise HTTPException(status_code=400, detail="Port must be between 1 and 65535")
    try:
        await reconnect_ib_on(body.port)
    except Exception as e:
        logger.error(f"IB reconnect to port {body.port} failed: {e}")
        raise HTTPException(status_code=400, detail=str(e))
    persisted = True
    try:
        update_env({"IB_PORT": str(body.port)})
    except Exception as e:
        logger.warning(f"Failed to persist IB_PORT to .env: {e}")
        persisted = False
    return {"ok": True, "port": body.port, "persisted": persisted}


@app.get("/api/settings/sim")
async def get_sim_settings(request: Request):
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Localhost only")
    return {"workers": parallel.configured_workers(),
            "cpu_count": os.cpu_count() or 1}


@app.post("/api/settings/sim")
async def post_sim_settings(body: SimSettingsIn, request: Request):
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Localhost only")
    if body.workers < 0:
        raise HTTPException(status_code=400,
                            detail="workers must be >= 0 (0 = auto)")
    # Hot-apply first: resolve_workers reads the live env, so the next run picks
    # this up without a restart; the .env write only makes it survive restarts.
    os.environ["SIM_WORKERS"] = str(body.workers)
    persisted = True
    try:
        update_env({"SIM_WORKERS": str(body.workers)})
    except Exception as e:
        logger.warning(f"Failed to persist SIM_WORKERS to .env: {e}")
        persisted = False
    return {"ok": True, "workers": body.workers,
            "cpu_count": os.cpu_count() or 1, "persisted": persisted}


@app.get("/api/settings/dealer")
async def get_dealer_settings(request: Request):
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Localhost only")
    return {"model": state.dealer_model, "models": list(config.DEALER_MODELS)}


@app.post("/api/settings/dealer")
async def post_dealer_settings(body: DealerSettingsIn, request: Request):
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Localhost only")
    try:
        model = config._dealer_model(body.model)
    except ValueError:
        raise HTTPException(status_code=400,
                            detail=f"model must be one of {', '.join(config.DEALER_MODELS)}")
    # Hot-apply first: the next chain publish reads state.dealer_model; the .env write only makes it survive restarts.
    state.dealer_model = model
    os.environ["DEALER_POSITION_MODEL"] = model
    persisted = True
    try:
        update_env({"DEALER_POSITION_MODEL": model})
    except Exception as e:
        logger.warning(f"Failed to persist DEALER_POSITION_MODEL to .env: {e}")
        persisted = False
    return {"ok": True, "model": model, "persisted": persisted}


def _recording_payload(s: record_settings.RecordSettings) -> dict:
    return {**s.to_dict(),
            "running": bool(capture_manager is not None and capture_manager.running)}


@app.get("/api/settings/recording")
async def get_recording_settings(request: Request):
    """Recorder settings. Returns::

        {"enabled": bool, "connection": "dashboard" | "separate", "host": str, "port": int,
         "client_id": int, "running": bool}

    ``host`` / ``port`` / ``client_id`` are the separate login's (used only in ``separate``
    mode); ``running`` is whether the in-process separate-login capture task is alive.
    """
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Localhost only")
    return _recording_payload(record_settings.load_settings())


@app.post("/api/settings/recording")
async def post_recording_settings(body: RecordingSettingsIn, request: Request):
    """Validate, hot-apply, persist to .env and restart the capture. Body::

        {"enabled": bool, "connection": "dashboard" | "separate", "host": str, "port": int,
         "client_id": int}

    Returns the GET shape plus ``"ok": true`` and ``"persisted": bool`` (the .env write);
    400 with ``detail`` on a bad field.
    """
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Localhost only")
    new = record_settings.RecordSettings(
        enabled=body.enabled, connection=body.connection.strip(), host=body.host.strip(),
        port=body.port, client_id=body.client_id)
    try:
        new.validate()
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    persisted = record_settings.save_settings(new)
    await apply_recording(new)
    return {"ok": True, **_recording_payload(new), "persisted": persisted}


@app.get("/api/recording/status")
async def get_recording_status(request: Request):
    """Recorder status line. Returns::

        {"enabled": bool, "mode": "dashboard" | "separate", "connected": bool,
         "sweeps_today": int, "last_record": "YYYY-MM-DDTHH:MM:SS-04:00" | null, "dark": bool}

    ``dark``: the session is open and nothing was recorded for over 5 minutes.
    """
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Localhost only")
    s = record_settings.load_settings()
    separate = s.connection == "separate"
    recorder = (getattr(capture_manager, "recorder", None) if separate else chain_recorder)
    client = getattr(capture_manager, "ib", None) if separate else None
    return await asyncio.to_thread(record_settings.status, state, settings=s,
                                   recorder=recorder, capture_client=client)


@app.get("/api/recording/schedule")
async def get_recording_schedule(request: Request):
    """The daily Windows task. Returns ``{"exists": bool, "next_run": str | null}``
    (``next_run`` as schtasks prints it, in local time)."""
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Localhost only")
    return await asyncio.to_thread(record_settings.query_schedule)


@app.post("/api/recording/schedule")
async def post_recording_schedule(body: RecordingScheduleIn, request: Request):
    """Create or delete the daily task. Body ``{"action": "create" | "delete"}``. Returns
    ``{"ok": true, "action": ...}`` or ``{"ok": false, "action": ..., "command": "<run this
    by hand>", "error": "<schtasks message>"}``; 400 for an unknown action."""
    if not _is_localhost(request):
        raise HTTPException(status_code=403, detail="Localhost only")
    if body.action not in record_settings.SCHEDULE_ACTIONS:
        raise HTTPException(status_code=400,
                            detail=f"action must be one of {', '.join(record_settings.SCHEDULE_ACTIONS)}")
    return await asyncio.to_thread(record_settings.run_schedule, body.action)


# ---------------------------------------------------------------------------
# WebSocket endpoint (delegates to ws_handler)
# ---------------------------------------------------------------------------
@app.websocket("/ws")
async def websocket_route(ws: WebSocket):
    await ws_endpoint(ws, ib, state, broadcast_fn)


# ---------------------------------------------------------------------------
# Simulation (intraday MC stress test)
# ---------------------------------------------------------------------------

@app.post("/api/sim/run")
async def api_sim_run(body: dict = Body(...)):
    try:
        out = jobs.start_run(body, state=state, ib=ib)
        return out
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})
    except RuntimeError as e:
        return JSONResponse(status_code=409, content={"detail": str(e)})


@app.get("/api/sim/status/{job_id}")
async def api_sim_status(job_id: str):
    try:
        return jobs.get_status(job_id)
    except KeyError:
        return JSONResponse(status_code=404, content={"detail": "unknown job"})


@app.get("/api/sim/result/{job_id}")
async def api_sim_result(job_id: str):
    try:
        result = jobs.get_result(job_id)
    except KeyError:
        return JSONResponse(status_code=404, content={"detail": "unknown job"})
    if result is None:
        return JSONResponse(status_code=409, content={"detail": "job not finished"})
    return result


@app.post("/api/sim/cancel/{job_id}")
async def api_sim_cancel(job_id: str):
    return {"cancelled": jobs.cancel(job_id)}


@app.get("/api/sim/pricing")
async def api_sim_pricing(tier: str = "auto"):
    from spx_trade_desk.sim import library as sim_library
    try:
        return await asyncio.to_thread(sim_library.pricing_summary, tier)
    except ValueError as e:
        return JSONResponse(status_code=400, content={"detail": str(e)})


@app.post("/api/sim/pricing/rebuild")
async def api_sim_pricing_rebuild():
    from spx_trade_desk.sim import library as sim_library
    try:
        await asyncio.to_thread(sim_library.build_and_write)
    except Exception as e:
        logger.exception("Pricing library rebuild failed")
        return JSONResponse(status_code=500, content={"detail": f"rebuild failed: {e}"})
    return await asyncio.to_thread(sim_library.pricing_summary)


# ---------------------------------------------------------------------------
# Static files (must be after routes)
# ---------------------------------------------------------------------------
app.include_router(lab_routes.make_router(lambda: state, lambda: ib, lambda: broadcast_fn))
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
def run_server(server: uvicorn.Server) -> None:
    """Serve on the project's event loop (selector on Windows, via core.loop). Only this entry point
    selects the loop: `uvicorn spx_trade_desk.server:app` runs on uvicorn's own loop (Proactor on
    Windows). Runner's exit cancels leftover tasks and shuts down async generators and the default
    executor before closing."""
    with asyncio.Runner(loop_factory=loop_factory()) as runner:
        try:
            runner.run(server.serve())
        except KeyboardInterrupt:
            logger.info("KeyboardInterrupt received; shutting down...")
            server.should_exit = True


if __name__ == "__main__":
    uvi_config = uvicorn.Config(
        app,
        host=config.SERVER_HOST,
        port=config.SERVER_PORT,
        log_level="info",
        loop="none",
    )
    server = uvicorn.Server(uvi_config)

    shutdown_requested = {"value": False}

    def _handle_shutdown_signal(signum, _frame):
        try:
            signame = signal.Signals(signum).name
        except Exception:
            signame = str(signum)

        if not shutdown_requested["value"]:
            shutdown_requested["value"] = True
            logger.info(f"Shutdown signal received ({signame}); stopping server gracefully...")
            server.should_exit = True
        else:
            logger.warning(f"Second shutdown signal received ({signame}); forcing exit...")
            server.force_exit = True

    for sig_name in ("SIGINT", "SIGTERM", "SIGBREAK"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _handle_shutdown_signal)
            except Exception as e:
                logger.debug(f"Unable to register handler for {sig_name}: {e}")

    logger.info(f"Server starting on {config.SERVER_HOST}:{config.SERVER_PORT}")
    if config.SERVER_HOST == "0.0.0.0":
        logger.info(f"  Local access    : http://localhost:{config.SERVER_PORT}")
        logger.info(f"  Network access  : http://<your-local-ip>:{config.SERVER_PORT}")
    else:
        logger.info(f"  Access at       : http://{config.SERVER_HOST}:{config.SERVER_PORT}")

    run_server(server)
    logger.info("Server shutdown complete")
