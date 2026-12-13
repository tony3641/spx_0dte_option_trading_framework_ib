import asyncio
import json
import os
from types import SimpleNamespace

import discord
import pytest
from starlette.requests import Request

from spx_trade_desk import server
from spx_trade_desk.discord.settings import DiscordSettings, DiscordSettingsManager


def _req(host="127.0.0.1"):
    return Request({"type": "http", "client": (host, 5000)})


async def _ready():
    return True


class FakeBot:
    def __init__(self, error=None, ready_hangs=False):
        self.alert_bridge = {"bridge": True}
        self.closed = False
        self._error = error
        if ready_hangs:
            self.bot = SimpleNamespace(wait_until_ready=lambda: asyncio.Event().wait())
        else:
            self.bot = SimpleNamespace(wait_until_ready=_ready)

    async def start(self):
        if self._error is not None:
            raise self._error
        await asyncio.Event().wait()

    async def close(self):
        self.closed = True


def _manager(monkeypatch, persist_calls, bot_error=None):
    state = SimpleNamespace(alert_bridge=None, background_tasks=[])
    m = DiscordSettingsManager(
        None, state,
        bot_factory=lambda ib, st, **kw: FakeBot(bot_error),
        persist=lambda u: persist_calls.append(dict(u)))
    monkeypatch.setattr(server, "discord_manager", m)
    # Guard the .env writer: the IB settings endpoint calls server.update_env
    # directly, so route it into the same recorder — no test may touch the
    # real .env file.
    monkeypatch.setattr(server, "update_env",
                        lambda u, path=None: persist_calls.append(dict(u)))
    return m


def _run(coro):
    return asyncio.run(coro)


# ---- localhost guard -------------------------------------------------------
def test_settings_403_for_remote(monkeypatch):
    _manager(monkeypatch, [])
    for call in (
        lambda: server.get_discord_settings(_req("10.0.0.9")),
        lambda: server.post_discord_settings(server.DiscordSettingsIn(token="x"), _req("10.0.0.9")),
        lambda: server.get_ib_settings(_req("10.0.0.9")),
        lambda: server.post_ib_settings(server.IbSettingsIn(port=7497), _req("10.0.0.9")),
    ):
        with pytest.raises(server.HTTPException) as ei:
            _run(call())
        assert ei.value.status_code == 403


# ---- discord endpoints -----------------------------------------------------
def test_discord_settings_503_when_manager_none(monkeypatch, ib_state):
    # Degraded boot (IB failure leaves the manager unconstructed): the Discord
    # settings endpoints must answer 503, not crash with AttributeError; the
    # IB endpoints keep working.
    monkeypatch.setattr(server, "discord_manager", None)
    with pytest.raises(server.HTTPException) as ei:
        _run(server.get_discord_settings(_req()))
    assert ei.value.status_code == 503
    with pytest.raises(server.HTTPException) as ei:
        _run(server.post_discord_settings(server.DiscordSettingsIn(token="x"), _req()))
    assert ei.value.status_code == 503
    assert _run(server.get_ib_settings(_req())) == {"port": 7497, "connected": True}


def test_get_discord_masks_token(monkeypatch):
    calls = []
    m = _manager(monkeypatch, calls)
    m.settings = DiscordSettings(token="abcdwxyz", guild_id="1", channel_id="2",
                                 allowed_user_ids=[5], allowed_role="trader")
    m.bot = object()
    resp = _run(server.get_discord_settings(_req()))
    assert resp["token_set"] is True
    assert resp["token_hint"] == "…wxyz"
    assert resp["running"] is True
    assert "abcdwxyz" not in json.dumps(resp)


def test_get_discord_no_token(monkeypatch):
    m = _manager(monkeypatch, [])
    m.settings = DiscordSettings()
    resp = _run(server.get_discord_settings(_req()))
    assert resp["token_set"] is False
    assert resp["token_hint"] is None
    assert resp["running"] is False


