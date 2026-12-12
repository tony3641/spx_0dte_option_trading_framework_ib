"""IBKR Activity Statement CSV loader and SPXW spread-try reconstruction.

An Activity Statement CSV is a stack of sections, each a run of rows whose first cell names
the section and whose second cell is ``Header``, ``Data``, ``SubTotal`` or ``Total``. Two
sections matter here:

- ``Trades``: one ``Data,Order`` row per fill (aggregated per order), with second timestamps
  (``Date/Time`` = ``YYYY-MM-DD, HH:MM:SS``, ET), a signed ``Quantity``, ``T. Price``
  (trade price), ``C. Price`` (closing / settlement price), ``Comm/Fee`` (negative = paid),
  ``Realized P/L`` and ``Code`` (``;``-separated tokens: ``O`` open, ``C`` close, ``Ep``
  expired, ``A`` assignment, ``Ex`` exercise, ``P`` partial, ...). A section may repeat its
  header (one per asset category, with or without an ``Account`` column).
- ``Option Cash Settlements``: the cash of ITM index options settled at expiry, one row per
  contract/date (``Description`` = ``Assignment ( SPXW 03JUN30 5000 P )``).

`spread_tries` turns the trades into the fills frame: one row per vertical spread "try"
(an opening combo), with its exit. See the function for the rules.

This module reads the user's private statements: nothing it produces belongs in the repo.
"""
from __future__ import annotations

import csv
import re
from collections import defaultdict, deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Union

import numpy as np
import pandas as pd

PathLike = Union[str, Path]

TRADE_COLUMNS = ("ts", "symbol", "underlying", "expiry", "strike", "right", "qty", "price",
                 "close_price", "proceeds", "comm_fee", "code", "realized_pnl")
SETTLEMENT_COLUMNS = ("ts", "kind", "symbol", "underlying", "expiry", "strike", "right",
                      "amount")
FILLS_COLUMNS = ("entry_ts", "expiry", "right", "k_short", "k_long", "qty", "credit",
                 "exit_ts", "exit_kind", "exit_debit", "open_comm", "close_comm",
                 "same_second_close", "rolled")

OPTION_CATEGORY = "Equity and Index Options"
SPREAD_UNDERLYING = "SPXW"
MULTIPLIER = 100.0
_SYMBOL_RE = re.compile(r"^(\S+) (\d{2}[A-Z]{3}\d{2}) ([\d.]+) ([PC])$")
_SETTLE_DESC_RE = re.compile(r"^\s*(\w+)\s*\(\s*(.+?)\s*\)\s*$")
_TS_FORMAT = "%Y-%m-%d, %H:%M:%S"
_EPS = 1e-9


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

def _section_rows(path: PathLike, section: str, discriminator: str | None = None) -> list[dict]:
    """Data rows of one section as dicts keyed by the latest header row of that section."""
    out: list[dict] = []
    header: list[str] | None = None
    with open(path, encoding="utf-8-sig", newline="") as fh:
        for row in csv.reader(fh):
            if len(row) < 2 or row[0] != section:
                continue
            if row[1] == "Header":
                header = row
            elif row[1] == "Data" and header is not None:
                if discriminator is not None and (len(row) < 3 or row[2] != discriminator):
                    continue
                out.append(dict(zip(header, row)))
    return out


def _number(values) -> pd.Series:
    s = pd.Series(values, dtype="object").astype(str).str.replace(",", "", regex=False).str.strip()
    return pd.to_numeric(s, errors="coerce")


def _split_symbol(symbols: pd.Series) -> pd.DataFrame:
    """``SPXW 03JUN26 5000 P`` -> underlying, expiry (date), strike, right (NaN if no match)."""
    m = symbols.str.extract(_SYMBOL_RE)
    expiry = pd.to_datetime(m[1], format="%d%b%y", errors="coerce")
    return pd.DataFrame({
        "underlying": m[0],
        "expiry": [d.date() if pd.notna(d) else None for d in expiry],
        "strike": pd.to_numeric(m[2], errors="coerce"),
        "right": m[3],
    }, index=symbols.index)


