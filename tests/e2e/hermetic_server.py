"""Start the real dashboard server for browser tests, with IB pointed at a closed port.

The server comes up with ``connected: false`` and no background loops, so a test can drive the
page by injecting messages into ``handleMessage()`` without any IB traffic.
"""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from contextlib import contextmanager

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# An init script for a browser context that opens the Strategy Lab without the Data & costs drawer
# popping up on its own (it does that the first time the Lab opens with no usable price history,
# and these servers start with an empty store). It sets the flag static/js/lab-data.js reads.
LAB_DRAWER_SEEN_JS = "try { sessionStorage.setItem('spx0dte.labDataSeen', '1'); } catch (e) {}"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@contextmanager
def hermetic_server(deadline_s: float = 60.0, seed_strategies: dict | None = None, *,
                    history_dir: str | None = None, module: str = "spx_trade_desk.server",
                    extra_env: dict | None = None):
    """``seed_strategies`` ({name: strategy dict}) is written to the child's strategies file before
    boot. Strategy saves and Lab drafts go to a temp dir, never to the repo's config/.

    ``history_dir`` is the 1-minute history store the Lab reads and imports into (``HISTORY_DIR``);
    None gives an empty temp dir, so a developer's real store never reaches a test. Saved Lab runs
    (``LAB_RUNS_DIR``) and validation reports (``REPORT_OUTPUT_DIR``) always go to temp dirs.
    ``module`` is the ``python -m`` entry point, for a launcher that adds test-only pieces before
    it runs the server (``tests/e2e/lab_test_server.py``).
    ``extra_env`` is added to the child's environment last (a replay test points ``CHAIN_LIBRARY_DIR``
    at a folder that does not exist and sets ``SIM_WORKERS=1`` so a run needs no process pool)."""
    port = _free_port()
    cfg_dir = tempfile.mkdtemp(prefix="spx-e2e-config-")
    strategies_path = os.path.join(cfg_dir, "strategies.json")
    if seed_strategies:
        with open(strategies_path, "w", encoding="utf-8") as f:
            json.dump(seed_strategies, f)
    env = dict(os.environ, SERVER_PORT=str(port), SERVER_HOST="127.0.0.1")
    # Strip Discord secrets (an ambient token adds a ~15s login to boot) and point the child at
    # an empty .env, since config.load_dotenv() would otherwise read the repo .env back in.
    for k in list(env):
        if k.startswith("DISCORD_"):
            env.pop(k, None)
    fd, dotenv = tempfile.mkstemp(suffix=".env")
    os.close(fd)
    env["DOTENV_PATH"] = dotenv
    env["STRATEGIES_PATH"] = strategies_path
    env["LAB_DRAFTS_PATH"] = os.path.join(cfg_dir, "lab_drafts.json")
    env["LAB_RUNS_DIR"] = os.path.join(cfg_dir, "lab_runs")
    env["REPORT_OUTPUT_DIR"] = os.path.join(cfg_dir, "reports")
    history = history_dir if history_dir is not None else os.path.join(cfg_dir, "history")
    os.makedirs(history, exist_ok=True)
    env["HISTORY_DIR"] = str(history)
    env["IB_HOST"] = "127.0.0.1"
    env["IB_PORT"] = str(_free_port())          # nothing listens there: connect fails fast
    env.update({k: str(v) for k, v in (extra_env or {}).items()})
    # cwd=ROOT so ``-m`` imports this checkout's package (a worktree), not the editable install.
    proc = subprocess.Popen([sys.executable, "-m", module], env=env, cwd=ROOT,
                            stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
    url = f"http://127.0.0.1:{port}"
    try:
        end = time.time() + deadline_s
        while time.time() < end:
            if proc.poll() is not None:
                raise RuntimeError(f"hermetic server exited early (code {proc.returncode})")
            try:
                urllib.request.urlopen(f"{url}/api/state", timeout=1)
                break
            except Exception:
                time.sleep(0.3)
        else:
            raise RuntimeError("hermetic server did not start in time")
        yield url
    finally:
        try:
            proc.send_signal(signal.SIGINT)
        except (ValueError, OSError):
            proc.terminate()                     # Windows: no SIGINT through Popen
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            proc.kill()
        if os.path.exists(dotenv):
            os.remove(dotenv)
        shutil.rmtree(cfg_dir, ignore_errors=True)
