"""Strategy Lab job runner: one heavy job at a time, sharing the Monte Carlo's slot.

A job kind registers a ``runner(params, ctx)`` callable. The runner executes on a daemon
thread, reports progress through ``ctx.progress`` (bridged to the browser as a
``lab_progress`` WebSocket message), and checks ``ctx.cancelled()`` to stop early. The
runner's ``finally`` semantics live here, not in the runner: the job's temp directory is
removed and the shared slot released no matter how the runner ends.

A finished ``done`` run is written to ``resources.LAB_RUNS_DIR/<job_id>.json`` as
``{run_id, kind, created, params, strategy_hash, holdout_active, result}``. Upload handles
(``upload_id``) and paths inside the job's temp directory never reach the stored params.
Error and cancelled runs are not persisted. The directory keeps the newest 50 runs.

State machine: ``queued -> running -> done | error | cancelled``. The heavy-job slot is
``sim.jobs.claim_slot``/``release_slot``; a lab job holds it with its kind as the label, so
the busy message names what is running (``a <kind> job is already running``). A terminal state
is set LAST, after the temp directory is removed and the slot released: seeing ``done`` means
the next job can start at once (and that the run file exists).

The history kinds live here too: ``history_import`` (uploaded 1-minute CSVs into the store) and
``history_fetch`` (``history_fetch.refresh`` on the app's event loop, read-only, paced).
"""
import asyncio
import concurrent.futures
import copy
import json
import logging
import math
import re
import shutil
import sys
import tempfile
import threading
import traceback
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import date, datetime, timezone
from itertools import count
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import numpy as np
import pandas as pd

from spx_trade_desk import resources
from spx_trade_desk.sim import history, history_fetch, jobs
from spx_trade_desk.strategy import lab_store
from spx_trade_desk.strategy.models import Strategy
from spx_trade_desk.web import uploads

logger = logging.getLogger(__name__)

_RUN_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
_RUNS_KEPT = 50                  # persisted run files kept on disk
_REGISTRY_MAX_KEPT = 10          # finished job results kept in memory (mirrors sim.jobs)
_TERMINAL_STATES = ("done", "error", "cancelled")
_ACTIVE_STATES = ("queued", "running")
_DROP = object()                 # marker for values scrubbed out of persisted params
_FETCH_POLL_S = 0.2              # how often a running fetch looks at the cancel flag
_FETCH_UNWIND_S = 5.0            # most a cancel waits for the fetch to release the store lock
_IMPORT_SERIES = ("SPX", "VIX1D")


@dataclass
class JobContext:
    progress: Callable[[float, str], None]
    cancelled: Callable[[], bool]
    state: Any
    ib: Any
    loop: Any
    tmpdir: Path


_RUNNERS: Dict[str, Callable[[dict, JobContext], dict]] = {}
_registry: Dict[str, dict] = {}
_lock = threading.Lock()
_seq = count()                   # insertion order for the in-memory registry (clock-free)


# ---------------------------------------------------------------------------
# Registrations and lifecycle
# ---------------------------------------------------------------------------

def register(kind: str, runner: Callable[[dict, JobContext], dict]) -> None:
    """Register (or replace) the runner for a job kind."""
    if not isinstance(kind, str) or not kind:
        raise ValueError("job kind must be a non-empty string")
    if not callable(runner):
        raise ValueError(f"runner for '{kind}' is not callable")
    _RUNNERS[kind] = runner


def reset() -> None:
    """Test hook: clear the registry and free the shared slot from any of its jobs."""
    with _lock:
        job_ids = list(_registry)
        _registry.clear()
    for job_id in job_ids:
        jobs.release_slot(job_id)


def _prune_registry(max_keep: int = _REGISTRY_MAX_KEPT) -> None:
    """Drop the oldest finished jobs beyond the most recent ``max_keep`` (active kept)."""
    if max_keep < 1:
        return
    with _lock:
        finished = sorted((job.get("seq", 0), job_id)
                          for job_id, job in _registry.items()
                          if job["state"] in _TERMINAL_STATES)
        for _, job_id in finished[:-max_keep]:
            _registry.pop(job_id, None)


