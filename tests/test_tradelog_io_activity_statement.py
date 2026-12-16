"""IBKR Activity Statement loader and the spread-try fills frame, on an invented statement."""
from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from spx_trade_desk.tradelog.io.load_activity_statement import (
    FILLS_COLUMNS,
    load_activity_trades,
    load_cash_settlements,
    spread_tries,
)
from tests.ledger_activity_fixture import TRY_PNL, WING_ROLL_PNL, write_activity_statement


@pytest.fixture
def statement(tmp_path):
    return write_activity_statement(tmp_path)


@pytest.fixture
def fills(statement):
    return spread_tries(load_activity_trades(statement), load_cash_settlements(statement))


def _row(fills: pd.DataFrame, entry: str, **match) -> pd.DataFrame:
    sel = fills[fills["entry_ts"] == pd.Timestamp(entry)]
    for col, val in match.items():
        sel = sel[sel[col] == val]
    return sel


def _pnl(df: pd.DataFrame) -> pd.Series:
    return (df["credit"] - df["exit_debit"]) * df["qty"] * 100 - df["open_comm"] - df["close_comm"]


def test_parses_trades_and_commas(statement):
    t = load_activity_trades(statement)
    # 35 SPXW + 2 ACME option rows; the stock and forecast-contract rows are dropped
    assert len(t) == 37
    assert set(t["underlying"]) == {"SPXW", "ACME"}
    assert t["ts"].notna().all()
    short = t[(t["symbol"] == "SPXW 03JUN30 5100 C") & (t["code"] == "O")].iloc[0]
    assert short["ts"] == pd.Timestamp("2030-06-03 12:00:00")
    assert short["expiry"] == date(2030, 6, 3)
    assert short["strike"] == 5100.0 and short["right"] == "C"
    assert short["qty"] == -10 and short["price"] == pytest.approx(1.40)
    assert short["proceeds"] == pytest.approx(1400.0)        # "1,400.00"
    assert short["comm_fee"] == pytest.approx(-6.50)
    expiry = t[(t["symbol"] == "SPXW 03JUN30 5100 C") & (t["code"] == "C;Ep")].iloc[0]
    assert expiry["realized_pnl"] == pytest.approx(1393.50)  # "1,393.50"
    s = load_cash_settlements(statement)
    assert len(s) == 1                                       # the Total row is dropped
    assert s.iloc[0]["symbol"] == "SPXW 04JUN30 5020 P"
    assert s.iloc[0]["kind"] == "Assignment"
    assert s.iloc[0]["amount"] == pytest.approx(-1500.0)     # "-1,500.00"
    assert s.iloc[0]["expiry"] == date(2030, 6, 4)


def test_same_second_combo_becomes_one_try(fills):
    assert tuple(fills.columns) == FILLS_COLUMNS
    a = _row(fills, "2030-06-03 10:00:00")
    assert len(a) == 1
    a = a.iloc[0]
    assert (a["k_short"], a["k_long"], a["right"], a["qty"]) == (5000.0, 4950.0, "P", 2)
    assert a["credit"] == pytest.approx(0.65 - 0.30)
    assert a["expiry"] == date(2030, 6, 3)
    # the combo close of B is one exit at its second
    b = _row(fills, "2030-06-03 11:00:00").iloc[0]
    assert b["exit_kind"] == "early_close"
    assert b["exit_ts"] == pd.Timestamp("2030-06-03 13:30:15")
    assert b["exit_debit"] == pytest.approx(3.10 - 1.00)
    # the ACME round trip never becomes a try
    assert set(fills["expiry"]) == {date(2030, 6, 3), date(2030, 6, 4)}


def test_close_open_row_splits_into_close_and_open(fills):
    f = _row(fills, "2030-06-03 11:30:00")
    assert len(f) == 1
    f = f.iloc[0]
    assert f["exit_kind"] == "early_close"
    assert f["exit_ts"] == pd.Timestamp("2030-06-03 12:15:00")
    assert f["exit_debit"] == pytest.approx(1.50)            # its long expired worthless
    assert f["close_comm"] == pytest.approx(1.05)            # half of the C;O row's fee
    g = _row(fills, "2030-06-03 12:15:00")
    assert len(g) == 1
    g = g.iloc[0]
    assert (g["k_short"], g["k_long"], g["qty"]) == (5030.0, 4980.0, 1)
    assert g["credit"] == pytest.approx(3.00 - 1.50)
    assert g["open_comm"] == pytest.approx(2.10)             # its short + the other half
    assert g["exit_kind"] == "expired"


def test_expired_and_settled_exit_kinds(fills):
    a = _row(fills, "2030-06-03 10:00:00").iloc[0]
    assert a["exit_kind"] == "expired"
    assert a["exit_debit"] == 0.0
    assert a["exit_ts"] == pd.Timestamp("2030-06-03 16:20:00")
    e = _row(fills, "2030-06-04 10:00:00").iloc[0]
    assert e["exit_kind"] == "itm_settled"
    assert e["exit_debit"] == pytest.approx(15.00)
    assert e["credit"] == pytest.approx(0.50)


def test_settlement_row_alone_marks_itm_settled(statement):
    """A settlement row decides the kind even when the trade row's code lacks ``A``."""
    trades = load_activity_trades(statement)
    trades.loc[trades["code"] == "A;C", "code"] = "C"
    fills = spread_tries(trades, load_cash_settlements(statement))
    e = _row(fills, "2030-06-04 10:00:00").iloc[0]
    assert e["exit_kind"] == "itm_settled"
    assert e["exit_debit"] == pytest.approx(15.00)


