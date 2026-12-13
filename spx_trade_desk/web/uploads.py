"""Safe uploads for the Strategy Lab: sanitized names, size and type limits, a short-lived
temp store, and consumption by a job.

``save_upload`` writes one uploaded file into a directory: only the basename is kept, every
character outside ``[A-Za-z0-9._-]`` becomes ``_``, a short random prefix keeps same-named files
apart, and the file is refused when its extension is not allowed, it is empty, it looks binary,
or it is larger than the limit (the copy is streamed in chunks and stops at the limit).

``store`` keeps one directory per upload under a ``tempfile`` parent created on first use and
hands out its opaque name as the ``upload_id``. An upload lives 30 minutes or until a job
``take``s it: the files move into the job's own temp directory, which the job runner removes
however the job ends. ``purge_expired`` runs lazily (on every new upload and on the Lab's data
and job calls) and from one daemon timer that is always set for the oldest pending upload, so
an upload nobody asks about again is still removed when it expires, not at process exit.
Statements are never kept.

Two caps keep a stray client from filling the disk: ``MAX_FILES_PER_UPLOAD`` files in one
request and ``MAX_PENDING_BYTES`` across all unconsumed uploads (a request that does not fit
is refused whole).

Nothing from an upload is logged beyond counts: no file name, no content, no token.
"""
import atexit
import logging
import re
import secrets
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

logger = logging.getLogger(__name__)

PURPOSES = ("history", "statements")
MAX_UPLOAD_BYTES = 25 * 1024 * 1024        # per file; read when a call is made
MAX_FILES_PER_UPLOAD = 20                  # files in one upload request
MAX_PENDING_BYTES = 200 * 1024 * 1024      # all unconsumed uploads together
MAX_NAME_CHARS = 100                       # a sanitized name, extension included
UPLOAD_TTL_S = 30 * 60
_PURGE_SLACK_S = 1.0                       # the purge timer fires this long after an expiry
_PREFIX_TRIES = 3
_CHUNK = 1024 * 1024
_SNIFF_BYTES = 4096                        # a NUL byte in the first bytes means binary data

_SEPARATORS = re.compile(r"[\\/]")
_UNSAFE = re.compile(r"[^A-Za-z0-9._-]")
_PREFIX = re.compile(r"^[0-9a-f]{8}_")
_UPLOAD_ID = re.compile(r"[0-9a-f]{32}")      # used with fullmatch: "$" accepts a trailing newline

_GONE = (f"That upload is no longer available (uploads are kept for {UPLOAD_TTL_S // 60} "
         f"minutes and a job uses them once); drop the files again.")


class UploadError(ValueError):
    """An upload was refused. The message is plain and may name the file, so the job runner
    keeps it out of the logs."""


class UploadTooLarge(UploadError):
    """A file is larger than the per-file limit."""


@dataclass
class _Upload:
    purpose: str
    path: Path
    created: float
    size: int = 0                          # bytes on disk, for the pending-bytes cap


_lock = threading.Lock()
_uploads: Dict[str, _Upload] = {}
_parent: Optional[Path] = None
_timer: Optional[threading.Timer] = None   # the one pending purge timer, if any


def _now() -> float:
    return time.time()


def _megabytes(limit: int) -> str:
    return f"{limit / (1024 * 1024):g} MB" if limit >= 1024 * 1024 else f"{limit} bytes"


# ---------------------------------------------------------------- one file

def _clean_name(raw, allowed_ext: Tuple[str, ...]) -> str:
    """The basename with unsafe characters replaced, shortened, and checked for its extension."""
    base = _SEPARATORS.split(str(raw or ""))[-1]
    safe = _UNSAFE.sub("_", base)
    wanted = " or ".join(allowed_ext)
    if not safe:
        raise UploadError(f"A file without a name was not accepted; upload {wanted} files.")
    ext = next((e for e in allowed_ext if safe.lower().endswith(e.lower())), None)
    if ext is None:
        raise UploadError(f"'{safe[:MAX_NAME_CHARS]}' is not an allowed file type; "
                          f"upload {wanted} files.")
    if len(safe) == len(ext):               # only an extension, no name
        raise UploadError(f"A file without a name was not accepted; upload {wanted} files.")
    if len(safe) > MAX_NAME_CHARS:
        safe = safe[:MAX_NAME_CHARS - len(ext)] + safe[-len(ext):]
    return safe


