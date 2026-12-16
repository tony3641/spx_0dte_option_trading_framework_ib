"""Recorder settings: .env round trip, endpoint choice, status line, schtasks commands, the
in-process (separate-login) capture manager, and the no-order-API rule.

Nothing here runs schtasks, connects to IB or writes the developer's .env: subprocess.run is
replaced, the .env path points into tmp_path and the capture's connect is a fake.
"""
import asyncio
import gzip
import json
import re
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from spx_trade_desk.core import env_store
from spx_trade_desk.market import capture as cap
from spx_trade_desk.market import chain_recorder as rec_mod
from spx_trade_desk.market import record_settings as rs
from spx_trade_desk.market.chain_recorder import ChainRecorder
from spx_trade_desk.market.hours import ET
from spx_trade_desk.sim import history, history_fetch

KEYS = ("RECORD_CHAINS", "RECORD_CONNECTION", "RECORD_IB_HOST", "RECORD_IB_PORT",
        "RECORD_IB_CLIENT_ID")


@pytest.fixture
def env_file(monkeypatch, tmp_path):
    """A tmp .env and a clean RECORD_* environment that monkeypatch restores afterwards."""
    path = tmp_path / ".env"
    monkeypatch.setattr(env_store, "DOTENV_PATH", path)
    for k in KEYS:
        monkeypatch.setenv(k, "x")          # registers the restore, then unset for the test
        monkeypatch.delenv(k)
    return path


@pytest.fixture(autouse=True)
def full_day(monkeypatch):
    monkeypatch.setattr(rec_mod, "is_short_trading_day", lambda d=None: False)


def at(h, m, s=0, day=5):
    return datetime(2026, 10, day, h, m, s, tzinfo=ET)


# ---- settings ---------------------------------------------------------------

def test_defaults(env_file):
    s = rs.load_settings()
    assert (s.enabled, s.connection, s.host, s.client_id) == (True, "dashboard", "127.0.0.1", 98)


def test_settings_roundtrip_env(env_file, monkeypatch):
    new = rs.RecordSettings(enabled=False, connection="separate", host="10.9.8.7", port=4102,
                            client_id=321)
    assert rs.save_settings(new) is True
    assert env_store.read_env(env_file) == {
        "RECORD_CHAINS": "false", "RECORD_CONNECTION": "separate", "RECORD_IB_HOST": "10.9.8.7",
        "RECORD_IB_PORT": "4102", "RECORD_IB_CLIENT_ID": "321"}
    assert rs.load_settings() == new                     # hot-applied to the live env
    for k in KEYS:                                       # and read back from the file alone
        monkeypatch.delenv(k)
    for k, v in env_store.read_env(env_file).items():
        monkeypatch.setenv(k, v)
    assert rs.load_settings() == new


def test_save_reports_a_failed_write(env_file, monkeypatch):
    def boom(updates, path=None):
        raise OSError("read-only")
    monkeypatch.setattr(env_store, "update_env", boom)
    assert rs.save_settings(rs.RecordSettings()) is False


def test_an_unknown_connection_falls_back_to_dashboard(env_file, monkeypatch):
    monkeypatch.setenv("RECORD_CONNECTION", "carrier-pigeon")
    assert rs.load_settings().connection == "dashboard"


def test_endpoint_dashboard_vs_separate():
    s = rs.RecordSettings(enabled=True, connection="dashboard", host="10.0.0.5", port=4002,
                          client_id=98)
    assert s.endpoint("127.0.0.1", 7497) == ("127.0.0.1", 7497)
    s.connection = "separate"
    assert s.endpoint("127.0.0.1", 7497) == ("10.0.0.5", 4002)


@pytest.mark.parametrize("field,value", [
    ("connection", "both"), ("port", 0), ("port", 70000), ("host", "  "), ("client_id", -1)])
def test_validate_rejects(field, value):
    s = rs.RecordSettings()
    setattr(s, field, value)
    with pytest.raises(ValueError):
        s.validate()


# ---- status -----------------------------------------------------------------

def _state(connected=True):
    return SimpleNamespace(connected=connected)


def _record(rec, t):
    rec.write({"v": 1, "ts": t.isoformat(timespec="seconds"), "rows": []}, t)


