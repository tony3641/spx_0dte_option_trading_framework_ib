"""Advisory lock around history-store writes.

The history store is gitignored local data that several processes write: the after-close
capture step, a manual ``python -m spx_trade_desk.sim.history refresh``, and (later) the
Lab's history jobs. Two writers landing on the same year file would race on the read-merge-
replace in ``history._merge``, so the frame-import write path takes this lock.

    with history_lock(root=None, owner="refresh"):
        ...

The lock file is ``{root}/.history.lock``, created with ``O_EXCL`` and holding
``{"pid", "owner", "ts"}`` (plus the host and an ownership token). ``root=None`` resolves to
``history.HISTORY_DIR`` at call time, exactly as ``history._root`` does, so tests can pass a
temporary root or monkeypatch the module constant.

- **Re-entrant within one thread.** ``history_fetch.refresh`` runs on the event loop and calls
  ``history.import_frame`` synchronously in the same thread, so a thread-local depth counter
  makes the nested acquisition a no-op. This also means the lock cannot separate two async
  tasks on one event loop; it serializes writers in different threads and processes.
- **Stale locks are taken over.** A lock older than ``stale_after_s`` (the holder crashed, say)
  is removed and recreated with ``O_EXCL``. A lock file that is unparsable or lacks ``ts``
  counts as fresh until its own mtime is older than ``stale_after_s``. A fresh lock is never
  deleted; losing a takeover race (the file vanished or was recreated first) is retried once
  and then refused with ``HistoryLocked``.
- **Removed on every exit**, including exceptions, and only by the process that owns it (the
  token in the file must still match, so a holder whose lock was taken over as stale cannot
  delete its successor).

Nothing here places, modifies or cancels orders. This module is stdlib-only so importing it
from the capture path stays cheap; the ``history`` import is deferred to call time.
"""
import json
import logging
import math
import os
import socket
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

logger = logging.getLogger(__name__)

LOCK_NAME = ".history.lock"
DEFAULT_STALE_AFTER_S = 7200            # 2 h: longer than any refresh, short enough to heal
MESSAGE = "the history store is being updated, try again in a minute"
_local = threading.local()              # .depth: re-entrant acquisitions in this thread


class HistoryLocked(RuntimeError):
    """Another writer holds the history store lock; try again later."""

    def __init__(self, message: str = MESSAGE):
        super().__init__(message)


def _root(root) -> Path:
    if root is not None:
        return Path(root)
    from spx_trade_desk.sim import history      # call time: the test session repoints it
    return Path(history.HISTORY_DIR)


@contextmanager
def history_lock(root=None, *, owner: str, stale_after_s: float = DEFAULT_STALE_AFTER_S):
    """Hold ``<root>/.history.lock`` for this block; raise ``HistoryLocked`` if another writer
    has it and it is not stale. ``owner`` names the operation in the lock file."""
    depth = getattr(_local, "depth", 0)
    if depth:
        _local.depth = depth + 1
        try:
            yield
        finally:
            _local.depth = depth
        return
    path = _root(root) / LOCK_NAME
    payload = _payload(owner)
    _acquire(path, payload, stale_after_s)
    _local.depth = 1
    try:
        yield
    finally:
        _local.depth = 0
        _release(path, payload["token"])


def _payload(owner: str) -> dict:
    return {"pid": os.getpid(), "owner": owner, "ts": time.time(),
            "host": socket.gethostname(), "token": uuid.uuid4().hex}


def _create(path: Path, payload: dict) -> None:
    """Create ``path`` exclusively; FileExistsError when someone holds it."""
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except BaseException:
        _unlink(path)                  # a half-written lock must not block the store for hours
        raise


def _acquire(path: Path, payload: dict, stale_after_s: float) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    for _ in range(2):
        try:
            _create(path, payload)
            return
        except FileExistsError:
            pass
        state = _lock_state(path, stale_after_s)
        if state == "stale":
            _take_over(path, payload, stale_after_s)
            return
        if state == "missing":         # vanished between create and read: try again once
            continue
        raise HistoryLocked()
    raise HistoryLocked()


def _lock_state(path: Path, stale_after_s: float) -> str:
    """Whether the lock file at ``path`` is "missing", "fresh" or "stale".

    A corrupt file (bad JSON, no ``ts``) is judged by its mtime; a file that cannot be read
    for another reason is judged by its age."""
    try:
        st = path.stat()
    except FileNotFoundError:
        return "missing"
    age = time.time() - st.st_mtime
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return "missing"
    except OSError:
        return "stale" if age > stale_after_s else "fresh"
    try:
        ts = float(json.loads(text)["ts"])
        if not math.isfinite(ts):
            raise ValueError("non-finite ts")
    except (ValueError, TypeError, KeyError):
        return "stale" if age > stale_after_s else "fresh"
    return "stale" if time.time() - ts > stale_after_s else "fresh"


def _take_over(path: Path, payload: dict, stale_after_s: float) -> None:
    """Replace a stale lock; refuse if a fresh one appears meanwhile. One retry, then refuse."""
    for attempt in (0, 1):
        state = _lock_state(path, stale_after_s)
        if state == "fresh":
            raise HistoryLocked()
        if state == "stale":
            try:
                path.unlink()
            except FileNotFoundError:
                pass                    # another process got there first: recreate below
            except OSError:
                raise HistoryLocked() from None
        try:
            _create(path, payload)
            return
        except FileExistsError:
            if attempt:                 # lost the race twice: give up rather than delete
                raise HistoryLocked() from None
        except OSError:
            raise HistoryLocked() from None
    raise HistoryLocked()


def _release(path: Path, token: str) -> None:
    """Remove ``path`` on exit, unless a contender took it over as stale and now owns it."""
    try:
        holder = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(holder, dict) and holder.get("token") != token:
            return
    except FileNotFoundError:
        return
    except (OSError, ValueError):
        pass                            # unreadable: ours to remove
    try:
        path.unlink()
    except FileNotFoundError:
        pass
    except OSError as e:
        logger.warning(f"History lock {path} could not be removed: {e}")


def _unlink(path: Path) -> None:
    try:
        os.unlink(path)
    except OSError:
        pass
