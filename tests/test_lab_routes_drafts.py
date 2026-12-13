"""Strategy Lab draft routes: CRUD, copy, and the safe promote path (invented data only)."""
import pytest
from fastapi.testclient import TestClient

from spx_trade_desk import server
from spx_trade_desk.strategy import store
from spx_trade_desk.strategy.models import Strategy


@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setattr("spx_trade_desk.resources.LAB_DRAFTS_PATH", tmp_path / "lab_drafts.json")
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