def test_status_dark_after_5_min_in_session(tmp_path):
    rec = ChainRecorder(tmp_path)
    _record(rec, at(10, 0))
    s = rs.RecordSettings()
    st = lambda now: rs.status(_state(), settings=s, recorder=rec, clock=lambda: now,
                               root=tmp_path)
    fresh = st(at(10, 4, 59))
    assert fresh == {"enabled": True, "mode": "dashboard", "connected": True, "sweeps_today": 1,
                     "last_record": "2026-10-05T10:00:00-04:00", "dark": False}
    assert st(at(10, 5, 1))["dark"] is True
    assert st(at(16, 30))["dark"] is False                # session over
    assert st(at(10, 30, day=4))["dark"] is False         # Sunday


def test_status_is_not_dark_in_the_first_minutes_of_the_session(tmp_path):
    rec = ChainRecorder(tmp_path)
    s = rs.RecordSettings()
    assert rs.status(_state(), settings=s, recorder=rec, clock=lambda: at(9, 34),
                     root=tmp_path)["dark"] is False
    assert rs.status(_state(), settings=s, recorder=rec, clock=lambda: at(9, 37),
                     root=tmp_path)["dark"] is True


def test_status_is_never_dark_when_recording_is_off(tmp_path):
    s = rs.RecordSettings(enabled=False)
    out = rs.status(_state(), settings=s, recorder=ChainRecorder(tmp_path),
                    clock=lambda: at(12, 0), root=tmp_path)
    assert out["enabled"] is False and out["dark"] is False


def test_status_falls_back_to_the_day_file(tmp_path):
    other = ChainRecorder(tmp_path, source="standalone")      # another process wrote today
    _record(other, at(10, 0))
    _record(other, at(10, 2))
    out = rs.status(_state(), settings=rs.RecordSettings(), recorder=ChainRecorder(tmp_path),
                    clock=lambda: at(10, 3), root=tmp_path)
    assert out["sweeps_today"] == 2
    assert out["last_record"] == "2026-10-05T10:02:00-04:00"
    assert out["dark"] is False


def test_status_reads_a_truncated_day_file(tmp_path):
    path = tmp_path / "20261005.jsonl.gz"
    with gzip.open(path, "at", encoding="utf-8") as f:
        f.write(json.dumps({"ts": at(10, 0).isoformat()}) + "\n")
    path.write_bytes(path.read_bytes() + b"\x1f\x8b\x08\x00")  # a crash mid-member
    out = rs.status(_state(), settings=rs.RecordSettings(), recorder=None,
                    clock=lambda: at(10, 1), root=tmp_path)
    assert out["sweeps_today"] == 1


def test_status_connected_follows_the_capture_client_in_separate_mode(tmp_path):
    s = rs.RecordSettings(connection="separate")
    kw = dict(settings=s, recorder=None, clock=lambda: at(12, 0), root=tmp_path)
    assert rs.status(_state(True), capture_client=None, **kw)["connected"] is False
    assert rs.status(_state(True), capture_client=SimpleNamespace(connected=False),
                     **kw)["connected"] is False
    assert rs.status(_state(False), capture_client=SimpleNamespace(connected=True),
                     **kw)["connected"] is True
    dash = dict(kw, settings=rs.RecordSettings())
    assert rs.status(_state(False), capture_client=SimpleNamespace(connected=True),
                     **dash)["connected"] is False


# ---- schtasks -----------------------------------------------------------------

PY = r"C:\work\desk\.venv\Scripts\python.exe"
REPO = r"C:\work\desk"


def test_schtasks_cmd_shape():
    cmd = rs.schtasks_create_cmd(PY, REPO, local_tz=ET)
    assert cmd[0] == "schtasks" and "/Create" in cmd
    assert cmd[cmd.index("/TN") + 1] == "SPX chain capture"
    assert cmd[cmd.index("/SC") + 1] == "WEEKLY"
    assert cmd[cmd.index("/D") + 1] == "MON,TUE,WED,THU,FRI"
    assert cmd[cmd.index("/ST") + 1] == "09:20"
    action = cmd[cmd.index("/TR") + 1]
    assert f'"{PY}" -m spx_trade_desk.market.capture' in action
    assert f'cd /d "{REPO}"' in action
    assert "/F" in cmd


