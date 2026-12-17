"""Strategy Lab draft store: drafts live in their own file, never in the live strategy set.

Drafts are plain ``Strategy`` objects plus bookkeeping. Nothing here touches
``config/strategies.json`` or places an order; ``promote`` is pure and returns the
strategies for the caller to write, always disarmed.
"""
import copy
import hashlib
import json
import logging
import math
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from spx_trade_desk import resources
from spx_trade_desk.strategy.models import Strategy
from spx_trade_desk.strategy.rules import live_rule_problems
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
    """A blank draft with the Strategies tab's "new strategy" defaults; added to ``drafts``.

    An explicit name must be a string and must not already be a draft: creating a draft never
    silently overwrites another one."""
    if name is not None and not isinstance(name, str):
        raise ValueError("name must be a string")
    if not name:
        n = len(drafts) + 1
        while f"New {n}" in drafts:
            n += 1
        name = f"New {n}"
    elif name in drafts:
        raise ValueError(f"A draft named '{name}' already exists.")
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
    if not isinstance(live_name, str) or live_name not in live:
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
        # Fields added after a hash was cached are left out at their default, so a
        # strategy that doesn't use them keeps its old hash (and its cached runs).
        if not d.get("waves"):
            d.pop("waves", None)
        if d.get("daily_stop_cap") is None:
            d.pop("daily_stop_cap", None)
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
        if not isinstance(new_name, str) or not new_name.strip():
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
    # Drafts are exempt from the live-only rules (stop mandatory, no family); going live is not.
    merged = {**live, **{s.name: s for s in tree}}
    for s in tree:
        problems = live_rule_problems(s, merged)
        if problems:
            raise PromoteError(problems[0])
    kept = validate_strategy_tree({s.name: s for s in tree})
    # A promoted root's parent is outside the tree only if the draft itself is a child.
    if len(kept) != len(tree):
        dropped = [s.name for s in tree if s.name not in kept]
        raise PromoteError(
            "The strategy tree is invalid and cannot go live: "
            + ", ".join(f"'{n}'" for n in dropped)
            + " (a child needs a parent and at least one enabled trigger).")
    return tree


# ---------------------------------------------------------------------------
# Promote check: the over-tuning guard applied to the draft's cached runs
# ---------------------------------------------------------------------------

_NO_ELIGIBLE = ("No replay or replay-tune run with the hold-out guard on matches this "
                "draft's current rules.")
_NO_HELD_OUT_SPAN = ("The newest eligible run has no held-out span to check (too few days "
                     "to hold any out, or no held-out numbers).")


def _number(value) -> Optional[float]:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    return number if math.isfinite(number) else None


def _span_total(summary) -> Optional[float]:
    """The ``total`` of a span summary, or None when it is missing / NaN / not a number."""
    return _number(summary.get("total")) if isinstance(summary, dict) else None


def _held_out_dates(result: dict) -> List[str]:
    """The held-out dates in a stored result: top-level ``holdout`` or ``meta.holdout``."""
    blocks = [result.get("holdout")]
    meta = result.get("meta")
    if isinstance(meta, dict):
        blocks.append(meta.get("holdout"))
    for block in blocks:
        if isinstance(block, dict):
            dates = block.get("held_out_dates")
            if isinstance(dates, list) and dates:
                return dates
    return []


def _eligible(run: dict, draft_hash: str) -> bool:
    """A stored replay or replay-tune run made on ``draft_hash`` with the guard on."""
    if not isinstance(run, dict) or not isinstance(draft_hash, str) or not draft_hash:
        return False
    if run.get("strategy_hash") != draft_hash or not run.get("holdout_active"):
        return False
    params = run.get("params") if isinstance(run.get("params"), dict) else {}
    kind = run.get("kind")
    if kind == "replay":
        return params.get("evaluate_on") in (None, "replay")
    if kind == "tune":
        return params.get("evaluate_on") == "replay"
    return False


def _replay_held_out_net(result) -> Optional[float]:
    if not isinstance(result, dict) or not _held_out_dates(result):
        return None
    return _span_total(result.get("summary_held_out"))


