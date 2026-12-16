"""
Shared application state container.

Extracted from server.py so every module can import and type-check against
AppState without pulling in the entire server.
"""

import asyncio
from collections import deque
from typing import Dict, List, Optional, Set

from spx_trade_desk.core import config
from spx_trade_desk.ib.contracts import ContractRegistry
from spx_trade_desk.market.gex import GEXResult, OptionData
from spx_trade_desk.market.atm import AtmIvHistory, ExpectedMoveAnchor
from spx_trade_desk.market.charm_history import CharmHistory
from spx_trade_desk.market.flow import FlowTracker, VolumeHistory
from spx_trade_desk.market.level_history import LevelHistory
from spx_trade_desk.market.signals import SignalTracker
from spx_trade_desk.market.quote_book import QuoteBook
from spx_trade_desk.strategy.models import RuntimeState


class AppState:
    """Mutable singleton holding all runtime state for the dashboard."""

    def __init__(self):
        # SPX index
        self.spx_contract = None          # Optional[Contract]
        self.spx_stream = None            # Optional[TickStream]  (native)
        self.spx_price: float = 0.0       # latest known SPX price (live or historical)
        self.live_price: float = 0.0      # latest live streaming price (0 when not streaming)
        self.price_history: deque = deque(maxlen=28800)  # OHLC bars (1-min)
        self.price_session_date: str = ""            # ISO date of the bars in price_history
        self.price_overnight: deque = deque(maxlen=1440)   # ES-derived SPX points outside RTH
        self.price_feed = None                       # market.price_bars.PriceBarFeed

        # GEX
        self.latest_gex: Optional[dict] = None
        self.latest_dealer: Optional[dict] = None    # the dealer block of latest_gex (levels, nodes, flows)
        self.gex_result: Optional[GEXResult] = None
        self.em_anchor = ExpectedMoveAnchor()        # open band: the spot and ATM straddle at the first eligible publish
        self.atm_iv_history = AtmIvHistory()         # per-minute ATM IV of the expiration (vanna IV trend)
        self.level_history = LevelHistory()          # wall / flip / max-pain changes, for the price chart
        self.charm_history = CharmHistory()          # per-minute charm exposure by strike (charm heatmap)
        self.signal_tracker = SignalTracker()        # timestamped market events (price chart markers), per expiration

        # Chain parameters
        self.expiration: str = ""
        self.trading_class: str = "SPXW"   # PM-settled class the strategy trades: SPXW (weekly) or SPX (monthly fallback)
        self.expirations: List[str] = []
        self.strikes: List[float] = []

        # Connection
        self.connected: bool = False
        self.ib_port: int = config.IB_PORT   # live port; updated by connect_ib
        self.chain_fetching: bool = False
        self.last_chain_update: str = ""
        self.ws_clients: dict = {}       # WebSocket -> web.push.ClientChannel
        self.alert_bridge = None       # Optional[AlertBridge] — Discord event observer
        self.background_tasks: List[asyncio.Task] = []

        # Mode tracking
        self.data_mode: str = "initializing"  # "live" | "historical" | "initializing"
        self.historical_date: str = ""

        # Volatility
        self.annual_vol: float = 0.20
        self.risk_free_rate: float = 0.043

        # ES futures (off-hours derived SPX price)
        self.es_contract = None           # Optional[Contract]
        self.es_stream = None             # Optional[TickStream]  (native)
        self.es_price: float = 0.0
        self.es_at_spx_close: float = 0.0
        self.spx_last_close: float = 0.0
        self.es_derived: bool = False

        # Option chain data for Tab 2
        self.chain_data: List[OptionData] = []
        self.chain_quotes_cache: Optional[dict] = None
        self.chain_stream_tickers: dict = {}
        self.chain_stream_contracts: dict = {}
        self.chain_resync_requested: bool = False  # a browser just got its `init`: the stream resends whole rows
        self.quote_book = QuoteBook()              # merged stream + poll quotes (chain service)
        self.flow_tracker = FlowTracker()          # customer buy/sell flow of the streamed keys (per cycle)
        self.dealer_model: str = config.DEALER_POSITION_MODEL   # "oi_assumed" | "flow_blend" (gear menu)
        self.volume_history = VolumeHistory()      # per-minute total volume per strike (hot strikes, vol_15m)
        self.flow_failed_mono: float = float("-inf")   # last "Flow tracking failed" log (rate limit)
        self.contracts = ContractRegistry()        # one qualified-contract registry: stream, poller, fetcher, order path
        self.force_chain_fetch_event: Optional[asyncio.Event] = None
        self.active_tab: str = "dashboard"
        self.viewport_center_strike: float = 0.0
        self.viewport_center_last_ts: float = 0.0

        # Monthly GEX (Dashboard toggle: 0DTE ↔ Monthly)
        self.gex_mode: str = "0dte"                   # "0dte" | "monthly"
        self.monthly_expiration: str = ""
        self.monthly_expirations: List[str] = []
        self.monthly_strikes: List[float] = []
        self.monthly_gex_result: Optional[GEXResult] = None
        self.monthly_latest_gex: Optional[dict] = None
        self.monthly_chain_data: List[OptionData] = []
        self.monthly_last_fetch_ts: float = 0.0       # time.monotonic()

        # Account / portfolio / orders (Tab 3)
        self.account_summary: dict = {}
        self.positions: List[dict] = []
        self.positions_seq: int = 0              # bumped by every refresh_account_state read of positions
        self.positions_complete: bool = False    # that read came after IB's accountDownloadEnd
        self.open_orders: List[dict] = []
        self.executions: List[dict] = []
        self.position_rows: List[dict] = []      # positions grouped into spreads (ib/account.position_rows)
        self.account_dirty: bool = False
        self.active_trades: dict = {}     # {orderId: OrderHandle}

        # Strategy engine (Task: credit-spread strategies)
        self.strategies: dict = {}               # {name: Strategy}
        self.strategy_candidates: dict = {}      # {name: [Candidate.to_dict()]}
        self.vix: float | None = None            # spot VIX (index)
        self.vix_stream = None                   # Optional[TickStream] (native)
        self.vix1d_stream = None             # Optional[TickStream] (chain recorder regime key)
        self.auto_trade_kill_switch: bool = False
        self.strategy_log: list = []             # audit entries for auto trades
        self.strategy_open_positions: dict = {}   # {strategy_name: entered Candidate dict}

        # Subsequent-strategy runtime (per-strategy lifecycle + parent trades)
        self.runtime: dict = {}      # {strategy_name: RuntimeState}
        self.day_key: str = ""       # "YYYY-MM-DD" (drives daily cycle reset)

        # Log console (Tab 5): in-memory ring buffer of framework log records.
        # A root-logger handler (see log_buffer.py) appends here; a background
        # log_push_loop drains and broadcasts new entries to WebSocket clients.
        self.log_buffer: deque = deque(maxlen=500)
        self.log_seq: int = 0        # monotonically increasing record id


def create_app_state() -> AppState:
    """Factory for clean AppState instances (useful in tests)."""
    return AppState()
