"""Invented IBKR Activity Statement CSV for the activity-statement loader tests.

Every value is made up: invented 2030 expiries, strikes, prices, commissions and a placeholder
account id. Never copy anything from a real statement into this file.

Scenarios (SPX closes 5060 on 03JUN30 and 5005 on 04JUN30):
- A  03JUN30 10:00:00  2x 5000/4950 P, credit 0.65 - 0.30 = 0.35, both legs expire.
- B  03JUN30 11:00:00  1x 4990/4940 P, credit 0.70, combo closed 13:30:15 at 3.10 / 1.00.
- C  03JUN30 12:00:00  10x 5100/5150 C, credit 0.80, expires (four-digit proceeds: commas).
- F  03JUN30 11:30:00  1x 4980/4930 P, credit 0.45. At 12:15:00 a ``C;O`` buy of 2 x 4980 P
     at 1.50 closes F's short and opens the long wing of
- G  03JUN30 12:15:00  1x 5030/4980 P, credit 3.00 - 1.50 = 1.50, expires.
- P  03JUN30 10:15:00  2x 4900/4850 P, credit 0.25; one spread closed 14:00:00 at 1.25 / 0.45,
     the other expires (a partial exit).
- E  04JUN30 10:00:00  1x 5020/4970 P, credit 0.50; the short is cash-settled at 15.00.
- H  04JUN30 10:30:00  1x 5050/5100 C, credit 0.70; at 13:00:00 its short is bought back at
     0.40 and a short-only 5060 C is sold at 0.30 (a wing roll: skipped from the fills).
Noise: an ACME option round trip, a stock row and a forecast-contract row with a date-only
stamp, plus SubTotal / Total rows.
"""
from __future__ import annotations

import csv
import io
from pathlib import Path

ACCOUNT = "U***12345"
TRADES_HEADER = ["Trades", "Header", "DataDiscriminator", "Asset Category", "Currency",
                 "Account", "Symbol", "Date/Time", "Quantity", "T. Price", "C. Price",
                 "Proceeds", "Comm/Fee", "Basis", "Realized P/L", "MTM P/L", "Code"]
OPT = "Equity and Index Options"
D1, D2 = "2030-06-03", "2030-06-04"
E1, E2 = "03JUN30", "04JUN30"

# (symbol, date, time, qty, T. Price, C. Price, Comm/Fee, Realized P/L, Code)
OPTION_FILLS = [
    # A
    (f"SPXW {E1} 5000 P", D1, "10:00:00", -2, 0.65, 0.20, -2.10, 0.0, "O"),
    (f"SPXW {E1} 4950 P", D1, "10:00:00", 2, 0.30, 0.10, -2.10, 0.0, "O"),
    # P
    (f"SPXW {E1} 4900 P", D1, "10:15:00", -2, 0.40, 0.20, -2.10, 0.0, "O"),
    (f"SPXW {E1} 4850 P", D1, "10:15:00", 2, 0.15, 0.10, -2.10, 0.0, "O"),
    # B
    (f"SPXW {E1} 4990 P", D1, "11:00:00", -1, 1.20, 1.00, -1.05, 0.0, "O"),
    (f"SPXW {E1} 4940 P", D1, "11:00:00", 1, 0.50, 0.40, -1.05, 0.0, "O"),
    # F
    (f"SPXW {E1} 4980 P", D1, "11:30:00", -1, 0.80, 0.70, -1.05, 0.0, "O"),
    (f"SPXW {E1} 4930 P", D1, "11:30:00", 1, 0.35, 0.30, -1.05, 0.0, "O"),
    # C
    (f"SPXW {E1} 5100 C", D1, "12:00:00", -10, 1.40, 1.20, -6.50, 0.0, "O"),
    (f"SPXW {E1} 5150 C", D1, "12:00:00", 10, 0.60, 0.50, -6.50, 0.0, "O"),
    # F's short closes and G's long opens in one C;O row; G's short in the same second
    (f"SPXW {E1} 4980 P", D1, "12:15:00", 2, 1.50, 1.40, -2.10, -72.10, "C;O"),
    (f"SPXW {E1} 5030 P", D1, "12:15:00", -1, 3.00, 2.90, -1.05, 0.0, "O"),
    # B closes as a combo
    (f"SPXW {E1} 4990 P", D1, "13:30:15", 1, 3.10, 3.20, -1.05, -192.10, "C"),
    (f"SPXW {E1} 4940 P", D1, "13:30:15", -1, 1.00, 1.10, -1.05, 47.90, "C"),
    # P closes one of two spreads
    (f"SPXW {E1} 4900 P", D1, "14:00:00", 1, 1.25, 1.30, -1.05, -87.10, "C;P"),
    (f"SPXW {E1} 4850 P", D1, "14:00:00", -1, 0.45, 0.50, -1.05, 27.90, "C;P"),
    # Expiries of day 1
    (f"SPXW {E1} 5000 P", D1, "16:20:00", 2, 0.0, 0.0, 0.0, 127.90, "C;Ep"),
    (f"SPXW {E1} 4950 P", D1, "16:20:00", -2, 0.0, 0.0, 0.0, -62.10, "C;Ep"),
    (f"SPXW {E1} 4900 P", D1, "16:20:00", 1, 0.0, 0.0, 0.0, 38.95, "C;Ep"),
    (f"SPXW {E1} 4850 P", D1, "16:20:00", -1, 0.0, 0.0, 0.0, -16.05, "C;Ep"),
    (f"SPXW {E1} 4930 P", D1, "16:20:00", -1, 0.0, 0.0, 0.0, -36.05, "C;Ep"),
    (f"SPXW {E1} 5030 P", D1, "16:20:00", 1, 0.0, 0.0, 0.0, 298.95, "C;Ep"),
    (f"SPXW {E1} 4980 P", D1, "16:20:00", -1, 0.0, 0.0, 0.0, -151.05, "C;Ep"),
    (f"SPXW {E1} 5100 C", D1, "16:20:00", 10, 0.0, 0.0, 0.0, 1393.50, "C;Ep"),
    (f"SPXW {E1} 5150 C", D1, "16:20:00", -10, 0.0, 0.0, 0.0, -606.50, "C;Ep"),
    # E
    (f"SPXW {E2} 5020 P", D2, "10:00:00", -1, 0.90, 0.80, -1.05, 0.0, "O"),
    (f"SPXW {E2} 4970 P", D2, "10:00:00", 1, 0.40, 0.30, -1.05, 0.0, "O"),
    # H, then its wing roll
    (f"SPXW {E2} 5050 C", D2, "10:30:00", -1, 1.00, 0.90, -1.05, 0.0, "O"),
    (f"SPXW {E2} 5100 C", D2, "10:30:00", 1, 0.30, 0.20, -1.05, 0.0, "O"),
    (f"SPXW {E2} 5050 C", D2, "13:00:00", 1, 0.40, 0.30, -1.05, 57.90, "C"),
    (f"SPXW {E2} 5060 C", D2, "13:00:00", -1, 0.30, 0.20, -1.05, 0.0, "O"),
    # Expiries of day 2: E's short is assigned (cash-settled at 15.00)
    (f"SPXW {E2} 5020 P", D2, "16:20:00", 1, 0.0, 15.00, 0.0, -1411.05, "A;C"),
    (f"SPXW {E2} 4970 P", D2, "16:20:00", -1, 0.0, 0.0, 0.0, -41.05, "C;Ep"),
    (f"SPXW {E2} 5100 C", D2, "16:20:00", -1, 0.0, 0.0, 0.0, -31.05, "C;Ep"),
    (f"SPXW {E2} 5060 C", D2, "16:20:00", 1, 0.0, 0.0, 0.0, 28.95, "C;Ep"),
    # Another underlying: kept by load_activity_trades, ignored by spread_tries
    ("ACME 21JUN30 50 C", D1, "10:05:00", 1, 2.00, 2.10, -0.65, 0.0, "O"),
    ("ACME 21JUN30 50 C", D2, "10:05:00", -1, 2.50, 2.40, -0.65, 48.70, "C"),
]

