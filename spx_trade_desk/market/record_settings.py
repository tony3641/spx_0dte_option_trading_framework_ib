"""Chain-recorder settings: which IB login records, the status line and the daily schedule.

Settings (env var -> .env -> params.yaml -> default, see core/config.py):
- ``RECORD_CHAINS`` (bool, true): false stops both the dashboard recorder and the capture.
- ``RECORD_CONNECTION``: ``dashboard`` records from the dashboard's own quote book;
  ``separate`` records over a second, data-only login (``RECORD_IB_HOST`` / ``RECORD_IB_PORT``,
  client id ``RECORD_IB_CLIENT_ID``), because IB blocks a paper login's market data while
  the live account is logged in elsewhere. The standalone capture keeps ``CAPTURE_CLIENT_ID``.

The Windows schedule runs the standalone capture on weekdays at 09:20 ET, converted to the
machine's local time. ``schtasks`` runs without a shell and never elevated; when it fails the
caller gets the command to run by hand.

Nothing here places, modifies or cancels orders.
"""
import csv
import gzip
import io
import json
import logging
import os
import subprocess
import zlib
from dataclasses import asdict, dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Optional, Tuple

from spx_trade_desk.core import config, env_store
from spx_trade_desk.market.chain_recorder import RECORD_START, session_close
from spx_trade_desk.market.hours import ET, now_et, nyse_sessions
from spx_trade_desk.resources import CHAIN_LIBRARY_DIR

logger = logging.getLogger(__name__)

TASK_NAME = "SPX chain capture"
CAPTURE_START_ET = time(9, 20)
CAPTURE_MODULE = "spx_trade_desk.market.capture"
SCHTASKS_TIMEOUT_S = 15
DARK_AFTER = timedelta(minutes=5)
SCHEDULE_ACTIONS = ("create", "delete")
MAX_CLIENT_ID = 2 ** 31 - 1                 # IB client ids are 32-bit signed ints
_LOOPBACK = ("localhost", "127.0.0.1", "::1")
_WEEKDAYS = ("MON", "TUE", "WED", "THU", "FRI", "SAT", "SUN")


def _host_key(host: str) -> str:
    """A host for endpoint comparison: case-folded, every loopback spelling the same."""
    h = str(host).strip().lower()
    return "loopback" if h in _LOOPBACK else h


@dataclass
class RecordSettings:
    enabled: bool = True
    connection: str = "dashboard"
    host: str = "127.0.0.1"
    port: int = 7497
    client_id: int = 98

    def endpoint(self, dashboard_host: str, dashboard_port: int) -> Tuple[str, int]:
        """(host, port) the recorder connects to: the dashboard's own in ``dashboard`` mode,
        the configured data login in ``separate`` mode."""
        if self.connection == "separate":
            return self.host, int(self.port)
        return dashboard_host, int(dashboard_port)

    def validate(self) -> None:
        """Raise ValueError naming the first bad field."""
        if self.connection not in config.RECORD_CONNECTIONS:
            raise ValueError(f"connection must be one of {', '.join(config.RECORD_CONNECTIONS)}")
        host = str(self.host)
        if not host.strip():
            raise ValueError("host must not be empty")
        if any(ch.isspace() or not ch.isprintable() for ch in host):
            # a newline would write a second key into .env
            raise ValueError("host must not contain spaces or control characters")
        if not 1 <= int(self.port) <= 65535:
            raise ValueError("port must be between 1 and 65535")
        if not 0 <= int(self.client_id) <= MAX_CLIENT_ID:
            raise ValueError(f"client id must be between 0 and {MAX_CLIENT_ID}")
        clash = self.client_id_clash()
        if clash is not None:
            raise ValueError(clash)

    def client_id_clash(self) -> Optional[str]:
        """Why this client id would collide with the dashboard's own login, or None.

        On the dashboard's endpoint (always in ``dashboard`` mode, where ``sim.history
        refresh`` uses this id; in ``separate`` mode when it points at the same host and port),
        ``IB_CLIENT_ID`` is the dashboard's and ``CAPTURE_CLIENT_ID`` the standalone capture's.
        TWS gives an id to the first connection only, so the capture could take the
        dashboard's id before its boot, and the dashboard boot does not retry."""
        host, port = self.endpoint(config.IB_HOST, config.IB_PORT)
        if (_host_key(host), int(port)) != (_host_key(config.IB_HOST), int(config.IB_PORT)):
            return None
        taken = {int(config.IB_CLIENT_ID): "IB_CLIENT_ID (the dashboard)",
                 int(config.CAPTURE_CLIENT_ID): "CAPTURE_CLIENT_ID (the standalone capture)"}
        owner = taken.get(int(self.client_id))
        if owner is None:
            return None
        return (f"client id {int(self.client_id)} is {owner} on the dashboard's endpoint "
                f"{config.IB_HOST}:{config.IB_PORT}; pick another")

    def to_dict(self) -> dict:
        return asdict(self)


