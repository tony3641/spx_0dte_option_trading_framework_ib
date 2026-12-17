import os, re, pytest
from spx_trade_desk.strategy.models import Strategy, Condition, ExitRules, TriggerSpec
from spx_trade_desk.strategy.store import load_strategies, save_strategy, delete_strategy


def _s(name="a"):
    return Strategy(name=name, direction="bull_put", conditions=[Condition(kind="short_delta", params={"min": 0.1, "max": 0.3})])


def test_save_and_load_roundtrip(tmp_path):
    p = str(tmp_path / "strategies.json")
    save_strategy(p, _s("a"))
    out = load_strategies(p)
    assert out["a"].direction == "bull_put"
    assert out["a"].conditions[0].kind == "short_delta"


def test_delete(tmp_path):
    p = str(tmp_path / "strategies.json")
    save_strategy(p, _s("a"))
    save_strategy(p, _s("b"))
    delete_strategy(p, "a")
    assert set(load_strategies(p)) == {"b"}


def test_malformed_file_is_safe(tmp_path):
    p = str(tmp_path / "strategies.json")
    with open(p, "w") as f:
        f.write("{not valid json")
    assert load_strategies(p) == {}


from spx_trade_desk.strategy.store import validate_strategy_tree


def _child(name, parent, enabled=True, logic="any"):
    return Strategy(name=name, direction="bull_put", conditions=[],
                    parent_name=parent,
                    subsequent_triggers=[TriggerSpec(kind="parent_exit_reason",
                                                     params={"reason": "stop_loss"},
                                                     enabled=enabled)],
                    trigger_logic=logic)


def test_validate_accepts_clean_tree():
    strat = {"master": Strategy(name="master", direction="bull_put", conditions=[]),
             "child": _child("child", "master")}
    assert set(validate_strategy_tree(strat)) == {"master", "child"}


def test_validate_drops_orphan_child():
    strat = {"child": _child("child", "nowhere")}
    assert validate_strategy_tree(strat) == {}


def test_validate_drops_child_with_no_enabled_trigger():
    strat = {"master": Strategy(name="master", direction="bull_put", conditions=[]),
             "child": _child("child", "master", enabled=False)}
    assert set(validate_strategy_tree(strat)) == {"master"}


def test_validate_drops_cycle():
    a = _child("a", "b")
    b = _child("b", "a")
    assert validate_strategy_tree({"a": a, "b": b}) == {}


def test_load_applies_validation(tmp_path):
    # A saved child whose parent is deleted on disk should not survive load.
    p = tmp_path / "strategies.json"
    from spx_trade_desk.strategy.store import save_strategies
    save_strategies(str(p), {
        "master": Strategy(name="master", direction="bull_put", conditions=[]),
        "orphan": _child("orphan", "gone"),
    })
    assert set(load_strategies(str(p))) == {"master"}


# ---------------------------------------------------------------------------
# Live rules for wave strategies (piece 2)
# ---------------------------------------------------------------------------

from spx_trade_desk.strategy.models import StopLoss, WaveSpec

STOP_MSG = "a strategy with waves needs a stop-loss multiplier (and can't hold to expiry)"
FAMILY_MSG = "a strategy with waves can't be a parent or a child"


def _wave_strategy(name="WaveTest", stop=True, hold=False, parent=""):
    return Strategy(name=name, direction="bull_put", conditions=[],
                    exit_rules=ExitRules(stop_loss=StopLoss(multiplier=4.0) if stop else None,
                                         hold_to_expire=hold),
                    waves=[WaveSpec(start="13:00", end="13:30")],
                    parent_name=parent,
                    subsequent_triggers=([TriggerSpec(kind="parent_exit_reason",
                                                      params={"reason": "stop_loss"})]
                                         if parent else []))


def test_save_refuses_wave_strategy_without_stop(tmp_path):
    p = str(tmp_path / "strategies.json")
    with pytest.raises(ValueError, match=re.escape(STOP_MSG)):
        save_strategy(p, _wave_strategy(stop=False))
    with pytest.raises(ValueError, match=re.escape(STOP_MSG)):
        save_strategy(p, _wave_strategy(hold=True))
    assert load_strategies(p) == {}


