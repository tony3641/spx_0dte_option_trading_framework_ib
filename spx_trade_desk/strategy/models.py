"""Pure data models for a credit-spread trading strategy."""
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


DIRECTIONS = ("bull_put", "bear_call")
TREND_INDICATORS = ("rsi", "pmove")
BUCKET_OPS = ("above", "below", "range")

DEFAULT_RUN_DAYS = [0, 1, 2, 3, 4]   # Mon=0 .. Fri=4 (all weekdays)

CONDITION_KINDS = ("entry_window", "short_delta", "short_distance", "spread_width",
                   "credit", "trend", "volatility")


@dataclass
class Condition:
    kind: str                                    # one of CONDITION_KINDS
    enabled: bool = True
    params: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"kind": self.kind, "enabled": self.enabled, "params": dict(self.params)}

    @classmethod
    def from_dict(cls, d: dict) -> "Condition":
        return cls(kind=d["kind"], enabled=d.get("enabled", True), params=dict(d.get("params") or {}))


@dataclass
class TakeProfit:
    mode: str = "pct_credit"    # pct_credit | dollar | credit_price
    value: float = 0.0

    def to_dict(self) -> dict:
        return {"mode": self.mode, "value": self.value}

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> Optional["TakeProfit"]:
        if not d:
            return None
        return cls(mode=d.get("mode", "pct_credit"), value=float(d.get("value", 0.0)))


@dataclass
class StopLoss:
    """Stop-loss as a single multiplier of the collected credit.

    The IB stop-limit bracket's trigger price = |credit| * multiplier (signed
    negative, e.g. credit -0.30 with multiplier 5.0 -> -1.50). The engine
    derives the bracket stop/limit from this one input.
    """
    multiplier: float = 1.0

    def to_dict(self) -> dict:
        return {"multiplier": self.multiplier}

    @classmethod
    def from_dict(cls, d: Optional[dict]) -> Optional["StopLoss"]:
        if not d:
            return None
        return cls(multiplier=float(d.get("multiplier", 1.0)))


