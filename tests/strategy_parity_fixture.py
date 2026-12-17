"""Scripted-day parity harness (spec 5.9): one invented day drives the simulator's wave runner
(``sim.engine.run_cell``) and the live engine (``strategy.engine.run_strategy_tick``) through
the same minutes, and both report their spreads in one shape.

The day is 2030-03-12 (invented), 1-minute bars 09:31..16:00 (bar t closes at 09:31 + t).
Put quotes depend only on the distance of the strike from spot: mid = 10 * exp((K - S) / 20)
and |delta| = 0.5 * exp((K - S) / 20). Marks therefore move only when the scripted spot jumps,
so a stop or take profit fires at the jump in both engines, never on a slow drift that a
tick of rounding could put a minute apart (live rounds its stop trigger to the tick, the sim
tick-floors its fill credit). With a 0.05..0.30 delta band and 10-wide spreads the richest
spread at spot S shorts S - 15 (credit 1.86); a 20-point drop stops a 2x stop and a 20-point
rally takes a 50% take profit.

Bids stay above zero everywhere (half-spread 20% of the mid, capped at 0.05): the live engine
marks a zero-bid leg at ask / 2 while the sim marks the mid, so a zero bid would be a pricing
difference of the fixture, not of the engines.

The live side emulates IB around the real engine (nothing reaches TWS):
- an entry order fills on placement: its handle is Filled and both legs appear in positions
  (the response still says Submitted, as IB acknowledges before it reports the fill);
- the bracket stop (trigger from the engine's own payload) fills when the spread mid reaches
  the trigger: its handle turns Filled and the legs leave positions;
- a take-profit close order fills at once (the legs leave);
- at 16:00 every spread still held settles (the legs leave), and two more refreshes at
  16:01 / 16:02 let the engine confirm the closes.
Each minute: market data, IB stop fills, one complete position refresh, ``run_strategy_tick``,
then ``take_profit_tick``. The entry pass runs before the take-profit pass, so a spread
closing by take profit at minute e still holds its strikes for entries at e, as the sim holds
a spread's strikes through its exit bar inclusive.
"""
import asyncio
import datetime as dt
import time
from dataclasses import dataclass
from types import SimpleNamespace
from typing import Dict, List, Optional

import numpy as np
import pytest

from spx_trade_desk.sim.config import SimRunConfig
from spx_trade_desk.sim.engine import resolve_costs, run_cell
from spx_trade_desk.sim.paths import SimPaths
from spx_trade_desk.sim.price_source import Quote

DAY = dt.date(2030, 3, 12)          # invented (a Tuesday)
EXPIRY = "20300312"
STEPS = 390                         # 09:31 .. 16:00
LADDER = np.arange(4800.0, 5101.0, 5.0)
MID_SCALE, MID_LEN, DELTA_SCALE = 10.0, 20.0, 0.5


def bar_of(hhmm: str) -> int:
    h, m = (int(x) for x in hhmm.split(":"))
    return h * 60 + m - 9 * 60 - 31


def hhmm_of(t: int) -> str:
    m = 9 * 60 + 31 + int(t)
    return f"{m // 60:02d}:{m % 60:02d}"


@dataclass
class ScriptedDay:
    spot: np.ndarray         # (390,)
    vix1d: np.ndarray        # (390,), no gaps
    ladder: np.ndarray       # strikes
    mid: np.ndarray          # (390, M) put mids
    half_spread: np.ndarray  # (390, M)
    delta: np.ndarray        # (390, M) put deltas (negative)


def _steps(script: Dict[str, float], default: float) -> np.ndarray:
    """{"HH:MM": value}: the value holds from that minute until the next key."""
    out = np.full(STEPS, float(default))
    for hm in sorted(script, key=bar_of):
        out[max(bar_of(hm), 0):] = float(script[hm])
    return out


def scripted_day(spot: Dict[str, float], vix1d: Optional[Dict[str, float]] = None,
                 spot0: float = 5000.0, vix1d0: float = 15.0) -> ScriptedDay:
    s = _steps(spot, spot0)
    v = _steps(vix1d or {}, vix1d0)
    x = np.exp((LADDER[None, :] - s[:, None]) / MID_LEN)
    mid = MID_SCALE * x
    hs = np.minimum(0.05, 0.2 * mid)
    return ScriptedDay(spot=s, vix1d=v, ladder=LADDER.copy(), mid=mid, half_spread=hs,
                       delta=-DELTA_SCALE * x)


class ScriptedSource:
    """``PriceSource`` serving a ScriptedDay (one path)."""
    rate = 0.0

    def __init__(self, day: ScriptedDay):
        self.day = day
        self.steps = STEPS

    def quote(self, t, spot, ladder, sigma):
        n = np.asarray(spot).shape[0]
        d = self.day
        return Quote(mid=np.repeat(d.mid[t][None, :], n, axis=0),
                     half_spread=np.repeat(d.half_spread[t][None, :], n, axis=0),
                     delta=np.repeat(d.delta[t][None, :], n, axis=0))

    def mark(self, t, spot, ladder, sigma):
        return self.day.mid[t].copy()

    def vix1d(self, t, sigma):
        return np.full(np.asarray(sigma).reshape(-1).shape[0], float(self.day.vix1d[t]))