def test_post_sets_token_and_persists(monkeypatch):
    calls = []
    m = _manager(monkeypatch, calls)
    resp = _run(server.post_discord_settings(server.DiscordSettingsIn(
        token="newtok", guild_id="111", channel_id="222",
        allowed_user_ids="1,2", allowed_role="trader"), _req()))
    assert resp == {"ok": True, "running": True, "persisted": True}
    assert m.settings.token == "newtok"
    assert m.settings.allowed_user_ids == [1, 2]
    assert calls[-1]["DISCORD_TOKEN"] == "newtok"


def test_post_without_token_keeps_existing(monkeypatch):
    calls = []
    m = _manager(monkeypatch, calls)
    m.settings = DiscordSettings(token="oldtok")
    _run(server.post_discord_settings(server.DiscordSettingsIn(guild_id="9"), _req()))
    assert m.settings.token == "oldtok"
    assert calls[-1]["DISCORD_TOKEN"] == "oldtok"


def test_post_empty_token_clears_and_stops(monkeypatch):
    calls = []
    m = _manager(monkeypatch, calls)
    _run(server.post_discord_settings(server.DiscordSettingsIn(token="t"), _req()))
    assert m.running is True
    resp = _run(server.post_discord_settings(server.DiscordSettingsIn(token=""), _req()))
    assert resp["running"] is False
    assert m.running is False
    assert calls[-1]["DISCORD_TOKEN"] == ""


def test_post_invalid_user_ids_400(monkeypatch):
    _manager(monkeypatch, [])
    with pytest.raises(server.HTTPException) as ei:
        _run(server.post_discord_settings(
            server.DiscordSettingsIn(token="t", allowed_user_ids="abc"), _req()))
    assert ei.value.status_code == 400


def test_post_non_numeric_guild_id_400(monkeypatch):
    calls = []
    _manager(monkeypatch, calls)
    with pytest.raises(server.HTTPException) as ei:
        _run(server.post_discord_settings(
            server.DiscordSettingsIn(token="t", guild_id="abc"), _req()))
    assert ei.value.status_code == 400
    assert "Guild ID" in ei.value.detail
    assert calls == []                       # rejected before any apply/persist


def test_post_non_numeric_channel_id_400(monkeypatch):
    calls = []
    _manager(monkeypatch, calls)
    with pytest.raises(server.HTTPException) as ei:
        _run(server.post_discord_settings(
            server.DiscordSettingsIn(token="t", channel_id="abc"), _req()))
    assert ei.value.status_code == 400
    assert "Channel ID" in ei.value.detail
    assert calls == []


def test_post_empty_ids_still_allowed(monkeypatch):
    # Empty guild/channel means cleared and must stay legal.
    m = _manager(monkeypatch, [])
    resp = _run(server.post_discord_settings(
        server.DiscordSettingsIn(token="t"), _req()))
    assert resp["ok"] is True
    assert m.settings.guild_id == ""
    assert m.settings.channel_id == ""


def test_post_bad_token_400_no_persist_old_kept(monkeypatch):
    calls = []
    state = SimpleNamespace(alert_bridge=None, background_tasks=[])
    m = DiscordSettingsManager(
        None, state,
        bot_factory=lambda ib, st, **kw: FakeBot(discord.LoginFailure()),
        persist=lambda u: calls.append(dict(u)))
    monkeypatch.setattr(server, "discord_manager", m)
    monkeypatch.setattr(server, "update_env",
                        lambda u, path=None: calls.append(dict(u)))
    initial_token = m.settings.token
    with pytest.raises(server.HTTPException) as ei:
        _run(server.post_discord_settings(server.DiscordSettingsIn(token="bad"), _req()))
    assert ei.value.status_code == 400
    assert "rejected" in ei.value.detail
    assert calls == []
    assert m.settings.token == initial_token   # unchanged


# ---- ib endpoints ----------------------------------------------------------
@pytest.fixture
def ib_state(monkeypatch):
    st = SimpleNamespace(ib_port=7497, connected=True)
    monkeypatch.setattr(server, "state", st)
    return st