def start_job(kind: str, params: dict, state=None, ib=None, *,
              loop=None, broadcast=None) -> dict:
    """Start a job of ``kind`` on a daemon thread; returns ``{"job_id": ...}``.

    Raises ``ValueError`` for an unknown kind or non-dict params, and ``RuntimeError`` when
    another heavy job (a lab job or the Monte Carlo) holds the shared slot. ``loop`` and
    ``broadcast`` are the browser bridge; without them (scripts) progress stays internal.
    """
    if not isinstance(kind, str) or kind not in _RUNNERS:
        raise ValueError(f"unknown job kind '{kind}'")
    runner = _RUNNERS[kind]
    if not isinstance(params, dict):
        raise ValueError("job params must be an object")
    params = copy.deepcopy(params)

    job_id = uuid.uuid4().hex[:12]
    jobs.claim_slot(job_id, label=kind)          # RuntimeError -> busy, nothing created yet
    tmpdir: Optional[Path] = None
    try:
        tmpdir = Path(tempfile.mkdtemp(prefix="lab-job-"))
        if loop is None:
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                loop = None                  # script use: no browser to push to
        job = dict(job_id=job_id, kind=kind, state="queued", progress=0.0, message="",
                   result=None, cancelled=False, params=params, tmpdir=tmpdir,
                   loop=loop, broadcast=broadcast,
                   created=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                   seq=next(_seq))              # insertion order for the in-memory prune
        _prune_registry()
        with _lock:
            _registry[job_id] = job
    except BaseException:
        jobs.release_slot(job_id)
        if tmpdir is not None:
            shutil.rmtree(tmpdir, ignore_errors=True)
        raise

    try:
        # The job dict is the thread's own reference: a reset() that clears the registry
        # must not kill the worker before its finally can remove the tmpdir and the slot.
        threading.Thread(target=_execute, args=(job, runner, state, ib), daemon=True).start()
    except Exception as e:
        # A failed start would strand the slot and a queued job that never runs.
        jobs.release_slot(job_id)
        job["state"], job["message"] = "error", f"failed to start lab job thread: {e}"
        shutil.rmtree(tmpdir, ignore_errors=True)
    return {"job_id": job_id}


def _execute(job: dict, runner: Callable[[dict, JobContext], dict], state, ib) -> None:
    """Worker-thread body: run the kind, persist a done run, clean up, then set the state.

    The terminal state is the LAST thing set (see the module docstring): the temp directory is
    gone and the shared slot free by then, and a ``done`` run is already on disk.
    """
    job_id = job["job_id"]

    def progress(value, message):
        job["progress"], job["message"] = float(value), str(message)
        _push_ws(job)

    ctx = JobContext(progress=progress, cancelled=lambda: job["cancelled"],
                     state=state, ib=ib, loop=job.get("loop"), tmpdir=job["tmpdir"])
    end = None                           # (state, message, result) once the run has decided
    try:
        job["state"] = "running"
        # The runner gets its own copy: a kind that consumes params must not change the
        # persisted snapshot.
        result = runner(copy.deepcopy(job["params"]), ctx)
        if job["cancelled"]:
            end = ("cancelled", None, result)
        elif not isinstance(result, dict):
            end = ("error", "runner returned no result", None)
        else:
            try:
                _persist(job, result)    # before the flip: done implies the run file exists
            except Exception:
                # The run itself succeeded; a disk problem must not turn it into an error.
                logger.exception("lab job %s finished but could not be saved", job_id)
            end = ("done", None, result)
    except Exception as e:
        if job["cancelled"]:
            # A runner that cancels what it waits on (a future) may raise for it: that is
            # the cancel, not a failure.
            end = ("cancelled", None, None)
        else:
            if isinstance(e, uploads.UploadError):
                # The message names the user's file: it goes to the job status, not the log.
                logger.warning("lab job %s (%s) refused an uploaded file", job_id, job["kind"])
            elif "upload_id" in job["params"]:
                # The job read someone's file: an unexpected error's message can carry its path
                # or a cell, so the log gets the exception type and the call frames only.
                frames = "".join(traceback.format_tb(e.__traceback__)).rstrip()
                logger.error("lab job %s (%s) failed on an uploaded file: %s\n%s",
                             job_id, job["kind"], type(e).__name__, frames)
            else:
                logger.exception("lab job %s failed", job_id)
            end = ("error", str(e) or type(e).__name__, None)
    finally:
        try:
            shutil.rmtree(job["tmpdir"], ignore_errors=True)
            jobs.release_slot(job_id)
        finally:
            _finish(job, end)


