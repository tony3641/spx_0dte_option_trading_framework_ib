"""Strategy Lab draft routes: CRUD, copy, and the safe promote path (invented data only)."""
import json

import pytest
from fastapi.testclient import TestClient

from spx_trade_desk import resources, server
from spx_trade_desk.strategy import store
from spx_trade_desk.strategy.models import Strategy


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setattr("spx_trade_desk.resources.LAB_DRAFTS_PATH", tmp_path / "lab_drafts.json")
    monkeypatch.setattr("spx_trade_desk.resources.LAB_RUNS_DIR", tmp_path / "lab_runs")
    monkeypatch.setattr(store, "STRATEGIES_PATH", tmp_path / "strategies.json")
    monkeypatch.setattr(server.state, "strategies", {})
    monkeypatch.setattr(server.state, "account_summary", {})
    return TestClient(server.app)


def _strat(name="MyStrategy", **kw):
    return Strategy(name=name, direction="bull_put", conditions=[], **kw).to_dict()


def _names(client):
    return {d["name"] for d in client.get("/api/lab/drafts").json()["drafts"]}


def test_draft_crud(client):
    assert client.get("/api/lab/drafts").json() == {"drafts": []}
    r = client.put("/api/lab/drafts/MyStrategy", json=_strat())
    assert r.status_code == 200
    d = client.get("/api/lab/drafts").json()["drafts"][0]
    assert d["name"] == "MyStrategy" and d["strategy"]["name"] == "MyStrategy"
    assert d["parent_name"] == "" and d["promoted"] is None and len(d["hash"]) == 64
    created = d["created"]
    bad = _strat(); bad["direction"] = "sideways"
    r = client.put("/api/lab/drafts/MyStrategy", json=bad)
    assert r.status_code == 400 and "direction" in r.json()["detail"]
    changed = _strat(); changed["budget"] = 500
    assert client.put("/api/lab/drafts/MyStrategy", json=changed).status_code == 200
    d2 = client.get("/api/lab/drafts").json()["drafts"][0]
    assert d2["created"] == created and d2["hash"] != d["hash"]
    assert client.delete("/api/lab/drafts/MyStrategy").status_code == 200
    assert _names(client) == set()


def test_copy_new_and_delete(client):
    server.state.strategies["Live1"] = Strategy.from_dict(_strat("Live1", armed=True))
    r = client.post("/api/lab/drafts/copy", json={"live_name": "Live1"})
    assert r.status_code == 200
    d = [x for x in client.get("/api/lab/drafts").json()["drafts"] if x["name"] == "Live1"][0]
    assert d["source"] == "Live1" and d["strategy"]["armed"] is False
    assert client.post("/api/lab/drafts/copy", json={"live_name": "Nope"}).status_code == 404
    assert client.post("/api/lab/drafts/new", json={}).status_code == 200
    assert client.post("/api/lab/drafts/new", json={"name": "Blank"}).status_code == 200
    assert {"Live1", "New 2", "Blank"} <= _names(client) or {"Live1", "Blank"} <= _names(client)
    client.delete("/api/lab/drafts/Blank")
    assert "Blank" not in _names(client)


def test_new_draft_refuses_an_existing_name(client):
    client.put("/api/lab/drafts/MyStrategy", json=_strat())
    before = client.get("/api/lab/drafts").json()["drafts"]
    r = client.post("/api/lab/drafts/new", json={"name": "MyStrategy"})
    assert r.status_code == 409
    assert "MyStrategy" in r.json()["detail"] and "already exists" in r.json()["detail"]
    assert client.get("/api/lab/drafts").json()["drafts"] == before   # untouched
    r = client.post("/api/lab/drafts/new", json={"name": ["x"]})
    assert r.status_code == 400 and "name" in r.json()["detail"]
    # The normal UI flow (no name) still generates a fresh name.
    assert client.post("/api/lab/drafts/new", json={}).status_code == 200


@pytest.mark.parametrize("body", [
    {"on_clash": "rename", "new_name": 123},
    {"on_clash": "rename", "new_name": ["x"]},
    {"new_name": {"x": 1}},
])
def test_promote_non_string_new_name_is_400(client, body):
    client.put("/api/lab/drafts/MyStrategy", json=_strat())
    r = client.post("/api/lab/drafts/MyStrategy/promote", json=body)
    assert r.status_code == 400 and "new_name" in r.json()["detail"]
    assert "MyStrategy" not in server.state.strategies