def load_settings() -> RecordSettings:
    """The recorder settings as they resolve now (the gear menu changes them at runtime)."""
    return RecordSettings(**config.record_settings_values())


def _env_values(s: RecordSettings) -> dict:
    return {"RECORD_CHAINS": "true" if s.enabled else "false",
            "RECORD_CONNECTION": s.connection,
            "RECORD_IB_HOST": str(s.host).strip(),
            "RECORD_IB_PORT": str(int(s.port)),
            "RECORD_IB_CLIENT_ID": str(int(s.client_id))}


def save_settings(s: RecordSettings) -> bool:
    """Hot-apply ``s`` to this process's environment and persist it to ``.env``.

    Returns whether the ``.env`` write succeeded (the live environment is updated either way,
    so ``load_settings`` returns ``s`` until the next restart).
    """
    values = _env_values(s)
    os.environ.update(values)
    try:
        env_store.update_env(values)
        return True
    except Exception as e:
        logger.warning(f"Failed to persist the recorder settings to .env: {e}")
        return False


# ---------------------------------------------------------------- status

_day_file_cache: dict = {}


def _day_file_counts(path: Path) -> Tuple[int, Optional[datetime]]:
    """(records, last record time) in a day file; cached by size and mtime. A file cut short
    by a crash counts the records before the cut."""
    try:
        st = path.stat()
    except OSError:
        return 0, None
    key = (str(path), st.st_size, st.st_mtime_ns)
    if key in _day_file_cache:
        return _day_file_cache[key]
    n, last = 0, None
    try:
        with gzip.open(path, "rt", encoding="utf-8") as f:
            for line in f:
                if line.strip():
                    n, last = n + 1, line
    except (EOFError, OSError, zlib.error, UnicodeDecodeError):
        pass
    ts = None
    if last is not None:
        try:
            ts = datetime.fromisoformat(json.loads(last)["ts"])
        except Exception:
            ts = None
    _day_file_cache.clear()           # one day file matters at a time
    _day_file_cache[key] = (n, ts)
    return n, ts


def _session_window(t: datetime) -> Optional[Tuple[datetime, datetime]]:
    """Today's recording window (09:31 to the close, ET) or None on a non-session day."""
    d = t.date()
    if not nyse_sessions(d, d):
        return None
    return (datetime.combine(d, RECORD_START, tzinfo=ET),
            datetime.combine(d, session_close(d), tzinfo=ET))


def status(state, *, settings: Optional[RecordSettings] = None, recorder=None,
           capture_client=None, clock=now_et, root=None) -> dict:
    """The gear menu's recorder status line.

    Returns::

        {"enabled": bool,                 # RECORD_CHAINS
         "mode": "dashboard" | "separate",
         "connected": bool,               # separate: the capture's own client; dashboard: the main one
         "sweeps_today": int,             # records written today
         "last_record": "2026-10-05T15:42:10-04:00" | None,   # ET, ISO 8601 with offset
         "dark": bool}                    # session open and no record for over 5 minutes

    ``recorder`` is the active recorder (its in-memory counters are used first); with no
    record from it today the counts come from the day file, which any process may have
    written. ``dark`` counts from 09:31 when nothing was recorded yet today.
    """
    s = settings or load_settings()
    t = clock().astimezone(ET)
    if s.connection == "separate":
        connected = bool(getattr(capture_client, "connected", False))
    else:
        connected = bool(getattr(state, "connected", False))
    n, last = recorder.today_counts(t.date()) if recorder is not None else (0, None)
    if n == 0:
        path = Path(root or CHAIN_LIBRARY_DIR) / f"{t:%Y%m%d}.jsonl.gz"
        n, last = _day_file_counts(path)
    if last is not None and last.astimezone(ET).date() != t.date():
        n, last = 0, None
    dark = False
    window = _session_window(t)
    if s.enabled and window is not None and window[0] <= t < window[1]:
        since = max(last, window[0]) if last is not None else window[0]
        dark = t - since > DARK_AFTER
    return {"enabled": bool(s.enabled), "mode": s.connection, "connected": connected,
            "sweeps_today": int(n),
            "last_record": last.astimezone(ET).isoformat(timespec="seconds") if last else None,
            "dark": bool(dark)}