def display_name(path) -> str:
    """The sanitized name a stored file was uploaded under (its random prefix removed)."""
    return _PREFIX.sub("", Path(path).name)


def _new_prefix() -> str:
    return secrets.token_hex(4)


def _open_new(dest_dir: Path, name: str):
    """Create ``dest_dir/<8 hex>_<name>`` exclusively and return ``(path, binary file)``. The
    prefix is random, so a clash is one in four billion; a new prefix is drawn rather than
    ever replace a stored file."""
    for _ in range(_PREFIX_TRIES):
        path = dest_dir / f"{_new_prefix()}_{name}"
        try:
            return path, open(path, "xb")
        except FileExistsError:
            continue
    raise UploadError(f"'{name}' could not be stored; try again.")


def save_upload(file, dest_dir, *, allowed_ext: Tuple[str, ...] = (".csv",),
                max_bytes: Optional[int] = None) -> Path:
    """Write ``file`` (an ``UploadFile``) into ``dest_dir`` under a safe name; return its path.

    Raises ``UploadError`` (a ``ValueError``) for a wrong extension, an empty file or binary
    content, and ``UploadTooLarge`` once the copy passes ``max_bytes`` (default
    ``MAX_UPLOAD_BYTES``, read at call time); a refused file leaves nothing behind.
    """
    limit = MAX_UPLOAD_BYTES if max_bytes is None else int(max_bytes)
    name = _clean_name(getattr(file, "filename", None), tuple(allowed_ext))
    dest_dir = Path(dest_dir)
    dest_dir.mkdir(parents=True, exist_ok=True)
    target, out = _open_new(dest_dir, name)
    source = getattr(file, "file", file)
    try:
        source.seek(0)
    except Exception:                      # a stream that cannot rewind is read from where it is
        pass
    total = 0
    try:
        with out:
            while True:
                chunk = source.read(_CHUNK)
                if not chunk:
                    break
                if total == 0 and b"\x00" in chunk[:_SNIFF_BYTES]:
                    raise UploadError(f"'{name}' does not look like a text CSV file "
                                      f"(it holds binary data).")
                total += len(chunk)
                if total > limit:
                    raise UploadTooLarge(f"'{name}' is larger than the {_megabytes(limit)} "
                                         f"limit; split it into smaller files.")
                out.write(chunk)
        if total == 0:
            raise UploadError(f"'{name}' is empty.")
    except BaseException:
        target.unlink(missing_ok=True)     # never leave a partial file
        raise
    return target


# ---------------------------------------------------------------- the store

def store_dir() -> Path:
    """The directory holding pending uploads (a fresh ``tempfile`` directory per process)."""
    global _parent
    with _lock:
        if _parent is None or not _parent.is_dir():
            _parent = Path(tempfile.mkdtemp(prefix="lab-uploads-"))
        return _parent


def _expired(upload: _Upload) -> bool:
    return _now() - upload.created > UPLOAD_TTL_S


def _pending_bytes() -> int:
    with _lock:
        return sum(upload.size for upload in _uploads.values())


def _full_message() -> str:
    return (f"Too many uploaded files are waiting to be used ({_megabytes(MAX_PENDING_BYTES)} "
            f"in total). Use or wait out the earlier uploads (they are kept for "
            f"{UPLOAD_TTL_S // 60} minutes), then drop the files again.")