def test_get_ib_settings(monkeypatch, ib_state):
    _manager(monkeypatch, [])
    assert _run(server.get_ib_settings(_req())) == {"port": 7497, "connected": True}


def test_post_ib_persists_port(monkeypatch, ib_state):
    calls = []
    _manager(monkeypatch, calls)
    reconnected = []

    async def fake_reconnect(port):
        reconnected.append(port)

    monkeypatch.setattr(server, "reconnect_ib_on", fake_reconnect)
    resp = _run(server.post_ib_settings(server.IbSettingsIn(port=4002), _req()))
    assert resp == {"ok": True, "port": 4002, "persisted": True}
    assert reconnected == [4002]
    assert calls[-1] == {"IB_PORT": "4002"}


def test_post_ib_invalid_port(monkeypatch, ib_state):
    _manager(monkeypatch, [])
    with pytest.raises(server.HTTPException) as ei:
        _run(server.post_ib_settings(server.IbSettingsIn(port=70000), _req()))
    assert ei.value.status_code == 400


def test_post_ib_reconnect_failure_no_persist(monkeypatch, ib_state):
    calls = []
    _manager(monkeypatch, calls)

    async def boom(port):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(server, "reconnect_ib_on", boom)
    with pytest.raises(server.HTTPException) as ei:
        _run(server.post_ib_settings(server.IbSettingsIn(port=4002), _req()))
    assert ei.value.status_code == 400
    assert all("IB_PORT" not in c for c in calls)


# ---- sim endpoints ---------------------------------------------------------
def test_sim_settings_403_for_remote(monkeypatch):
    _manager(monkeypatch, [])
    for call in (
        lambda: server.get_sim_settings(_req("10.0.0.9")),
        lambda: server.post_sim_settings(server.SimSettingsIn(workers=2), _req("10.0.0.9")),
    ):
        with pytest.raises(server.HTTPException) as ei:
            _run(call())
        assert ei.value.status_code == 403


def test_get_sim_settings(monkeypatch):
    _manager(monkeypatch, [])
    monkeypatch.setenv("SIM_WORKERS", "3")
    resp = _run(server.get_sim_settings(_req()))
    assert resp["workers"] == 3
    assert resp["cpu_count"] >= 1


def test_post_sim_persists_and_hot_applies(monkeypatch):
    calls = []
    _manager(monkeypatch, calls)
    monkeypatch.setenv("SIM_WORKERS", "1")
    resp = _run(server.post_sim_settings(server.SimSettingsIn(workers=4), _req()))
    assert resp == {"ok": True, "workers": 4, "cpu_count": os.cpu_count() or 1,
                    "persisted": True}
    assert os.environ["SIM_WORKERS"] == "4"          # next run reads it — no restart
    assert calls[-1] == {"SIM_WORKERS": "4"}


def test_post_sim_negative_400(monkeypatch):
    calls = []
    _manager(monkeypatch, calls)
    with pytest.raises(server.HTTPException) as ei:
        _run(server.post_sim_settings(server.SimSettingsIn(workers=-1), _req()))
    assert ei.value.status_code == 400
    assert calls == []


# ---- dealer position model endpoints ---------------------------------------
@pytest.fixture
def dealer_state(monkeypatch):
    st = SimpleNamespace(dealer_model="oi_assumed")
    monkeypatch.setattr(server, "state", st)
    return st


def test_dealer_settings_403_for_remote(monkeypatch, dealer_state):
    _manager(monkeypatch, [])
    for call in (
        lambda: server.get_dealer_settings(_req("10.0.0.9")),
        lambda: server.post_dealer_settings(server.DealerSettingsIn(model="flow_blend"), _req("10.0.0.9")),
    ):
        with pytest.raises(server.HTTPException) as ei:
            _run(call())
        assert ei.value.status_code == 403
    assert dealer_state.dealer_model == "oi_assumed"


def test_get_dealer_settings(monkeypatch, dealer_state):
    _manager(monkeypatch, [])
    assert _run(server.get_dealer_settings(_req())) == {
        "model": "oi_assumed", "models": ["oi_assumed", "flow_blend"]}


