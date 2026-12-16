"""Standalone capture: idles while the dashboard records, takes over when it stops."""
import asyncio
import gzip
import json
import os
import time
from datetime import datetime, timedelta

import pytest

from spx_trade_desk.market import capture as cap
from spx_trade_desk.market import chain_recorder as rec_mod
from spx_trade_desk.market.chain_recorder import ChainRecorder
from spx_trade_desk.market.gex import OptionData
from spx_trade_desk.market.hours import ET
from spx_trade_desk.market.quote_book import QuoteBook


@pytest.fixture(autouse=True)
def full_day(monkeypatch, tmp_path):
    monkeypatch.setattr(rec_mod, "is_short_trading_day", lambda d=None: False)
    monkeypatch.setattr(cap, "update_spx_es_prices", _noop)
    # the after-close claim marker defaults to the chain library: keep it in tmp_path
    monkeypatch.setattr(cap, "CHAIN_LIBRARY_DIR", tmp_path / "library")


async def _noop(*a, **k):
    return None


class FakeClock:
    """ET wall clock + epoch + monotonic that only move when ``sleep`` is awaited."""

    def __init__(self, start: datetime):
        self.t = start

    def now(self):
        return self.t

    def epoch(self):
        return self.t.timestamp()

    def mono(self):
        return self.t.timestamp()

    async def sleep(self, s):
        self.t += timedelta(seconds=s)


def _state(app_state):
    st = app_state
    st.expiration, st.spx_price, st.strikes = "20261005", 7700.0, [7700.0]
    st.quote_book = QuoteBook()
    return st


async def _fetch(*a, **k):
    return [OptionData(7700.0, "P", bid=1.0)]


def test_heartbeat_fresh(tmp_path):
    hb = tmp_path / ".heartbeat-dashboard"
    assert not cap.heartbeat_fresh(hb, time.time())          # missing file
    hb.touch()
    assert cap.heartbeat_fresh(hb, time.time())
    assert not cap.heartbeat_fresh(hb, time.time() + 181)


def test_standalone_heartbeat_is_separate(tmp_path):
    assert ChainRecorder(tmp_path, source="standalone").heartbeat != tmp_path / ".heartbeat-dashboard"


@pytest.mark.asyncio
async def test_capture_records_on_schedule_and_stops_at_close(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 15, 50, tzinfo=ET))
    rec = ChainRecorder(tmp_path, source="standalone")
    n = await cap.capture_session(None, _state(app_state), rec, tmp_path / ".heartbeat-dashboard",
                                  clock=clock.now, epoch=clock.epoch, mono=clock.mono,
                                  sleep=clock.sleep, fetch=_fetch)
    assert n == 10                                  # 15:50 .. 15:59 at 60 s
    assert clock.t.time() >= datetime(2026, 10, 5, 16, 0).time()


@pytest.mark.asyncio
async def test_capture_idles_while_dashboard_heartbeat_is_fresh(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 15, 57, tzinfo=ET))
    hb = tmp_path / ".heartbeat-dashboard"
    hb.touch()
    os.utime(hb, (clock.epoch() + 10_000, clock.epoch() + 10_000))   # stays fresh all session
    rec = ChainRecorder(tmp_path, source="standalone")
    n = await cap.capture_session(None, _state(app_state), rec, hb, clock=clock.now,
                                  epoch=clock.epoch, mono=clock.mono, sleep=clock.sleep,
                                  fetch=_fetch)
    assert n == 0


@pytest.mark.asyncio
async def test_capture_takes_over_when_dashboard_heartbeat_goes_stale(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 15, 50, tzinfo=ET))
    hb = tmp_path / ".heartbeat-dashboard"
    hb.touch()
    os.utime(hb, (clock.epoch(), clock.epoch()))     # dashboard's last write: 15:50
    rec = ChainRecorder(tmp_path, source="standalone")
    n = await cap.capture_session(None, _state(app_state), rec, hb, clock=clock.now,
                                  epoch=clock.epoch, mono=clock.mono, sleep=clock.sleep,
                                  fetch=_fetch)
    # idle until the heartbeat is 180 s old (15:53, next check 15:53/15:54), then 60 s cadence
    assert 6 <= n <= 7


