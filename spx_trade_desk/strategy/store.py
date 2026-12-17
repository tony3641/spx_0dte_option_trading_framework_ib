"""JSON persistence for strategies. Fail-safe (malformed file -> empty)."""
import json
import logging
import os
from pathlib import Path
from typing import Dict, Optional

from spx_trade_desk.resources import CONFIG_DIR
from spx_trade_desk.strategy.models import Strategy
from spx_trade_desk.strategy.rules import live_rule_problems, take_profit_problems

logger = logging.getLogger(__name__)

# Env override lets the hermetic e2e server keep saves out of the real config/.
STRATEGIES_PATH = Path(os.getenv("STRATEGIES_PATH", CONFIG_DIR / "strategies.json"))


def _resolve(path) -> Path:
    return Path(path) if path is not None else STRATEGIES_PATH


def load_strategies(path=None) -> Dict[str, Strategy]:
    p = _resolve(path)
    if not p.exists():
        return {}
    try:
        with p.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        data = {name: Strategy.from_dict(d) for name, d in data.items()}
        out = validate_strategy_tree(data)
    except Exception as e:
        logger.error(f"Failed to load strategies from {p}: {e} — starting empty")
        return {}
    for name, s in out.items():
        problems = take_profit_problems(s)
        if problems and s.armed:
            # Kept (never dropped: saving would lose it) but never armed with a bad value.
            logger.error(f"Disarming strategy '{name}': {'; '.join(problems)}")
            s.armed = False
    return out


def validate_strategy_tree(strategies) -> dict:
    """Keep only strategies that are valid in the parent/child tree.

    Drops (fail-safe, logged): a child whose parent is missing, a child with no
    enabled trigger, any strategy in a parent cycle, and a wave strategy that fails
    ``live_rule_problems`` (in a family, or no stop). Any other master is kept. A bad take
    profit value never drops a strategy (``load_strategies`` disarms it instead).
    """
    ok = dict(strategies)

    def own_invalid(s):
        if s.parent_name == "":
            return False
        return not any(t.enabled for t in s.subsequent_triggers)

    changed = True
    while changed:
        changed = False
        names = set(ok)
        for n in list(ok):
            s = ok[n]
            if own_invalid(s):
                logger.error(f"Dropping strategy '{n}': child must have >=1 enabled trigger")
                del ok[n]; changed = True; continue
            if s.parent_name != "" and s.parent_name not in names:
                logger.error(f"Dropping strategy '{n}': parent '{s.parent_name}' not found")
                del ok[n]; changed = True; continue
            if s.waves:
                problems = live_rule_problems(s, ok, check_take_profit=False)
                if problems:
                    logger.error(f"Dropping strategy '{n}': {'; '.join(problems)}")
                    del ok[n]; changed = True; continue
        names = set(ok)
        for n in list(ok):
            seen = set(); cur = n
            while cur in ok and cur != "":
                if cur in seen:
                    logger.error(f"Dropping strategy '{n}': parent cycle detected")
                    del ok[n]; changed = True; break
                seen.add(cur)
                cur = ok[cur].parent_name
    return ok


def save_strategies(path, strategies: Dict[str, Strategy], checked=None) -> None:
    """Write the whole set. Raises ValueError (nothing written) when any strategy
    fails ``live_rule_problems``. The take-profit value is checked only for the strategies
    named in ``checked`` (all when None): one saved before the rule existed never blocks
    saving or deleting the others."""
    for s in strategies.values():
        problems = live_rule_problems(s, strategies,
                                      check_take_profit=checked is None or s.name in checked)
        if problems:
            raise ValueError("; ".join(problems))
    p = _resolve(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {name: s.to_dict() for name, s in strategies.items()}
    tmp = p.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    tmp.replace(p)   # atomic


def save_strategy(path, strategy: Strategy) -> None:
    strategies = load_strategies(path)
    strategies[strategy.name] = strategy
    save_strategies(path, strategies, checked={strategy.name})


def delete_strategy(path, name: str) -> bool:
    strategies = load_strategies(path)
    if name not in strategies:
        return False
    del strategies[name]
    save_strategies(path, strategies, checked=set())
    return True