def test_schtasks_start_is_the_local_equivalent_of_0920_et():
    la = rs.schtasks_create_cmd(PY, REPO, local_tz=ZoneInfo("America/Los_Angeles"))
    assert la[la.index("/ST") + 1] == "06:20"
    assert la[la.index("/D") + 1] == "MON,TUE,WED,THU,FRI"
    nz = rs.schtasks_create_cmd(PY, REPO, local_tz=ZoneInfo("Pacific/Auckland"))
    assert nz[nz.index("/D") + 1] == "TUE,WED,THU,FRI,SAT"         # 09:20 ET is the next day there


def test_schtasks_query_and_delete_cmds():
    assert rs.schtasks_query_cmd()[:4] == ["schtasks", "/Query", "/TN", "SPX chain capture"]
    assert rs.schtasks_delete_cmd() == ["schtasks", "/Delete", "/TN", "SPX chain capture", "/F"]


class FakeRun:
    def __init__(self, returncode=0, stdout="", stderr="", raises=None):
        self.calls = []
        self.out = SimpleNamespace(returncode=returncode, stdout=stdout, stderr=stderr)
        self.raises = raises

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        if self.raises is not None:
            raise self.raises
        return self.out


def test_run_schedule_create_runs_schtasks_without_a_shell(monkeypatch):
    fake = FakeRun()
    monkeypatch.setattr(subprocess, "run", fake)
    out = rs.run_schedule("create", python_exe=PY, repo_root=REPO)
    assert out["ok"] is True and out["action"] == "create"
    cmd, kw = fake.calls[0]
    assert cmd[:2] == ["schtasks", "/Create"]
    assert kw.get("shell", False) is False and kw["timeout"] == 15


@pytest.mark.parametrize("fake", [
    FakeRun(returncode=1, stderr="ERROR: Access is denied."),
    FakeRun(raises=subprocess.TimeoutExpired("schtasks", 15)),
    FakeRun(raises=FileNotFoundError("schtasks")),
])
def test_run_schedule_failure_returns_the_command_to_run_by_hand(monkeypatch, fake):
    monkeypatch.setattr(subprocess, "run", fake)
    out = rs.run_schedule("delete")
    assert out["ok"] is False
    assert out["command"] == subprocess.list2cmdline(rs.schtasks_delete_cmd())


def test_run_schedule_rejects_an_unknown_action(monkeypatch):
    fake = FakeRun()
    monkeypatch.setattr(subprocess, "run", fake)
    with pytest.raises(ValueError):
        rs.run_schedule("run-now")
    assert fake.calls == []


def test_query_schedule(monkeypatch):
    monkeypatch.setattr(subprocess, "run", FakeRun(
        stdout='"\\SPX chain capture","10/6/2026 6:20:00 AM","Ready"\r\n'))
    assert rs.query_schedule() == {"exists": True, "next_run": "10/6/2026 6:20:00 AM"}
    monkeypatch.setattr(subprocess, "run", FakeRun(returncode=1, stderr="ERROR: not found"))
    assert rs.query_schedule() == {"exists": False, "next_run": None}


# ---- in-process capture (separate mode) -------------------------------------

class Clock:
    def __init__(self, t):
        self.t = t

    def now(self):
        return self.t

    async def sleep(self, s):
        self.t += timedelta(seconds=s)


@pytest.mark.asyncio
async def test_in_process_capture_records_on_the_configured_endpoint(tmp_path, app_state):
    clock = Clock(at(9, 25))
    calls = []
    stop = asyncio.Event()

    async def run_day(**kw):
        calls.append(kw)
        clock.t = at(16, 20)
        stop.set()
        await asyncio.Event().wait()            # parked until the manager stops

    m = cap.InProcessCapture(tmp_path, run_day=run_day, clock=clock.now, sleep=clock.sleep)
    s = rs.RecordSettings(connection="separate", host="10.1.2.3", port=4102, client_id=321)
    await m.restart(s)
    await asyncio.wait_for(stop.wait(), 1)
    assert m.running
    assert m._task not in app_state.background_tasks
    kw = calls[0]
    assert (kw["host"], kw["port"], kw["client_id"]) == ("10.1.2.3", 4102, 321)
    assert kw["defer_to"] is None                          # the dashboard's own recorder
    assert kw["after_close_on_early_stop"] is False
    assert kw["failed_sweep_tick"] == m._keepalive
    assert kw["recorder"].heartbeat == ChainRecorder(tmp_path, "dashboard").heartbeat
    assert kw["recorder"].source == "separate"
    await m.stop()
    assert not m.running


@pytest.mark.asyncio
@pytest.mark.parametrize("s", [rs.RecordSettings(connection="dashboard"),
                               rs.RecordSettings(enabled=False, connection="separate")])