def _records(root, day="20261005"):
    with gzip.open(root / f"{day}.jsonl.gz", "rt", encoding="utf-8") as f:
        return [json.loads(line) for line in f]


@pytest.mark.asyncio
async def test_capture_survives_one_failed_sweep(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 15, 50, tzinfo=ET))
    calls = {"n": 0}

    async def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("pacing violation")
        return [OptionData(7700.0, "P", bid=1.0)]

    rec = ChainRecorder(tmp_path, source="standalone")
    n = await cap.capture_session(None, _state(app_state), rec, tmp_path / ".heartbeat-dashboard",
                                  clock=clock.now, epoch=clock.epoch, mono=clock.mono,
                                  sleep=clock.sleep, fetch=flaky)
    assert n > 0


@pytest.mark.asyncio
async def test_capture_gives_up_after_five_consecutive_failures(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 15, 50, tzinfo=ET))
    calls = {"n": 0}

    async def broken(*a, **k):
        calls["n"] += 1
        raise RuntimeError("no data")

    rec = ChainRecorder(tmp_path, source="standalone")
    n = await cap.capture_session(None, _state(app_state), rec, tmp_path / ".heartbeat-dashboard",
                                  clock=clock.now, epoch=clock.epoch, mono=clock.mono,
                                  sleep=clock.sleep, fetch=broken)
    assert n == 0
    assert calls["n"] == 5
    assert clock.t.time() < datetime(2026, 10, 5, 16, 0).time()      # returned early
    # failed sweeps wait a record interval (60 s here) before the next attempt
    assert clock.t >= datetime(2026, 10, 5, 15, 54, tzinfo=ET)


@pytest.mark.asyncio
async def test_a_failed_sweep_is_not_retried_before_the_record_interval(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 15, 50, tzinfo=ET))
    stamps = []

    async def broken(*a, **k):
        stamps.append(clock.t)
        raise RuntimeError("pacing violation")

    rec = ChainRecorder(tmp_path, source="standalone")
    await cap.capture_session(None, _state(app_state), rec, tmp_path / ".heartbeat-dashboard",
                              clock=clock.now, epoch=clock.epoch, mono=clock.mono,
                              sleep=clock.sleep, fetch=broken)
    gaps = [(b - a).total_seconds() for a, b in zip(stamps, stamps[1:])]
    assert gaps and all(g >= 60 for g in gaps)


@pytest.mark.asyncio
async def test_the_failure_count_resets_after_an_idle_spell(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 15, 20, tzinfo=ET))
    hb = tmp_path / ".heartbeat-dashboard"
    calls = {"n": 0}

    async def flaky(*a, **k):
        calls["n"] += 1
        if calls["n"] == 4:                       # dashboard comes back for ~3 minutes
            hb.touch()
            os.utime(hb, (clock.epoch() + 100, clock.epoch() + 100))
        if calls["n"] <= 8:
            raise RuntimeError("pacing violation")
        return [OptionData(7700.0, "P", bid=1.0)]

    rec = ChainRecorder(tmp_path, source="standalone")
    n = await cap.capture_session(None, _state(app_state), rec, hb, clock=clock.now,
                                  epoch=clock.epoch, mono=clock.mono, sleep=clock.sleep,
                                  fetch=flaky)
    assert calls["n"] > 8 and n > 0               # 4 + 4 failures are not 5 in a row


