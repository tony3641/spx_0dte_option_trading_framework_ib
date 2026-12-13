"""0DTE chain capture: the standalone fallback, and the dashboard's separate-login recorder.

    python -m spx_trade_desk.market.capture

Standalone (source "standalone", client id ``CAPTURE_CLIENT_ID``): reads the recorder settings
(``record_settings``), so a scheduled run uses the same IB endpoint as the dashboard's
recorder. While the dashboard's heartbeat is fresh it only watches, and it checks that before
connecting; once the dashboard stops writing for HEARTBEAT_STALE_S it captures with full
sweeps over the whole line budget (no stream runs here, so the 'poll' share gets almost every
line). After the close it refreshes the history store for the day on the same connection and
rebuilds the pricing library, then exits.

In-process (``InProcessCapture``, ``separate`` mode): the dashboard runs the same day loop on
its own ``IBClient`` connected to the data login with ``RECORD_IB_CLIENT_ID``. It records on
the dashboard's behalf (it keeps the dashboard heartbeat fresh, so a scheduled standalone
run idles) and does the after-close step itself.

Places no orders.
"""
import asyncio
import logging
import os
import time
from contextlib import ExitStack
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Callable, Optional

from spx_trade_desk.core.app_state import create_app_state
from spx_trade_desk.core.config import CAPTURE_CLIENT_ID, IB_HOST, IB_PORT, MARKET_DATA_LINES
from spx_trade_desk.ib.client import IBClient
from spx_trade_desk.ib.connection import (
    connect_ib, setup_spx_subscription, setup_vix1d_subscription, setup_vix_subscription,
    update_spx_es_prices,
)
from spx_trade_desk.ib.line_budget import split_lines
from spx_trade_desk.market.chain_fetcher import fetch_option_chain, get_chain_params
from spx_trade_desk.market.chain_recorder import (
    RECORD_START, ChainRecorder, record_interval, session_close,
)
from spx_trade_desk.market import record_settings
from spx_trade_desk.market.hours import ET, now_et, nyse_sessions
from spx_trade_desk.resources import CHAIN_LIBRARY_DIR

logger = logging.getLogger(__name__)

HEARTBEAT_STALE_S = 180.0
IDLE_CHECK_S = 60
TAKEOVER_GRACE_S = 60       # the standalone's first heartbeat check waits this long: a recorder
                            # started by the same 09:20 trigger gets to claim the heartbeat first
STEP_S = 5
MAX_FAILURES = 5


def heartbeat_fresh(path: Path, now_epoch: float, max_age: float = HEARTBEAT_STALE_S) -> bool:
    try:
        return now_epoch - path.stat().st_mtime < max_age
    except OSError:
        return False


async def _sweep(ib, state):
    return await fetch_option_chain(ib, state.spx_contract, state.expiration, state.strikes,
                                    state.spx_price, std_dev_range=8.0,
                                    annual_vol=state.annual_vol, trading_class="SPXW",
                                    registry=getattr(state, "contracts", None))


