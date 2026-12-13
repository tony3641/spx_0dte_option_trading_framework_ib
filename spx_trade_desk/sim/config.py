"""Run configuration for the intraday Monte Carlo simulator."""
from dataclasses import dataclass, field, fields
from typing import Dict, List, Optional, Union

BAR_SECONDS = {"5s": 5, "15s": 15, "30s": 30, "1m": 60, "5m": 300}
_MODES = ("single", "family")
_SOURCES = ("csv", "yfinance", "ib", "auto")
_STRIKE_MODES = ("engine", "dynamic_k")
_STOP_FILLS = ("trigger", "mark")
_STOP_CHECKS = ("close", "extreme")
_ENTRY_FILLS = ("natural", "mid")
_PRICE_SOURCES = ("auto", "model", "recorded")
_STOP_SLIPPAGE_MODES = ("calibrated", "auto")

# Keys removed by the z-model pricer (SP2). A saved config or tuning spec that still
# carries one loads; the key is dropped with a warning.
REMOVED_KEYS: Dict[str, str] = {
    "vol_beta": "vol_beta was removed: the ATM level now follows the path's GJR state",
    "skew_t_gamma": "skew_t_gamma was removed: the tau buckets of the pricing tables carry "
                    "the expiry steepening",
    "atm_budget": "atm_budget was removed: the variance-budget level link is always on",
}


def removed_key_warnings(d: dict) -> List[str]:
    """Warnings for removed keys whose value asked for behavior that no longer exists
    (a zero skew_t_gamma or a true atm_budget is what the sim does now: no warning)."""
    out = []
    for k, msg in REMOVED_KEYS.items():
        if k not in d or (k == "skew_t_gamma" and not d[k]) or (k == "atm_budget" and d[k]):
            continue
        out.append(f"config: {msg}")
    return out