@pytest.mark.asyncio
async def test_capture_returns_to_idle_when_dashboard_heartbeat_returns(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 15, 40, tzinfo=ET))
    hb = tmp_path / ".heartbeat-dashboard"
    handover = datetime(2026, 10, 5, 15, 50, tzinfo=ET)
    sleep_calls = {"fresh": False}

    async def sleep(s):
        await clock.sleep(s)
        if clock.t >= handover and not sleep_calls["fresh"]:
            sleep_calls["fresh"] = True
            hb.touch()
            os.utime(hb, (clock.epoch() + 10_000, clock.epoch() + 10_000))

    rec = ChainRecorder(tmp_path, source="standalone")
    n = await cap.capture_session(None, _state(app_state), rec, hb, clock=clock.now,
                                  epoch=clock.epoch, mono=clock.mono, sleep=sleep, fetch=_fetch)
    stamps = [datetime.fromisoformat(r["ts"]) for r in _records(tmp_path)]
    assert n == len(stamps) > 0
    assert sum(1 for ts in stamps if ts > handover) <= 1      # at most one in-flight


@pytest.mark.asyncio
async def test_capture_records_are_tagged_standalone(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 15, 57, tzinfo=ET))
    rec = ChainRecorder(tmp_path, source="standalone")
    n = await cap.capture_session(None, _state(app_state), rec, tmp_path / ".heartbeat-dashboard",
                                  clock=clock.now, epoch=clock.epoch, mono=clock.mono,
                                  sleep=clock.sleep, fetch=_fetch)
    records = _records(tmp_path)
    assert n == len(records) > 0
    assert {r["source"] for r in records} == {"standalone"}


@pytest.mark.asyncio
async def test_capture_waits_for_a_price_before_sweeping(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 15, 58, tzinfo=ET))
    st = _state(app_state)
    st.spx_price = 0.0
    calls = {"n": 0}

    async def fetch(*a, **k):
        calls["n"] += 1
        return [OptionData(7700.0, "P", bid=1.0)]

    rec = ChainRecorder(tmp_path, source="standalone")
    n = await cap.capture_session(None, st, rec, tmp_path / ".heartbeat-dashboard",
                                  clock=clock.now, epoch=clock.epoch, mono=clock.mono,
                                  sleep=clock.sleep, fetch=fetch)
    assert n == 0 and calls["n"] == 0


@pytest.mark.asyncio
async def test_capture_backs_off_when_a_sweep_records_nothing(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 15, 50, tzinfo=ET))
    calls = {"n": 0}

    async def empty(*a, **k):
        calls["n"] += 1
        return []                       # empty book -> maybe_record returns False

    rec = ChainRecorder(tmp_path, source="standalone")
    n = await cap.capture_session(None, _state(app_state), rec, tmp_path / ".heartbeat-dashboard",
                                  clock=clock.now, epoch=clock.epoch, mono=clock.mono,
                                  sleep=clock.sleep, fetch=empty)
    assert n == 0
    assert calls["n"] <= 10             # one sweep per 60 s interval, not one per 5 s step


def test_rebuild_pricing_library_runs_the_builder(monkeypatch):
    from spx_trade_desk.sim import library
    calls = []
    monkeypatch.setattr(library, "build_and_write", lambda *a, **k: calls.append(1) or {"days": 3})
    cap.rebuild_pricing_library()
    assert calls == [1]


def test_rebuild_pricing_library_never_raises(monkeypatch, caplog):
    from spx_trade_desk.sim import library

    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(library, "build_and_write", boom)
    with caplog.at_level("WARNING"):
        cap.rebuild_pricing_library()
    assert "Pricing library rebuild failed" in caplog.text


# ---- connection, heartbeat-before-connect and the after-close step (Task 11) -----------

class FakeConnect:
    """Records every connect with the fake clock's time; never talks to IB."""

    def __init__(self, clock, error=None):
        self.clock, self.error, self.calls = clock, error, []

    async def __call__(self, ib, state, host=None, port=None, client_id=None):
        self.calls.append({"t": clock_time(self.clock), "host": host, "port": port,
                           "client_id": client_id})
        if self.error is not None:
            raise self.error
        state.connected = True


def clock_time(clock):
    return clock.t


class FakeIB:
    def __init__(self):
        self.connected = False
        self.disconnects = 0

    def disconnect(self):
        self.disconnects += 1