def _tune_numbers(result):
    """``(best_variant_name, best_held_out_net, baseline_held_out_net)`` or None.

    The row under check is the best non-baseline variant on the tuned span (highest
    ``summary_tuned.total``, first on ties); missing/NaN totals mean no usable span."""
    if not isinstance(result, dict) or not _held_out_dates(result):
        return None
    variants = result.get("variants")
    if not isinstance(variants, list):
        return None
    baseline, candidates = None, []
    for payload in variants:
        if not isinstance(payload, dict):
            continue
        if payload.get("name") == "baseline":
            if baseline is None:
                baseline = payload
        else:
            candidates.append(payload)
    if baseline is None or not candidates:
        return None
    baseline_net = _span_total(baseline.get("summary_held_out"))
    if baseline_net is None:
        return None
    best, best_tuned = None, None
    for payload in candidates:
        tuned = _span_total(payload.get("summary_tuned"))
        if tuned is None:
            return None
        if best is None or tuned > best_tuned:
            best, best_tuned = payload, tuned
    best_net = _span_total(best.get("summary_held_out"))
    if best_net is None:
        return None
    return best.get("name"), best_net, baseline_net


def _fmt(value: float) -> str:
    text = f"{value:.2f}"
    return "0.00" if text == "-0.00" else text


def _unchecked(message: str) -> dict:
    return {"status": "unchecked", "message": message, "held_out_net": None}


def promote_check(draft_hash: str, runs: Sequence[dict]) -> dict:
    """The promote warning for a draft's cached runs (never starts a run).

    ``runs`` are stored run records (any order). Eligible runs are replay or replay-tune
    runs with the hold-out guard on, made on ``draft_hash`` (a replay without
    ``params.evaluate_on`` counts as replay; a tune needs ``evaluate_on == "replay"``) and
    with a held-out span to check. The newest by ``created`` is checked:

    - a replay run warns when its held-out net is zero or negative;
    - a tune run checks the best non-baseline variant on the tuned span (highest
      ``summary_tuned.total``, first on ties) and warns when its held-out net is zero or
      negative or strictly less than the baseline variant's held-out net.

    No eligible run, or no held-out span, is ``unchecked`` (the promote route lets it
    through without an acknowledgement). The message is plain English and a warning lists
    the held-out net (and, for a tune, the baseline's).
    """
    runs = list(runs or [])
    eligible = [run for run in runs if _eligible(run, draft_hash)]
    if not eligible:
        return _unchecked(_NO_ELIGIBLE)
    usable = []
    for run in eligible:
        result = run.get("result")
        if run.get("kind") == "replay":
            net = _replay_held_out_net(result)
            if net is not None:
                usable.append((str(run.get("created") or ""), run, net, None))
        else:
            numbers = _tune_numbers(result)
            if numbers is not None:
                usable.append((str(run.get("created") or ""), run, numbers[1], numbers))
    if not usable:
        return _unchecked(_NO_HELD_OUT_SPAN)
    _, run, net, tune_numbers = max(usable, key=lambda item: item[0])

    if run.get("kind") == "replay":
        if net <= 0:
            return {"status": "warn", "held_out_net": net,
                    "message": (f"The newest eligible replay run has a held-out net of "
                                f"{_fmt(net)}, which is zero or negative. Promoting anyway "
                                f"needs acknowledgement.")}
        return {"status": "ok", "held_out_net": net,
                "message": f"The newest eligible replay run has a held-out net of {_fmt(net)}."}

    name, best_net, baseline_net = tune_numbers
    label = name if isinstance(name, str) else "the best variant"
    if best_net <= 0:
        return {"status": "warn", "held_out_net": best_net,
                "message": (f"The best variant on the tuned span ({label}) has a held-out "
                            f"net of {_fmt(best_net)}, which is zero or negative; the "
                            f"baseline held-out net is {_fmt(baseline_net)}. Promoting "
                            f"anyway needs acknowledgement.")}
    if best_net < baseline_net:
        return {"status": "warn", "held_out_net": best_net,
                "message": (f"The best variant on the tuned span ({label}) has a held-out "
                            f"net of {_fmt(best_net)}, less than the baseline held-out net "
                            f"of {_fmt(baseline_net)}. Promoting anyway needs "
                            f"acknowledgement.")}
    return {"status": "ok", "held_out_net": best_net,
            "message": (f"The best variant on the tuned span ({label}) has a held-out net "
                        f"of {_fmt(best_net)} (baseline {_fmt(baseline_net)}).")}
