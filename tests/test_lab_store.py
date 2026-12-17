import pytest

from spx_trade_desk.strategy import lab_store, store
from spx_trade_desk.strategy.lab_store import (
    Draft, PromoteError, copy_from_live, delete_draft, load_drafts, new_draft, promote,
    promote_check, rules_hash, save_drafts)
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
    with pytest.raises(ValueError, match="already exists"):
        new_draft(drafts, "Mine")
    with pytest.raises(ValueError, match="string"):
        new_draft(drafts, ["Mine"])
    assert drafts["Mine"].strategy.name == "Mine"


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


def test_promote_rename_new_name_must_be_a_string():
    drafts = {}
    new_draft(drafts, "MyStrategy")
    for bad in (123, ["x"], {"x": 1}):
        with pytest.raises(PromoteError, match="Rename needs a new name"):
            promote(drafts, "MyStrategy", {}, on_clash="rename", new_name=bad)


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


# ---- promote check (the over-tuning guard's cached-run warning) --------------------------

def _stored_run(created="2031-01-01T00:00:00+00:00", kind="replay", hash_="hash-1",
                holdout_active=True, evaluate_on="replay", result=None, params=None):
    p = {"strategy": {"name": "MyStrategy"}, "children": []}
    if evaluate_on is not None:
        p["evaluate_on"] = evaluate_on
    if params:
        p.update(params)
    return {"run_id": created, "kind": kind, "created": created, "params": p,
            "strategy_hash": hash_, "holdout_active": holdout_active,
            "result": result or {}}


def _replay_result(total, dates=("2031-02-01",)):
    return {"holdout": {"active": bool(dates), "held_out_dates": list(dates)},
            "summary_held_out": {"total": total}}


def _tune_result(rows, held_dates=("2031-02-01",), top_level=True):
    """``rows`` is ``[(name, tuned_total, held_out_total)]``."""
    result = {
        "meta": {"holdout": {"held_out_dates": list(held_dates)}},
        "variants": [{"name": n, "summary_tuned": {"total": t},
                      "summary_held_out": {"total": h}} for n, t, h in rows],
    }
    if top_level:
        result["holdout"] = {"active": bool(held_dates), "held_out_dates": list(held_dates)}
    return result


def test_promote_check_branches():
    # replay: positive held-out net is ok, zero or negative warns with the number
    out = promote_check("hash-1", [_stored_run(result=_replay_result(120.0))])
    assert out["status"] == "ok" and out["held_out_net"] == 120.0
    assert "120.00" in out["message"]
    for total in (0.0, -250.5):
        out = promote_check("hash-1", [_stored_run(result=_replay_result(total))])
        assert out["status"] == "warn" and out["held_out_net"] == total
        assert f"{total:.2f}" in out["message"]

    # tune: the best non-baseline row on the tuned span is checked against baseline
    ok_rows = [("baseline", 100.0, 80.0), ("credit.min=3", 200.0, 80.0)]
    out = promote_check("hash-1", [_stored_run(kind="tune", result=_tune_result(ok_rows))])
    assert out["status"] == "ok" and out["held_out_net"] == 80.0
    worse_rows = [("baseline", 100.0, 80.0), ("credit.min=3", 200.0, 50.0),
                  ("credit.min=4", 150.0, 90.0)]
    out = promote_check("hash-1", [_stored_run(kind="tune", result=_tune_result(worse_rows))])
    assert out["status"] == "warn" and out["held_out_net"] == 50.0
    assert "50.00" in out["message"] and "80.00" in out["message"]
    # a row whose held-out net is non-positive warns even when the baseline is worse
    neg_rows = [("baseline", 100.0, -50.0), ("credit.min=3", 200.0, -10.0)]
    out = promote_check("hash-1", [_stored_run(kind="tune", result=_tune_result(neg_rows))])
    assert out["status"] == "warn" and out["held_out_net"] == -10.0
    assert "-10.00" in out["message"] and "-50.00" in out["message"]
    # the first non-baseline row on a tuned-span tie is the one checked
    tie_rows = [("baseline", 100.0, 40.0), ("a", 200.0, 10.0), ("b", 200.0, 50.0)]
    out = promote_check("hash-1", [_stored_run(kind="tune", result=_tune_result(tie_rows))])
    assert out["status"] == "warn" and out["held_out_net"] == 10.0
    # held-out dates in meta.holdout alone still count
    meta_only = _tune_result(ok_rows, top_level=False)
    out = promote_check("hash-1", [_stored_run(kind="tune", result=meta_only)])
    assert out["status"] == "ok"

    # no run, or a run on different rules: unchecked
    out = promote_check("hash-1", [])
    assert out["status"] == "unchecked" and out["held_out_net"] is None and out["message"]
    out = promote_check("hash-1", [_stored_run(hash_="other", result=_replay_result(120.0))])
    assert out["status"] == "unchecked" and out["held_out_net"] is None

    # below the day threshold / no held-out span: unchecked
    for run in (
            _stored_run(holdout_active=False, result=_replay_result(120.0)),
            _stored_run(result=_replay_result(120.0, dates=())),
            _stored_run(result={"holdout": {"active": True, "held_out_dates": ["d"]}}),
            _stored_run(result={"holdout": {"active": True, "held_out_dates": ["d"]},
                                "summary_held_out": {"total": float("nan")}}),
            _stored_run(kind="tune", result=_tune_result(ok_rows, held_dates=())),
            _stored_run(kind="tune", result={"meta": {"holdout": {"held_out_dates": ["d"]}},
                                             "variants": [{"name": "baseline",
                                                           "summary_tuned": {"total": 1.0}}]})):
        out = promote_check("hash-1", [run])
        assert out["status"] == "unchecked" and out["held_out_net"] is None, run

    # only replay or replay-tune runs are eligible; newest matching run wins
    mc_tune = _stored_run(kind="tune", evaluate_on="mc", created="2031-06-01T00:00:00+00:00",
                          result=_tune_result(ok_rows))
    no_eval_tune = _stored_run(kind="tune", evaluate_on=None,
                               created="2031-06-02T00:00:00+00:00",
                               result=_tune_result(ok_rows))
    other_kind = _stored_run(kind="replay", created="2031-06-03T00:00:00+00:00",
                             result=_replay_result(-1.0))
    other_kind["kind"] = "history_import"
    inactive_new = _stored_run(created="2031-06-04T00:00:00+00:00", holdout_active=False,
                               result=_replay_result(-1.0))
    older_ok = _stored_run(created="2031-01-01T00:00:00+00:00", result=_replay_result(90.0))
    newer_warn = _stored_run(created="2031-02-01T00:00:00+00:00", result=_replay_result(-5.0))
    out = promote_check("hash-1", [older_ok, newer_warn, inactive_new, other_kind,
                                   mc_tune, no_eval_tune])
    assert out["status"] == "warn" and out["held_out_net"] == -5.0
    # a replay run without evaluate_on is replay; a missing span on the newest eligible
    # run is unchecked when no other eligible run has one
    legacy = _stored_run(evaluate_on=None, result=_replay_result(30.0))
    assert promote_check("hash-1", [legacy])["status"] == "ok"
    spanless_newest = _stored_run(created="2031-02-01T00:00:00+00:00",
                                  result=_replay_result(1.0, dates=()))
    out = promote_check("hash-1", [spanless_newest])
    assert out["status"] == "unchecked"