def _fresh_forever(hb, clock):
    hb.touch()
    os.utime(hb, (clock.epoch() + 100_000, clock.epoch() + 100_000))


@pytest.mark.asyncio
async def test_capture_checks_heartbeat_before_connect(tmp_path, monkeypatch):
    clock = FakeClock(datetime(2026, 10, 5, 15, 50, tzinfo=ET))
    hb = tmp_path / ".heartbeat-dashboard"
    _fresh_forever(hb, clock)
    connect = FakeConnect(clock)
    out = await cap.run_capture_day(
        host="127.0.0.1", port=7497, client_id=97, recorder=ChainRecorder(tmp_path, "standalone"),
        defer_to=hb, after_close_if_deferred=False, make_client=FakeIB, connect=connect,
        clock=clock.now, epoch=clock.epoch, mono=clock.mono, sleep=clock.sleep)
    assert out is None and connect.calls == []       # the dashboard covered the whole session


@pytest.mark.asyncio
async def test_capture_connects_only_after_the_close_when_it_must_refresh(tmp_path, monkeypatch):
    clock = FakeClock(datetime(2026, 10, 5, 15, 50, tzinfo=ET))
    hb = tmp_path / ".heartbeat-dashboard"
    _fresh_forever(hb, clock)
    connect = FakeConnect(clock)
    steps = []

    async def after_close(ib, day, **kw):
        steps.append(day)
    monkeypatch.setattr(cap, "after_close", after_close)

    async def no_session(*a, **k):
        raise AssertionError("the dashboard recorded today: no capture")
    monkeypatch.setattr(cap, "_record_session", no_session)
    ib = FakeIB()
    await cap.run_capture_day(
        host="127.0.0.1", port=7497, client_id=97, recorder=ChainRecorder(tmp_path, "standalone"),
        defer_to=hb, after_close_if_deferred=True, make_client=lambda: ib, connect=connect,
        clock=clock.now, epoch=clock.epoch, mono=clock.mono, sleep=clock.sleep)
    assert [c["t"].time() >= datetime(2026, 10, 5, 16, 0).time() for c in connect.calls] == [True]
    assert steps == [datetime(2026, 10, 5).date()] and ib.disconnects == 1


@pytest.mark.asyncio
async def test_capture_connects_to_the_given_endpoint_when_its_turn_comes(tmp_path, monkeypatch):
    clock = FakeClock(datetime(2026, 10, 5, 15, 50, tzinfo=ET))
    connect = FakeConnect(clock, error=ConnectionError("refused"))
    with pytest.raises(ConnectionError):
        await cap.run_capture_day(
            host="10.1.2.3", port=4102, client_id=321,
            recorder=ChainRecorder(tmp_path, "standalone"), defer_to=tmp_path / ".hb-missing",
            make_client=FakeIB, connect=connect, clock=clock.now, epoch=clock.epoch,
            mono=clock.mono, sleep=clock.sleep)
    assert [(c["host"], c["port"], c["client_id"]) for c in connect.calls] == [
        ("10.1.2.3", 4102, 321)]


@pytest.mark.asyncio
async def test_capture_skips_a_day_without_a_session(tmp_path):
    clock = FakeClock(datetime(2026, 10, 4, 10, 0, tzinfo=ET))       # Sunday
    connect = FakeConnect(clock)
    out = await cap.run_capture_day(
        host="127.0.0.1", port=7497, client_id=97, recorder=ChainRecorder(tmp_path, "standalone"),
        defer_to=None, make_client=FakeIB, connect=connect, clock=clock.now, epoch=clock.epoch,
        mono=clock.mono, sleep=clock.sleep)
    assert out is None and connect.calls == []