def test_post_dealer_persists_and_hot_applies(monkeypatch, dealer_state):
    calls = []
    _manager(monkeypatch, calls)
    monkeypatch.setenv("DEALER_POSITION_MODEL", "oi_assumed")   # monkeypatch restores the env after the test
    resp = _run(server.post_dealer_settings(server.DealerSettingsIn(model="flow_blend"), _req()))
    assert resp == {"ok": True, "model": "flow_blend", "persisted": True}
    assert dealer_state.dealer_model == "flow_blend"             # the next publish uses it, no restart
    assert os.environ["DEALER_POSITION_MODEL"] == "flow_blend"
    assert calls[-1] == {"DEALER_POSITION_MODEL": "flow_blend"}


def test_post_dealer_unknown_model_400(monkeypatch, dealer_state):
    calls = []
    _manager(monkeypatch, calls)
    with pytest.raises(server.HTTPException) as ei:
        _run(server.post_dealer_settings(server.DealerSettingsIn(model="nonsense"), _req()))
    assert ei.value.status_code == 400
    assert dealer_state.dealer_model == "oi_assumed"
    assert calls == []


# ---- recording endpoints (Task 11) -------------------------------------------
REC_KEYS = ("RECORD_CHAINS", "RECORD_CONNECTION", "RECORD_IB_HOST", "RECORD_IB_PORT",
            "RECORD_IB_CLIENT_ID")


class FakeCapture:
    """Stands in for server.capture_manager: records restarts, never connects."""

    def __init__(self):
        self.restarts = []
        self.ib = None
        self.recorder = None
        self.running = False

    async def restart(self, s):
        self.restarts.append(s)
        self.running = s.enabled and s.connection == "separate"

    async def stop(self):
        self.running = False


@pytest.fixture
def rec_env(monkeypatch, tmp_path):
    """A tmp .env, a clean RECORD_* env (restored afterwards) and a fake capture manager."""
    from spx_trade_desk.core import env_store
    path = tmp_path / ".env"
    monkeypatch.setattr(env_store, "DOTENV_PATH", path)
    monkeypatch.setattr(server.record_settings, "CHAIN_LIBRARY_DIR", tmp_path / "library")
    for k in REC_KEYS:
        monkeypatch.setenv(k, "x")
        monkeypatch.delenv(k)
    fake = FakeCapture()
    monkeypatch.setattr(server, "capture_manager", fake)
    monkeypatch.setattr(server, "state", SimpleNamespace(ib_port=7497, connected=True))
    monkeypatch.setattr(server.chain_recorder, "active", True)
    return SimpleNamespace(path=path, capture=fake)


def _rec_body(**kw):
    body = dict(enabled=True, connection="separate", host="10.1.2.3", port=4102, client_id=321)
    body.update(kw)
    return server.RecordingSettingsIn(**body)


def test_recording_api_localhost_only(monkeypatch, rec_env):
    import subprocess
    ran = []
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: ran.append(a))
    for call in (
        lambda: server.get_recording_settings(_req("10.0.0.9")),
        lambda: server.post_recording_settings(_rec_body(), _req("10.0.0.9")),
        lambda: server.get_recording_status(_req("10.0.0.9")),
        lambda: server.get_recording_schedule(_req("10.0.0.9")),
        lambda: server.post_recording_schedule(
            server.RecordingScheduleIn(action="create"), _req("10.0.0.9")),
    ):
        with pytest.raises(server.HTTPException) as ei:
            _run(call())
        assert ei.value.status_code == 403
    assert ran == [] and rec_env.capture.restarts == [] and not rec_env.path.exists()


def test_get_recording_settings_defaults(rec_env):
    resp = _run(server.get_recording_settings(_req()))
    assert resp["enabled"] is True and resp["connection"] == "dashboard"
    assert resp["client_id"] == 98 and resp["running"] is False
    assert set(resp) == {"enabled", "connection", "host", "port", "client_id", "running"}


