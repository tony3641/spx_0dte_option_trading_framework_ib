"""Strategy Lab draft store: drafts live in their own file, never in the live strategy set.

Drafts are plain ``Strategy`` objects plus bookkeeping. Nothing here touches
``config/strategies.json`` or places an order; ``promote`` is pure and returns the
strategies for the caller to write, always disarmed.
"""
import copy
import hashlib
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from spx_trade_desk import resources
from spx_trade_desk.strategy.models import Strategy
from spx_trade_desk.strategy.store import validate_strategy_tree

logger = logging.getLogger(__name__)

_CLASH_MODES = ("refuse", "overwrite", "rename")


class PromoteError(ValueError):
    """A promotion that must not go ahead; the message is safe to show to the user."""


@dataclass
class Draft:
    strategy: Strategy
    created: str
    source: Optional[str] = None      # live strategy name this draft was copied from
    promoted: Optional[str] = None    # live name it was last promoted as

    def to_dict(self) -> dict:
        return {"strategy": self.strategy.to_dict(), "created": self.created,
                "source": self.source, "promoted": self.promoted}

    @classmethod
    def from_dict(cls, d: dict) -> "Draft":
        return cls(strategy=Strategy.from_dict(d["strategy"]), created=d.get("created", ""),
                   source=d.get("source"), promoted=d.get("promoted"))


def _resolve(path) -> Path:
    return Path(path) if path is not None else resources.LAB_DRAFTS_PATH


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_drafts(path=None) -> Dict[str, Draft]:
    p = _resolve(path)
    if not p.exists():
        return {}
    try:
        with p.open("r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return {}
        return {name: Draft.from_dict(d) for name, d in data.items()}
    except Exception as e:
        logger.error(f"Failed to load lab drafts from {p}: {e} - starting empty")
        return {}


def save_drafts(path, drafts: Dict[str, Draft]) -> None:
    p = _resolve(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    data = {name: d.to_dict() for name, d in drafts.items()}
    tmp = p.with_suffix(".tmp")
    with tmp.open("w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    tmp.replace(p)   # atomic


def _free_name(base: str, taken) -> str:
    if base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


def new_draft(drafts: Dict[str, Draft], name: Optional[str] = None) -> Draft:
    """A blank draft with the Strategies tab's "new strategy" defaults; added to ``drafts``."""
    if not name:
        n = len(drafts) + 1
        while f"New {n}" in drafts:
            n += 1
        name = f"New {n}"
    d = Draft(strategy=Strategy(name=name, direction="bull_put", conditions=[]),
              created=_now())
    drafts[name] = d
    return d


def _tree(strategies: Dict[str, Strategy], name: str) -> List[Strategy]:
    """``name`` first, then its descendants in dict order."""
    names = [name]
    changed = True
    while changed:
        changed = False
        for n, s in strategies.items():
            if n not in names and s.parent_name in names:
                names.append(n)
                changed = True
    return [strategies[n] for n in names]


def copy_from_live(live: Dict[str, Strategy], live_name: str,
                   drafts: Dict[str, Draft]) -> List[Draft]:
    """Copy a live strategy and its children into ``drafts``, disarmed; returns parent first."""
    if live_name not in live:
        raise KeyError(live_name)
    taken = set(drafts)
    mapping: Dict[str, str] = {}
    out: List[Draft] = []
    for s in _tree(live, live_name):
        new = _free_name(s.name, taken)
        taken.add(new)
        mapping[s.name] = new
        c = copy.deepcopy(s)
        c.name = new
        c.armed = False
        c.auto_execute = False
        if s.name != live_name:
            c.parent_name = mapping.get(s.parent_name, c.parent_name)
        out.append(Draft(strategy=c, created=_now(), source=live_name))
    for d in out:
        drafts[d.strategy.name] = d
    return out


def delete_draft(drafts: Dict[str, Draft], name: str) -> List[str]:
    """Remove a draft and its child drafts; returns the removed names."""
    if name not in drafts:
        return []
    removed = [s.name for s in _tree({n: d.strategy for n, d in drafts.items()}, name)]
    for n in removed:
        del drafts[n]
    return removed


def rules_hash(strategy: Strategy, children: Sequence[Strategy] = ()) -> str:
    """Hash of the trading rules only: arming state is excluded."""
    def rules(s: Strategy) -> dict:
        d = s.to_dict()
        d.pop("armed", None)
        d.pop("auto_execute", None)
        return d
    payload = {"strategy": rules(strategy),
               "children": [rules(c) for c in sorted(children, key=lambda c: c.name)]}
    blob = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()


def promote(drafts: Dict[str, Draft], name: str, live: Dict[str, Strategy], *,
            on_clash: str = "refuse", new_name: Optional[str] = None) -> List[Strategy]:
    """The strategies to write to the live set for draft ``name`` (parent, then children).

    Pure: neither ``drafts`` nor ``live`` is changed. Every result is disarmed.
    """
    if on_clash not in _CLASH_MODES:
        raise PromoteError(f"Unknown clash mode '{on_clash}'.")
    if name not in drafts:
        raise PromoteError(f"No draft named '{name}'.")
    tree = [copy.deepcopy(s) for s in _tree({n: d.strategy for n, d in drafts.items()}, name)]
    clashes = [s.name for s in tree if s.name in live]

    if on_clash == "refuse" and clashes:
        raise PromoteError(
            f"A live strategy named '{clashes[0]}' already exists; choose overwrite or rename.")
    if on_clash == "overwrite":
        for n in clashes:
            if live[n].armed:
                raise PromoteError(
                    f"Live strategy '{n}' is armed; disarm it before overwriting.")
    if on_clash == "rename":
        if not new_name or not new_name.strip():
            raise PromoteError("Rename needs a new name.")
        new_name = new_name.strip()
        if new_name in live:
            raise PromoteError(f"A live strategy named '{new_name}' already exists.")
        taken = set(live) | {new_name}
        mapping = {name: new_name}
        for s in tree[1:]:
            mapping[s.name] = _free_name(s.name, taken)
            taken.add(mapping[s.name])
        for s in tree:
            s.parent_name = mapping.get(s.parent_name, s.parent_name) \
                if s.name != name else s.parent_name
            s.name = mapping[s.name]

    for s in tree:
        s.armed = False
        s.auto_execute = False
    kept = validate_strategy_tree({s.name: s for s in tree})
    # A promoted root's parent is outside the tree only if the draft itself is a child.
    if len(kept) != len(tree):
        dropped = [s.name for s in tree if s.name not in kept]
        raise PromoteError(
            "The strategy tree is invalid and cannot go live: "
            + ", ".join(f"'{n}'" for n in dropped)
            + " (a child needs a parent and at least one enabled trigger).")
    return tree