def load_activity_trades(path: PathLike) -> pd.DataFrame:
    """Option fills of the ``Trades`` section (asset category ``Equity and Index Options``).

    Columns: ``ts`` (ET-naive datetime; unparseable stamps -> NaT), ``symbol``, ``underlying``,
    ``expiry`` (date), ``strike``, ``right`` (``P``/``C``), ``qty`` (signed, + = bought),
    ``price`` (T. Price), ``close_price`` (C. Price), ``proceeds``, ``comm_fee``
    (negative = paid), ``code``, ``realized_pnl``. File order is kept.
    """
    rows = [r for r in _section_rows(path, "Trades", "Order")
            if r.get("Asset Category") == OPTION_CATEGORY]
    if not rows:
        return pd.DataFrame(columns=list(TRADE_COLUMNS))
    raw = pd.DataFrame(rows)
    symbol = raw["Symbol"].astype(str).str.strip()
    parts = _split_symbol(symbol)
    df = pd.DataFrame({
        "ts": pd.to_datetime(raw["Date/Time"], format=_TS_FORMAT, errors="coerce"),
        "symbol": symbol,
        "underlying": parts["underlying"],
        "expiry": parts["expiry"],
        "strike": parts["strike"],
        "right": parts["right"],
        "qty": _number(raw["Quantity"]),
        "price": _number(raw["T. Price"]),
        "close_price": _number(raw["C. Price"]),
        "proceeds": _number(raw["Proceeds"]),
        "comm_fee": _number(raw["Comm/Fee"]).fillna(0.0),
        "code": raw["Code"].fillna("").astype(str).str.strip(),
        "realized_pnl": _number(raw["Realized P/L"]).fillna(0.0),
    })
    return df.reset_index(drop=True)


def load_cash_settlements(path: PathLike) -> pd.DataFrame:
    """The ``Option Cash Settlements`` section (empty frame when the statement has none).

    Columns: ``ts``, ``kind`` (``Assignment`` / ``Exercise`` / ...), ``symbol``, ``underlying``,
    ``expiry``, ``strike``, ``right``, ``amount`` (signed dollars, negative = paid).
    Total rows are dropped.
    """
    rows = [r for r in _section_rows(path, "Option Cash Settlements")
            if not str(r.get("Currency", "")).startswith("Total")]
    if not rows:
        return pd.DataFrame(columns=list(SETTLEMENT_COLUMNS))
    raw = pd.DataFrame(rows)
    desc = raw["Description"].astype(str).str.extract(_SETTLE_DESC_RE)
    symbol = desc[1].fillna("").str.strip()
    parts = _split_symbol(symbol)
    df = pd.DataFrame({
        "ts": pd.to_datetime(raw["Date"], format=_TS_FORMAT, errors="coerce"),
        "kind": desc[0],
        "symbol": symbol,
        "underlying": parts["underlying"],
        "expiry": parts["expiry"],
        "strike": parts["strike"],
        "right": parts["right"],
        "amount": _number(raw["Amount"]),
    })
    return df.reset_index(drop=True)


# ---------------------------------------------------------------------------
# Spread-try reconstruction
# ---------------------------------------------------------------------------

def _tokens(code: str) -> set[str]:
    return {t.strip() for t in str(code).split(";") if t.strip()}


@dataclass
class _Close:
    ts: pd.Timestamp
    leg: str            # "S" short leg bought back / "L" long leg sold
    qty: float          # contracts (positive)
    kind: str           # "trade" | "expired" | "settled"
    debit: float        # per contract in price units: + = paid to close (short), - = received
    comm: float         # comm_fee share (negative = paid)


@dataclass
class _Try:
    entry_ts: pd.Timestamp
    expiry: object
    right: str
    kind: str                               # spread | short_only | long_only | other
    qty: float = 0.0
    k_short: float = np.nan
    k_long: float = np.nan
    credit: float = np.nan                  # short price - long price, per spread
    open_cash: float = 0.0                  # proceeds of the opening fills, excl. commissions
    open_comm: float = 0.0                  # comm_fee (negative = paid)
    closes: list = field(default_factory=list)
    open_qty: float = 0.0                   # contracts still open (all legs)


