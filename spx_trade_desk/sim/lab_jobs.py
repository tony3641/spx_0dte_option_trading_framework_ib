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

So does ``replay``: a strategy (and, on request, its children) replayed through the store's real
days with ``replay.run_replay``, whose days are split by ``sim.holdout`` into the tuned span and
the held-out span. ``run_replay`` has no cancel hook, so the runner's progress callback raises a
private exception once Cancel was requested (it unwinds the replay and ends the job
``cancelled``). The result is ``{summary_all, summary_tuned, summary_held_out, holdout: {active,
fraction, tuned_dates, held_out_dates, notice}, days, waves, warnings, caveats, price_sources}``;
the warnings and caveats are the engine's own, and always present. ``waves`` is the per-wave
table over all replayed days (``replay.wave_summary``; each ``summary_*`` carries its own span's
table under ``waves``), None for a strategy without waves. A range with no replayed day
(all rows skipped by the strategy's schedule or excluded for their data) is refused naming
the Data & costs drawer.

And ``fillcal`` / ``validate``: both read a ``statements`` upload, which is moved into the
job's temp dir and deleted again in a ``finally`` (on success and failure; a bad parameter
or a missing calibration is refused before the upload is touched, and an upload with no
parsed SPXW option spread trades is refused with a plain message before anything is fitted,
validated or written). ``fillcal`` fits ``sim.fillcal.build`` into the job's temp dir and
installs the calibration at ``fillcal.FILL_CALIBRATION_PATH`` (resolved at call time) only
when the job was not cancelled, returning the summary ``{commission_open, commission_close,
slippage_ticks, months_fit, months_held_out}``. ``validate`` runs
``sim.replay_report.validate`` against the stored calibration (none: a plain refusal in
``validate``'s own words) and, only when the job was not cancelled, writes its HTML report
under ``resources.REPORT_OUTPUT_DIR`` (resolved at call time), returning ``{pills, report}``
with a small flat dict of headline numbers and the report's file name.

And ``tune``: knob variants (``sim.tune_spec.build_spec`` from the page's tries) run through
``tune.run_experiment`` in memory with the draft's strategy and children, on the store's days
(with ``holdout.HOLDOUT_FRACTION`` in the dataset only when the guard is on) or on the
Monte Carlo (one seed with the guard off, the ranking seed plus the next two with it on).
The result is ``run_experiment``'s output plus ``parent_only`` and a top-level
``holdout: {active, ...}`` block (``_persist`` reads ``holdout.active``). A ``ValueError``
``tune`` raises (VIX refusal, child refusal, a bad spec) is the job's plain refusal, in the
command line's own words. ``run_experiment`` has no cancel hook either; its ``log`` callback
is where the runner reports each finished run and raises the shared cancel exception.

How a failure reaches the client and the log: a ``JobRefused``, an ``UploadError`` or a
``HistoryLocked`` is an ordinary refusal (IB down, a bad date, a busy store, a bad file): its
plain message is the job's error and the log gets one WARNING line without a traceback.
Anything else is a bug or a disk error: a job that carries an ``upload_id`` reports only fixed
text and the exception type (``history import failed (OSError)``) and logs the type and call
frames, since the message can hold the server's temp path or the user's file name; other kinds
keep their message and log the traceback.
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
import time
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
from spx_trade_desk.sim import (fillcal, history, history_fetch, history_lock, holdout, jobs,
                                replay, replay_report, tune, tune_spec)
from spx_trade_desk.sim.config import SimRunConfig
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
_PROGRESS_EVERY_S = 1.0          # how often a running fetch reports its elapsed time
_FETCH_PROGRESS_SCALE_S = 180.0  # age at which the elapsed-time bar is half of its 0.9 ceiling
_IMPORT_SERIES = ("SPX", "VIX1D")


class JobRefused(ValueError):
    """A job cannot run as asked, for a reason the user can fix or wait out (IB not
    connected, a bad date or parameter, IB refusing the data). The message is plain text for
    the user; the log gets one WARNING line and no traceback."""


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
        # A failed start would strand the slot and a queued job that never runs. End it the
        # way _execute does: clean up first, then the message, and the state LAST.
        shutil.rmtree(tmpdir, ignore_errors=True)
        jobs.release_slot(job_id)
        job["message"] = f"failed to start lab job thread: {e}"
        job["state"] = "error"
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
            end = ("error", _failure_message(job, e), None)
    finally:
        try:
            shutil.rmtree(job["tmpdir"], ignore_errors=True)
            jobs.release_slot(job_id)
        finally:
            _finish(job, end)


def _failure_message(job: dict, e: Exception) -> str:
    """The job's error text for the client; logs the failure once, as the module docstring
    describes: a plain refusal is one WARNING line, and for a job that read an uploaded file
    anything unexpected keeps its message away from the client and the log."""
    job_id, kind = job["job_id"], job["kind"]
    if isinstance(e, uploads.UploadError):
        # The message names the user's file: it goes to the job status, not the log.
        logger.warning("lab job %s (%s) refused an uploaded file", job_id, kind)
        return str(e)
    if isinstance(e, (JobRefused, history_lock.HistoryLocked)):
        logger.warning("lab job %s (%s) refused: %s", job_id, kind, e)
        return str(e)
    if "upload_id" in job["params"]:
        # The job read someone's file: an unexpected error's message can carry the server's
        # temp path or a cell, so the client gets the type only, and the log the type and the
        # call frames.
        frames = "".join(traceback.format_tb(e.__traceback__)).rstrip()
        logger.error("lab job %s (%s) failed on an uploaded file: %s\n%s",
                     job_id, kind, type(e).__name__, frames)
        return f"{kind.replace('_', ' ')} failed ({type(e).__name__})"
    logger.exception("lab job %s failed", job_id)
    return str(e) or type(e).__name__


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
    holdout_block = result.get("holdout") if isinstance(result, dict) else None
    record = {
        "run_id": job["job_id"],
        "kind": job["kind"],
        "created": job["created"],
        "params": _scrub(_strip_uploads_and_tmpdirs(params, job["tmpdir"])),
        "strategy_hash": _strategy_hash(params),
        "holdout_active": (bool(holdout_block.get("active"))
                           if isinstance(holdout_block, dict) else False),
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


def _number_or_none(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _tune_headline(result: dict) -> Optional[str]:
    """The tune headline: the best tuned-side total over the distinct variants, or their count."""
    variants = result.get("variants")
    if not isinstance(variants, list):
        return None
    entries = [v for v in variants if isinstance(v, dict)]
    names = []
    for v in entries:
        name = v.get("name")
        if isinstance(name, str) and name not in names:
            names.append(name)
    if not names:
        return None
    count = len(names)
    holdout_block = result.get("holdout") if isinstance(result.get("holdout"), dict) else {}
    meta = result.get("meta") if isinstance(result.get("meta"), dict) else {}
    seeds = holdout_block.get("seeds") or meta.get("seeds") or []
    ranking_seed = holdout_block.get("ranking_seed")
    if ranking_seed is None and isinstance(seeds, list) and seeds:
        ranking_seed = seeds[0]
    best = None
    for v in entries:
        total = None
        for key in ("summary_tuned", "summary"):
            summary = v.get(key)
            if isinstance(summary, dict):
                total = _number_or_none(summary.get("total"))
                if total is not None:
                    break
        if total is None and isinstance(v.get("cell"), dict):
            if ranking_seed is not None and v.get("seed") != ranking_seed:
                continue                              # a held-out seed: not the tuned side
            stats = v["cell"].get("stats")
            total = _number_or_none(stats.get("mean") if isinstance(stats, dict) else None)
        if total is not None and (best is None or total > best):
            best = total
    plural = "" if count == 1 else "s"
    if best is None:
        return f"{count} variant{plural}"
    return f"best tuned {best:+.2f} · {count} variant{plural}"


def _headline(kind: Optional[str], result) -> Optional[str]:
    """A short plain line for the Recent runs menu; None when there is nothing to say."""
    if not isinstance(result, dict):
        return None
    if kind == "replay":
        summary = result.get("summary_all")
        if not isinstance(summary, dict):
            return None
        total = _number_or_none(summary.get("total"))
        traded = summary.get("traded")
        if total is None or isinstance(traded, bool) or not isinstance(traded, int):
            return None
        return f"net {total:+.2f} · {traded} day{'' if traded == 1 else 's'}"
    if kind == "tune":
        return _tune_headline(result)
    return None


def recent_runs(limit: int = 20) -> List[dict]:
    """Summaries of the stored runs, newest first (no uploads or statement data). Each carries a
    plain ``headline`` for the reloadable kinds (replay, tune); None for the other kinds."""
    entries = sorted(_scan_runs(), key=lambda entry: (entry[0], entry[1]), reverse=True)
    return [{"run_id": data.get("run_id", path.stem),
             "kind": data.get("kind"),
             "created": data.get("created"),
             "strategy_name": _strategy_name(data.get("params")),
             "holdout_active": bool(data.get("holdout_active")),
             "headline": _headline(data.get("kind"), data.get("result"))}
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


def _earlier_note(imported: int) -> str:
    """" (2 earlier files were already imported)": what a failure part-way through leaves."""
    if not imported:
        return ""
    return f" ({imported} earlier file{' was' if imported == 1 else 's were'} already imported)"


def _file_problem(name: str, error: Exception, imported: int) -> uploads.UploadError:
    text = str(error)
    if text.startswith("frame: "):
        text = text[len("frame: "):]
    return uploads.UploadError(f"{name}: {text}{_earlier_note(imported)}")


def _run_history_import(params: dict, ctx: JobContext) -> dict:
    """``{upload_id, series: SPX|VIX1D, label: open|close}``: merge each uploaded 1-minute CSV
    into the history store with ``history.import_frame`` and return the summed counts.

    The parameters are checked first and the store lock is taken before the upload is used up,
    so a bad parameter or a busy store leaves the files waiting for a retry. One hold covers
    every file: no other writer gets in between two of them, and a busy store is refused
    before the first. This worker thread holds the lock and runs ``import_frame``, whose own
    acquisition nests inside it (``history_fetch``, which merges from worker threads on
    behalf of an event-loop task, uses ``import_frame_locked`` instead)."""
    series = params.get("series")
    if series not in _IMPORT_SERIES:
        raise JobRefused("series must be SPX or VIX1D")
    label = params.get("label") or "open"
    if label not in history.LABELS:
        raise JobRefused("label must be open or close")
    with history_lock.history_lock(owner=f"lab import {series}"):
        with consumed_upload(params, ctx, "history") as files:
            _check_history_headers(files)
            totals = {"added": 0, "dupes": 0, "dropped": 0}
            for index, path in enumerate(files):
                if ctx.cancelled():                # what was imported stays
                    plural = "" if len(files) == 1 else "s"
                    ctx.progress(index / len(files),
                                 f"Cancelled after {index} of {len(files)} file{plural}; "
                                 f"what was imported stays in the store")
                    break
                name = uploads.display_name(path)
                ctx.progress(index / len(files),
                             f"Importing {name} ({index + 1} of {len(files)})")
                try:
                    counts = history.import_frame(
                        pd.read_csv(path, encoding="utf-8-sig"), series, label=label)
                except history_lock.HistoryLocked as e:
                    raise JobRefused(f"{e}{_earlier_note(index)}") from None
                except ValueError as e:            # bad stamps or prices, label mismatch
                    raise _file_problem(name, e, index) from None
                for key in totals:
                    totals[key] += counts[key]
            else:
                ctx.progress(1.0, "Import finished")
    return totals


def _parse_day(value, field: str) -> Optional[date]:
    if value in (None, ""):
        return None
    try:
        return date.fromisoformat(str(value))
    except ValueError:
        raise JobRefused(f"{field} must be a date like 2026-07-01") from None


def _elapsed_text(seconds: float) -> str:
    minutes, secs = divmod(int(seconds), 60)
    return f"{minutes} min {secs} s" if minutes else f"{secs} s"


def _run_history_fetch(params: dict, ctx: JobContext) -> dict:
    """``{since?, until?}``: run ``history_fetch.refresh`` on the app's event loop (read-only,
    on the paced data lane), polling the cancel flag and cancelling the future when set.

    While it runs the job reports its elapsed time about once a second, with a bar that
    creeps toward (and never past) 0.9: the elapsed time is all this runner can see of the
    work, so the bar says "alive", not "how much is done"."""
    if not ib_connected(ctx.ib):
        raise JobRefused("IB is not connected, so history cannot be fetched")
    if ctx.loop is None:
        raise JobRefused("The server's event loop is not available, so history cannot be "
                         "fetched")
    since = _parse_day(params.get("since"), "since")
    until = _parse_day(params.get("until"), "until")
    if since is not None and until is not None and since > until:
        raise JobRefused("since must not be after until")
    if since is None and all(history.last_day(series) is None for series in history.SERIES):
        raise JobRefused("The history store is empty, so choose the first day to fetch")
    if ctx.cancelled():
        return {}
    ctx.progress(0.0, "Fetching history from IB; this can take several minutes")
    unwound = threading.Event()
    gate = threading.Lock()                        # decides who wins: the start or the cancel
    began = {"started": False, "abandoned": False}

    async def fetch() -> dict:
        with gate:
            if began["abandoned"]:
                return {}                          # cancelled before it began: nothing to run
            began["started"] = True
        try:
            return await history_fetch.refresh(ctx.ib, since, until=until)
        finally:
            unwound.set()                          # the store lock is released by now

    future = asyncio.run_coroutine_threadsafe(fetch(), ctx.loop)
    started_at = time.monotonic()
    next_report = started_at + _PROGRESS_EVERY_S
    while True:
        done, _ = concurrent.futures.wait([future], timeout=min(_FETCH_POLL_S, _PROGRESS_EVERY_S))
        if done:
            break
        if ctx.cancelled():
            with gate:
                started = began["started"]
                began["abandoned"] = not started
            future.cancel()
            if started:
                # Let the coroutine unwind first so its store lock is free when the job
                # reports cancelled (an import started right after must not be refused). A
                # coroutine the busy loop never got to start has nothing to unwind.
                unwound.wait(_FETCH_UNWIND_S)
            break
        if ctx.loop.is_closed():
            raise RuntimeError("The server stopped while the fetch was running")
        now = time.monotonic()
        if now >= next_report:
            next_report = now + _PROGRESS_EVERY_S
            elapsed = now - started_at
            ctx.progress(0.9 * elapsed / (elapsed + _FETCH_PROGRESS_SCALE_S),
                         f"Fetching history from IB: {_elapsed_text(elapsed)} so far; "
                         f"this can take several minutes")
    result = future.result()                       # CancelledError after a cancel: see _execute
    if "error" in result:
        added = ", ".join(f"{series} {result[series]}" for series in history.SERIES
                          if series in result)
        raise JobRefused(f"{result['error']}. Added before it stopped: {added}.")
    ctx.progress(1.0, "Fetch finished")
    return result


# ---------------------------------------------------------------------------
# Replay kind: a strategy over the store's real days, with the hold-out split
# ---------------------------------------------------------------------------

_PRICE_SOURCES = ("auto", "model", "recorded")
_NO_HISTORY = ("No price history for that range. Open Data & costs (top right) and fetch or "
               "import SPX and VIX1D history first.")
_NO_REPLAY_DAYS = ("No days were replayed: every day in the range was skipped by the strategy's "
                   "schedule or excluded for its data. Open Data & costs (top right) to check "
                   "the history store.")


class _JobCancelled(Exception):
    """Raised from a replay/tune callback once Cancel was requested. Neither ``run_replay``
    nor ``run_experiment`` has a cancel hook, but an exception out of the callback unwinds
    the run (a process pool is terminated in its ``finally``), and ``_execute`` ends a job
    that raises after Cancel as ``cancelled``."""


# The replay kind's old private name, kept as an alias for anything importing it.
_ReplayCancelled = _JobCancelled


def _option(params: dict, name: str, default):
    """``params[name]``; an absent or null option means ``default``."""
    value = params.get(name)
    return default if value is None else value


def _flag(params: dict, name: str, default: bool) -> bool:
    value = _option(params, name, default)
    if not isinstance(value, bool):
        raise JobRefused(f"{name} must be true or false")
    return value


def _load_strategy(value, what: str) -> Strategy:
    if not isinstance(value, dict):
        raise JobRefused(f"{what} must be an object with the strategy's rules")
    try:
        return Strategy.from_dict(value)
    except KeyError as e:
        raise JobRefused(f"{what} is missing the field {e}") from None
    except (TypeError, ValueError, AttributeError) as e:
        raise JobRefused(f"{what} is not valid: {e}") from None


def _replay_window(start: Optional[date], end: Optional[date]) -> tuple:
    """``(start, end)``, the store's first and last SPX day standing in for a missing end (as
    the command line does). A store with no day in that range is a plain refusal that points
    at the Data & costs drawer."""
    years = history.years_present("SPX")
    stored = (history.trading_days(date(years[0], 1, 1), date(years[-1], 12, 31))
              if years else [])
    if not stored:
        raise JobRefused(_NO_HISTORY)
    start, end = start or stored[0], end or stored[-1]
    if not any(start <= day <= end for day in stored):
        raise JobRefused(
            f"No price history for that range: the store has days from {stored[0]} to "
            f"{stored[-1]}. Choose dates inside that span, or open Data & costs (top right) "
            f"to fetch or import more history.")
    return start, end


def _replay_payload(res, use_holdout: bool) -> dict:
    """The replay as the page reads it. The spans split the days the replay ran
    (``holdout.replayed_dates``); the day table keeps every day, a skipped one with its reason.
    Every summary (``summary_all`` included) counts only those replayed days, never the
    skipped or excluded rows. With the guard off, or too few days to split,
    ``summary_tuned`` is the whole run and ``summary_held_out`` the empty summary. A range
    where no day was replayed is a plain refusal naming the Data & costs drawer. The
    engine's warnings and caveat are always included: the page shows them above the numbers
    and cannot dismiss them."""
    days, by_strategy = res.days, res.days_by_strategy
    waves = (res.by_wave, res.n_waves)
    replayed = holdout.replayed_dates(days)
    if not replayed:
        raise JobRefused(_NO_REPLAY_DAYS)
    if use_holdout:
        tuned, held_out, notice = holdout.split_days(replayed, holdout.HOLDOUT_FRACTION,
                                                      holdout.MIN_DAYS)
    else:
        tuned, held_out, notice = replayed, [], None
    active = bool(held_out)
    summary_all = holdout.summarize_span(days, replayed, by_strategy, *waves)
    return _scrub({
        "summary_all": summary_all,
        "summary_tuned": holdout.summarize_span(days, tuned, by_strategy, *waves),
        "summary_held_out": holdout.summarize_span(days, held_out, by_strategy, *waves),
        "waves": summary_all["waves"],
        "holdout": {"active": active,
                    "fraction": holdout.HOLDOUT_FRACTION if use_holdout else 0.0,
                    "tuned_dates": [d.isoformat() for d in tuned],
                    "held_out_dates": [d.isoformat() for d in held_out],
                    "notice": notice},
        "days": days.to_dict("records"),
        "warnings": list(res.meta["warnings"]),
        "caveats": list(res.meta["caveats"]),
        "price_sources": {"days": dict(res.meta["source_days"]),
                          "bars": dict(res.meta["source_bars"])},
    })


def _run_replay(params: dict, ctx: JobContext) -> dict:
    """``{strategy, children, from?, to?, price_source, with_children, holdout}``: replay the
    strategy through the store's real days with ``replay.run_replay`` and split the replayed
    days into the tuned and the held-out span (``sim.holdout``).

    ``from`` / ``to`` default to the store's first and last day, ``price_source`` to ``auto``
    (recorded chains where a day has enough of them, the model elsewhere: ``run_replay``'s own
    rule), ``with_children`` and ``holdout`` to true; a null option is the default. With
    ``with_children`` false the ``children`` are not even read. A bad parameter, a child named on
    its own (as the replay command and tune refuse it: replay its parent), a strategy the
    simulator refuses and a store with no day in range are plain refusals (``JobRefused``) before
    any compute. It reads the history store and the chain library and touches nothing else:
    no IB, no live strategy."""
    with_children = _flag(params, "with_children", True)
    use_holdout = _flag(params, "holdout", True)
    price_source = _option(params, "price_source", "auto")
    if price_source not in _PRICE_SOURCES:
        raise JobRefused("price_source must be auto, model or recorded")
    strategy = _load_strategy(params.get("strategy"), "strategy")
    if strategy.parent_name:          # the command line's refusal, word for word (sim/replay.py)
        raise JobRefused(f"strategy {strategy.name!r} is a child of {strategy.parent_name!r}; "
                         f"replay its parent, which runs the whole family")
    children: List[Strategy] = []
    if with_children:
        raw = _option(params, "children", [])
        if not isinstance(raw, list):
            raise JobRefused("children must be a list of strategies")
        children = [_load_strategy(child, f"child {i}") for i, child in enumerate(raw, 1)]
    start, end = _parse_day(params.get("from"), "from"), _parse_day(params.get("to"), "to")
    if start is not None and end is not None and start > end:
        raise JobRefused("from must not be after to")
    start, end = _replay_window(start, end)
    cfg = SimRunConfig(strategy_name=strategy.name, mode="family" if children else "single",
                       price_source=price_source)
    try:
        replay._check(strategy, children, cfg)    # what run_replay refuses first, as a refusal
    except ValueError as e:
        raise JobRefused(str(e)) from None
    if ctx.cancelled():
        return {}

    def on_progress(fraction: float, message: str) -> None:
        if ctx.cancelled():
            raise _JobCancelled()
        ctx.progress(fraction, f"Replaying days: {message}")

    ctx.progress(0.0, "Loading days from the history store")
    res = replay.run_replay(strategy, cfg, start, end, children=children,
                            progress_cb=on_progress)
    return _replay_payload(res, use_holdout)


# ---------------------------------------------------------------------------
# Tune kind: knob variants over replay days or the Monte Carlo
# ---------------------------------------------------------------------------

_TUNE_EVALUATIONS = ("replay", "mc")
_MC_DATASET_KEYS = ("source", "csv_path", "bar_size", "lookback_days", "spot0")
_MC_RUN_KEYS = ("chunk_size", "equity", "ruin_threshold_pct", "bootstrap_seqs",
                "bootstrap_len")


def _mc_options(mc) -> tuple:
    """``(dataset, run, stress, seed, n_paths, smoke)`` from the tune job's ``mc`` object.

    Recognised keys are tune's own dataset / run / stress keys, top-level in ``mc`` or
    inside a nested ``dataset`` / ``run`` / ``stress`` object. ``seed`` defaults to 42 (the
    CLI's default), ``n_paths`` and the seed are passed to ``run_experiment`` explicitly (as
    the CLI does, so an explicit ``n_paths`` beats ``smoke``). Unknown keys are ignored.
    """
    if mc is None:
        mc = {}
    if not isinstance(mc, dict):
        raise JobRefused("mc must be an object of Monte Carlo options")
    nested_dataset = mc.get("dataset") if isinstance(mc.get("dataset"), dict) else {}
    nested_run = mc.get("run") if isinstance(mc.get("run"), dict) else {}
    nested_stress = mc.get("stress") if isinstance(mc.get("stress"), dict) else {}
    dataset_src = {**nested_dataset, **mc}
    run_src = {**nested_run, **mc}
    source = dataset_src.get("source")
    if source is None:
        source = "csv" if dataset_src.get("csv_path") else "auto"
    dataset = {"source": source}
    for key in _MC_DATASET_KEYS:
        if key != "source" and dataset_src.get(key) is not None:
            dataset[key] = dataset_src[key]
    run = {key: run_src[key] for key in _MC_RUN_KEYS if run_src.get(key) is not None}
    stress = dict(nested_stress)
    for key in tune._STRESS_KEYS:
        if mc.get(key) is not None:
            stress[key] = mc[key]
    seed = run_src.get("seed", 42)
    if seed is None:
        seed = 42
    if isinstance(seed, bool) or not isinstance(seed, int):
        raise JobRefused("mc.seed must be a whole number")
    n_paths = run_src.get("n_paths")
    if n_paths is not None and (isinstance(n_paths, bool) or not isinstance(n_paths, int)):
        raise JobRefused("mc.n_paths must be a whole number")
    smoke = mc.get("smoke", False)
    if not isinstance(smoke, bool):
        raise JobRefused("mc.smoke must be true or false")
    return dataset, run, stress, seed, n_paths, smoke


def _tune_replay_dataset(params: dict, use_holdout: bool) -> dict:
    """The replay dataset for a tune: source, from/to only when given, and the hold-out
    fraction only when the guard is on (the key is absent when it is off). Bad dates and a
    range the store does not cover are refused like the replay kind."""
    start = _parse_day(params.get("from"), "from")
    end = _parse_day(params.get("to"), "to")
    if start is not None and end is not None and start > end:
        raise JobRefused("from must not be after to")
    _replay_window(start, end)              # same Data & costs refusal as the replay kind
    dataset = {"source": "replay"}
    if start is not None:
        dataset["from"] = start.isoformat()
    if end is not None:
        dataset["to"] = end.isoformat()
    if use_holdout:
        dataset["holdout"] = holdout.HOLDOUT_FRACTION
    return dataset


def _tune_holdout_block(evaluate_on: str, use_holdout: bool, seeds, out: dict) -> dict:
    """The top-level ``holdout`` block ``_persist`` reads (``active``) and the page shows."""
    if evaluate_on == "replay":
        meta_holdout = (out.get("meta") or {}).get("holdout")
        meta_holdout = meta_holdout if isinstance(meta_holdout, dict) else {}
        held = list(meta_holdout.get("held_out_dates") or [])
        return {"active": bool(held),
                "fraction": meta_holdout.get(
                    "fraction", holdout.HOLDOUT_FRACTION if use_holdout else 0.0),
                "tuned_dates": list(meta_holdout.get("tuned_dates") or []),
                "held_out_dates": held,
                "notice": meta_holdout.get("notice")}
    return {"active": len(seeds) > 1, "seeds": list(seeds), "ranking_seed": seeds[0],
            "held_out_seeds": list(seeds[1:])}


def _run_tune(params: dict, ctx: JobContext) -> dict:
    """``{strategy, children, evaluate_on, tries, mode, from?, to?, holdout, mc?}``: build a
    tune spec from the tries (``sim.tune_spec.build_spec``) and run it with
    ``tune.run_experiment`` in memory over the draft's strategy and children (never the live
    store).

    Replay tunes over the store's days, with the hold-out fraction in the dataset only when
    the guard is on. A Monte Carlo tune runs one seed with the guard off, or the seed and
    the next two (the first ranks, the two after are held out) with it on. Tune is
    parent-only: children are passed in the strategies (so the stored rules hash covers the
    family) and ``parent_only`` is true when they were given. A ``ValueError`` from tune is
    the job's plain refusal in the command line's own words. ``run_experiment`` has no
    cancel hook, so its log callback is where Cancel is observed and progress reported.
    """
    evaluate_on = params.get("evaluate_on")
    if evaluate_on not in _TUNE_EVALUATIONS:
        raise JobRefused("evaluate_on must be replay or mc")
    use_holdout = _flag(params, "holdout", True)
    strategy = _load_strategy(params.get("strategy"), "strategy")
    if strategy.parent_name:          # the command line's refusal, word for word (sim/tune.py)
        raise JobRefused(f"strategy {strategy.name!r} is a child of {strategy.parent_name!r}; "
                         f"tune its parent")
    raw_children = _option(params, "children", [])
    if not isinstance(raw_children, list):
        raise JobRefused("children must be a list of strategies")
    children = [_load_strategy(child, f"child {i}")
                for i, child in enumerate(raw_children, 1)]
    strategies = {strategy.name: strategy}
    for child in children:
        strategies[child.name] = child
    parent_only = bool(children)

    if evaluate_on == "replay":
        dataset = _tune_replay_dataset(params, use_holdout)
        run = stress = None
        seeds = n_paths = None
        smoke = False
    else:
        dataset, run, stress, seed, n_paths, smoke = _mc_options(_option(params, "mc", {}))
        seeds = [seed, seed + 1, seed + 2] if use_holdout else [seed]

    try:
        spec = tune_spec.build_spec(strategy.name, params.get("tries"), params.get("mode"),
                                    dataset, stress=stress, run=run)
    except ValueError as e:
        raise JobRefused(str(e)) from None
    if ctx.cancelled():
        return {}

    variants = len(spec["variants"])
    total_runs = (variants + 1) * (len(seeds) if seeds else 1)
    finished = {"runs": 0}

    def on_log(line: str) -> None:
        # run_experiment's only per-run hook: one progress line per finished run (and one
        # starting line per seed / experiment). Warnings and caveats are echoed separately.
        if ctx.cancelled():
            raise _JobCancelled()
        if line.startswith("  ") and not line.startswith(("  warning:", "  caveat:")):
            finished["runs"] += 1
            fraction = min(finished["runs"] / max(total_runs, 1), 0.99)
            ctx.progress(fraction, f"Tune: {min(finished['runs'], total_runs)} of "
                                   f"{total_runs} runs done")

    ctx.progress(0.0, f"Running {variants} variant(s) ({total_runs} runs)")
    out_dir = str(Path(ctx.tmpdir) / "tune")
    try:
        out = tune.run_experiment(spec, out_dir, strategies=strategies, seeds=seeds,
                                  n_paths=n_paths, smoke=smoke, log=on_log)
    except (ValueError, FileNotFoundError) as e:
        raise JobRefused(str(e)) from None
    if ctx.cancelled():
        return {}
    result = _scrub(out)
    result["parent_only"] = parent_only
    result["holdout"] = _scrub(_tune_holdout_block(evaluate_on, use_holdout, seeds, out))
    ctx.progress(1.0, "Tune finished")
    return result


# ---------------------------------------------------------------------------
# Calibration and validation kinds: statements in, a fitted calibration / report out
# ---------------------------------------------------------------------------

_NO_FILL_CALIBRATION = ("no fill calibration: run 'python -m spx_trade_desk.sim.fillcal "
                        "build --statement ...' first")
_NO_STATEMENT_TRADES = ("No SPXW option spread trades were found in the uploaded files. "
                        "Drop IBKR Activity Statement CSVs with SPXW option trades.")
_STATEMENT_PURPOSE = "statements"


def _require_statement_trades(files: List[Path]) -> None:
    """Refuse an upload that yields no SPXW option spread trades (a history or other
    wrong-type CSV) before anything is fitted, validated or written."""
    if len(fillcal.load_fills([str(p) for p in files])) == 0:
        raise JobRefused(_NO_STATEMENT_TRADES)


def calibration_summary(cal) -> dict:
    """The calibration summary the Lab shows: the ``fillcal`` job's result and the
    ``calibration`` block of ``GET /api/lab/data``. Floats are JSON-safe (NaN -> None) and
    the month counts come from the provenance's train / holdout month lists."""
    provenance = cal.provenance if isinstance(cal.provenance, dict) else {}
    slip = cal.slippage_ticks if isinstance(cal.slippage_ticks, dict) else {}
    return _scrub({
        "commission_open": cal.commission_open,
        "commission_close": cal.commission_close,
        "slippage_ticks": slip.get("median"),
        "months_fit": len(provenance.get("train_months") or []),
        "months_held_out": len(provenance.get("holdout_months") or []),
    })


def _file_count(n: int) -> str:
    return f"{n} statement file{'' if n == 1 else 's'}"


def _run_fillcal(params: dict, ctx: JobContext) -> dict:
    """``{upload_id, holdout?: "odd-months"|"none"}``: fit the fill calibration from the
    uploaded IBKR Activity Statement CSVs with ``sim.fillcal.build`` and return its summary.

    ``holdout`` defaults to ``odd-months``; anything outside ``fillcal.HOLDOUTS`` is refused
    before the upload is consumed, so the files wait for a corrected retry. An upload with no
    parsed SPXW option spread trades is refused before the fit. The calibration is built in
    the job's temp dir and installed at ``fillcal.FILL_CALIBRATION_PATH`` only when the job
    was not cancelled, so a cancel leaves any previously stored calibration unchanged. The
    upload is moved into the job's temp dir and removed however the job ends; nothing names
    the files in progress, logs or the persisted run."""
    holdout = _option(params, "holdout", "odd-months")
    if not isinstance(holdout, str) or holdout not in fillcal.HOLDOUTS:
        raise JobRefused(f"holdout must be one of: {', '.join(fillcal.HOLDOUTS)}")
    if ctx.cancelled():
        return {}
    with consumed_upload(params, ctx, _STATEMENT_PURPOSE) as files:
        ctx.progress(0.0, f"Fitting fill calibration from {_file_count(len(files))}")
        _require_statement_trades(files)
        if ctx.cancelled():
            return {}
        staged = Path(ctx.tmpdir) / "fill_calibration.json"
        cal = fillcal.build([str(p) for p in files], out=staged, holdout=holdout)
        if ctx.cancelled():
            return {}
        fillcal.save_calibration(cal, fillcal.FILL_CALIBRATION_PATH)
    ctx.progress(1.0, "Fill calibration written")
    return calibration_summary(cal)


def _validate_pills(result: dict) -> dict:
    """The validate job's headline numbers (the four report KPI cards plus their counts),
    as a flat JSON-safe dict: no dollar amounts, file names or account ids."""
    meta, oos = result["meta"], result["out_of_sample"]
    credit = oos["credit"]
    stop = oos["stop"]["model_plus_slippage"]
    return _scrub({
        "tries": meta["tries"],
        "tries_in_sample": meta["tries_by_sample"]["in_sample"],
        "tries_held_out": meta["tries_by_sample"]["out_of_sample"],
        "credit_buckets_passing": sum(1 for st in credit.values() if st["pass"]),
        "credit_buckets_held_out": len(credit),
        "stop_error_held_out": stop["median_err"],
        "stop_error_held_out_n": stop["n"],
        "stop_error_pass": bool(stop["pass"]),
        "slippage_ticks": meta["slippage_ticks"],
        "stress_beta": meta["stress"]["beta"],
        "stress_gamma": meta["stress"]["gamma"],
    })


def _run_validate(params: dict, ctx: JobContext) -> dict:
    """``{upload_id}``: validate replay's modeled prices against the uploaded IBKR Activity
    Statement CSVs with ``sim.replay_report.validate`` and write its HTML report under
    ``resources.REPORT_OUTPUT_DIR`` (resolved at call time), returning ``{pills, report}``.

    With no stored calibration the job is a plain refusal in ``validate``'s own words, checked
    before the upload is consumed so the files wait for a retry after ``fillcal`` runs. An
    upload with no parsed SPXW option spread trades is refused before validation. Cancel is
    observed when ``validate`` returns: a cancelled job writes no report (an earlier report is
    left as it was). The upload is moved into the job's temp dir and removed however the job
    ends; progress, logs and the persisted run carry no statement text."""
    if ctx.cancelled():
        return {}
    if fillcal.load_calibration() is None:
        raise JobRefused(_NO_FILL_CALIBRATION)
    with consumed_upload(params, ctx, _STATEMENT_PURPOSE) as files:
        ctx.progress(0.0, f"Validating {_file_count(len(files))} against the fill calibration")
        _require_statement_trades(files)
        if ctx.cancelled():
            return {}
        try:
            result = replay_report.validate([str(p) for p in files])
        except ValueError as e:
            if str(e).startswith("no fill calibration"):
                raise JobRefused(_NO_FILL_CALIBRATION) from None
            raise                           # unexpected: _failure_message hides it (upload job)
        if ctx.cancelled():
            return {}
        ctx.progress(0.9, "Writing the validation report")
        out_dir = Path(resources.REPORT_OUTPUT_DIR)      # resolved at call time
        report = replay_report.write_report(result, out_dir=out_dir)
    ctx.progress(1.0, "Validation finished")
    return {"pills": _validate_pills(result), "report": report.name}


register("history_import", _run_history_import)
register("history_fetch", _run_history_fetch)
register("replay", _run_replay)
register("tune", _run_tune)
register("fillcal", _run_fillcal)
register("validate", _run_validate)
