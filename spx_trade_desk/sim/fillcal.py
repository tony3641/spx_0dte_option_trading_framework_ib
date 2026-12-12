"""Fill calibration: skew correction, exit slippage and commissions fitted from real fills.

Stub until the calibration builder lands: ``load_calibration`` always reports that no
calibration exists, so every "calibrated" config value falls back (with a run warning) to
its legacy default. The builder keeps this signature.

Callers pass ``FILL_CALIBRATION_PATH`` read from this module at call time, so the test
session's isolation (which repoints the module attribute) reaches them.
"""
from pathlib import Path
from typing import Optional

from spx_trade_desk.resources import FILL_CALIBRATION_PATH


def load_calibration(path: Path = FILL_CALIBRATION_PATH) -> Optional[object]:
    """The fitted calibration at ``path``, or None when there is none (always None for now)."""
    return None