def test_save_refuses_wave_strategy_in_family(tmp_path):
    p = str(tmp_path / "strategies.json")
    save_strategy(p, Strategy(name="master", direction="bull_put", conditions=[]))
    with pytest.raises(ValueError, match=re.escape(FAMILY_MSG)):
        save_strategy(p, _wave_strategy(parent="master"))
    # A wave strategy that another strategy names as its parent.
    save_strategy(p, _wave_strategy(name="WaveParent"))
    with pytest.raises(ValueError, match=re.escape(FAMILY_MSG)):
        save_strategy(p, _child("kid", "WaveParent"))
    assert set(load_strategies(p)) == {"master", "WaveParent"}


def test_save_accepts_valid_wave_strategy(tmp_path):
    p = str(tmp_path / "strategies.json")
    save_strategy(p, _wave_strategy())
    out = load_strategies(p)
    assert out["WaveTest"].waves == [WaveSpec(start="13:00", end="13:30")]


def test_validate_drops_wave_strategy_failing_live_rules():
    strat = {"WaveTest": _wave_strategy(stop=False), "ok": _wave_strategy(name="ok")}
    assert set(validate_strategy_tree(strat)) == {"ok"}


def test_live_rule_problems_lists_every_problem():
    from spx_trade_desk.strategy.rules import live_rule_problems, wave_problems
    s = _wave_strategy(stop=False, parent="master")
    assert wave_problems(s) == []
    assert live_rule_problems(s, {"master": Strategy(name="master", direction="bull_put",
                                                     conditions=[])}) == [FAMILY_MSG, STOP_MSG]


# ---------------------------------------------------------------------------
# Take profit fraction of credit (pct_credit) must be 0 < value < 1
# ---------------------------------------------------------------------------

from spx_trade_desk.strategy.models import TakeProfit

TP_MSG = ("take profit: the fraction of credit must be greater than 0 and less than 1 "
          "(0.5 = close at half the credit)")


def _tp_strategy(value, name="TpTest", mode="pct_credit", armed=False):
    return Strategy(name=name, direction="bull_put", conditions=[], armed=armed,
                    exit_rules=ExitRules(take_profit=TakeProfit(mode=mode, value=value)))


@pytest.mark.parametrize("value", [0.0, -0.2, 1.0, 50.0])
def test_live_rules_refuse_a_pct_credit_take_profit_outside_0_1(value):
    from spx_trade_desk.strategy.rules import live_rule_problems
    assert live_rule_problems(_tp_strategy(value), {}) == [TP_MSG]


@pytest.mark.parametrize("mode,value", [("pct_credit", 0.5), ("pct_credit", 0.99),
                                        ("dollar", 50.0), ("credit_price", 0.05)])
def test_live_rules_accept_a_valid_take_profit(mode, value):
    from spx_trade_desk.strategy.rules import live_rule_problems
    assert live_rule_problems(_tp_strategy(value, mode=mode), {}) == []


def test_save_refuses_a_pct_credit_take_profit_of_1_or_more(tmp_path):
    p = str(tmp_path / "strategies.json")
    with pytest.raises(ValueError, match=re.escape(TP_MSG)):
        save_strategy(p, _tp_strategy(50.0))
    assert load_strategies(p) == {}


def test_an_existing_bad_take_profit_loads_disarmed_and_blocks_only_its_own_save(tmp_path):
    """A file written before the rule loads without a crash or a drop; the strategy comes up
    disarmed, other strategies still save and delete, and saving it needs a valid value."""
    import json
    p = tmp_path / "strategies.json"
    p.write_text(json.dumps({"TpTest": _tp_strategy(50.0, armed=True).to_dict(),
                             "b": _s("b").to_dict()}), encoding="utf-8")
    out = load_strategies(str(p))
    assert set(out) == {"TpTest", "b"} and out["TpTest"].armed is False
    save_strategy(str(p), _s("c"))
    delete_strategy(str(p), "b")
    assert set(load_strategies(str(p))) == {"TpTest", "c"}
    with pytest.raises(ValueError, match=re.escape(TP_MSG)):
        save_strategy(str(p), _tp_strategy(2.0))
    save_strategy(str(p), _tp_strategy(0.5))
    assert load_strategies(str(p))["TpTest"].exit_rules.take_profit.value == 0.5