def _close_kinds(t: pd.DataFrame, settlements: pd.DataFrame | None) -> pd.Series:
    """Per row: ``expired`` (code ``Ep``), ``settled`` or ``trade``.

    A row is settled when its code has ``A`` / ``Ex``, or when the settlements section has a
    row for its contract and the row is an unpriced fill stamped on the expiry date.
    """
    keys = set()
    if settlements is not None and len(settlements):
        keys = set(zip(settlements["symbol"], settlements["expiry"]))

    def kind(r) -> str:
        tok = _tokens(r.code)
        if "Ep" in tok:
            return "expired"
        if tok & {"A", "Ex"}:
            return "settled"
        if ((r.symbol, r.expiry) in keys and r.ts.date() == r.expiry
                and not (abs(r.price) > _EPS)):
            return "settled"
        return "trade"

    return pd.Series([kind(r) for r in t.itertuples(index=False)], index=t.index, dtype=object)


def _settlement_debits(t: pd.DataFrame, kinds: pd.Series,
                       settlements: pd.DataFrame | None) -> dict:
    """(symbol, expiry) -> per-contract closing debit from the settlements section.

    A settlement amount is the cash of the whole position settled that day; it is spread over
    the settled contracts of the trade rows for that symbol and expiry.
    """
    out: dict = {}
    if settlements is None or not len(settlements):
        return out
    settled = t[kinds == "settled"]
    contracts = settled.groupby(["symbol", "expiry"])["qty"].apply(lambda q: q.abs().sum())
    amounts = settlements.groupby(["symbol", "expiry"])["amount"].sum()
    for key, amount in amounts.items():
        n = contracts.get(key, 0.0)
        if n > _EPS:
            out[key] = -amount / (n * MULTIPLIER)
    return out


def _build_tries(trades: pd.DataFrame, settlements: pd.DataFrame | None):
    """Walk SPXW option fills in time order with FIFO lots per contract.

    Returns ``(tries, unmatched_close_rows, open_keys)``; ``open_keys`` holds the
    ``(ts, expiry, right)`` of every second with an opening fill.
    """
    t = trades[(trades["underlying"] == SPREAD_UNDERLYING) & trades["ts"].notna()
               & trades["right"].isin(["P", "C"])]
    t = t.sort_values("ts", kind="stable")
    t = t.assign(close_kind=_close_kinds(t, settlements))
    settle_debit = _settlement_debits(t, t["close_kind"], settlements)

    tries: list[_Try] = []
    lots: dict = defaultdict(deque)      # symbol -> deque of [try_idx, leg, remaining]
    unmatched = 0
    open_keys: set = set()

    for ts, sec in t.groupby("ts", sort=True):
        opens: list[dict] = []
        for r in sec.itertuples(index=False):
            tok = _tokens(r.code)
            qty = float(r.qty)
            if abs(qty) < _EPS:
                continue
            remaining = abs(qty)
            if "C" in tok:
                kind = r.close_kind
                if kind == "expired":
                    per_debit = 0.0
                elif kind == "settled":
                    per_debit = settle_debit.get((r.symbol, r.expiry),
                                                 float(np.sign(qty)) * float(r.close_price))
                else:
                    per_debit = float(np.sign(qty)) * float(r.price)
                book = lots[r.symbol]
                while remaining > _EPS and book:
                    lot = book[0]
                    if (lot[1] == "S") != (qty > 0):     # a close must offset the lot's sign
                        break
                    use = min(remaining, lot[2])
                    tries[lot[0]].closes.append(_Close(
                        ts=ts, leg=lot[1], qty=use, kind=kind, debit=per_debit,
                        comm=float(r.comm_fee) * use / abs(qty)))
                    tries[lot[0]].open_qty -= use
                    lot[2] -= use
                    remaining -= use
                    if lot[2] <= _EPS:
                        book.popleft()
                if remaining > _EPS and "O" not in tok:
                    unmatched += 1
                    continue
            if "O" in tok and remaining > _EPS:
                opens.append(dict(symbol=r.symbol, expiry=r.expiry, right=r.right,
                                  strike=float(r.strike), qty=float(np.sign(qty)) * remaining,
                                  price=float(r.price),
                                  comm=float(r.comm_fee) * remaining / abs(qty)))
        if opens:
            open_keys.update((ts, o["expiry"], o["right"]) for o in opens)
            _open_tries(ts, opens, tries, lots)
    return tries, unmatched, open_keys