@pytest.mark.parametrize("bad", [["MyStrategy"], {"name": "MyStrategy"}, 5, None])
def test_copy_non_string_live_name_is_400(client, bad):
    r = client.post("/api/lab/drafts/copy", json={"live_name": bad})
    assert r.status_code == 400 and "live_name" in r.json()["detail"]
    assert _names(client) == set()


def test_promote_writes_live_disarmed_and_updates_state(client):
    s = _strat(); s["armed"] = True; s["auto_execute"] = True
    client.put("/api/lab/drafts/MyStrategy", json=s)
    r = client.post("/api/lab/drafts/MyStrategy/promote", json={})
    assert r.status_code == 200 and r.json() == {"promoted": ["MyStrategy"]}
    assert "MyStrategy" in store.load_strategies(None)
    live = server.state.strategies["MyStrategy"]
    assert live.armed is False and live.auto_execute is False
    d = client.get("/api/lab/drafts").json()["drafts"][0]
    assert d["promoted"] == "MyStrategy"


def test_promote_name_clash_409_then_rename_ok(client):
    server.state.strategies["MyStrategy"] = Strategy.from_dict(_strat())
    client.put("/api/lab/drafts/MyStrategy", json=_strat())
    r = client.post("/api/lab/drafts/MyStrategy/promote", json={})
    assert r.status_code == 409 and "MyStrategy" in r.json()["detail"]
    r = client.post("/api/lab/drafts/MyStrategy/promote",
                    json={"on_clash": "rename", "new_name": "MyStrategy v2"})
    assert r.status_code == 200 and r.json() == {"promoted": ["MyStrategy v2"]}
    assert "MyStrategy v2" in server.state.strategies


def test_promote_over_armed_live_409_message_names_the_strategy(client):
    server.state.strategies["MyStrategy"] = Strategy.from_dict(_strat(armed=True))
    client.put("/api/lab/drafts/MyStrategy", json=_strat())
    r = client.post("/api/lab/drafts/MyStrategy/promote", json={"on_clash": "overwrite"})
    assert r.status_code == 409
    assert "MyStrategy" in r.json()["detail"] and "armed" in r.json()["detail"]
    assert server.state.strategies["MyStrategy"].armed is True


def test_promote_budget_over_liquidity_refused(client):
    server.state.account_summary = {"ExcessLiquidity": 100.0}
    s = _strat(); s["budget"] = 5000
    client.put("/api/lab/drafts/MyStrategy", json=s)
    r = client.post("/api/lab/drafts/MyStrategy/promote", json={})
    assert r.status_code == 409 and "excess liquidity" in r.json()["detail"]
    assert "MyStrategy" not in server.state.strategies


def test_draft_never_in_state_strategies(client):
    client.put("/api/lab/drafts/MyStrategy", json=_strat())
    client.post("/api/lab/drafts/new", json={"name": "Blank"})
    assert server.state.strategies == {}


def test_same_name_draft_does_not_touch_live(client):
    live = Strategy.from_dict(_strat())
    server.state.strategies["MyStrategy"] = live
    changed = _strat(); changed["budget"] = 777
    client.put("/api/lab/drafts/MyStrategy", json=changed)
    assert server.state.strategies["MyStrategy"] is live
    assert live.budget != 777


def test_promote_broadcasts_strategy_list(client):
    from fastapi import FastAPI
    from spx_trade_desk.web import lab_routes
    sent = []

    async def fake_broadcast(msg):
        sent.append(msg)

    app = FastAPI()
    app.include_router(lab_routes.make_router(lambda: server.state, lambda: None,
                                              lambda: fake_broadcast))
    c = TestClient(app)
    c.put("/api/lab/drafts/MyStrategy", json=_strat())
    assert c.post("/api/lab/drafts/MyStrategy/promote", json={}).status_code == 200
    assert len(sent) == 1 and sent[0]["type"] == "strategy_list"
    assert "MyStrategy" in [s["name"] for s in sent[0]["data"]["strategies"]]


def _write_run(run_id="r1", created="2031-01-01T00:00:00+00:00", draft_hash=None,
               held_out_total=-250.5, held_out_dates=("2031-01-02",)):
    runs_dir = resources.LAB_RUNS_DIR
    runs_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "run_id": run_id, "kind": "replay", "created": created,
        "params": {"strategy": _strat(), "children": [], "evaluate_on": "replay"},
        "strategy_hash": draft_hash, "holdout_active": True,
        "result": {"holdout": {"active": True, "held_out_dates": list(held_out_dates)},
                   "summary_held_out": {"total": held_out_total}},
    }
    (runs_dir / f"{run_id}.json").write_text(json.dumps(record), encoding="utf-8")


