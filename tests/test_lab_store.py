import pytest

from spx_trade_desk.strategy import lab_store, store
from spx_trade_desk.strategy.lab_store import (
    Draft, PromoteError, copy_from_live, delete_draft, load_drafts, new_draft, promote,
    rules_hash, save_drafts)
from spx_trade_desk.strategy.models import (
    Condition, ExitRules, StopLoss, Strategy, TriggerSpec)


def _strategy(name="MyStrategy", parent="", armed=False, auto=False, credit=3.0):
    return Strategy(
        name=name, direction="bull_put",
        conditions=[Condition(kind="credit", params={"min": credit}),
                    Condition(kind="entry_window", params={"start": "09:35", "end": "10:00"})],
        exit_rules=ExitRules(stop_loss=StopLoss(multiplier=6.0)),
        armed=armed, auto_execute=auto, parent_name=parent,
        subsequent_triggers=([TriggerSpec(kind="parent_exit_reason", params={"reason": "stop"})]
                             if parent else []))


def _live():
    return {"MyStrategy": _strategy(), "MyChild": _strategy("MyChild", parent="MyStrategy")}


def test_round_trip_and_isolation(tmp_path, monkeypatch):
    live_path = tmp_path / "strategies.json"
    monkeypatch.setattr(store, "STRATEGIES_PATH", live_path)
    drafts = {}
    copy_from_live(_live(), "MyStrategy", drafts)
    path = tmp_path / "lab_drafts.json"
    save_drafts(path, drafts)
    loaded = load_drafts(path)
    assert loaded == drafts
    assert not live_path.exists()
    assert load_drafts(tmp_path / "missing.json") == {}
    path.write_text("{not json", encoding="utf-8")
    assert load_drafts(path) == {}


def test_new_draft_defaults(tmp_path):
    drafts = {}
    d = new_draft(drafts)
    s = d.strategy
    assert s.name == "New 1" and s.direction == "bull_put" and s.conditions == []
    assert s.exit_rules.take_profit is None and s.exit_rules.stop_loss is None
    assert not s.armed and not s.auto_execute and s.run_on_fomc and s.run_on_nfp and not s.gth
    assert s.run_days == [0, 1, 2, 3, 4] and not s.short_day_enabled
    assert d.source is None and d.promoted is None and d.created
    assert new_draft(drafts).strategy.name == "New 2"
    assert new_draft(drafts, "Mine").strategy.name == "Mine"


def test_copy_from_live_names_and_children():
    live = _live()
    live["MyStrategy"].armed = True
    live["MyStrategy"].auto_execute = True
    drafts = {}
    first = copy_from_live(live, "MyStrategy", drafts)
    assert [d.strategy.name for d in first] == ["MyStrategy", "MyChild"]
    second = copy_from_live(live, "MyStrategy", drafts)
    assert [d.strategy.name for d in second] == ["MyStrategy-2", "MyChild-2"]
    assert second[1].strategy.parent_name == "MyStrategy-2"
    assert set(drafts) == {"MyStrategy", "MyChild", "MyStrategy-2", "MyChild-2"}
    for d in first + second:
        assert not d.strategy.armed and not d.strategy.auto_execute
        assert d.source == "MyStrategy"
    assert live["MyStrategy"].armed   # live object untouched


def test_promote_always_disarmed():
    drafts = {}
    d = new_draft(drafts, "MyStrategy")
    d.strategy.armed = True
    d.strategy.auto_execute = True
    out = promote(drafts, "MyStrategy", {})
    assert [(s.armed, s.auto_execute) for s in out] == [(False, False)]
    assert d.strategy.armed   # draft itself untouched


def test_promote_clash_rules():
    drafts = {}
    copy_from_live(_live(), "MyStrategy", drafts)
    live = _live()
    with pytest.raises(PromoteError):
        promote(drafts, "MyStrategy", live)
    live["MyStrategy"].armed = True
    with pytest.raises(PromoteError):
        promote(drafts, "MyStrategy", live, on_clash="overwrite")
    live["MyStrategy"].armed = False
    out = promote(drafts, "MyStrategy", live, on_clash="overwrite")
    assert [s.name for s in out] == ["MyStrategy", "MyChild"]
    with pytest.raises(PromoteError):
        promote(drafts, "MyStrategy", live, on_clash="rename")
    with pytest.raises(PromoteError):
        promote(drafts, "MyStrategy", live, on_clash="rename", new_name="MyChild")
    out = promote(drafts, "MyStrategy", live, on_clash="rename", new_name="MyStrategy-v2")
    assert out[0].name == "MyStrategy-v2"
    assert out[1].name == "MyChild-2" and out[1].parent_name == "MyStrategy-v2"
    assert all(not s.armed and not s.auto_execute for s in out)


def test_promote_rejects_invalid_tree():
    drafts = {}
    copy_from_live(_live(), "MyStrategy", drafts)
    drafts["MyChild"].strategy.subsequent_triggers[0].enabled = False
    with pytest.raises(PromoteError):
        promote(drafts, "MyStrategy", {})


def test_delete_parent_removes_children():
    drafts = {}
    copy_from_live(_live(), "MyStrategy", drafts)
    copy_from_live(_live(), "MyStrategy", drafts)
    assert delete_draft(drafts, "MyStrategy") == ["MyStrategy", "MyChild"]
    assert set(drafts) == {"MyStrategy-2", "MyChild-2"}
    assert delete_draft(drafts, "nope") == []


def test_rules_hash():
    a = _strategy()
    base = rules_hash(a)
    assert rules_hash(_strategy(armed=True, auto=True)) == base
    assert rules_hash(_strategy(credit=3.5)) != base
    child = _strategy("MyChild", parent="MyStrategy")
    assert rules_hash(a, [child]) != base
    child2 = _strategy("AChild", parent="MyStrategy")
    assert rules_hash(a, [child, child2]) == rules_hash(a, [child2, child])