# The P/L of every SPXW row above, by try (hand-computed; the tests check the loader against it).
TRY_PNL = {"A": 65.80, "B": -144.20, "C": 787.00, "F": -108.15, "G": 147.90, "P": -36.30,
           "E": -1452.10, "H": 26.85}
WING_ROLL_PNL = 28.95

SETTLEMENTS = [(f"{D2}, 16:20:00", f"Assignment ( SPXW {E2} 5020 P )", -1500.00)]


def _money(x: float) -> str:
    return f"{x:,.2f}"


def _price(x: float) -> str:
    return f"{x:g}"


def activity_statement_text() -> str:
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["Statement", "Header", "Field Name", "Field Value"])
    w.writerow(["Statement", "Data", "Title", "Activity Statement"])
    w.writerow(["Account Information", "Header", "Field Name", "Field Value"])
    w.writerow(["Account Information", "Data", "Account", ACCOUNT])
    w.writerow(TRADES_HEADER)
    for sym, d, tm, qty, tp, cp, comm, rpl, code in OPTION_FILLS:
        proceeds = -qty * tp * 100
        w.writerow(["Trades", "Data", "Order", OPT, "USD", ACCOUNT, sym, f"{d}, {tm}",
                    str(qty), _price(tp), _price(cp), _money(proceeds), _money(comm), "",
                    _money(rpl), "0", code])
    w.writerow(["Trades", "SubTotal", "", OPT, "USD", "", "SPXW", "", "", "", "", "0", "0", "",
                "0", "0", ""])
    # A second header for another asset category, without the Account column
    w.writerow([c for c in TRADES_HEADER if c != "Account"])
    w.writerow(["Trades", "Data", "Order", "Stocks", "USD", "ACME", f"{D1}, 09:45:00", "10",
                "50", "50.5", "-500", "-1", "501", "0", "5", "O"])
    w.writerow(["Trades", "Data", "Order", "Forecast Contracts by ForecastEx", "USD",
                "ACME rain 2030", D1, "-100", "0.4", "0.5", "40", "0", "0", "0", "0", "C;S1"])
    w.writerow(["Trades", "Total", "", "", "USD", "", "", "", "", "", "", "0", "0", "", "0",
                "0", ""])
    w.writerow(["Option Cash Settlements", "Header", "Currency", "Account", "Date",
                "Description", "Amount", ""])
    for when, desc, amount in SETTLEMENTS:
        w.writerow(["Option Cash Settlements", "Data", "USD", ACCOUNT, when, desc,
                    _money(amount), ""])
    w.writerow(["Option Cash Settlements", "Data", "Total", "", "", "",
                _money(sum(a for *_, a in SETTLEMENTS)), ""])
    return buf.getvalue()


def write_activity_statement(directory: Path) -> Path:
    path = Path(directory) / "activity_statement.csv"
    # IBKR writes a UTF-8 BOM
    path.write_text("﻿" + activity_statement_text(), encoding="utf-8")
    return path