async def capture_session(ib, state, recorder: ChainRecorder, dashboard_heartbeat: Optional[Path],
                          *, clock=now_et, epoch=time.time, mono=time.monotonic,
                          sleep=asyncio.sleep, fetch=_sweep,
                          on_data: Optional[Callable[[], None]] = None,
                          pre_window_tick: Optional[Callable[[], None]] = None,
                          failed_sweep_tick: Optional[Callable[[], None]] = None) -> int:
    """Capture until the session close; return the number of records written.

    A failed or empty sweep is not repeated before the recorder's interval has passed;
    MAX_FAILURES failures in a row end the session early. Idling while the dashboard is alive
    resets the failure count. ``dashboard_heartbeat=None`` defers to nobody (the
    separate-login capture is the dashboard's recorder). ``on_data`` runs after each sweep
    that returned contracts, ``pre_window_tick`` on each step before 09:31 ET and
    ``failed_sweep_tick`` after a failed sweep that does not end the session: the
    separate-login capture keeps the dashboard heartbeat fresh with them, so one failed sweep
    (followed by a record interval's back-off) never looks like a dead recorder, while a login
    that stops delivering data lets it go stale.
    """
    written = 0
    failures = 0
    next_sweep_mono = 0.0
    while True:
        t = clock()
        if t.time() >= session_close(t.date()):
            return written
        if dashboard_heartbeat is not None and heartbeat_fresh(dashboard_heartbeat, epoch()):
            failures = 0
            await sleep(IDLE_CHECK_S)
            continue
        if pre_window_tick is not None and t.time() < RECORD_START:
            pre_window_tick()
        if recorder.due(t) and mono() >= next_sweep_mono:
            try:
                await update_spx_es_prices(state)
                if (state.spx_price or 0) > 0:
                    opts = await fetch(ib, state)
                    if opts and on_data is not None:
                        on_data()
                    if state.quote_book.expiry != state.expiration:
                        state.quote_book.reset(state.expiration)
                    state.quote_book.update(opts, "poll", mono())
                    failures = 0
                    if recorder.maybe_record(state, t, mono()):
                        written += 1
                        logger.info(f"Captured {len(opts)} contracts at {t:%H:%M:%S}")
                    else:
                        next_sweep_mono = mono() + (record_interval(t) or STEP_S)
            except Exception as e:
                failures += 1
                next_sweep_mono = mono() + (record_interval(t) or STEP_S)
                logger.warning(f"Capture sweep failed ({failures}/{MAX_FAILURES}): {e}")
                if failures >= MAX_FAILURES:
                    logger.error("Capture stopping after repeated sweep failures")
                    return written
                if failed_sweep_tick is not None:
                    failed_sweep_tick()
        await sleep(STEP_S)


def rebuild_pricing_library() -> None:
    """Rebuild the sim pricing model from the library once the session is over. Never
    raises: a failed rebuild leaves the previous model in place."""
    try:
        from spx_trade_desk.sim import library as sim_library   # sim stays off the capture path
        summary = sim_library.build_and_write()
        logger.info(f"Pricing library rebuilt from {summary['days']} days")
    except Exception as e:
        logger.warning(f"Pricing library rebuild failed: {e}")


async def wait_for_turn(heartbeat: Path, *, clock=now_et, epoch=time.time,
                        sleep=asyncio.sleep, grace_s: float = TAKEOVER_GRACE_S) -> bool:
    """Idle while ``heartbeat`` is fresh. True once it is stale (this process records), False
    when the session closed first (the other recorder covered the day). The first check
    waits ``grace_s``, so a recorder started at the same moment claims the heartbeat first."""
    first = True
    while True:
        t = clock()
        if t.time() >= session_close(t.date()):
            return False
        if first and grace_s > 0:
            first = False
            await sleep(grace_s)
            continue
        if not heartbeat_fresh(heartbeat, epoch()):
            return True
        await sleep(IDLE_CHECK_S)


def claim_after_close(day: date, root=None) -> bool:
    """Claim ``day``'s after-close step for this process; False when another process has it.

    The claim is a marker file ``.after-close-YYYYMMDD`` in the chain library, created with
    ``O_CREAT | O_EXCL`` (atomic, so two recorders never both win) and holding the pid and
    the claim time. It is never released: a step that fails is not retried. A claim that cannot
    be written for another reason (disk, permissions) is logged and the step runs anyway.
    """
    root = Path(root) if root is not None else CHAIN_LIBRARY_DIR
    path = root / f".after-close-{day:%Y%m%d}"
    try:
        root.mkdir(parents=True, exist_ok=True)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        return False
    except OSError as e:
        logger.warning(f"After-close claim {path} could not be written ({e}); running the step anyway")
        return True
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(f"pid={os.getpid()} claimed={datetime.now(ET).isoformat(timespec='seconds')}\n")
    except OSError as e:
        logger.warning(f"After-close claim {path} details not written: {e}")
    return True


def release_after_close(day: date, root=None) -> bool:
    """Remove ``day``'s after-close claim when this process made it and the step did not run.

    Only the history-lock-contention outcome uses this: the store was being written by
    another process, so the day must stay open for a later start. A claim made by another
    process is never touched.
    """
    root = Path(root) if root is not None else CHAIN_LIBRARY_DIR
    path = root / f".after-close-{day:%Y%m%d}"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    if not text.startswith(f"pid={os.getpid()} "):
        return False
    try:
        path.unlink()
        return True
    except OSError:
        return False