@dataclass
class ExitRules:
    take_profit: Optional[TakeProfit] = None
    stop_loss: Optional[StopLoss] = None
    hold_to_expire: bool = False

    def to_dict(self) -> dict:
        return {
            "take_profit": self.take_profit.to_dict() if self.take_profit else None,
            "stop_loss": self.stop_loss.to_dict() if self.stop_loss else None,
            "hold_to_expire": self.hold_to_expire,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "ExitRules":
        return cls(
            take_profit=TakeProfit.from_dict(d.get("take_profit")),
            stop_loss=StopLoss.from_dict(d.get("stop_loss")),
            hold_to_expire=bool(d.get("hold_to_expire", False)),
        )


TRIGGER_KINDS = ("time_of_day", "parent_exit_reason", "parent_unrealized_pnl")
TRIGGER_LOGIC = ("any", "all")


@dataclass
class TriggerSpec:
    kind: str
    enabled: bool = True
    params: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {"kind": self.kind, "enabled": self.enabled, "params": dict(self.params)}

    @classmethod
    def from_dict(cls, d: dict) -> "TriggerSpec":
        return cls(kind=d["kind"], enabled=d.get("enabled", True), params=dict(d.get("params") or {}))


def _whole_or_raw(v: Any) -> Any:
    """An integral number as int (9 or 9.0 -> 9); anything else unchanged so
    ``rules.wave_problems`` can report it. Booleans are never whole numbers."""
    if isinstance(v, float) and not isinstance(v, bool) and v.is_integer():
        return int(v)
    return v


@dataclass
class WaveSpec:
    """One entry wave: its own ET window, size and re-entry allowance (spec 5.1)."""
    start: str                      # "HH:MM" ET, inclusive
    end: str                        # "HH:MM" ET, inclusive
    budget: Optional[float] = None  # margin for one entry of this wave; None = strategy budget
    carry_surplus: bool = False     # wave 2+: add wave N-1's unused budget
    min_lots: Optional[int] = None  # fewest spreads worth opening; None = 1
    max_lots: Optional[int] = None  # most spreads to open; None = no cap beyond the budget
    reentries: int = 0              # new spreads allowed after this wave's own stops (0..10)
    wait_for_previous: bool = False  # wave 2+ only

    def to_dict(self) -> dict:
        return {
            "start": self.start,
            "end": self.end,
            "budget": self.budget,
            "carry_surplus": self.carry_surplus,
            "min_lots": self.min_lots,
            "max_lots": self.max_lots,
            "reentries": self.reentries,
            "wait_for_previous": self.wait_for_previous,
        }

    @classmethod
    def from_dict(cls, d: dict, index: int) -> "WaveSpec":
        """Parse wave ``index`` (0-based). Normalizes wave 1's wait/carry to False and
        makes ``carry_surplus`` force ``wait_for_previous``. Raises ValueError only on a
        value that cannot be read at all; the range rules live in ``rules.wave_problems``."""
        n = index + 1
        if not isinstance(d, dict):
            raise ValueError(f"wave {n}: start and end must be HH:MM")
        budget = d.get("budget")
        if budget is not None:
            try:
                budget = float(budget)
            except (TypeError, ValueError):
                raise ValueError(f"wave {n}: budget must be greater than 0") from None
        carry = bool(d.get("carry_surplus", False))
        wait = bool(d.get("wait_for_previous", False))
        if index == 0:
            carry = wait = False
        elif carry:
            wait = True
        reentries = d.get("reentries", 0)
        return cls(
            start=d.get("start", ""),
            end=d.get("end", ""),
            budget=budget,
            carry_surplus=carry,
            min_lots=_whole_or_raw(d.get("min_lots")),
            max_lots=_whole_or_raw(d.get("max_lots")),
            reentries=_whole_or_raw(0 if reentries is None else reentries),
            wait_for_previous=wait,
        )


@dataclass
class SlotState:
    """One wave's per-day state in the live engine (spec 5.3, 5.6)."""
    wave: int                         # 1-based
    released_at: Optional[str] = None # "HH:MM" when released
    entries: int = 0                  # entries that filled (an unfilled order uses none)
    reentries_used: int = 0
    done: bool = False
    done_reason: str = ""
    trade: Optional[dict] = None      # same shape as RuntimeState.trade, plus "wave"
    pending: Optional[dict] = None    # a working entry order not yet filled
    retry_after_mono: float = 0.0     # no new entry before this monotonic time
    first_fill_qty: Optional[int] = None      # the first entry's filled spreads (fixes the surplus)
    first_fill_margin: Optional[float] = None # margin per spread of that entry (width x 100)
    budget_avail: Optional[float] = None      # the wave's available budget, last sized


@dataclass
class RuntimeState:
    cycle: int = 0                 # current arming cycle (increments on re-arm / day roll)
    entered: bool = False          # opened the cycle's one position
    done: bool = False             # that position closed; idle until a reset
    trade: Optional[dict] = None   # the single trade record (see strategy_engine)
    time_met: bool = False         # T1: the time window was reached during the parent's current trade
    parent_cycle: int = 0          # the parent cycle time_met was latched against
    pending: Optional[dict] = None # a working entry order not yet filled (engine.check_pending_entry)
    retry_after_mono: float = 0.0  # no new entry before this monotonic time (after a rejected entry)
    slots: Dict[int, SlotState] = field(default_factory=dict)  # wave strategies: wave -> slot
    stops_today: int = 0           # stop_loss closes across the strategy's slots today


@dataclass
class Strategy:
    name: str
    direction: str
    conditions: List[Condition]
    exit_rules: ExitRules = field(default_factory=ExitRules)
    auto_execute: bool = False
    armed: bool = False
    target_expiry: str = ""
    budget: Optional[float] = None    # max per-trade margin this strategy may risk (None = no cap)
    run_days: List[int] = field(default_factory=lambda: list(DEFAULT_RUN_DAYS))  # Mon=0..Fri=4
    short_day_enabled: bool = False   # if True, allowed to execute on early-close (half) days
    run_on_fomc: bool = True          # if True, allowed to execute on FOMC days
    run_on_nfp: bool = True           # if True, allowed to execute on NFP (jobs) days
    gth: bool = False                 # if True, orders submit with outsideRth=True + tif GTC
    parent_name: str = ""                                # "" = master (standalone)
    subsequent_triggers: List[TriggerSpec] = field(default_factory=list)
    trigger_logic: str = "any"                           # "any" | "all"
    waves: List[WaveSpec] = field(default_factory=list)  # [] = one implicit wave (spec 5.2)
    daily_stop_cap: Optional[int] = None                 # None = off; no new entries after N stops today

    def to_dict(self) -> dict:
        return {
            "name": self.name,
            "direction": self.direction,
            "conditions": [c.to_dict() for c in self.conditions],
            "exit_rules": self.exit_rules.to_dict(),
            "auto_execute": self.auto_execute,
            "armed": self.armed,
            "target_expiry": self.target_expiry,
            "budget": self.budget,
            "run_days": list(self.run_days),
            "short_day_enabled": self.short_day_enabled,
            "run_on_fomc": self.run_on_fomc,
            "run_on_nfp": self.run_on_nfp,
            "gth": self.gth,
            "parent_name": self.parent_name,
            "subsequent_triggers": [t.to_dict() for t in self.subsequent_triggers],
            "trigger_logic": self.trigger_logic,
            "waves": [w.to_dict() for w in self.waves],
            "daily_stop_cap": self.daily_stop_cap,
        }

    @classmethod
    def from_dict(cls, d: dict) -> "Strategy":
        direction = d["direction"]
        if direction not in DIRECTIONS:
            raise ValueError(f"Invalid direction: {direction}")
        budget = d.get("budget")
        if budget is not None:
            budget = float(budget)
            if budget < 0:
                raise ValueError(f"Invalid budget: {budget} (must be >= 0)")
        run_days = d.get("run_days")
        if run_days is None:
            run_days = list(DEFAULT_RUN_DAYS)
        else:
            run_days = [int(x) for x in run_days]
            if not run_days or any(x < 0 or x > 4 for x in run_days):
                raise ValueError(f"Invalid run_days: {run_days} (each day must be 0-4)")
        trigger_logic = d.get("trigger_logic", "any")
        if trigger_logic not in TRIGGER_LOGIC:
            raise ValueError(f"Invalid trigger_logic: {trigger_logic}")
        triggers = [TriggerSpec.from_dict(t) for t in d.get("subsequent_triggers", [])]
        for t in triggers:
            if t.kind not in TRIGGER_KINDS:
                raise ValueError(f"Invalid trigger kind: {t.kind}")
        waves = [WaveSpec.from_dict(w, i) for i, w in enumerate(d.get("waves") or [])]
        s = cls(
            name=d["name"],
            direction=direction,
            conditions=[Condition.from_dict(c) for c in d.get("conditions", [])],
            exit_rules=ExitRules.from_dict(d.get("exit_rules") or {}),
            auto_execute=bool(d.get("auto_execute", False)),
            armed=bool(d.get("armed", False)),
            target_expiry=d.get("target_expiry", ""),
            budget=budget,
            run_days=run_days,
            short_day_enabled=bool(d.get("short_day_enabled", False)),
            run_on_fomc=bool(d.get("run_on_fomc", True)),
            run_on_nfp=bool(d.get("run_on_nfp", True)),
            gth=bool(d.get("gth", False)),
            parent_name=d.get("parent_name", ""),
            subsequent_triggers=triggers,
            trigger_logic=trigger_logic,
            waves=waves,
            daily_stop_cap=_whole_or_raw(d.get("daily_stop_cap")),
        )
        from spx_trade_desk.strategy.rules import wave_problems   # rules imports this module
        problems = wave_problems(s)
        if problems:
            raise ValueError("; ".join(problems))
        return s