def _open_tries(ts, opens: list[dict], tries: list[_Try], lots) -> None:
    """Group one second's opening fills by (expiry, right) into tries and book their lots."""
    frame = pd.DataFrame(opens)
    for (expiry, right), g in frame.groupby(["expiry", "right"], sort=False):
        legs = []
        for sym, s in g.groupby("symbol", sort=False):
            q = s["qty"].sum()
            if abs(q) < _EPS:
                continue
            px = float((s["price"] * s["qty"].abs()).sum() / s["qty"].abs().sum())
            legs.append(dict(symbol=sym, strike=float(s["strike"].iloc[0]), qty=float(q),
                             price=px, comm=float(s["comm"].sum())))
        shorts = [leg for leg in legs if leg["qty"] < 0]
        longs = [leg for leg in legs if leg["qty"] > 0]
        tr = _Try(entry_ts=ts, expiry=expiry, right=right, kind="other")
        if (len(shorts) == 1 and len(longs) == 1
                and abs(-shorts[0]["qty"] - longs[0]["qty"]) < _EPS):
            s, lg = shorts[0], longs[0]
            tr.kind, tr.qty = "spread", lg["qty"]
            tr.k_short, tr.k_long = s["strike"], lg["strike"]
            tr.credit = s["price"] - lg["price"]
        elif shorts and not longs:
            tr.kind = "short_only"
        elif longs and not shorts:
            tr.kind = "long_only"
        tr.open_cash = sum(-leg["qty"] * leg["price"] * MULTIPLIER for leg in legs)
        tr.open_comm = sum(leg["comm"] for leg in legs)
        tr.open_qty = sum(abs(leg["qty"]) for leg in legs)
        idx = len(tries)
        tries.append(tr)
        for leg in legs:
            lots[leg["symbol"]].append([idx, "S" if leg["qty"] < 0 else "L", abs(leg["qty"])])


def _try_pnl(tr: _Try) -> float:
    close_cash = sum(-c.debit * c.qty * MULTIPLIER for c in tr.closes)
    return tr.open_cash + close_cash + tr.open_comm + sum(c.comm for c in tr.closes)


_EXIT_KIND = {"trade": "early_close", "settled": "itm_settled", "expired": "expired"}


def _exit_pieces(tr: _Try) -> list[dict]:
    """Split a closed spread try into exit pieces: one per (second, kind) of its short closes.

    Each piece carries ``qty`` short contracts and the same number of long contracts: first
    the long closes of the same second, then the remaining long closes in time order. A long
    close's commission follows its contracts.
    """
    pieces: list[dict] = []
    for c in sorted((c for c in tr.closes if c.leg == "S"), key=lambda c: c.ts):
        if pieces and pieces[-1]["ts"] == c.ts and pieces[-1]["kind"] == c.kind:
            piece = pieces[-1]
        else:
            piece = {"ts": c.ts, "kind": c.kind, "qty": 0.0, "debit": 0.0, "comm": 0.0,
                     "long_qty": 0.0, "same_second_long": 0.0}
            pieces.append(piece)
        piece["qty"] += c.qty
        piece["debit"] += c.debit * c.qty
        piece["comm"] += c.comm
    longs = sorted((c for c in tr.closes if c.leg == "L"), key=lambda c: c.ts)
    pool = [[c, c.qty] for c in longs]

    def take(piece: dict, same_second_only: bool) -> None:
        for entry in pool:
            need = piece["qty"] - piece["long_qty"]
            if need <= _EPS:
                return
            close, left = entry
            if left <= _EPS or (same_second_only and close.ts != piece["ts"]):
                continue
            use = min(need, left)
            piece["long_qty"] += use
            if close.ts == piece["ts"] and close.kind == "trade":
                piece["same_second_long"] += use
            piece["debit"] += close.debit * use
            piece["comm"] += close.comm * use / close.qty
            entry[1] -= use

    for piece in pieces:
        take(piece, same_second_only=True)
    for piece in pieces:
        take(piece, same_second_only=False)
    return pieces