@pytest.mark.asyncio
async def test_capture_runs_history_refresh_after_close(monkeypatch):
    from spx_trade_desk.sim import history_fetch, library
    clock = FakeClock(datetime(2026, 10, 5, 16, 0, 5, tzinfo=ET))
    steps = []

    async def refresh(ib, since, root=None, until=None):
        steps.append(("refresh", ib, since, until, clock.t))
        return {"SPX": 1, "VIX1D": 1, "VIX": 1}
    monkeypatch.setattr(history_fetch, "refresh", refresh)
    monkeypatch.setattr(library, "build_and_write",
                        lambda *a, **k: steps.append(("rebuild",)) or {"days": 1})
    ib = object()
    await cap.after_close(ib, clock.t.date(), clock=clock.now, sleep=clock.sleep)
    day = clock.t.date()
    assert [s[0] for s in steps] == ["refresh", "rebuild"]
    assert steps[0][1:4] == (ib, day, day)
    assert steps[0][4] >= datetime(2026, 10, 5, 16, 15, tzinfo=ET)    # bars settled first


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["raises", "refused"])
async def test_a_failed_history_refresh_never_stops_the_rebuild(monkeypatch, caplog, outcome):
    from spx_trade_desk.sim import history_fetch, library
    clock = FakeClock(datetime(2026, 10, 5, 16, 30, tzinfo=ET))
    steps = []

    async def refresh(ib, since, root=None, until=None):
        steps.append("refresh")
        if outcome == "raises":
            raise ConnectionError("socket closed")
        return {"SPX": 0, "error": "IB error 10197: refresh stopped"}
    monkeypatch.setattr(history_fetch, "refresh", refresh)
    monkeypatch.setattr(library, "build_and_write",
                        lambda *a, **k: steps.append("rebuild") or {"days": 1})
    with caplog.at_level("WARNING"):
        await cap.after_close(object(), clock.t.date(), clock=clock.now, sleep=clock.sleep)
    assert steps == ["refresh", "rebuild"]
    assert "History refresh after the close" in caplog.text


@pytest.mark.asyncio
async def test_separate_capture_defers_to_nobody_and_keeps_the_heartbeat_fresh(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 15, 57, tzinfo=ET))
    hb = tmp_path / ".heartbeat-dashboard"
    rec = ChainRecorder(tmp_path, source="separate", heartbeat=hb)
    ticks = []

    def on_data():
        ticks.append(clock.t)
        rec.touch_heartbeat()

    n = await cap.capture_session(None, _state(app_state), rec, None, clock=clock.now,
                                  epoch=clock.epoch, mono=clock.mono, sleep=clock.sleep,
                                  fetch=_fetch, on_data=on_data)
    assert n == 3 and {r["source"] for r in _records(tmp_path)} == {"separate"}
    assert len(ticks) == 3 and hb.exists()
    assert not (tmp_path / ".heartbeat-separate").exists()


@pytest.mark.asyncio
async def test_main_does_nothing_when_recording_is_off(monkeypatch):
    from spx_trade_desk.market import record_settings as rs
    monkeypatch.setattr(rs, "load_settings", lambda: rs.RecordSettings(enabled=False))

    async def boom(**kw):
        raise AssertionError("must not run")
    monkeypatch.setattr(cap, "run_capture_day", boom)
    await cap.main()


@pytest.mark.asyncio
@pytest.mark.parametrize("mode,refresh_if_deferred", [("dashboard", True), ("separate", False)])
async def test_main_uses_the_recorder_endpoint_and_the_capture_client_id(monkeypatch, mode,
                                                                          refresh_if_deferred):
    from spx_trade_desk.market import record_settings as rs
    monkeypatch.setattr(rs, "load_settings", lambda: rs.RecordSettings(
        connection=mode, host="10.1.2.3", port=4102, client_id=321))
    monkeypatch.setattr(cap, "IB_HOST", "127.0.0.1")
    monkeypatch.setattr(cap, "IB_PORT", 7497)
    seen = {}

    async def run_day(**kw):
        seen.update(kw)
    monkeypatch.setattr(cap, "run_capture_day", run_day)
    await cap.main()
    expected = ("127.0.0.1", 7497) if mode == "dashboard" else ("10.1.2.3", 4102)
    assert (seen["host"], seen["port"]) == expected
    assert seen["client_id"] == cap.CAPTURE_CLIENT_ID
    assert seen["recorder"].source == "standalone"
    assert seen["defer_to"].name == ".heartbeat-dashboard"
    assert seen["after_close_if_deferred"] is refresh_if_deferred