async def after_close(ib, day, *, clock=now_et, sleep=asyncio.sleep, root=None) -> bool:
    """Best effort, after ``day``'s close, run once per day across processes: once its bars
    are settled, take the history-store lock, claim the step (``claim_after_close``), refresh
    the history store up to ``day`` on this connection (also refilling the sessions an earlier
    step missed, up to ``history_fetch.CATCH_UP_SESSIONS`` back), then rebuild the pricing
    library. A refresh that fails or that IB refuses is logged and never stops the rebuild.
    A store already being written by another process is logged and the day's marker is left
    unclaimed, so a later start retries. A client that is not connected once the bars settle
    does not claim the step. Returns whether this process ran it."""
    try:
        from spx_trade_desk.sim import history_fetch      # sim stays off the capture path
        from spx_trade_desk.sim.history_lock import HistoryLocked, history_lock
        settle = history_fetch.SETTLED_AFTER_CLOSE
    except Exception as e:
        logger.warning(f"History refresh after the close unavailable: {e}")
        history_fetch = history_lock = HistoryLocked = None
        settle = timedelta(minutes=15)
    settled = datetime.combine(day, session_close(day), tzinfo=ET) + settle
    wait = settled.timestamp() - clock().timestamp()
    if wait > 0:
        await sleep(wait)
    if not getattr(ib, "connected", True):
        # a dead socket would only fail the refresh, and the claim is never released: leave
        # the day to a recorder that is connected (or to this one after a reconnect)
        logger.warning(f"Not connected after the close of {day}; leaving the after-close "
                       f"step to another recorder")
        return False
    with ExitStack() as stack:
        if history_fetch is not None:
            try:
                stack.enter_context(history_lock(owner=f"after-close {day}"))
            except HistoryLocked as e:
                logger.warning(f"History store busy after the close of {day} ({e}); "
                               f"leaving the after-close step unclaimed for a later start")
                return False
        if not claim_after_close(day, root):
            logger.info(f"The after-close step for {day} is claimed by another recorder; "
                        f"skipping it")
            return False
        if history_fetch is not None:
            try:
                # from a bounded look-back, so a session an earlier step missed heals today
                res = await history_fetch.refresh(ib, history_fetch.catch_up_since(day),
                                                  until=day)
                if "error" in res:
                    logger.warning(f"History refresh after the close: {res['error']}")
                else:
                    logger.info(f"History refresh after the close: {res}")
            except HistoryLocked as e:
                # our own lock makes this unreachable; keep the day open if it happens anyway
                logger.warning(f"History refresh after the close hit the store lock: {e}")
                release_after_close(day, root)
                return False
            except Exception as e:
                logger.warning(f"History refresh after the close failed: {e}")
        await asyncio.to_thread(rebuild_pricing_library)
        return True


def _make_client() -> IBClient:
    return IBClient(line_shares=split_lines(MARKET_DATA_LINES, stream_cap=0))


async def _record_session(ib, state, recorder: ChainRecorder, defer_to: Optional[Path], *,
                          clock=now_et, epoch=time.time, mono=time.monotonic,
                          sleep=asyncio.sleep, on_data: Optional[Callable[[], None]] = None,
                          pre_window_tick: Optional[Callable[[], None]] = None,
                          failed_sweep_tick: Optional[Callable[[], None]] = None) -> Optional[int]:
    """Subscribe and capture today's 0DTE chain; None when there is no 0DTE expiry today."""
    await setup_spx_subscription(ib, state)
    await setup_vix_subscription(ib, state)
    await setup_vix1d_subscription(ib, state)
    exps, strikes = await get_chain_params(ib, state.spx_contract)
    today = clock().strftime("%Y%m%d")
    if today not in exps:
        logger.info("No 0DTE SPXW expiry today; nothing to capture")
        return None
    state.expiration, state.strikes, state.trading_class = today, strikes, "SPXW"
    await sleep(2)
    await update_spx_es_prices(state)
    n = await capture_session(ib, state, recorder, defer_to, clock=clock, epoch=epoch,
                              mono=mono, sleep=sleep, on_data=on_data,
                              pre_window_tick=pre_window_tick,
                              failed_sweep_tick=failed_sweep_tick)
    logger.info(f"Session over: {n} records written to {recorder.root}")
    return n