def test_commissions_split_open_close(fills):
    a = _row(fills, "2030-06-03 10:00:00").iloc[0]
    assert (a["open_comm"], a["close_comm"]) == (pytest.approx(4.20), pytest.approx(0.0))
    b = _row(fills, "2030-06-03 11:00:00").iloc[0]
    assert (b["open_comm"], b["close_comm"]) == (pytest.approx(2.10), pytest.approx(2.10))
    c = _row(fills, "2030-06-03 12:00:00").iloc[0]
    assert (c["open_comm"], c["close_comm"]) == (pytest.approx(13.0), pytest.approx(0.0))


def test_partial_exit_is_one_row_per_piece(fills):
    p = _row(fills, "2030-06-03 10:15:00").sort_values("exit_ts")
    assert list(p["exit_kind"]) == ["early_close", "expired"]
    assert list(p["qty"]) == [1, 1]
    closed, expired = p.iloc[0], p.iloc[1]
    assert closed["exit_ts"] == pd.Timestamp("2030-06-03 14:00:00")
    assert closed["exit_debit"] == pytest.approx(1.25 - 0.45)
    assert (closed["open_comm"], closed["close_comm"]) == (pytest.approx(2.10), pytest.approx(2.10))
    assert expired["exit_debit"] == 0.0
    assert expired["open_comm"] == pytest.approx(2.10)
    assert expired["close_comm"] == pytest.approx(0.0)
    assert fills.attrs["partial_exit_tries"] == 1


def test_wing_roll_short_only_open_is_skipped(fills):
    assert fills.attrs["skipped"] == {"short_only": 1, "long_only": 0, "other": 0,
                                      "open_at_end": 0, "unmatched_close": 0}
    assert fills.attrs["skipped_pnl"] == pytest.approx(WING_ROLL_PNL)
    h = _row(fills, "2030-06-04 10:30:00").iloc[0]
    assert h["exit_kind"] == "early_close"
    assert h["exit_debit"] == pytest.approx(0.40)
    assert len(fills) == 9          # 8 tries, P in two pieces


def test_tries_reconcile_to_realized_pnl(statement, fills):
    t = load_activity_trades(statement)
    realized = t.loc[t["underlying"] == "SPXW", "realized_pnl"].sum()
    rows = _pnl(fills)
    assert rows.sum() + fills.attrs["skipped_pnl"] == pytest.approx(realized, abs=0.01)
    # without the skipped wing roll the emitted tries alone carry the rest of the P/L
    assert rows.sum() == pytest.approx(sum(TRY_PNL.values()), abs=0.01)
    by_entry = rows.groupby(fills["entry_ts"]).sum()
    assert by_entry[pd.Timestamp("2030-06-03 11:30:00")] == pytest.approx(TRY_PNL["F"], abs=0.01)
    assert by_entry[pd.Timestamp("2030-06-04 10:00:00")] == pytest.approx(TRY_PNL["E"], abs=0.01)


def test_unmatched_close_and_open_at_end_are_counted(statement):
    t = load_activity_trades(statement)
    # drop A's opening fills (a position opened before the statement) and E's expiry rows
    t = t[~((t["ts"] == pd.Timestamp("2030-06-03 10:00:00")))]
    t = t[~((t["ts"] == pd.Timestamp("2030-06-04 16:20:00"))
            & t["symbol"].isin(["SPXW 04JUN30 5020 P", "SPXW 04JUN30 4970 P"]))]
    fills = spread_tries(t, load_cash_settlements(statement))
    assert fills.attrs["skipped"]["unmatched_close"] == 2
    assert fills.attrs["skipped"]["open_at_end"] == 1
    assert _row(fills, "2030-06-04 10:00:00").empty


def test_empty_statement_sections(tmp_path):
    path = tmp_path / "empty.csv"
    path.write_text("Statement,Header,Field Name,Field Value\n", encoding="utf-8")
    trades, settlements = load_activity_trades(path), load_cash_settlements(path)
    assert trades.empty and settlements.empty
    fills = spread_tries(trades, settlements)
    assert fills.empty and tuple(fills.columns) == FILLS_COLUMNS


def test_same_second_close_and_roll_markers(fills):
    assert fills["same_second_close"].dtype == bool and fills["rolled"].dtype == bool
    # B: both legs closed as a combo in one second, no new open -> a true spread debit
    b = _row(fills, "2030-06-03 11:00:00").iloc[0]
    assert (b["same_second_close"], b["rolled"]) == (True, False)
    # H: short bought back while its 5100 C stayed open, and a new short sold in that second
    h = _row(fills, "2030-06-04 10:30:00").iloc[0]
    assert (h["same_second_close"], h["rolled"]) == (False, True)
    # F: the C;O row closes the short and opens G's wing in the same second; F's long expires
    f = _row(fills, "2030-06-03 11:30:00").iloc[0]
    assert (f["same_second_close"], f["rolled"]) == (False, True)
    # P: the closed piece is a same-second combo; the expired piece is not an early close
    p = _row(fills, "2030-06-03 10:15:00").sort_values("exit_ts")
    assert list(p["same_second_close"]) == [True, False]
    assert not p["rolled"].any()
    # non-early-close rows are always False
    other = fills[fills["exit_kind"] != "early_close"]
    assert not other["same_second_close"].any() and not other["rolled"].any()