def store(files, purpose: str) -> Tuple[str, List[dict]]:
    """Save ``files`` as one upload; return ``(upload_id, [{"name", "bytes"}, ...])``.

    All or nothing: if any file is refused, the files saved before it are removed too. A
    request with more than ``MAX_FILES_PER_UPLOAD`` files is refused (``UploadError``), and so
    is one that would take the unconsumed uploads past ``MAX_PENDING_BYTES``
    (``UploadTooLarge``). The byte cap is checked as each file streams in, so a request stops
    at the room that is left. (Two requests at the very same moment can overshoot it by one
    request: this is a one-user local tool, not an admission controller.)
    """
    if purpose not in PURPOSES:
        raise UploadError(f"The upload purpose must be one of: {', '.join(PURPOSES)}.")
    files = list(files or [])
    if not files:
        raise UploadError("No files were uploaded.")
    if len(files) > MAX_FILES_PER_UPLOAD:
        raise UploadError(f"Upload at most {MAX_FILES_PER_UPLOAD} files at a time; "
                          f"drop the rest in another batch.")
    purge_expired()
    room = MAX_PENDING_BYTES - _pending_bytes()
    if room <= 0:
        raise UploadTooLarge(_full_message())
    upload_id = secrets.token_hex(16)
    dest = store_dir() / upload_id
    dest.mkdir()
    saved: List[dict] = []
    try:
        for file in files:
            limit = min(MAX_UPLOAD_BYTES, room)
            try:
                path = save_upload(file, dest, max_bytes=limit)
            except UploadTooLarge:
                if limit < MAX_UPLOAD_BYTES:
                    # the shared budget ran out, not this file's own limit
                    raise UploadTooLarge(_full_message()) from None
                raise
            size = path.stat().st_size
            room -= size
            saved.append({"name": display_name(path), "bytes": size})
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    with _lock:
        _uploads[upload_id] = _Upload(purpose=purpose, path=dest, created=_now(),
                                      size=sum(item["bytes"] for item in saved))
    _schedule_purge()
    logger.info("lab upload stored: %d file(s) for %s", len(saved), purpose)
    return upload_id, saved


def take(upload_id, purpose: str, into) -> List[Path]:
    """Move an upload's files into ``into`` (a path that does not exist yet) and return them
    ordered by name. The upload is gone from the store afterwards: it is used once.

    Raises ``UploadError`` for an unknown, expired or malformed id, and for an upload made for
    another purpose (which stays in the store for its own consumer).
    """
    if not isinstance(upload_id, str) or not _UPLOAD_ID.fullmatch(upload_id):
        raise UploadError(_GONE)
    with _lock:
        upload = _uploads.get(upload_id)
        if upload is not None and _expired(upload):
            del _uploads[upload_id]
            shutil.rmtree(upload.path, ignore_errors=True)
            upload = None
        if upload is None or not upload.path.is_dir():
            _uploads.pop(upload_id, None)
            raise UploadError(_GONE)
        if upload.purpose != purpose:
            raise UploadError(f"That upload was made for {upload.purpose}, not for {purpose}.")
        del _uploads[upload_id]
    into = Path(into)
    into.parent.mkdir(parents=True, exist_ok=True)
    shutil.move(str(upload.path), str(into))
    return sorted((p for p in into.iterdir() if p.is_file()),
                  key=lambda p: (display_name(p), p.name))


def purge_expired() -> int:
    """Remove uploads older than ``UPLOAD_TTL_S``; return how many were removed."""
    with _lock:
        stale = [upload_id for upload_id, upload in _uploads.items() if _expired(upload)]
        removed = [_uploads.pop(upload_id) for upload_id in stale]
    for upload in removed:
        shutil.rmtree(upload.path, ignore_errors=True)
    if removed:
        logger.info("lab uploads purged: %d expired", len(removed))
    return len(removed)


def _schedule_purge(rearm: bool = False) -> None:
    """Keep one daemon timer pending for the oldest upload's expiry (plus a little slack).

    Without it an upload nobody asks about again would stay on disk until the process exits.
    A pending timer is kept (the oldest upload is the one it already waits for), a cancelled
    or spent one is replaced, and ``rearm`` replaces the one that is firing. With nothing
    pending there is no timer, so an idle server holds no thread."""
    global _timer
    with _lock:
        if _timer is not None and (rearm or _timer.finished.is_set()):
            _timer.cancel()
            _timer = None
        if _timer is not None or not _uploads:
            return
        due = min(upload.created for upload in _uploads.values()) + UPLOAD_TTL_S + _PURGE_SLACK_S
        timer = threading.Timer(max(0.0, due - _now()), _timed_purge)
        timer.daemon = True
        timer.start()
        _timer = timer


def _timed_purge() -> None:
    """The timer's body: remove what has expired, then wait for the next expiry, if any."""
    purge_expired()
    _schedule_purge(rearm=True)


def reset() -> None:
    """Test hook: forget every upload, stop the purge timer and remove the store directory."""
    global _parent, _timer
    with _lock:
        _uploads.clear()
        parent, _parent = _parent, None
        timer, _timer = _timer, None
    if timer is not None:
        timer.cancel()
    if parent is not None:
        shutil.rmtree(parent, ignore_errors=True)


@atexit.register
def _remove_store_at_exit() -> None:
    reset()                                # pending statements must not outlive the server
