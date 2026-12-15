"""Repository-relative resource locations.

The single place that derives paths from the repository root. Every other
module imports from here rather than computing ``Path(__file__).parent``
itself, so that relocating a module cannot silently change which file it
reads.

Resolution is anchored to this file's location, never to the current working
directory.
"""

import os
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

CONFIG_DIR = REPO_ROOT / "config"
# Env override lets the hermetic e2e server keep drafts out of the real config/.
LAB_DRAFTS_PATH = Path(os.getenv("LAB_DRAFTS_PATH", CONFIG_DIR / "lab_drafts.json"))
STATIC_DIR = REPO_ROOT / "static"
DOCS_DIR = REPO_ROOT / "docs"
EXPERIMENTS_DIR = DOCS_DIR / "experiments"

REPORTS_DIR = REPO_ROOT / "reports"
REPORT_DATA_DIR = REPORTS_DIR / "data"
# Env override lets the hermetic e2e server keep validation reports out of the real reports/output/.
REPORT_OUTPUT_DIR = Path(os.getenv("REPORT_OUTPUT_DIR", REPORTS_DIR / "output"))

# Strategy Lab run files (gitignored with the rest of reports/output/). Resolved at call
# time by sim/lab_jobs.py so tests and the hermetic e2e server can redirect it.
LAB_RUNS_DIR = Path(os.getenv("LAB_RUNS_DIR", REPORT_OUTPUT_DIR / "lab"))

# An explicit DOTENV_PATH override keeps working, matching the behaviour of the
# former config.py. If it is set to a relative path it stays cwd-relative.
ENV_PATH = Path(os.getenv("DOTENV_PATH", REPO_ROOT / ".env"))

# Local 0DTE chain library written by the chain recorder (gitignored; never committed).
CHAIN_LIBRARY_DIR = Path(os.getenv("CHAIN_LIBRARY_DIR", REPO_ROOT / "data" / "chain_library"))

# Historical replay store: per-day bars, reconstructed fills and the fill calibration
# (gitignored; real statement-derived data never leaves this directory).
HISTORY_DIR = Path(os.getenv("HISTORY_DIR", REPO_ROOT / "data" / "history"))
FILLS_DIR = HISTORY_DIR / "fills"
FILL_CALIBRATION_PATH = HISTORY_DIR / "fill_calibration.json"