async def run_capture_day(*, host: str, port: int, client_id: int, recorder: ChainRecorder,
                          defer_to: Optional[Path] = None,
                          on_data: Optional[Callable[[], None]] = None,
                          pre_window_tick: Optional[Callable[[], None]] = None,
                          failed_sweep_tick: Optional[Callable[[], None]] = None,
                          after_close_if_deferred: bool = True,
                          after_close_on_early_stop: bool = True,
                          after_close_only: bool = False, make_client=None,
                          connect=connect_ib, clock=now_et, epoch=time.time,
                          mono=time.monotonic, sleep=asyncio.sleep) -> Optional[int]:
    """One trading day on one IB connection; returns the records written.

    With ``defer_to`` the heartbeat is checked *before* connecting: while it is fresh nothing
    connects. If it stays fresh until the close, the after-close step still runs (connecting
    then) unless ``after_close_if_deferred`` is False, in which case nothing connects at all.
    With ``after_close_on_early_stop`` False a capture that ends before the close (repeated
    sweep failures) returns at once without the after-close step, so the caller can reconnect.
    ``after_close_only`` connects for the after-close step alone (a day whose capture ended
    without it). The after-close step itself runs once per day across processes
    (``claim_after_close``), so whichever recorder reaches it first does it.
    Returns None when nothing was captured: no session today, the other recorder covered it,
    no 0DTE expiry, or ``after_close_only``. Connection errors propagate.
    """
    today = clock().date()
    if not nyse_sessions(today, today):
        logger.info(f"{today} is not a trading session; nothing to capture")
        return None
    turn = not after_close_only
    if defer_to is not None and not after_close_only:
        turn = await wait_for_turn(defer_to, clock=clock, epoch=epoch, sleep=sleep)
        if not turn and not after_close_if_deferred:
            logger.info("The dashboard recorded the whole session and runs the after-close step")
            return None
    ib = (make_client or _make_client)()
    state = create_app_state()
    try:
        await connect(ib, state, host=host, port=port, client_id=client_id)  # a cancel here still disconnects
        n = None
        if turn:
            n = await _record_session(ib, state, recorder, defer_to, clock=clock, epoch=epoch,
                                      mono=mono, sleep=sleep, on_data=on_data,
                                      pre_window_tick=pre_window_tick,
                                      failed_sweep_tick=failed_sweep_tick)
            if n is None:
                return None
            if not after_close_on_early_stop and clock().time() < session_close(today):
                logger.warning(f"Capture stopped early after {n} records; not running the "
                               f"after-close step yet")
                return n
        await after_close(ib, today, clock=clock, sleep=sleep, root=recorder.root)
        return n
    finally:
        ib.disconnect()


async def main(port: Optional[int] = None) -> None:
    """The standalone capture: the recorder settings' endpoint, ``CAPTURE_CLIENT_ID``."""
    s = record_settings.load_settings()
    if not s.enabled:
        logger.info("RECORD_CHAINS is off; nothing to capture")
        return
    host, p = s.endpoint(IB_HOST, IB_PORT)
    await run_capture_day(
        host=host, port=port or p, client_id=CAPTURE_CLIENT_ID,
        recorder=ChainRecorder(CHAIN_LIBRARY_DIR, source="standalone"),
        defer_to=ChainRecorder(CHAIN_LIBRARY_DIR, source="dashboard").heartbeat,
        # separate mode: a dashboard that recorded all day did it over the data login and
        # runs the after-close step itself; dashboard mode has no after-close step of its own
        after_close_if_deferred=(s.connection == "dashboard"))