async def test_in_process_capture_only_runs_in_separate_mode(tmp_path, s):
    async def run_day(**kw):
        raise AssertionError("must not run")
    m = cap.InProcessCapture(tmp_path, run_day=run_day)
    await m.restart(s)
    assert not m.running


@pytest.mark.asyncio
async def test_in_process_capture_retries_after_a_failed_connect(tmp_path):
    clock = Clock(at(10, 0))
    tries = []
    done = asyncio.Event()

    async def run_day(**kw):
        tries.append(clock.t)
        if len(tries) < 3:
            raise ConnectionError("refused")
        done.set()
        await asyncio.Event().wait()

    m = cap.InProcessCapture(tmp_path, run_day=run_day, clock=clock.now, sleep=clock.sleep)
    await m.restart(rs.RecordSettings(connection="separate"))
    await asyncio.wait_for(done.wait(), 1)
    assert [(b - a).total_seconds() for a, b in zip(tries, tries[1:])] == [
        cap.InProcessCapture.RETRY_S] * 2
    await m.stop()


@pytest.mark.asyncio
async def test_in_process_capture_waits_for_the_next_session(tmp_path):
    clock = Clock(at(17, 0, day=2))                # Friday evening
    started = asyncio.Event()

    async def run_day(**kw):
        started.set()
        await asyncio.Event().wait()

    m = cap.InProcessCapture(tmp_path, run_day=run_day, clock=clock.now, sleep=clock.sleep)
    await m.restart(rs.RecordSettings(connection="separate"))
    await asyncio.wait_for(started.wait(), 1)
    assert clock.t == at(9, 20, day=5)             # Monday 09:20 ET
    await m.stop()


@pytest.mark.asyncio
async def test_in_process_capture_claims_the_heartbeat_before_each_connect(tmp_path):
    clock = Clock(at(9, 20))
    hb = ChainRecorder(tmp_path, "dashboard").heartbeat
    claims = []
    done = asyncio.Event()

    async def run_day(**kw):
        claims.append(hb.exists())
        hb.unlink(missing_ok=True)
        if len(claims) < 2:
            raise ConnectionError("refused")
        done.set()
        await asyncio.Event().wait()

    m = cap.InProcessCapture(tmp_path, run_day=run_day, clock=clock.now, sleep=clock.sleep)
    await m.restart(rs.RecordSettings(connection="separate"))
    await asyncio.wait_for(done.wait(), 1)
    assert claims == [True, True]
    await m.stop()


@pytest.mark.asyncio
async def test_in_process_capture_reconnects_when_the_day_stops_early(tmp_path):
    clock = Clock(at(10, 0))
    runs = []
    done = asyncio.Event()

    async def run_day(**kw):
        runs.append(clock.t)
        if len(runs) == 1:
            clock.t = at(10, 5)                 # gave up after repeated sweep failures
            return 2
        done.set()
        await asyncio.Event().wait()

    m = cap.InProcessCapture(tmp_path, run_day=run_day, clock=clock.now, sleep=clock.sleep)
    await m.restart(rs.RecordSettings(connection="separate"))
    await asyncio.wait_for(done.wait(), 1)
    assert runs == [at(10, 0), at(10, 5) + timedelta(seconds=cap.InProcessCapture.RETRY_S)]
    await m.stop()


def test_keepalive_touches_only_while_connected(tmp_path):
    m = cap.InProcessCapture(tmp_path)
    hb = m.recorder.heartbeat
    m._keepalive()
    assert not hb.exists()                       # no client
    m.ib = SimpleNamespace(connected=False)
    m._keepalive()
    assert not hb.exists()
    m.ib = SimpleNamespace(connected=True)
    m._keepalive()
    assert hb.exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["early_stop", "raises"])
async def test_a_run_ending_just_before_the_close_still_gets_the_after_close_step(tmp_path,
                                                                                ending):
    clock = Clock(at(15, 59))
    calls = []
    done = asyncio.Event()

    async def run_day(**kw):
        calls.append((clock.t, kw.get("after_close_only", False)))
        if len(calls) == 1:
            clock.t = at(15, 59, 30)
            if ending == "raises":
                raise ConnectionError("socket closed")
            return 0
        done.set()
        await asyncio.Event().wait()

    m = cap.InProcessCapture(tmp_path, run_day=run_day, clock=clock.now, sleep=clock.sleep)
    await m.restart(rs.RecordSettings(connection="separate"))
    await asyncio.wait_for(done.wait(), 1)
    assert calls[0] == (at(15, 59), False)
    assert calls[1][1] is True and calls[1][0] >= at(16, 0)
    await m.stop()