# ---------------------------------------------------------------- Windows schedule

def _local_start(local_tz=None, on: Optional[date] = None) -> Tuple[str, int]:
    """(HH:MM local, day shift) of 09:20 ET on ``on`` (default today)."""
    on = on or now_et().date()
    et = datetime.combine(on, CAPTURE_START_ET, tzinfo=ET)
    loc = et.astimezone(local_tz) if local_tz is not None else et.astimezone()
    return loc.strftime("%H:%M"), (loc.date() - on).days


def schtasks_create_cmd(python_exe: str, repo_root: str, *, local_tz=None,
                        on: Optional[date] = None) -> list[str]:
    """``schtasks /Create`` for the standalone capture: weekdays at the local equivalent of
    09:20 ET (computed for ``on``, default today: a DST change in only one of the two zones
    shifts it until the task is created again), working directory = the repo root."""
    hhmm, shift = _local_start(local_tz, on)
    days = ",".join(_WEEKDAYS[(i + shift) % 7] for i in range(5))
    action = f'cmd /c cd /d "{repo_root}" && "{python_exe}" -m {CAPTURE_MODULE}'
    return ["schtasks", "/Create", "/TN", TASK_NAME, "/TR", action, "/SC", "WEEKLY",
            "/D", days, "/ST", hhmm, "/F"]


def schtasks_query_cmd() -> list[str]:
    return ["schtasks", "/Query", "/TN", TASK_NAME, "/FO", "CSV", "/NH"]


def schtasks_delete_cmd() -> list[str]:
    return ["schtasks", "/Delete", "/TN", TASK_NAME, "/F"]


def _run(cmd: list[str]):
    return subprocess.run(cmd, capture_output=True, text=True, errors="replace",
                          timeout=SCHTASKS_TIMEOUT_S, shell=False)


def run_schedule(action: str, *, python_exe: Optional[str] = None,
                 repo_root: Optional[str] = None) -> dict:
    """Create or delete the daily task.

    Returns ``{"ok": True, "action": action}`` or, when schtasks fails or cannot run,
    ``{"ok": False, "action": action, "command": "<command line to run by hand>",
    "error": "<schtasks message>"}``. Raises ValueError for an unknown action.
    """
    if action not in SCHEDULE_ACTIONS:
        raise ValueError(f"action must be one of {', '.join(SCHEDULE_ACTIONS)}")
    if action == "create":
        import sys
        from spx_trade_desk.resources import REPO_ROOT
        cmd = schtasks_create_cmd(python_exe or sys.executable, str(repo_root or REPO_ROOT))
    else:
        cmd = schtasks_delete_cmd()
    try:
        res = _run(cmd)
        if res.returncode == 0:
            return {"ok": True, "action": action}
        error = (res.stderr or res.stdout or "").strip() or f"exit code {res.returncode}"
    except (OSError, subprocess.SubprocessError) as e:
        error = f"{type(e).__name__}: {e}"
    logger.warning(f"schtasks {action} failed: {error}")
    return {"ok": False, "action": action, "command": subprocess.list2cmdline(cmd),
            "error": error}


def query_schedule() -> dict:
    """``{"exists": bool, "next_run": "<schtasks' local next run time>" | None}``."""
    try:
        res = _run(schtasks_query_cmd())
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning(f"schtasks query failed: {e}")
        return {"exists": False, "next_run": None}
    if res.returncode != 0:
        return {"exists": False, "next_run": None}
    for row in csv.reader(io.StringIO(res.stdout or "")):
        if len(row) >= 2:
            return {"exists": True, "next_run": row[1].strip() or None}
    return {"exists": True, "next_run": None}