def _finish(job: dict, end: Optional[tuple]) -> None:
    """Set the terminal state last. ``end`` is None only when a BaseException (SystemExit,
    KeyboardInterrupt, ...) is leaving the worker: the job must not stay ``running``."""
    if end is None:
        exc = sys.exc_info()[1]
        if job["cancelled"]:
            end = ("cancelled", None, None)
        else:
            what = type(exc).__name__ if exc is not None else "an unknown stop"
            end = ("error", f"job stopped unexpectedly ({what})", None)
    state, message, result = end
    if message is not None:
        job["message"] = message
    job["result"] = result
    job["state"] = state                 # last: readers key off the state


def _push_ws(job: dict) -> None:
    """Best-effort ``lab_progress`` push, using the loop captured at start_job time."""
    loop, broadcast = job.get("loop"), job.get("broadcast")
    if loop is None or broadcast is None:
        return
    payload = {"type": "lab_progress",
               "data": {"job_id": job["job_id"], "kind": job["kind"],
                        "progress": job["progress"], "message": job["message"]}}
    try:
        # Same bridge as sim.jobs._push_ws: broadcast is a bound coroutine, so schedule
        # its task on the captured loop from this worker thread.
        loop.call_soon_threadsafe(lambda: asyncio.create_task(broadcast(payload)))
    except RuntimeError:
        pass                              # loop closed (server shutting down)


# ---------------------------------------------------------------------------
# Status
# ---------------------------------------------------------------------------

def get_status(job_id: str) -> dict:
    job = _registry[job_id]               # KeyError -> 404 at the API layer
    return {"state": job["state"], "progress": job["progress"],
            "message": job["message"], "kind": job["kind"]}


def get_result(job_id: str):
    job = _registry[job_id]
    if job["state"] not in _TERMINAL_STATES:
        return None                       # running: /result is 409, never a half-built payload
    # Scrubbed like the persisted copy: a kind may hand back numpy/pandas values, and the
    # result route must not depend on which one ran.
    return _scrub(job["result"])


def cancel(job_id: str) -> bool:
    job = _registry.get(job_id)
    if job is None:
        return False
    job["cancelled"] = True
    return True


def active_job() -> Optional[dict]:
    """The queued or running job (the page-reload recovery path), or None."""
    with _lock:
        active = [(job.get("seq", 0), job_id, job) for job_id, job in _registry.items()
                  if job["state"] in _ACTIVE_STATES]
    if not active:
        return None
    _, job_id, job = max(active, key=lambda item: item[0])
    return {"job_id": job_id, "kind": job["kind"], "state": job["state"],
            "progress": job["progress"], "message": job["message"]}


# ---------------------------------------------------------------------------
# Persisted runs
# ---------------------------------------------------------------------------

def _runs_dir() -> Path:
    # Resolved at call time so tests and the hermetic e2e server can redirect it.
    return Path(resources.LAB_RUNS_DIR)


def _strategy_hash(params: dict) -> Optional[str]:
    strategy = params.get("strategy")
    if not isinstance(strategy, dict):
        return None
    try:
        children = [c for c in (params.get("children") or []) if isinstance(c, dict)]
        return lab_store.rules_hash(Strategy.from_dict(strategy),
                                    [Strategy.from_dict(c) for c in children])
    except Exception:
        logger.warning("could not hash the strategy of a lab run", exc_info=True)
        return None


def _strategy_name(params) -> Optional[str]:
    strategy = params.get("strategy") if isinstance(params, dict) else None
    if isinstance(strategy, dict) and isinstance(strategy.get("name"), str):
        return strategy["name"]
    return None


def _strip_uploads_and_tmpdirs(value, tmpdir: Path):
    """Drop ``upload_id`` entries and strings that are paths under the job's temp dir.

    Everything else (the strategy/children snapshots, scalar params) is kept. Returns
    ``_DROP`` when the value itself must be removed.
    """
    if isinstance(value, dict):
        out = {}
        for key, item in value.items():
            if key == "upload_id":
                continue
            cleaned = _strip_uploads_and_tmpdirs(item, tmpdir)
            if cleaned is not _DROP:
                out[key] = cleaned
        return out
    if isinstance(value, (list, tuple)):
        return [c for c in (_strip_uploads_and_tmpdirs(v, tmpdir) for v in value)
                if c is not _DROP]
    if isinstance(value, str):
        try:
            path = Path(value)
            if not path.is_absolute():
                return value
            path.resolve().relative_to(tmpdir.resolve())
        except (OSError, RuntimeError, ValueError):
            return value
        return _DROP
    return value