def chain_rows_at(day: ScriptedDay, t: int) -> List[dict]:
    """The live chain rows at minute t: put bid/ask/delta per strike, quoted this instant."""
    rows = []
    for j, k in enumerate(day.ladder):
        m, h = float(day.mid[t, j]), float(day.half_spread[t, j])
        rows.append({"strike": float(k), "put_bid": m - h, "put_ask": m + h,
                     "put_delta": float(day.delta[t, j]), "put_age_s": 0.0})
    return rows


_SIM_REASON = {"stop_loss": "stop", "expire": "expired"}


def _trade(wave, entry_t, short, long, qty, exit_t, reason) -> dict:
    return {"wave": wave, "entry_hhmm": hhmm_of(entry_t), "short": float(short),
            "long": float(long), "qty": int(qty),
            "exit_hhmm": hhmm_of(exit_t) if exit_t is not None else None,
            "exit_reason": _SIM_REASON.get(reason, reason)}


def _sorted(trades: List[dict]) -> List[dict]:
    return sorted(trades, key=lambda d: (d["entry_hhmm"], d["wave"] or 0))


# --------------------------------------------------------------------------------------
# Simulator
# --------------------------------------------------------------------------------------

def sim_config() -> SimRunConfig:
    """Instant fills at the tick-floored mid, no costs, stops checked on the bar close."""
    cfg = SimRunConfig(strategy_name="WaveTest", bar_size="1m", tick_size=0.05,
                       commission_per_contract=0.0, stop_fill="trigger", stop_slippage=None,
                       stop_extra=0.0, stop_check="close", entry_fill="mid",
                       entry_concession=0.0)
    cfg.validate()
    return cfg


def run_sim(day: ScriptedDay, strategy) -> List[dict]:
    cfg = sim_config()
    paths = SimPaths(spots=day.spot[None, :].copy(), sigmas=np.full((1, STEPS), 0.0005))
    res = run_cell(None, cfg, strategy, paths, day.ladder, source=ScriptedSource(day),
                   costs=resolve_costs(cfg))[0]
    if res.trades is not None:
        return _sorted([_trade(tr.wave, tr.entry_minute, tr.short_strike, tr.long_strike,
                               tr.qty, tr.exit_minute, tr.exit_reason) for tr in res.trades])
    if not res.entered:
        return []
    return [_trade(None, res.entry_minute, res.short_strike, res.long_strike, res.qty,
                   res.exit_minute, res.exit_reason)]


# --------------------------------------------------------------------------------------
# Live engine with an emulated IB
# --------------------------------------------------------------------------------------

class _Handle:
    """Order handle stand-in: what the pending check and the stop watcher read."""

    def __init__(self, status: str, filled: float, remaining: float):
        self.status, self.filled, self.remaining = status, float(filled), float(remaining)