# ---- fix round 1: heartbeat claim, data-only touches, early-stop reconnect ---------------

@pytest.mark.asyncio
@pytest.mark.parametrize("price,fetched", [(0.0, [OptionData(7700.0, "P", bid=1.0)]),
                                           (7700.0, [])])
async def test_on_data_never_fires_without_data(tmp_path, app_state, price, fetched):
    """No SPX price on the login, or sweeps that return nothing: no liveness touch."""
    clock = FakeClock(datetime(2026, 10, 5, 15, 50, tzinfo=ET))
    st = _state(app_state)
    st.spx_price = price
    touched = []

    async def fetch(*a, **k):
        return list(fetched)

    await cap.capture_session(None, st, ChainRecorder(tmp_path, "separate"), None,
                              clock=clock.now, epoch=clock.epoch, mono=clock.mono,
                              sleep=clock.sleep, fetch=fetch, on_data=lambda: touched.append(1))
    assert touched == []


@pytest.mark.asyncio
async def test_pre_window_tick_runs_only_before_0931(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 9, 29, tzinfo=ET))
    ticks = []

    async def sleep(s):
        await clock.sleep(s)
        if clock.t >= datetime(2026, 10, 5, 9, 40, tzinfo=ET):
            clock.t = datetime(2026, 10, 5, 16, 0, tzinfo=ET)        # end the session

    await cap.capture_session(None, _state(app_state), ChainRecorder(tmp_path, "separate"),
                              None, clock=clock.now, epoch=clock.epoch, mono=clock.mono,
                              sleep=sleep, fetch=_fetch,
                              pre_window_tick=lambda: ticks.append(clock.t))
    assert ticks and all(t.time() < datetime(2026, 10, 5, 9, 31).time() for t in ticks)


@pytest.mark.asyncio
async def test_standalone_waits_a_grace_so_a_claim_at_0920_wins(tmp_path):
    """Both start at 09:20:00 with a stale heartbeat; the in-process claim lands a second
    later. The standalone (separate mode) never connects."""
    clock = FakeClock(datetime(2026, 10, 5, 9, 20, tzinfo=ET))
    hb = tmp_path / ".heartbeat-dashboard"
    hb.touch()
    os.utime(hb, (clock.epoch() - 86_400, clock.epoch() - 86_400))     # yesterday's close
    checks = []

    async def sleep(s):
        checks.append((clock.t, s))
        await clock.sleep(s)
        if clock.t <= datetime(2026, 10, 5, 9, 21, tzinfo=ET):        # the claim lands
            _fresh_forever(hb, clock)

    connect = FakeConnect(clock)
    out = await cap.run_capture_day(
        host="10.1.2.3", port=4102, client_id=97, recorder=ChainRecorder(tmp_path, "standalone"),
        defer_to=hb, after_close_if_deferred=False, make_client=FakeIB, connect=connect,
        clock=clock.now, epoch=clock.epoch, mono=clock.mono, sleep=sleep)
    assert out is None and connect.calls == []
    assert checks[0] == (datetime(2026, 10, 5, 9, 20, tzinfo=ET), cap.TAKEOVER_GRACE_S)