def _scrub(value):
    """JSON-safe copy: numpy/pandas scalars to native types, NaN/inf to null."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _scrub(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_scrub(v) for v in value]
    if isinstance(value, np.ndarray):
        return _scrub(value.tolist())
    if isinstance(value, np.generic):
        return _scrub(value.item())
    if isinstance(value, int):
        return int(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    isoformat = getattr(value, "isoformat", None)
    if callable(isoformat):
        return isoformat()
    return str(value)


def _persist(job: dict, result) -> None:
    params = job.get("params") if isinstance(job.get("params"), dict) else {}
    holdout = result.get("holdout") if isinstance(result, dict) else None
    record = {
        "run_id": job["job_id"],
        "kind": job["kind"],
        "created": job["created"],
        "params": _scrub(_strip_uploads_and_tmpdirs(params, job["tmpdir"])),
        "strategy_hash": _strategy_hash(params),
        "holdout_active": bool(holdout.get("active")) if isinstance(holdout, dict) else False,
        "result": _scrub(result),
    }
    runs = _runs_dir()
    runs.mkdir(parents=True, exist_ok=True)
    target = runs / f"{job['job_id']}.json"
    tmp = runs / f"{job['job_id']}.tmp"
    tmp.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(target)                   # atomic
    _prune_runs()


def _scan_runs() -> List[tuple]:
    """Readable run files as ``(created, mtime, data, path)`` tuples (unreadable skipped)."""
    entries = []
    for path in _runs_dir().glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            mtime = path.stat().st_mtime
        except (OSError, ValueError):
            continue
        if not isinstance(data, dict):
            continue
        entries.append((str(data.get("created") or ""), mtime, data, path))
    return entries


def _prune_runs(keep: int = _RUNS_KEPT) -> None:
    """Keep the newest ``keep`` run files, ordered by their stored ``created`` field."""
    entries = _scan_runs()
    oldest_first = sorted(entries, key=lambda entry: (entry[0], entry[1]))
    for _, _, _, path in oldest_first[:max(0, len(entries) - keep)]:
        try:
            path.unlink()
        except OSError:
            pass


def load_run(run_id: str) -> dict:
    """The full stored run; KeyError (404) for an unknown or unsafe id."""
    if not isinstance(run_id, str) or not _RUN_ID_RE.match(run_id):
        raise KeyError(run_id)
    try:
        data = json.loads((_runs_dir() / f"{run_id}.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise KeyError(run_id) from None
    if not isinstance(data, dict):
        raise KeyError(run_id)
    return data


def recent_runs(limit: int = 20) -> List[dict]:
    """Summaries of the stored runs, newest first (no uploads or statement data)."""
    entries = sorted(_scan_runs(), key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [{"run_id": data.get("run_id", path.stem),
             "kind": data.get("kind"),
             "created": data.get("created"),
             "strategy_name": _strategy_name(data.get("params")),
             "holdout_active": bool(data.get("holdout_active"))}
            for _, _, data, path in entries[:max(0, limit)]]


# ---------------------------------------------------------------------------
# History kinds: import uploaded CSVs, fetch from IB
# ---------------------------------------------------------------------------

def ib_connected(ib) -> bool:
    """Whether the dashboard's IB client holds a live TWS connection (the order path's own
    test). False for no client at all, as when the dashboard failed to boot."""
    try:
        return bool(ib is not None and ib.isConnected())
    except Exception:
        return False


@contextmanager
def consumed_upload(params: dict, ctx: JobContext, purpose: str):
    """The files of the job's upload, moved into the job's own temp directory and removed
    again on exit, however the job ends (a statement upload is never kept)."""
    into = Path(ctx.tmpdir) / "upload"
    try:
        yield uploads.take(params.get("upload_id"), purpose, into)
    finally:
        shutil.rmtree(into, ignore_errors=True)


def _check_history_headers(files: List[Path]) -> None:
    """Refuse the whole upload when any file lacks a history column, before anything is
    written (the store cannot be rolled back)."""
    for path in files:
        name = uploads.display_name(path)
        try:
            columns = list(pd.read_csv(path, nrows=0, encoding="utf-8-sig").columns)
        except Exception:
            raise uploads.UploadError(f"{name}: could not be read as a CSV file.") from None
        missing = [c for c in history.COLUMNS if c not in columns]
        if missing:
            raise uploads.UploadError(
                f"{name}: missing column(s) {missing}; need {history.COLUMNS}.")


def _file_problem(name: str, error: Exception, imported: int) -> uploads.UploadError:
    text = str(error)
    if text.startswith("frame: "):
        text = text[len("frame: "):]
    note = ""
    if imported:
        note = (f" ({imported} earlier file{' was' if imported == 1 else 's were'} "
                f"already imported)")
    return uploads.UploadError(f"{name}: {text}{note}")


def _run_history_import(params: dict, ctx: JobContext) -> dict:
    """``{upload_id, series: SPX|VIX1D, label: open|close}``: merge each uploaded 1-minute CSV
    into the history store with ``history.import_frame`` and return the summed counts."""
    with consumed_upload(params, ctx, "history") as files:
        series = params.get("series")
        if series not in _IMPORT_SERIES:
            raise ValueError("series must be SPX or VIX1D")
        label = params.get("label") or "open"
        if label not in history.LABELS:
            raise ValueError("label must be open or close")
        _check_history_headers(files)
        totals = {"added": 0, "dupes": 0, "dropped": 0}
        for index, path in enumerate(files):
            if ctx.cancelled():
                break                              # what was imported stays
            name = uploads.display_name(path)
            ctx.progress(index / len(files), f"Importing {name} ({index + 1} of {len(files)})")
            try:
                counts = history.import_frame(
                    pd.read_csv(path, encoding="utf-8-sig"), series, label=label)
            except ValueError as e:                # bad stamps or prices, label mismatch
                raise _file_problem(name, e, index) from None
            for key in totals:
                totals[key] += counts[key]
        ctx.progress(1.0, "Import finished")
    return totals


def _parse_day(value, field: str) -> Optional[date]:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise ValueError(f"{field} must be a date like 2026-07-01") from None


def _run_history_fetch(params: dict, ctx: JobContext) -> dict:
    """``{since?, until?}``: run ``history_fetch.refresh`` on the app's event loop (read-only,
    on the paced data lane), polling the cancel flag and cancelling the future when set."""
    if not ib_connected(ctx.ib):
        raise ValueError("IB is not connected, so history cannot be fetched")
    if ctx.loop is None:
        raise ValueError("The server's event loop is not available, so history cannot be "
                         "fetched")
    since = _parse_day(params.get("since"), "since")
    until = _parse_day(params.get("until"), "until")
    if since is not None and until is not None and since > until:
        raise ValueError("since must not be after until")
    if since is None and all(history.last_day(series) is None for series in history.SERIES):
        raise ValueError("The history store is empty, so choose the first day to fetch")
    if ctx.cancelled():
        return {}
    ctx.progress(0.0, "Fetching history from IB; this can take several minutes")
    unwound = threading.Event()

    async def fetch() -> dict:
        try:
            return await history_fetch.refresh(ctx.ib, since, until=until)
        finally:
            unwound.set()                          # the store lock is released by now

    future = asyncio.run_coroutine_threadsafe(fetch(), ctx.loop)
    while True:
        done, _ = concurrent.futures.wait([future], timeout=_FETCH_POLL_S)
        if done:
            break
        if ctx.cancelled():
            future.cancel()
            # Let the coroutine unwind first so its store lock is free when the job reports
            # cancelled (an import started right after must not be refused).
            unwound.wait(_FETCH_UNWIND_S)
            break
        if ctx.loop.is_closed():
            raise RuntimeError("The server stopped while the fetch was running")
    result = future.result()                       # CancelledError after a cancel: see _execute
    if "error" in result:
        added = ", ".join(f"{series} {result[series]}" for series in history.SERIES
                          if series in result)
        raise RuntimeError(f"{result['error']}. Added before it stopped: {added}.")
    ctx.progress(1.0, "Fetch finished")
    return result


register("history_import", _run_history_import)
register("history_fetch", _run_history_fetch)