class LiveRig:
    """The emulated IB side and the record of what the engine did."""

    def __init__(self, day: ScriptedDay, strategy):
        from spx_trade_desk.core.app_state import create_app_state
        from tests.conftest import MockIBClient
        self.day = day
        self.strategy = strategy
        self.ib = MockIBClient(connected=True, fill_immediately=False)
        st = create_app_state()
        st.connected = True
        st.account_summary = {}                  # no ExcessLiquidity cap: the sim has none
        st.positions, st.positions_complete, st.positions_seq = [], False, 0
        st.active_trades, st.executions = {}, []
        st.expiration, st.trading_class = EXPIRY, "SPXW"
        st.expirations, st.monthly_expirations = [], []
        st.strategies = {strategy.name: strategy}
        self.state = st
        self.legs: Dict[float, float] = {}
        self.spreads: Dict[int, dict] = {}       # entry order id -> the emulated spread
        self.tp_closes: List[dict] = []
        self.trades: Dict[int, dict] = {}        # entry order id -> the engine's trade record
        self.next_oid = 1001
        self.t = 0

    # -- the market and the account ------------------------------------------------------
    def _sync_positions(self) -> None:
        self.state.positions = [{"contract": {"strike": k, "right": "P"}, "position": v,
                                 "unrealizedPNL": 0.0}
                                for k, v in sorted(self.legs.items()) if v != 0]

    def _move_legs(self, short: float, long: float, n: int) -> None:
        """``n`` > 0 opens n spreads (short leg negative), < 0 closes them."""
        self.legs[short] = self.legs.get(short, 0.0) - n
        self.legs[long] = self.legs.get(long, 0.0) + n
        self._sync_positions()

    def _spread_mid(self, sp: dict) -> float:
        rows = {r["strike"]: r for r in self.state.chain_quotes_cache["strikes"]}
        s, l = rows[sp["short"]], rows[sp["long"]]
        return (s["put_bid"] + s["put_ask"]) / 2.0 - (l["put_bid"] + l["put_ask"]) / 2.0

    def set_market(self, t: int) -> None:
        self.state.spx_price = float(self.day.spot[t])
        self.state.chain_quotes_cache = {"strikes": chain_rows_at(self.day, t),
                                         "built_mono": time.monotonic()}
        self.state.vix1d_stream = SimpleNamespace(last=float(self.day.vix1d[t]),
                                                  last_tick_mono=time.monotonic())

    def fire_stops(self, t: int) -> None:
        """IB's stop orders: a working stop fills when the spread mid reaches its trigger."""
        for sp in self.spreads.values():
            if sp["open"] <= 0 or sp["stop_trigger"] is None or sp["entry_t"] >= t:
                continue
            if self._spread_mid(sp) >= sp["stop_trigger"]:
                h = self.state.active_trades[sp["stop_oid"]]
                h.status, h.filled, h.remaining = "Filled", float(sp["open"]), 0.0
                self._move_legs(sp["short"], sp["long"], -sp["open"])
                sp["open"], sp["exit_t"] = 0, t

    def settle(self, t: int) -> None:
        """16:00: every spread still held cash-settles and leaves the account."""
        for sp in self.spreads.values():
            if sp["open"] > 0:
                self._move_legs(sp["short"], sp["long"], -sp["open"])
                sp["open"], sp["exit_t"] = 0, t

    def refresh(self) -> None:
        self.state.positions_seq += 1
        self.state.positions_complete = True

    # -- IB order entry ------------------------------------------------------------------
    async def place(self, ib, state, payload, ws=None, refresh_fn=None) -> dict:
        legs = payload["legs"]
        oid = self.next_oid
        self.next_oid += 2
        qty = int(payload["comboQuantity"])
        sell = next(l for l in legs if l["action"] == "SELL")
        buy = next(l for l in legs if l["action"] == "BUY")
        if payload.get("stopLoss") is not None or sell["strike"] > buy["strike"]:
            short, long = float(sell["strike"]), float(buy["strike"])     # an entry
            stop = payload.get("stopLoss")
            state.active_trades[oid] = _Handle("Filled", qty, 0)
            if stop is not None:
                state.active_trades[oid + 1] = _Handle("Submitted", 0, qty)
            self._move_legs(short, long, qty)
            self.spreads[oid] = {"short": short, "long": long, "qty": qty, "open": qty,
                                 "entry_t": self.t, "exit_t": None, "stop_oid": oid + 1,
                                 "stop_trigger": abs(stop["stopPrice"]) if stop else None}
            return {"type": "order_status", "data": {"status": "Submitted", "orderId": oid,
                                                     "stopOrderId": oid + 1 if stop else None}}
        short, long = float(buy["strike"]), float(sell["strike"])         # a closing order
        sp = next(s for s in self.spreads.values()
                  if s["open"] > 0 and s["short"] == short and s["long"] == long)
        n = min(qty, sp["open"])
        state.active_trades[oid] = _Handle("Filled", n, 0)
        self._move_legs(short, long, -n)
        sp["open"] -= n
        if sp["open"] == 0:
            sp["exit_t"] = self.t
        self.tp_closes.append({"short": short, "qty": qty, "t": self.t})
        return {"type": "order_status", "data": {"status": "Submitted", "orderId": oid}}

    # -- the engine's trade records ------------------------------------------------------
    def collect(self) -> None:
        from spx_trade_desk.strategy.engine import get_runtime
        rt = get_runtime(self.state, self.strategy.name)
        recs = [rt.trade] + [s.trade for s in rt.slots.values()]
        for rec in recs:
            if rec is not None and rec.get("entry_order_id") is not None:
                self.trades[rec["entry_order_id"]] = rec

    def result(self) -> List[dict]:
        out = []
        for oid, sp in self.spreads.items():
            rec = self.trades.get(oid, {})
            out.append(_trade(rec.get("wave"), sp["entry_t"], sp["short"], sp["long"],
                              sp["qty"], sp["exit_t"], rec.get("close_reason")))
        return _sorted(out)


async def _drive(rig: LiveRig) -> None:
    from spx_trade_desk.strategy.engine import run_strategy_tick, take_profit_tick

    async def bcast(msg):
        return None

    base = dt.datetime(DAY.year, DAY.month, DAY.day, 9, 31)
    for t in range(STEPS + 2):                  # two refreshes after the close
        rig.t = min(t, STEPS - 1)
        rig.set_market(rig.t)
        if t < STEPS:
            rig.fire_stops(t)
        rig.refresh()
        now = base + dt.timedelta(minutes=t)
        await run_strategy_tick(rig.ib, rig.state, bcast, now, 1000.0 + 60.0 * t)
        if t < STEPS:
            await take_profit_tick(rig.ib, rig.state, bcast)
        rig.collect()
        if t == STEPS - 1:
            rig.settle(t)


def run_live(day: ScriptedDay, strategy) -> List[dict]:
    """Step ``run_strategy_tick`` (and the take-profit pass) through the day's minutes."""
    rig = run_live_rig(day, strategy)
    return rig.result()


def run_live_rig(day: ScriptedDay, strategy) -> LiveRig:
    rig = LiveRig(day, strategy)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("spx_trade_desk.ib.orders.handle_place_order", rig.place)
        asyncio.run(_drive(rig))
    return rig
