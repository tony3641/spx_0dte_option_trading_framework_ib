"""Chain recorder: appends the merged 0DTE quote book to a daily gzipped JSONL file.

The files under CHAIN_LIBRARY_DIR are the raw material for the simulator's smile library
(SP2). IV is stored exactly as IB reports it (decimal, calendar clock); unit handling
belongs to the consumer. One gzip member per record, so a crash mid-day leaves a valid
file. The recorder never raises into the loop that calls it. The dashboard also touches
its heartbeat on every successful publish tick (``touch_heartbeat``), not only when a
record is written, so the standalone capture can tell "dashboard alive" from "dashboard
idle until 09:31".
"""
import gzip
import json
import logging
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Optional, Tuple

from spx_trade_desk.ib.connection import index_price
from spx_trade_desk.market.hours import is_short_trading_day
from spx_trade_desk.market.qualification import norm_key

logger = logging.getLogger(__name__)

RECORD_START = time(9, 31)
FAST_S, SLOW_S = 60, 120


def session_close(d: date) -> time:
    return time(13, 0) if is_short_trading_day(d) else time(16, 0)


def record_interval(t: datetime) -> Optional[int]:
    """Seconds between records at ET time ``t``; None outside the recording window.

    Fast in the first half hour (overnight premium burns off) and in the last hour before
    the close (T -> 0), slow in between.
    """
    close = session_close(t.date())
    tt = t.time()
    if tt < RECORD_START or tt >= close:
        return None
    last_hour = (datetime.combine(t.date(), close) - timedelta(hours=1)).time()
    return FAST_S if (tt < time(10, 0) or tt >= last_hour) else SLOW_S


def flow_block(tracker, after: Optional[str], current: str) -> Tuple[dict, Optional[str]]:
    """The record's ``flow`` block and the newest minute it writes (the next record's ``after``).

    ``current`` is the record's own minute (``YYYY-MM-DDTHH:MM``). Only COMPLETED minutes are written: those
    strictly before ``current`` and strictly newer than ``after``. The minute still filling at write time is
    left for a later record, so no minute is written partial and none is skipped or repeated. ``cum`` holds
    each streamed key's running totals ``[strike, right, buy, sell, unclassified]`` at the record time.
    """
    cum = []
    for (strike, right), kf in sorted(tracker.keys().items()):
        k = int(strike) if strike == int(strike) else strike
        cum.append([k, right, kf.buy_vol, kf.sell_vol, kf.unclassified_vol])
    new = [m for m in tracker.minutes()
           if m["time"] < current and (after is None or m["time"] > after)]
    return {"cum": cum, "minutes": new}, (new[-1]["time"] if new else after)


def build_record(book, expiry, spot, vix, vix1d, source, t: datetime, now_mono: float,
                 flow: Optional[dict] = None) -> dict:
    ages, srcs = book.ages(now_mono), book.sources()
    rows = []
    for o in book.options():
        k = norm_key(o.strike, o.right)
        rows.append({"k": o.strike, "r": o.right, "bid": o.bid, "ask": o.ask, "last": o.last,
                     "iv": o.implied_vol, "delta": o.delta, "gamma": o.gamma,
                     "oi": o.open_interest, "vol": o.volume,
                     "age_s": round(ages[k], 1), "src": srcs[k]})
    rec = {"v": 1, "ts": t.isoformat(timespec="seconds"), "expiry": expiry, "spot": spot,
           "vix": vix, "vix1d": vix1d, "source": source, "rows": rows}
    if flow is not None:
        rec["flow"] = flow
    return rec


class ChainRecorder:
    """Appends records to the day file and touches its heartbeat.

    ``heartbeat`` defaults to ``.heartbeat-<source>``; the separate-login capture writes the
    dashboard's heartbeat, because it records on the dashboard's behalf. ``active = False``
    makes the recorder inert (no record, no heartbeat touch): the dashboard's quote-book
    recorder in ``separate`` mode or with recording off. ``today_counts`` gives the records
    this instance wrote on a day (the status line's cheap source).
    """

    def __init__(self, root, source: str = "dashboard", heartbeat: Optional[Path] = None):
        self.root = Path(root)
        self.source = source
        self.heartbeat = Path(heartbeat) if heartbeat is not None else self.root / f".heartbeat-{source}"
        self.active = True
        self._last: Optional[datetime] = None
        self._flow_after: Optional[str] = None    # newest flow minute already written
        self._count_day: Optional[date] = None
        self._count = 0

    def today_counts(self, day: date) -> Tuple[int, Optional[datetime]]:
        """(records written on ``day``, time of the last one) by this instance."""
        if self._count_day != day:
            return 0, None
        return self._count, self._last

    def due(self, t: datetime) -> bool:
        iv = record_interval(t)
        return iv is not None and (self._last is None
                                   or (t - self._last).total_seconds() >= iv)

    def write(self, record: dict, t: datetime) -> Path:
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / f"{t:%Y%m%d}.jsonl.gz"
        with gzip.open(path, "at", encoding="utf-8") as f:
            f.write(json.dumps(record, separators=(",", ":")) + "\n")
        self._last = t          # before the touch: a touch failure must not repeat the record
        if self._count_day != t.date():
            self._count_day, self._count = t.date(), 0
        self._count += 1
        self.touch_heartbeat()
        return path

    def touch_heartbeat(self) -> None:
        """Liveness mark for the standalone capture. Never raises; no-op while inactive."""
        if not self.active:
            return
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self.heartbeat.touch()
        except Exception as e:
            logger.warning(f"Chain recorder heartbeat touch failed: {e}")

    def maybe_record(self, state, t: datetime, now_mono: float) -> bool:
        if (not self.active or not self.due(t) or state.expiration != f"{t:%Y%m%d}"
                or len(state.quote_book) == 0 or not state.spx_price > 0):
            return False
        flow = covered = None
        tracker = getattr(state, "flow_tracker", None)
        if tracker is not None:
            try:
                flow, covered = flow_block(tracker, self._flow_after, f"{t:%Y-%m-%dT%H:%M}")
            except Exception as e:
                # The flow block is an extra: the chain record is still written, without the key.
                logger.warning(f"Chain recorder flow block failed; writing the record without flow: {e}")
                flow = None
        try:
            rec = build_record(state.quote_book, state.expiration, state.spx_price,
                               index_price(getattr(state, "vix_stream", None)),
                               index_price(getattr(state, "vix1d_stream", None)),
                               self.source, t, now_mono, flow=flow)
            self.write(rec, t)
            if flow is not None:
                self._flow_after = covered
            return True
        except Exception as e:
            logger.warning(f"Chain recorder write failed: {e}")
            return False
