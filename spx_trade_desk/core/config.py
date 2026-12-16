"""
Centralized configuration constants and tick-rounding helpers.

Load order for each setting:
1) Environment variable
2) repo-root `.env`
3) config/params.yaml
4) hardcoded default
"""

import os
from datetime import time
from pathlib import Path
from typing import Any, Callable, Dict

from spx_trade_desk.resources import CONFIG_DIR, ENV_PATH

try:
    import yaml
except Exception:  # pragma: no cover
    yaml = None

try:
    from dotenv import load_dotenv
except Exception:  # pragma: no cover
    load_dotenv = None


PARAMS_YAML_PATH = CONFIG_DIR / "params.yaml"

# The override is re-read here, not taken from resources.ENV_PATH alone: ENV_PATH
# is resolved once, when resources is first imported, so a later DOTENV_PATH change
# plus importlib.reload(config) would not be picked up. Reading it at config import
# time preserves the pre-refactor behaviour exactly.
DOTENV_PATH = Path(os.getenv("DOTENV_PATH", ENV_PATH))

# Repo-root .env fills the gap between real env vars and params.yaml.
# override=False (the default): an explicitly-set env var still wins.
if load_dotenv is not None:
    load_dotenv(dotenv_path=DOTENV_PATH)


def _load_yaml_params() -> Dict[str, Any]:
    if yaml is None or not PARAMS_YAML_PATH.exists():
        return {}
    try:
        with PARAMS_YAML_PATH.open("r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
            return data if isinstance(data, dict) else {}
    except Exception:
        return {}


_YAML_PARAMS = _load_yaml_params()


def _get_setting(name: str, default: Any, cast: Callable[[Any], Any]) -> Any:
    env_val = os.getenv(name)
    if env_val is not None and not env_val.strip() and cast is not str:
        return default      # `NAME=` (a blank .env line) means "not set", never False or 0
    if env_val is not None:
        try:
            return cast(env_val)
        except Exception:
            return default

    yaml_val = _YAML_PARAMS.get(name, default)
    try:
        return cast(yaml_val)
    except Exception:
        return default


def _as_bool(value: Any) -> bool:
    """Parse a boolean setting (env strings or YAML values); anything else is an error."""
    if isinstance(value, bool):
        return value
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off", ""):
        return False
    raise ValueError(f"not a boolean: {value!r}")


DEALER_MODELS = ("oi_assumed", "flow_blend")


def _dealer_model(value: Any) -> str:
    """Dealer position model name; anything outside DEALER_MODELS is an error."""
    text = str(value).strip()
    if text not in DEALER_MODELS:
        raise ValueError(f"not a dealer position model: {value!r}")
    return text


def _parse_hhmm(value: Any) -> time:
    text = str(value).strip()
    hh, mm = text.split(":", 1)
    return time(int(hh), int(mm))


def _get_time_setting(name: str, default_hhmm: str) -> time:
    env_val = os.getenv(name)
    if env_val is not None:
        try:
            return _parse_hhmm(env_val)
        except Exception:
            return _parse_hhmm(default_hhmm)

    yaml_val = _YAML_PARAMS.get(name, default_hhmm)
    try:
        return _parse_hhmm(yaml_val)
    except Exception:
        return _parse_hhmm(default_hhmm)

# ---------------------------------------------------------------------------
# IB connection
# ---------------------------------------------------------------------------
IB_HOST = _get_setting("IB_HOST", "127.0.0.1", str)
IB_PORT = _get_setting("IB_PORT", 7497, int)
IB_CLIENT_ID = _get_setting("IB_CLIENT_ID", 1, int)
# Standalone chain capture (python -m spx_trade_desk.market.capture) — its own IB client id.
CAPTURE_CLIENT_ID = _get_setting("CAPTURE_CLIENT_ID", 97, int)

# ---------------------------------------------------------------------------
# Chain recorder data connection (market/record_settings.py)
# ---------------------------------------------------------------------------
# dashboard: record from the dashboard's own quote book (its TWS login).
# separate: record over a second, data-only IB login at RECORD_IB_HOST:RECORD_IB_PORT, so a
# paper login's data block (error 10197 while the live account is logged in) does not stop it.
# Switchable in the gear menu; record_settings.load_settings() re-reads them at call time.
RECORD_CONNECTIONS = ("dashboard", "separate")


def _record_connection(value: Any) -> str:
    text = str(value).strip()
    if text not in RECORD_CONNECTIONS:
        raise ValueError(f"not a recorder connection: {value!r}")
    return text


def record_settings_values() -> Dict[str, Any]:
    """The recorder settings resolved now (env var / .env / yaml / default)."""
    return {
        "enabled": _get_setting("RECORD_CHAINS", True, _as_bool),
        "connection": _get_setting("RECORD_CONNECTION", "dashboard", _record_connection),
        "host": _get_setting("RECORD_IB_HOST", "127.0.0.1", str).strip() or "127.0.0.1",
        "port": _get_setting("RECORD_IB_PORT", IB_PORT, int),
        # the in-process capture's id; the standalone capture keeps CAPTURE_CLIENT_ID
        "client_id": _get_setting("RECORD_IB_CLIENT_ID", 98, int),
    }


_RECORD = record_settings_values()
RECORD_CHAINS = _RECORD["enabled"]
RECORD_CONNECTION = _RECORD["connection"]
RECORD_IB_HOST = _RECORD["host"]
RECORD_IB_PORT = _RECORD["port"]
RECORD_IB_CLIENT_ID = _RECORD["client_id"]

# ---------------------------------------------------------------------------
# Refresh cadences (seconds)
# ---------------------------------------------------------------------------
CHAIN_REFRESH_SECONDS = _get_setting("CHAIN_REFRESH_SECONDS", 10, int)
DASHBOARD_CHAIN_REFRESH_SECONDS = _get_setting("DASHBOARD_CHAIN_REFRESH_SECONDS", 300, int)
CHAIN_TAB_FULL_REFRESH_SECONDS = _get_setting("CHAIN_TAB_FULL_REFRESH_SECONDS", 300, int)
PRICE_PUSH_INTERVAL = _get_setting("PRICE_PUSH_INTERVAL", 1.0, float)
# Price chart bars (market/price_bars.py): False = one-shot backfill + live aggregation from SPX last.
PRICE_BARS_KEEP_UP_TO_DATE = _get_setting("PRICE_BARS_KEEP_UP_TO_DATE", True, _as_bool)
PRICE_BARS_STALL_S = 180.0      # RTH: no IB update for this long re-requests the bars

# ---------------------------------------------------------------------------
# Server
# ---------------------------------------------------------------------------
SERVER_HOST = _get_setting("SERVER_HOST", "0.0.0.0", str)
SERVER_PORT = _get_setting("SERVER_PORT", 8000, int)

# ---------------------------------------------------------------------------
# Simulator
# ---------------------------------------------------------------------------
# Worker processes for a sim run: 0 = auto (CPU count), 1 = serial.
# Overridable per run via SimRunConfig.n_workers.
SIM_WORKERS = _get_setting("SIM_WORKERS", 0, int)

# ---------------------------------------------------------------------------
# Dealer position model (market/dealer_model.py, chain_publisher.py)
# ---------------------------------------------------------------------------
# oi_assumed: dealers are long calls and short puts at the open interest (the GEX convention).
# flow_blend: the open interest less today's net customer volume, so the dealers' side follows the flow.
# An unknown value falls back to the default. Switchable in the gear menu; not in params.yaml.
DEALER_POSITION_MODEL = _get_setting("DEALER_POSITION_MODEL", "oi_assumed", _dealer_model)

# ---------------------------------------------------------------------------
# Chain streaming
# ---------------------------------------------------------------------------
# Market-data line budget (ib/line_budget.py). MARKET_DATA_LINES is the account's IB
# allowance shared by every API client; the split into shares is computed at startup.
MARKET_DATA_LINES = _get_setting("MARKET_DATA_LINES", 100, int)
CHAIN_STREAM_MAX_LINES_CAP = _get_setting("CHAIN_STREAM_MAX_LINES_CAP", 160, int)
CHAIN_STREAM_UPDATE_INTERVAL = _get_setting("CHAIN_STREAM_UPDATE_INTERVAL", 0.5, float)
# Quotes older than this are dimmed in the chain tab and skipped by the strategy engine.
CHAIN_QUOTE_MAX_AGE_S = _get_setting("CHAIN_QUOTE_MAX_AGE_S", 180.0, float)
CHAIN_STREAM_UNKNOWN_RETRY_SECS = _get_setting("CHAIN_STREAM_UNKNOWN_RETRY_SECS", 120.0, float)
VIEWPORT_CENTER_MIN_INTERVAL = _get_setting("VIEWPORT_CENTER_MIN_INTERVAL", 0.2, float)
# Push channel (web/push.py): per-browser send queue.
# Floors keep a typo from dropping every browser: a 10-message backlog limit or a 0 s timeout would.
PUSH_ORDERED_BACKLOG_MAX = max(10, _get_setting("PUSH_ORDERED_BACKLOG_MAX", 1000, int))   # unsent critical messages before the client is dropped (min 10)
PUSH_SEND_TIMEOUT_S = max(0.5, _get_setting("PUSH_SEND_TIMEOUT_S", 5.0, float))          # one send longer than this drops the client (min 0.5)

# ---------------------------------------------------------------------------
# Chain fetch internals
# ---------------------------------------------------------------------------
BATCH_SIZE = _get_setting("BATCH_SIZE", 200, int)
# QUALIFY_BATCH_SIZE only sizes the single-qualification fallback (the registry lists an expiry in one request).
QUALIFY_BATCH_SIZE = _get_setting("QUALIFY_BATCH_SIZE", 150, int)
DEFAULT_ANNUAL_VOL = _get_setting("DEFAULT_ANNUAL_VOL", 0.20, float)
TRADING_DAYS_PER_YEAR = _get_setting("TRADING_DAYS_PER_YEAR", 252, int)

# ---------------------------------------------------------------------------
# IB layer: request lanes, contract cache, perf log (ib/pacing.py, ib/contracts.py, core/perf.py)
# ---------------------------------------------------------------------------
PERF_LOG_SECONDS = _get_setting("PERF_LOG_SECONDS", 60.0, float)    # 0 disables the periodic perf log line
IB_REQUEST_RATE = _get_setting("IB_REQUEST_RATE", 30.0, float)     # data-lane messages/s; <= 0 disables the pacer
IB_REQUEST_BURST = _get_setting("IB_REQUEST_BURST", 5, int)
ORDER_USE_CONTRACT_CACHE = _get_setting("ORDER_USE_CONTRACT_CACHE", True, _as_bool)   # False: live lookup per order leg
ORDER_MID_MAX_AGE_S = _get_setting("ORDER_MID_MAX_AGE_S", 2.0, float)      # quote-book mid accepted for dynamic fill

# ---------------------------------------------------------------------------
# Monthly/account/risk-free
# ---------------------------------------------------------------------------
MONTHLY_CACHE_TTL = _get_setting("MONTHLY_CACHE_TTL", 600, int)
FORCE_REFRESH_INTERVAL = _get_setting("FORCE_REFRESH_INTERVAL", 10.0, float)
SGOV_TICKER = _get_setting("SGOV_TICKER", "SGOV", str)
DEFAULT_RISK_FREE_RATE = _get_setting("DEFAULT_RISK_FREE_RATE", 0.043, float)

# ---------------------------------------------------------------------------
# Discord bot
# ---------------------------------------------------------------------------
DISCORD_TOKEN = _get_setting("DISCORD_TOKEN", "", str)


def _parse_guild_id(val):
    try:
        return int(str(val).strip())
    except (TypeError, ValueError):
        return None


DISCORD_GUILD_ID = _get_setting("DISCORD_GUILD_ID", "", str)
DISCORD_CHANNEL_ID = _get_setting("DISCORD_CHANNEL_ID", "", str)


def parse_user_ids(val):
    if val is None:
        return []
    if isinstance(val, (list, tuple)):
        return [int(x) for x in val if str(x).isdigit()]
    out = []
    for tok in str(val).replace(";", ",").split(","):
        tok = tok.strip().strip("[] ")
        if tok.isdigit():
            out.append(int(tok))
    return out


DISCORD_ALLOWED_USER_IDS = _get_setting("DISCORD_ALLOWED_USER_IDS", [], parse_user_ids)
DISCORD_ALLOWED_ROLE = _get_setting("DISCORD_ALLOWED_ROLE", "", str)

# Enabled only when a token is configured. Never hardcode a real token default.
DISCORD_ENABLED = bool(DISCORD_TOKEN)

# ---------------------------------------------------------------------------
# Market-hours session windows (ET)
# ---------------------------------------------------------------------------
RTH_OPEN = _get_time_setting("RTH_OPEN", "09:30")
RTH_CLOSE = _get_time_setting("RTH_CLOSE", "16:15")
SPXW_CEASE = _get_time_setting("SPXW_CEASE", "16:00")
SPX_OPT_GAP_START = _get_time_setting("SPX_OPT_GAP_START", "17:00")
SPX_OPT_GAP_END = _get_time_setting("SPX_OPT_GAP_END", "20:15")

# FOMC policy-decision dates (YYYY-MM-DD): only day 2 of each two-day meeting (the
# statement and press conference); day 1 is a normal trading day. Update annually.
FOMC_DATES = [str(x) for x in (_YAML_PARAMS.get("FOMC_DATES", []) or [])]

# ---------------------------------------------------------------------------
# SPX tick-rounding helpers (pure functions)
# ---------------------------------------------------------------------------

def spx_tick_for_price(price: float) -> float:
    """SPX/SPXW price increment rule: > $2.00 uses 0.10, else 0.05."""
    return 0.10 if abs(float(price)) > 2.0 else 0.05


def round_abs_to_tick(price: float, tick: float) -> float:
    """Round an absolute price to the nearest tick increment (always positive)."""
    p = abs(float(price))
    t = max(0.0001, float(tick))
    ticks = round(p / t)
    rounded = ticks * t
    return max(t, round(rounded, 2))


def round_signed_to_tick(price: float, tick: float) -> float:
    """Round price to nearest tick, preserving sign (for credit/debit combos)."""
    sign = -1.0 if float(price) < 0 else 1.0
    return sign * round_abs_to_tick(price, tick)