# ---------------------------------------------------------------------------
# Wave drafts (piece 2): stop rule applies on promote, not to drafts
# ---------------------------------------------------------------------------

from spx_trade_desk.strategy.models import WaveSpec

_STOP_MSG = "a strategy with waves needs a stop-loss multiplier (and can't hold to expiry)"


def _wave_draft(drafts, name="WaveTest"):
    d = new_draft(drafts, name)
    d.strategy.waves = [WaveSpec(start="13:00", end="13:30", reentries=1)]
    return d


def test_draft_with_waves_and_no_stop_saves(tmp_path):
    drafts = {}
    _wave_draft(drafts)
    path = tmp_path / "lab_drafts.json"
    save_drafts(path, drafts)
    loaded = load_drafts(path)
    assert loaded["WaveTest"].strategy.waves[0].reentries == 1
    assert loaded["WaveTest"].strategy.exit_rules.stop_loss is None


def test_promote_refuses_wave_draft_without_stop():
    drafts = {}
    _wave_draft(drafts)
    with pytest.raises(PromoteError, match=_STOP_MSG.replace("(", r"\(").replace(")", r"\)")):
        promote(drafts, "WaveTest", {})
    drafts["WaveTest"].strategy.exit_rules = ExitRules(stop_loss=StopLoss(multiplier=4.0))
    assert [s.name for s in promote(drafts, "WaveTest", {})] == ["WaveTest"]


def test_promote_refuses_wave_draft_named_as_live_parent():
    drafts = {}
    d = _wave_draft(drafts, "MyStrategy")
    d.strategy.exit_rules = ExitRules(stop_loss=StopLoss(multiplier=4.0))
    with pytest.raises(PromoteError, match="can't be a parent or a child"):
        promote(drafts, "MyStrategy", _live(), on_clash="overwrite")


def test_rules_hash_unchanged_by_unused_wave_fields():
    import hashlib, json
    s = _strategy()
    legacy = s.to_dict()
    for k in ("armed", "auto_execute", "waves", "daily_stop_cap"):
        legacy.pop(k)
    blob = json.dumps({"strategy": legacy, "children": []}, sort_keys=True, separators=(",", ":"))
    assert rules_hash(s) == hashlib.sha256(blob.encode("utf-8")).hexdigest()
    s.daily_stop_cap = 2
    assert rules_hash(s) != hashlib.sha256(blob.encode("utf-8")).hexdigest()