def _hash(client, name="MyStrategy"):
    return [d["hash"] for d in client.get("/api/lab/drafts").json()["drafts"]
            if d["name"] == name][0]


def test_promote_check_route_unchecked_and_unknown_draft(client):
    client.put("/api/lab/drafts/MyStrategy", json=_strat())
    assert client.get("/api/lab/drafts/Nope/promote-check").status_code == 404
    check = client.get("/api/lab/drafts/MyStrategy/promote-check").json()
    assert check["status"] == "unchecked" and check["held_out_net"] is None
    assert client.post("/api/lab/drafts/MyStrategy/promote", json={}).status_code == 200


def test_promote_requires_ack_on_warn(client):
    client.put("/api/lab/drafts/MyStrategy", json=_strat())
    _write_run(draft_hash=_hash(client))
    check = client.get("/api/lab/drafts/MyStrategy/promote-check").json()
    assert check["status"] == "warn" and check["held_out_net"] == pytest.approx(-250.5)
    assert "-250.50" in check["message"]

    for body in ({}, {"acknowledged": False}, {"acknowledged": "true"},
                 {"acknowledged": 1}):
        r = client.post("/api/lab/drafts/MyStrategy/promote", json=body)
        assert r.status_code == 409, body
        assert "-250.50" in r.json()["detail"]
        assert "MyStrategy" not in server.state.strategies
        assert "MyStrategy" not in store.load_strategies(None)

    r = client.post("/api/lab/drafts/MyStrategy/promote", json={"acknowledged": True})
    assert r.status_code == 200 and r.json() == {"promoted": ["MyStrategy"]}
    assert "MyStrategy" in server.state.strategies


def test_promote_check_hashes_the_whole_family_tree(client):
    child = _strat("MyChild")
    child["parent_name"] = "MyStrategy"
    child["subsequent_triggers"] = [{"kind": "parent_exit_reason",
                                     "params": {"reason": "stop"}}]
    client.put("/api/lab/drafts/MyStrategy", json=_strat())
    client.put("/api/lab/drafts/MyChild", json=child)
    _write_run(draft_hash=_hash(client, "MyStrategy"), held_out_total=42.0)
    check = client.get("/api/lab/drafts/MyStrategy/promote-check").json()
    assert check["status"] == "ok" and check["held_out_net"] == pytest.approx(42.0)
    assert client.post("/api/lab/drafts/MyStrategy/promote", json={}).status_code == 200


def test_promote_refuses_adding_waves_while_a_trade_is_working(client, monkeypatch):
    from spx_trade_desk.strategy.engine import get_runtime
    monkeypatch.setattr(server.state, "runtime", {})
    monkeypatch.setattr(server.state, "strategy_open_positions", {})
    server.state.strategies["MyStrategy"] = Strategy.from_dict(_strat())
    get_runtime(server.state, "MyStrategy").pending = {"order_id": 501, "candidate": {}, "qty": 1}
    s = _strat()
    s["waves"] = [{"start": "13:00", "end": "13:30"}]
    s["exit_rules"] = {"stop_loss": {"multiplier": 3.0}}
    client.put("/api/lab/drafts/MyStrategy", json=s)
    r = client.post("/api/lab/drafts/MyStrategy/promote", json={"on_clash": "overwrite"})
    assert r.status_code == 409
    assert r.json()["detail"] == ("'MyStrategy': strategy MyStrategy: waves can't be added or "
                                  "removed while it has a working entry or an open spread; "
                                  "save again once it is flat")
    assert server.state.strategies["MyStrategy"].waves == []


def test_promote_refuses_a_take_profit_fraction_of_1_or_more(client):
    s = _strat()
    s["exit_rules"] = {"take_profit": {"mode": "pct_credit", "value": 50}}
    client.put("/api/lab/drafts/MyStrategy", json=s)          # a draft may hold it
    r = client.post("/api/lab/drafts/MyStrategy/promote", json={})
    assert r.status_code == 409
    assert r.json()["detail"] == ("take profit: the fraction of credit must be greater than 0 "
                                  "and less than 1 (0.5 = close at half the credit)")
    assert "MyStrategy" not in server.state.strategies