@pytest.mark.asyncio
@pytest.mark.parametrize("deferred_flag,runs", [(False, True), (True, True)])
async def test_a_connected_standalone_reaches_the_after_close_step_and_the_claim_decides(
        tmp_path, monkeypatch, deferred_flag, runs):
    clock = FakeClock(datetime(2026, 10, 5, 9, 20, tzinfo=ET))
    steps = []

    async def record_session(*a, **k):
        clock.t = datetime(2026, 10, 5, 16, 0, tzinfo=ET)           # idled all day
        return 0
    monkeypatch.setattr(cap, "_record_session", record_session)

    async def after_close(ib, day, **kw):
        steps.append(day)
    monkeypatch.setattr(cap, "after_close", after_close)
    await cap.run_capture_day(
        host="10.1.2.3", port=4102, client_id=97, recorder=ChainRecorder(tmp_path, "standalone"),
        defer_to=tmp_path / ".hb-missing", after_close_if_deferred=deferred_flag,
        make_client=FakeIB, connect=FakeConnect(clock), clock=clock.now, epoch=clock.epoch,
        mono=clock.mono, sleep=clock.sleep)
    assert bool(steps) is runs


@pytest.mark.asyncio
async def test_early_stop_returns_without_the_after_close_step_when_asked(tmp_path, monkeypatch):
    clock = FakeClock(datetime(2026, 10, 5, 10, 0, tzinfo=ET))
    steps = []

    async def record_session(*a, **k):
        clock.t = datetime(2026, 10, 5, 10, 5, tzinfo=ET)          # gave up after failures
        return 2
    monkeypatch.setattr(cap, "_record_session", record_session)

    async def after_close(ib, day, **kw):
        steps.append(day)
    monkeypatch.setattr(cap, "after_close", after_close)
    ib = FakeIB()
    n = await cap.run_capture_day(
        host="10.1.2.3", port=4102, client_id=321, recorder=ChainRecorder(tmp_path, "separate"),
        defer_to=None, after_close_on_early_stop=False, make_client=lambda: ib,
        connect=FakeConnect(clock), clock=clock.now, epoch=clock.epoch, mono=clock.mono,
        sleep=clock.sleep)
    assert n == 2 and steps == [] and ib.disconnects == 1


# ---- fix round 2: single-owner after-close step, failed sweeps keep the heartbeat ---------

def _counting_steps(monkeypatch, refresh_error=None):
    from spx_trade_desk.sim import history_fetch, library
    steps = []

    async def refresh(ib, since, root=None, until=None):
        steps.append("refresh")
        await asyncio.sleep(0)                  # let a contender interleave
        if refresh_error is not None:
            raise refresh_error
        return {"SPX": 1}
    monkeypatch.setattr(history_fetch, "refresh", refresh)
    monkeypatch.setattr(library, "build_and_write",
                        lambda *a, **k: steps.append("rebuild") or {"days": 1})
    return steps


@pytest.mark.asyncio
async def test_two_contenders_run_the_after_close_step_exactly_once(tmp_path, monkeypatch):
    steps = _counting_steps(monkeypatch)
    now = lambda: datetime(2026, 10, 5, 16, 20, tzinfo=ET)
    ran = await asyncio.gather(
        cap.after_close(object(), now().date(), clock=now, root=tmp_path),
        cap.after_close(object(), now().date(), clock=now, root=tmp_path))
    assert sorted(ran) == [False, True]
    assert steps == ["refresh", "rebuild"]
    assert "pid=" in (tmp_path / ".after-close-20261005").read_text(encoding="utf-8")


@pytest.mark.asyncio
async def test_a_failed_after_close_step_keeps_its_claim(tmp_path, monkeypatch):
    steps = _counting_steps(monkeypatch, refresh_error=ConnectionError("socket closed"))
    now = lambda: datetime(2026, 10, 5, 16, 20, tzinfo=ET)
    assert await cap.after_close(object(), now().date(), clock=now, root=tmp_path) is True
    assert await cap.after_close(object(), now().date(), clock=now, root=tmp_path) is False
    assert steps == ["refresh", "rebuild"]                    # not retried


def test_the_claim_is_per_day(tmp_path):
    assert cap.claim_after_close(datetime(2026, 10, 5).date(), tmp_path) is True
    assert cap.claim_after_close(datetime(2026, 10, 5).date(), tmp_path) is False
    assert cap.claim_after_close(datetime(2026, 10, 6).date(), tmp_path) is True