def test_post_recording_persists_and_restarts_the_capture(rec_env):
    resp = _run(server.post_recording_settings(_rec_body(), _req()))
    assert resp == {"ok": True, "enabled": True, "connection": "separate", "host": "10.1.2.3",
                    "port": 4102, "client_id": 321, "running": True, "persisted": True}
    assert "RECORD_CONNECTION=separate" in rec_env.path.read_text(encoding="utf-8")
    assert [s.connection for s in rec_env.capture.restarts] == ["separate"]
    assert server.chain_recorder.active is False        # no double recording
    _run(server.post_recording_settings(_rec_body(connection="dashboard"), _req()))
    assert server.chain_recorder.active is True
    _run(server.post_recording_settings(_rec_body(enabled=False, connection="dashboard"), _req()))
    assert server.chain_recorder.active is False        # RECORD_CHAINS=false disables both
    assert rec_env.capture.running is False


@pytest.mark.parametrize("bad", [dict(connection="both"), dict(port=0), dict(host=" "),
                                 dict(client_id=-1)])
def test_post_recording_invalid_400(rec_env, bad):
    with pytest.raises(server.HTTPException) as ei:
        _run(server.post_recording_settings(_rec_body(**bad), _req()))
    assert ei.value.status_code == 400
    assert rec_env.capture.restarts == [] and not rec_env.path.exists()


def test_get_recording_status_shape(rec_env):
    resp = _run(server.get_recording_status(_req()))
    assert set(resp) == {"enabled", "mode", "connected", "sweeps_today", "last_record", "dark"}
    assert resp["mode"] == "dashboard" and resp["connected"] is True


def test_post_recording_schedule_failure_returns_the_command(monkeypatch, rec_env):
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: SimpleNamespace(
        returncode=1, stdout="", stderr="ERROR: Access is denied."))
    resp = _run(server.post_recording_schedule(server.RecordingScheduleIn(action="create"),
                                               _req()))
    assert resp["ok"] is False and resp["command"].startswith("schtasks /Create")


def test_post_recording_schedule_unknown_action_400(monkeypatch, rec_env):
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda *a, **k: pytest.fail("ran schtasks"))
    with pytest.raises(server.HTTPException) as ei:
        _run(server.post_recording_schedule(server.RecordingScheduleIn(action="run"), _req()))
    assert ei.value.status_code == 400


def test_get_recording_schedule(monkeypatch, rec_env):
    import subprocess
    monkeypatch.setattr(subprocess, "run", lambda cmd, **kw: SimpleNamespace(
        returncode=0, stdout='"\\SPX chain capture","10/6/2026 6:20:00 AM","Ready"\n', stderr=""))
    assert _run(server.get_recording_schedule(_req())) == {
        "exists": True, "next_run": "10/6/2026 6:20:00 AM"}


@pytest.mark.parametrize("bad", [dict(host="10.1.2.3\nRECORD_CHAINS=false"),
                                 dict(client_id=2 ** 31)])
def test_post_recording_rejects_injection_and_out_of_range_ids(rec_env, bad):
    with pytest.raises(server.HTTPException) as ei:
        _run(server.post_recording_settings(_rec_body(**bad), _req()))
    assert ei.value.status_code == 400
    assert rec_env.capture.restarts == [] and not rec_env.path.exists()


@pytest.mark.parametrize("which", ["IB_CLIENT_ID", "CAPTURE_CLIENT_ID"])
def test_post_recording_rejects_the_dashboard_endpoints_client_ids(rec_env, monkeypatch, which):
    from spx_trade_desk.core import config
    body = _rec_body(host=config.IB_HOST, port=config.IB_PORT,
                     client_id=getattr(config, which))
    with pytest.raises(server.HTTPException) as ei:
        _run(server.post_recording_settings(body, _req()))
    assert ei.value.status_code == 400 and "client id" in ei.value.detail
    assert rec_env.capture.restarts == [] and not rec_env.path.exists()
