"""Named-knob tries to a ``sim.tune`` spec, and the 60-variant cap.

The Tune page keeps a list of "tries": one knob from ``tune.KNOB_WHITELIST`` (or a per-wave
``wave{N}.<field>`` knob, see ``tune.is_known_knob``) and the values to try for it. Two modes turn that list into the variants of a tune spec:

- ``one_at_a_time``: each value of each knob on its own against the baseline (the default);
- ``combine``: the full grid of every knob's values together.

Variant names are ``"<knob>=<value>"`` and, when combined, joined with ``" & "``. Nothing
here runs a simulation; the spec it builds is what ``tune.validate_spec`` / ``run_experiment``
accept.
"""
import copy
import itertools
from typing import List, Optional

from spx_trade_desk.sim import tune

MODES = ("one_at_a_time", "combine")
MAX_RUNS = 60               # the most variants one tune may run (proposed limit, design 5.7)


def _check_mode(mode) -> None:
    if mode not in MODES:
        raise ValueError(f"unknown mode: {mode!r} (use 'one_at_a_time' or 'combine')")


def _check_tries(tries) -> None:
    """Validate the shape and the knobs of ``tries``; a bad knob names itself and the
    allowed list (the same wording ``tune.apply_knobs`` uses)."""
    if not isinstance(tries, list):
        raise ValueError("tries must be a list of objects with 'knob' and 'values'")
    for index, item in enumerate(tries, 1):
        if not isinstance(item, dict):
            raise ValueError(f"try {index} must be an object with 'knob' and 'values'")
        knob = item.get("knob")
        if not tune.is_known_knob(knob):
            allowed = "\n  ".join(tune.allowed_knob_names())
            raise ValueError(f"unknown knob: {knob!r}\nallowed knobs:\n  {allowed}")
        values = item.get("values")
        if not isinstance(values, list) or not values:
            raise ValueError(f"try {knob!r} needs a non-empty list of values")


def count_runs(tries, mode: str) -> int:
    """How many variants ``tries`` make in ``mode``: sum of value counts one at a time,
    product combined. No tries (or an empty values list) is 0. Raises ``ValueError`` for an
    unknown mode."""
    _check_mode(mode)
    if not tries:
        return 0
    if mode == "one_at_a_time":
        return sum(len(t["values"]) for t in tries)
    total = 1
    for item in tries:
        total *= len(item["values"])
    return total


def _variant_name(pairs) -> str:
    return " & ".join(f"{knob}={value}" for knob, value in pairs)


def build_spec(strategy_name: str, tries, mode: str, dataset: dict,
               stress: Optional[dict] = None, run: Optional[dict] = None) -> dict:
    """A ``sim.tune`` spec for ``strategy_name`` from ``tries`` in ``mode``.

    ``variant names``: ``"<knob>=<value>"`` one at a time; combined variants join the pairs
    with ``" & "``. Raises ``ValueError`` for an unknown mode, a malformed try, a knob not in
    ``tune.is_known_knob``, nothing to run, or more than ``MAX_RUNS`` variants
    (``"this would run {n} variants; the limit is 60"``). The input dicts are copied.
    """
    if not isinstance(strategy_name, str) or not strategy_name:
        raise ValueError("strategy_name must be a non-empty string")
    _check_mode(mode)
    _check_tries(tries)
    if not isinstance(dataset, dict):
        raise ValueError("dataset must be an object")
    total = count_runs(tries, mode)
    if total == 0:
        raise ValueError("nothing to run: add at least one value to a try")
    if total > MAX_RUNS:
        raise ValueError(f"this would run {total} variants; the limit is {MAX_RUNS}")

    variants: List[dict] = []
    if mode == "one_at_a_time":
        for item in tries:
            knob = item["knob"]
            for value in item["values"]:
                variants.append({"name": _variant_name([(knob, value)]),
                                 "knobs": {knob: value}})
    else:
        for combo in itertools.product(*(item["values"] for item in tries)):
            pairs = [(item["knob"], value) for item, value in zip(tries, combo)]
            variants.append({"name": _variant_name(pairs), "knobs": dict(pairs)})
    return {
        "strategy": strategy_name,
        "dataset": copy.deepcopy(dataset),
        "stress": copy.deepcopy(stress) if stress else {},
        "run": copy.deepcopy(run) if run else {},
        "variants": variants,
    }