def spread_tries(trades: pd.DataFrame, settlements: pd.DataFrame | None = None) -> pd.DataFrame:
    """The fills frame of SPXW vertical-spread tries, columns `FILLS_COLUMNS`.

    Rules:
    - An **opening combo** (a try) is the opening fills of one second with the same expiry and
      right: exactly one short leg and one long leg of equal size. ``credit`` = short price -
      long price, per spread. Other opening groups (short-only or long-only opens, i.e. wing
      rolls, and anything else) are booked as lots so their closes match correctly, but are not
      emitted; they are counted in ``df.attrs["skipped"]``.
    - **Lots** are matched FIFO per contract. A ``C;O`` row first closes the opposite lots it
      offsets and opens the remainder (commission split by contracts).
    - **Exit** follows the short leg's closing fills: ``early_close`` when bought back in a
      trade, ``itm_settled`` when cash-settled (code ``A``/``Ex``, or an unpriced close on the
      expiry date of a contract with a settlement row), ``expired`` on code ``Ep``.
      ``exit_ts`` is the closing fill's statement stamp.
    - A try is **one row**, unless its short leg exits in pieces (part bought back, the rest
      expired, or bought back in several seconds): then one row per piece, each with the
      piece's ``qty``. Rows of one try share ``entry_ts``, ``k_short`` and ``k_long``; dedupe on
      those to count entries. ``df.attrs["partial_exit_tries"]`` counts such tries.
    - ``exit_debit`` is the per-spread closing debit of the row's contracts: the short's debit
      minus the long's proceeds, a settled leg at its settlement cash, an expired leg at zero.
      The long contracts are the ones closed in the same second first, then the remaining ones
      in time order. When both legs close together, it is the debit at that second. Hence
      ``(credit - exit_debit) * qty * 100 - open_comm - close_comm`` is the row's realized P/L.
    - ``open_comm`` / ``close_comm``: summed commissions and fees of the row's fills, positive
      dollars (a split try's opening commission is shared by contracts).
    - ``same_second_close`` (early_close rows only, else False): every short **and** long
      contract of the row was traded closed in ``exit_ts``'s second, so ``exit_debit`` is the
      spread's debit at that second. False when the long expired, settled or was sold in
      another second: then ``exit_debit`` reconciles P/L but is not a spread price at
      ``exit_ts`` (fit exit slippage on True rows only).
    - ``rolled`` (early_close rows only, else False): an opening fill of the same expiry and
      right landed in the exit second (a roll or wing roll: a new short, a new wing or a new
      combo), so the close was a reposition rather than a plain stop or exit.

    Other ``df.attrs``: ``skipped`` (counts by reason: ``short_only``, ``long_only``, ``other``,
    ``open_at_end`` tries and ``unmatched_close`` rows) and ``skipped_pnl`` (the realized P/L
    of the skipped tries, so rows + skipped reconcile to the statement).
    """
    tries, unmatched, open_keys = _build_tries(trades, settlements)
    skipped = {"short_only": 0, "long_only": 0, "other": 0, "open_at_end": 0,
               "unmatched_close": unmatched}
    skipped_pnl = 0.0
    partial = 0
    rows = []
    for tr in tries:
        if tr.kind != "spread":
            skipped[tr.kind] += 1
            skipped_pnl += _try_pnl(tr)
            continue
        if tr.open_qty > _EPS:
            skipped["open_at_end"] += 1
            continue
        pieces = _exit_pieces(tr)
        partial += len(pieces) > 1
        for p in pieces:
            rows.append({
                "entry_ts": tr.entry_ts, "expiry": tr.expiry, "right": tr.right,
                "k_short": tr.k_short, "k_long": tr.k_long, "qty": p["qty"],
                "credit": tr.credit, "exit_ts": p["ts"], "exit_kind": _EXIT_KIND[p["kind"]],
                "exit_debit": p["debit"] / p["qty"],
                "open_comm": -tr.open_comm * p["qty"] / tr.qty, "close_comm": -p["comm"],
                "same_second_close": bool(p["kind"] == "trade"
                                          and p["same_second_long"] >= p["qty"] - _EPS),
                "rolled": bool(p["kind"] == "trade"
                               and (p["ts"], tr.expiry, tr.right) in open_keys),
            })
    df = pd.DataFrame(rows, columns=list(FILLS_COLUMNS))
    df.attrs["skipped"] = skipped
    df.attrs["skipped_pnl"] = skipped_pnl
    df.attrs["partial_exit_tries"] = partial
    return df