@pytest.mark.asyncio
async def test_a_failed_slow_window_sweep_does_not_let_the_heartbeat_go_stale(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 10, 0, tzinfo=ET))
    touches = []

    class Rec(ChainRecorder):
        def touch_heartbeat(self):
            touches.append(clock.t)

    rec = Rec(tmp_path, source="separate")
    calls = {"n": 0}

    async def flaky(*a, **k):
        calls["n"] += 1
        await clock.sleep(20)                   # a sweep takes time
        if calls["n"] == 2:
            raise RuntimeError("pacing violation")
        return [OptionData(7700.0, "P", bid=1.0)]

    async def sleep(s):
        await clock.sleep(s)
        if clock.t >= datetime(2026, 10, 5, 10, 15, tzinfo=ET):
            clock.t = datetime(2026, 10, 5, 16, 0, tzinfo=ET)

    await cap.capture_session(None, _state(app_state), rec, None, clock=clock.now,
                              epoch=clock.epoch, mono=clock.mono, sleep=sleep, fetch=flaky,
                              on_data=rec.touch_heartbeat, failed_sweep_tick=rec.touch_heartbeat)
    assert calls["n"] >= 4
    in_session = [t for t in touches if t.hour < 16]
    gaps = [(b - a).total_seconds() for a, b in zip(in_session, in_session[1:])]
    assert gaps and max(gaps) < cap.HEARTBEAT_STALE_S


@pytest.mark.asyncio
async def test_the_session_ending_failure_does_not_touch(tmp_path, app_state):
    clock = FakeClock(datetime(2026, 10, 5, 15, 50, tzinfo=ET))
    ticks = []

    async def broken(*a, **k):
        raise RuntimeError("no data")

    await cap.capture_session(None, _state(app_state), ChainRecorder(tmp_path, "separate"), None,
                              clock=clock.now, epoch=clock.epoch, mono=clock.mono,
                              sleep=clock.sleep, fetch=broken,
                              failed_sweep_tick=lambda: ticks.append(1))
    assert len(ticks) == cap.MAX_FAILURES - 1


@pytest.mark.asyncio
async def test_after_close_only_connects_and_runs_just_the_step(tmp_path, monkeypatch):
    clock = FakeClock(datetime(2026, 10, 5, 16, 1, tzinfo=ET))
    roots = []

    async def no_session(*a, **k):
        raise AssertionError("no capture in after_close_only")
    monkeypatch.setattr(cap, "_record_session", no_session)

    async def after_close(ib, day, root=None, **kw):
        roots.append(root)
    monkeypatch.setattr(cap, "after_close", after_close)
    connect, ib = FakeConnect(clock), FakeIB()
    rec = ChainRecorder(tmp_path, "separate")
    out = await cap.run_capture_day(
        host="10.1.2.3", port=4102, client_id=321, recorder=rec, after_close_only=True,
        make_client=lambda: ib, connect=connect, clock=clock.now, epoch=clock.epoch,
        mono=clock.mono, sleep=clock.sleep)
    assert out is None and len(connect.calls) == 1 and ib.disconnects == 1
    assert roots == [rec.root]


# ---- final review: a dead socket never owns the day's after-close step -----------------

@pytest.mark.asyncio
async def test_a_disconnected_client_does_not_claim_the_after_close_step(tmp_path, monkeypatch):
    from types import SimpleNamespace
    steps = _counting_steps(monkeypatch)
    now = lambda: datetime(2026, 10, 5, 16, 20, tzinfo=ET)
    dead = SimpleNamespace(connected=False)
    assert await cap.after_close(dead, now().date(), clock=now, root=tmp_path) is False
    assert steps == [] and not (tmp_path / ".after-close-20261005").exists()
    live = SimpleNamespace(connected=True)                  # another recorder still can
    assert await cap.after_close(live, now().date(), clock=now, root=tmp_path) is True
    assert steps == ["refresh", "rebuild"]