@dataclass
class SimRunConfig:
    strategy_name: str
    mode: str = "single"                # "single" | "family"
    source: str = "auto"                # "csv" | "yfinance" | "ib" | "auto"
    csv_path: str = ""
    bar_size: str = "1m"
    lookback_days: int = 10
    spot0: Optional[float] = None       # day-open spot; None = live / last close
    n_paths: int = 10000
    seed: int = 42
    chunk_size: int = 250
    equity: float = 100_000.0
    ruin_threshold_pct: float = 0.20
    bootstrap_seqs: int = 500
    bootstrap_len: int = 60
    sl_multipliers: Optional[List[float]] = None    # None -> strategy's own; inf = hold past stop
    strike_mode: str = "engine"         # "engine" | "dynamic_k"
    dynamic_k_values: Optional[List[float]] = None  # None -> [0.5] when dynamic_k
    width_points: float = 50.0          # spread width in dynamic_k mode
    nu_override: Optional[float] = None             # stress: Student-t dof
    gamma_mult: float = 1.0             # stress: GJR leverage-term multiplier
    flat_iv: bool = False               # sanity mode: every strike at the ATM level (no smile)
    pricing_tier: str = "auto"          # option pricing tables: auto | cold | thin | library
    atm_iv: Optional[float] = None      # calendar-unit annual ATM IV (decimal, the IB / VIX-style number) to anchor the SPX fan; None = historical GARCH level
    vol_cap_mult: float = 2.0           # per-bar sigma cap as a multiple of the IV-implied per-bar vol
    stop_extra: float = 0.10            # market-order stop: trigger + this
    tick_size: float = 0.05
    ladder_range_pct: float = 0.15
    skew_beta: float = 0.0              # wing tilt per unit of the level link L - 1 (>= 0); 0 = off
    budget_beta: float = 1.0            # level-link state sensitivity (1.0 = theory)
    n_workers: int = 0                  # worker processes; 0 = auto (SIM_WORKERS env, else CPU count)
    # Realism (shared by the Monte Carlo and the replay). The legacy values
    # (0.0, "trigger", None, "close", "natural") reproduce the pre-realism results bit for bit,
    # except that a stop debit is now capped at the spread width (trigger + stop_extra > width).
    commission_per_contract: Optional[float] = None   # $ per contract per leg, each way; None = calibrated
    stop_fill: str = "mark"             # "trigger": trigger + slippage | "mark": max(trigger, mark) + slippage
    # ticks | "calibrated" | None = stop_extra dollars | "auto": "calibrated" on a replay,
    # stop_extra on the Monte Carlo (the calibrated median is measured against the replay
    # model's mid, so it mostly carries that model's stop-pricing error)
    stop_slippage: Union[float, str, None] = "auto"
    stop_check: str = "extreme"         # "close" | "extreme": also the mark at the bar's SPX low (when the paths carry lows)
    entry_fill: str = "mid"             # "natural": combo rule capped at the natural | "mid": tick-floored mid - concession
    entry_concession: float = 0.0       # ticks below the tick-floored mid (entry_fill="mid")
    price_source: str = "auto"          # replay only: "auto" | "model" | "recorded"
    load_warnings: List[str] = field(default_factory=list, compare=False, repr=False)

    def steps_per_day(self) -> int:
        return (390 * 60) // BAR_SECONDS[self.bar_size]

    def validate(self) -> None:
        if not self.strategy_name:
            raise ValueError("strategy_name is required")
        if self.mode not in _MODES:
            raise ValueError(f"mode must be one of {_MODES}")
        if self.source not in _SOURCES:
            raise ValueError(f"source must be one of {_SOURCES}")
        if self.source == "ib":
            raise ValueError("IB live bar ingestion is not implemented in the simulator — "
                             "use 'csv' or 'yfinance'")
        if self.mode == "family" and (self.sl_multipliers or self.dynamic_k_values):
            raise ValueError("SL/k sweep is not supported in family mode; leave "
                             "sl_multipliers and dynamic_k_values empty")
        if self.bar_size not in BAR_SECONDS:
            raise ValueError(f"bar_size must be one of {sorted(BAR_SECONDS)}")
        if self.n_paths <= 0:
            raise ValueError("n_paths must be > 0")
        if self.chunk_size <= 0:
            raise ValueError("chunk_size must be > 0")
        if self.n_workers < 0:
            raise ValueError("n_workers must be >= 0 (0 = auto, 1 = serial)")
        if self.equity <= 0:
            raise ValueError("equity must be > 0")
        if not (0 < self.ruin_threshold_pct <= 1):
            raise ValueError("ruin_threshold_pct must be in (0, 1]")
        if self.strike_mode not in _STRIKE_MODES:
            raise ValueError(f"strike_mode must be one of {_STRIKE_MODES}")
        for name in ("nu_override",):
            v = getattr(self, name)
            if v is not None and v <= 2.0:
                raise ValueError(f"{name} must be > 2.0 (Student-t needs finite variance)")
        if self.gamma_mult <= 0:
            raise ValueError("gamma_mult must be > 0")
        if self.skew_beta < 0:
            raise ValueError("skew_beta must be >= 0")
        from spx_trade_desk.sim.pricing_tables import TIERS   # lazy: config stays import-light
        if self.pricing_tier not in TIERS:
            raise ValueError(f"pricing_tier must be one of {TIERS}")
        if self.budget_beta < 0:
            raise ValueError("budget_beta must be >= 0")
        if self.vol_cap_mult <= 0:
            raise ValueError("vol_cap_mult must be > 0")
        if self.atm_iv is not None and not (0 < self.atm_iv < 5.0):
            raise ValueError("atm_iv must be in (0, 5.0) when set (calendar-unit annual IV, decimal)")
        if self.stop_extra < 0 or self.tick_size <= 0:
            raise ValueError("stop_extra must be >= 0 and tick_size > 0")
        self._validate_realism()
        for v in (self.sl_multipliers or []):
            if not (v > 0):
                raise ValueError("sl_multipliers entries must be > 0 (use inf for hold)")
        for v in (self.dynamic_k_values or []):
            if not (0 < v < 10):
                raise ValueError("dynamic_k_values entries must be in (0, 10)")
        if self.source == "csv" and not self.csv_path:
            raise ValueError("csv_path is required when source='csv'")

    def _validate_realism(self) -> None:
        for name, allowed in (("stop_fill", _STOP_FILLS), ("stop_check", _STOP_CHECKS),
                              ("entry_fill", _ENTRY_FILLS), ("price_source", _PRICE_SOURCES)):
            if getattr(self, name) not in allowed:
                raise ValueError(f"{name} must be one of {allowed}")
        c = self.commission_per_contract
        if c is not None and (isinstance(c, (bool, str)) or not c >= 0):
            raise ValueError("commission_per_contract must be >= 0 (or None = calibrated)")
        s = self.stop_slippage
        if s is not None and s not in _STOP_SLIPPAGE_MODES and (isinstance(s, (bool, str))
                                                                 or not s >= 0):
            raise ValueError("stop_slippage must be ticks >= 0, 'calibrated', 'auto' "
                             "(calibrated on a replay, stop_extra on the Monte Carlo), "
                             "or None (= stop_extra dollars)")
        if isinstance(self.entry_concession, (bool, str)) or not self.entry_concession >= 0:
            raise ValueError("entry_concession must be ticks >= 0")

    def to_dict(self) -> dict:
        d = {}
        for f in fields(self):
            if f.name == "load_warnings":
                continue
            v = getattr(self, f.name)
            if isinstance(v, list):
                v = ["inf" if x == float("inf") else x for x in v]
            elif v == float("inf"):
                v = "inf"
            d[f.name] = v
        return d

    @classmethod
    def from_dict(cls, d: dict) -> "SimRunConfig":
        d = dict(d or {})
        known = {f.name for f in fields(cls)} - {"load_warnings"}
        kwargs = {}
        for k, v in d.items():
            if k not in known:
                continue
            if isinstance(v, list):
                v = [float("inf") if x == "inf" else x for x in v]
            elif v == "inf":
                v = float("inf")
            kwargs[k] = v
        cfg = cls(**kwargs)
        cfg.load_warnings = removed_key_warnings(d)
        return cfg


def sweep_cells(cfg: SimRunConfig) -> list:
    """Cartesian product of the SL-multiplier list and the strike-k list.

    sl_multipliers None -> [None] (use the strategy's own stop multiplier).
    engine strike mode ignores k (single [None] column); dynamic_k defaults to [0.5].
    """
    sls = cfg.sl_multipliers or [None]
    ks = [None]
    if cfg.strike_mode == "dynamic_k":
        ks = cfg.dynamic_k_values or [0.5]
    return [{"sl_multiplier": s, "k": k} for s in sls for k in ks]
