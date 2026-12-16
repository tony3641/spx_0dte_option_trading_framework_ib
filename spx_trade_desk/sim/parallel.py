"""Process-pool execution of simulation chunks.

One task = one (sweep cell, chunk) pair. The serial and parallel paths both run
``compute_chunk``, so a parallel run yields the same trials, in the same order,
as the serial path: the RNG stream is a pure function of
``SeedSequence(entropy=cfg.seed, spawn_key=(cell_index, chunk_index))`` and
results are reassembled by index, never by completion order.

Processes (not threads): the hot loop in ``sim_engine.run_exits`` is per-path
Python, which the GIL serializes. Workers must be spawned (Windows default),
so the task payload is pickled — the model, config, strategy, ladder and run price
source are plain classes/dataclasses/arrays; the paths are regenerated inside the worker rather
than shipped. The run's costs (``engine.resolve_costs``) are resolved once in the parent and
shipped too, so a worker never reads the fill calibration itself.
"""
import multiprocessing as mp
import os
import sys
from typing import List

import numpy as np

from spx_trade_desk.core import config
from spx_trade_desk.sim.calibrate import CalibratedModel
from spx_trade_desk.sim.config import SimRunConfig
from spx_trade_desk.sim.engine import TrialResult, run_cell, run_family
from spx_trade_desk.sim.paths import simulate_chunk
from spx_trade_desk.sim.price_source import PriceSource
from spx_trade_desk.strategy.models import Strategy


# Auto mode grants one worker per this many paths. A 250-path chunk is ~4s of
# compute, comfortably above the ~2-3s pool startup, so a few hundred paths stay
# in-process and 1000+ fan out. Explicit n_workers/SIM_WORKERS override it.
AUTO_MIN_PATHS_PER_WORKER = 250


def configured_workers() -> int:
    """Operator worker setting, 0 = auto.

    The live ``SIM_WORKERS`` environment value wins (the settings panel writes
    both ``os.environ`` and ``.env``, so it hot-applies without a restart),
    falling back to the ``.env``-backed ``config.SIM_WORKERS``.
    """
    env = os.getenv("SIM_WORKERS")
    if env is not None:
        try:
            return max(0, int(env))
        except ValueError:
            pass
    return max(0, int(config.SIM_WORKERS or 0))


def resolve_workers(cfg: SimRunConfig, n_tasks: int) -> int:
    """Worker-process count for a run with ``n_tasks`` (cell, chunk) tasks.

    An explicit setting — ``cfg.n_workers`` per run, else ``SIM_WORKERS`` — wins
    (1 = serial); otherwise auto: CPU count, capped by the task count and by the
    run's size, so a few hundred paths stay in-process where a pool would cost
    more than it saves.
    """
    explicit = cfg.n_workers or configured_workers()
    if explicit > 0:
        return max(1, min(explicit, n_tasks))
    cpu = max(1, os.cpu_count() or 1)
    by_work = max(1, int(cfg.n_paths) // AUTO_MIN_PATHS_PER_WORKER)
    return max(1, min(cpu, n_tasks, by_work))


def compute_chunk(payload: tuple) -> dict:
    """Evaluate one (cell, chunk) task; the worker entry point.

    Payload is the fixed 12-element picklable tuple of ``chunk_payloads`` (its last
    element is the run's ``engine.resolve_costs`` result); returns the
    trial list plus this chunk's market paths for the first cell (the SPX fan
    is strategy-agnostic, so only one cell needs to ship them back).
    """
    (cfg, model, strategy, children, ladder, source, cell,
     ci, ch, n_here, spot0, costs) = payload
    seed_seq = np.random.SeedSequence(entropy=cfg.seed, spawn_key=(ci, ch))
    paths = simulate_chunk(model, cfg, spot0, n_here, seed_seq)
    if cfg.mode == "family" and children:
        results, total = run_family(model, cfg, strategy, children, paths, ladder,
                                    source=source, costs=costs)
        commission = [sum(rs[p].commission for rs in results.values()) for p in range(n_here)]
        trials = [TrialResult(entered=True, entry_minute=-1, exit_minute=-1,
                              exit_reason="expired", short_strike=0, long_strike=0,
                              width=0, qty=1, fill_credit=0, exit_debit=0,
                              pnl=float(total[p]), commission=float(commission[p]))
                  for p in range(n_here)]
    else:
        trials = run_cell(model, cfg, strategy, paths, ladder,
                          sl_multiplier=cell["sl_multiplier"], k=cell["k"], source=source,
                          costs=costs)
    return dict(ci=ci, ch=ch, trials=trials,
                spots=paths.spots if ci == 0 else None)


def chunk_payloads(cfg: SimRunConfig, model: CalibratedModel, strategy: Strategy,
                   children: List[Strategy], ladder: np.ndarray,
                   source: PriceSource, cells: List[dict], n_chunks: int,
                   spot0: float, costs: tuple) -> List[tuple]:
    """Cartesian (cell, chunk) task list in the serial execution order."""
    out = []
    for ci, cell in enumerate(cells):
        for ch in range(n_chunks):
            n_here = min(cfg.chunk_size, cfg.n_paths - ch * cfg.chunk_size)
            out.append((cfg, model, strategy, children, ladder, source, cell,
                        ci, ch, n_here, spot0, costs))
    return out


_WINDOWS = sys.platform == "win32"
# Windows PROCESS_INFORMATION_CLASS.ProcessPowerThrottling and
# PROCESS_POWER_THROTTLING_STATE {Version, ControlMask, StateMask}.
_PROCESS_POWER_THROTTLING = 4
_EXECUTION_SPEED = 1


def _clear_windows_power_throttling() -> bool:
    """Turn off Windows' execution-speed power throttle (EcoQoS) for this process.

    Windows 11 puts a process it treats as background — the dashboard server launched
    from a hidden/background shell, and the pool workers it spawns — into EcoQoS, which
    keeps its threads on the efficiency cores: on a hybrid CPU a 10-worker pool then
    runs on the 4 efficiency cores while the 6 performance cores stay idle. Clearing
    the throttle in each worker lets the scheduler use every core. Returns whether the
    OS accepted the setting; best-effort, never raises.
    """
    try:
        import ctypes
        from ctypes import wintypes

        class PowerThrottlingState(ctypes.Structure):
            _fields_ = [("Version", wintypes.ULONG), ("ControlMask", wintypes.ULONG),
                        ("StateMask", wintypes.ULONG)]

        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.GetCurrentProcess.restype = ctypes.c_void_p
        kernel32.SetProcessInformation.argtypes = [
            ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
        kernel32.SetProcessInformation.restype = wintypes.BOOL
        state = PowerThrottlingState(1, _EXECUTION_SPEED, 0)   # version 1, speed, off
        ok = kernel32.SetProcessInformation(kernel32.GetCurrentProcess(),
                                            _PROCESS_POWER_THROTTLING,
                                            ctypes.byref(state), ctypes.sizeof(state))
        return bool(ok)
    except Exception:
        return False


def _clear_power_throttling() -> bool:
    """Pool worker initializer: clear the Windows power throttle on this worker."""
    if not _WINDOWS:
        return False
    return _clear_windows_power_throttling()


def spawn_pool(workers: int):
    """Spawn-context worker pool.

    Explicit spawn on every platform: the sim runs inside the server's threaded
    process, and fork would inherit its locks and IB sockets. Every worker runs
    ``_clear_power_throttling`` before taking chunks so hybrid CPUs use all cores.
    """
    return mp.get_context("spawn").Pool(workers, initializer=_clear_power_throttling)