class InProcessCapture:
    """The dashboard's recorder in ``separate`` mode: ``run_capture_day`` on a second IB login.

    Owned like the Discord bot: its task is not in ``state.background_tasks``, so a reconnect
    of the dashboard's main client never cancels it. ``restart`` (lifespan and the settings
    endpoint) stops any running task and starts one only when recording is on and the mode is
    ``separate``; ``stop`` cancels it on shutdown.

    Heartbeat: it claims the dashboard heartbeat when a day starts and on every connect
    attempt, keeps it fresh before 09:31 while connected, and after that touches it only after
    a sweep that returned data. A login that delivers nothing for HEARTBEAT_STALE_S lets a
    scheduled standalone capture take over.

    A failed connect, or a capture that stops before the close, is retried after RETRY_S.
    If such a retry wakes after the close, it connects once for the day's after-close step
    (which runs only if no other recorder claimed it). After a day (or outside a session) it
    sleeps until 09:20 ET of the next day.
    """

    RETRY_S = 120.0

    def __init__(self, root=CHAIN_LIBRARY_DIR, *, run_day=None, clock=now_et,
                 sleep=asyncio.sleep):
        self.recorder = ChainRecorder(
            root, source="separate", heartbeat=ChainRecorder(root, source="dashboard").heartbeat)
        self.ib: Optional[IBClient] = None
        self._task: Optional[asyncio.Task] = None
        self._run_day = run_day or run_capture_day
        self._clock, self._sleep = clock, sleep

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def restart(self, settings) -> None:
        await self.stop()
        if settings.enabled and settings.connection == "separate":
            clash = settings.client_id_clash()
            if clash is not None:      # a .env edited by hand: the endpoint rejects it
                logger.error(f"Chain capture on the data login not started: {clash} "
                             f"(RECORD_IB_CLIENT_ID)")
                return
            host, port = settings.endpoint(IB_HOST, IB_PORT)
            self._task = asyncio.create_task(self._loop(host, port, int(settings.client_id)))
            logger.info(f"Chain capture on the data login {host}:{port} "
                        f"(client id {settings.client_id}) started")

    async def stop(self) -> None:
        task, self._task = self._task, None
        if task is not None and not task.done():
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        if self.ib is not None:
            try:
                self.ib.disconnect()
            except Exception:
                pass
            self.ib = None

    def _make_client(self) -> IBClient:
        self.ib = _make_client()
        return self.ib

    def _keepalive(self) -> None:
        if self.ib is not None and getattr(self.ib, "connected", False):
            self.recorder.touch_heartbeat()

    def _next_start(self, t: datetime) -> datetime:
        d = t.date()
        start = datetime.combine(d, record_settings.CAPTURE_START_ET, tzinfo=ET)
        if t < start and nyse_sessions(d, d):
            return start
        return datetime.combine(d + timedelta(days=1), record_settings.CAPTURE_START_ET, tzinfo=ET)

    async def _loop(self, host: str, port: int, client_id: int) -> None:
        pending: Optional[date] = None      # a day whose capture ended without its after-close step
        while True:
            t = self._clock()
            d = t.date()
            start = datetime.combine(d, record_settings.CAPTURE_START_ET, tzinfo=ET)
            session = bool(nyse_sessions(d, d))
            if session and start <= t and t.time() < session_close(d):
                pending = d
                self.recorder.touch_heartbeat()          # claim the day before connecting
                try:
                    await self._run_day(
                        host=host, port=port, client_id=client_id, recorder=self.recorder,
                        defer_to=None, on_data=self.recorder.touch_heartbeat,
                        pre_window_tick=self._keepalive, failed_sweep_tick=self._keepalive,
                        after_close_on_early_stop=False, make_client=self._make_client)
                except Exception as e:
                    logger.warning(f"Chain capture on {host}:{port} failed: {e}; "
                                   f"retrying in {self.RETRY_S:.0f}s")
                    await self._sleep(self.RETRY_S)
                    continue
                finally:
                    self.ib = None
                t = self._clock()
                if t.time() < session_close(d):        # stopped early: reconnect, same day
                    logger.warning(f"Chain capture on {host}:{port} stopped before the close; "
                                   f"reconnecting in {self.RETRY_S:.0f}s")
                    await self._sleep(self.RETRY_S)
                    continue
                pending = None                           # ran through the close and its step
            elif pending == d and session and t.time() >= session_close(d):
                pending = None
                try:
                    await self._run_day(
                        host=host, port=port, client_id=client_id, recorder=self.recorder,
                        after_close_only=True, make_client=self._make_client)
                except Exception as e:
                    logger.warning(f"After-close step on {host}:{port} failed: {e}")
                finally:
                    self.ib = None
                t = self._clock()
            nxt = self._next_start(t)
            await self._sleep(max(0.0, nxt.timestamp() - t.timestamp()))


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s [%(name)s] %(levelname)s: %(message)s")
    asyncio.run(main())