@pytest.mark.asyncio
async def test_no_after_close_attempt_for_a_day_that_never_ran(tmp_path):
    clock = Clock(at(17, 0))                    # dashboard started after the close
    calls = []
    done = asyncio.Event()

    async def run_day(**kw):
        calls.append((clock.t, kw.get("after_close_only", False)))
        done.set()
        await asyncio.Event().wait()

    m = cap.InProcessCapture(tmp_path, run_day=run_day, clock=clock.now, sleep=clock.sleep)
    await m.restart(rs.RecordSettings(connection="separate"))
    await asyncio.wait_for(done.wait(), 1)
    assert calls == [(at(9, 20, day=6), False)]          # next morning, a normal day run
    await m.stop()


# ---- read-only ------------------------------------------------------------------

def test_no_order_api_in_capture_path():
    pattern = re.compile(r"placeOrder|cancelOrder|\bplace_\w+|cancel_order|reqGlobalCancel")
    for mod in (cap, rs, rec_mod, history_fetch, history):
        assert not pattern.search(Path(mod.__file__).read_text(encoding="utf-8")), mod.__name__


# ---- final review: input bounds and client-id collisions ------------------------------

@pytest.mark.parametrize("host", ["10.0.0.1\nRECORD_CHAINS=false", "10.0.0.1\r", "a b",
                                  "h\x00st", "h\x7fst", "\tlocalhost"])
def test_validate_rejects_whitespace_and_control_characters_in_host(host):
    with pytest.raises(ValueError, match="host"):
        rs.RecordSettings(connection="separate", host=host, port=4102, client_id=321).validate()


@pytest.mark.parametrize("client_id", [2 ** 31, 10 ** 12])
def test_validate_bounds_client_id_to_32_bits(client_id):
    with pytest.raises(ValueError, match="client id"):
        rs.RecordSettings(client_id=client_id).validate()
    rs.RecordSettings(client_id=2 ** 31 - 1, connection="separate", host="10.9.9.9").validate()


@pytest.fixture
def dashboard_ids(monkeypatch):
    from spx_trade_desk.core import config
    monkeypatch.setattr(config, "IB_HOST", "127.0.0.1")
    monkeypatch.setattr(config, "IB_PORT", 7497)
    monkeypatch.setattr(config, "IB_CLIENT_ID", 1)
    monkeypatch.setattr(config, "CAPTURE_CLIENT_ID", 97)


@pytest.mark.parametrize("connection,host,port,client_id", [
    ("separate", "127.0.0.1", 7497, 1), ("separate", "localhost", 7497, 97),
    ("dashboard", "10.0.0.5", 4002, 1), ("dashboard", "10.0.0.5", 4002, 97)])
def test_validate_rejects_a_client_id_the_dashboard_endpoint_already_uses(
        dashboard_ids, connection, host, port, client_id):
    s = rs.RecordSettings(connection=connection, host=host, port=port, client_id=client_id)
    with pytest.raises(ValueError, match="client id"):
        s.validate()


@pytest.mark.parametrize("connection,host,port,client_id", [
    ("separate", "127.0.0.1", 7497, 98), ("separate", "127.0.0.1", 4002, 1),
    ("separate", "10.0.0.5", 7497, 97), ("dashboard", "10.0.0.5", 4002, 98)])
def test_validate_accepts_ids_that_cannot_collide(dashboard_ids, connection, host, port,
                                                   client_id):
    rs.RecordSettings(connection=connection, host=host, port=port, client_id=client_id).validate()


@pytest.mark.asyncio
async def test_in_process_capture_does_not_start_on_a_colliding_client_id(tmp_path, caplog,
                                                                           dashboard_ids):
    async def run_day(**kw):
        raise AssertionError("must not connect with the dashboard's client id")
    m = cap.InProcessCapture(tmp_path, run_day=run_day)
    with caplog.at_level("ERROR"):
        await m.restart(rs.RecordSettings(connection="separate", host="127.0.0.1", port=7497,
                                          client_id=1))
    assert not m.running
    assert "client id" in caplog.text
