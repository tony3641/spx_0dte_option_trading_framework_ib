"""Entry point for the hermetic e2e server with job kinds that hold, for tests only.

    python -m tests.e2e.lab_test_server        (what hermetic_server(module=...) starts)

The hermetic server runs with IB down, so no real history job can stay running long enough for a
browser test to reload the page under it: a fetch is refused at once and an import finishes in
milliseconds. A small replay finishes in a couple of seconds, too fast to click Cancel on reliably.
So three stand-ins wait for Cancel instead of working, and a test starts them through the ordinary
``POST /api/lab/jobs``:

* ``e2e_hold``: a job kind of its own (a job that is not a history job, nor a replay);
* ``history_import`` and ``replay`` with ``"e2e_hold": true`` in their params: the same kinds the
  pages follow, held. Without that param they run the real runner, untouched.

A held job reports 40% and ends only when it is cancelled (or after ``HOLD_LIMIT_S``).

They are registered here, before the real server module runs as ``__main__``, so no production
module knows about them and nothing outside the test processes that choose this entry point can
start one. ``runpy`` runs the server exactly as ``python -m spx_trade_desk.server`` would (same
``__main__`` module, same signal handling); the Lab job registry is the one the server then imports,
because this launcher only imports ``sim.lab_jobs``, never the server.
"""
import runpy
import time

from spx_trade_desk.sim import lab_jobs

HOLD_KIND = "e2e_hold"
HOLD_PARAM = "e2e_hold"
HOLD_LIMIT_S = 120.0            # a job nobody cancels still ends, so a crashed test frees the slot
HELD_KINDS = ("history_import", "replay")


def _hold(params, ctx):
    deadline = time.monotonic() + HOLD_LIMIT_S
    while not ctx.cancelled() and time.monotonic() < deadline:
        ctx.progress(0.4, "Holding for the test: 40% done")
        time.sleep(0.2)
    return {}


def _holdable(kind):
    """Register ``kind`` again: held when its params say so, the real runner otherwise."""
    real = lab_jobs._RUNNERS[kind]

    def runner(params, ctx):
        if isinstance(params, dict) and params.get(HOLD_PARAM):
            return _hold(params, ctx)
        return real(params, ctx)

    lab_jobs.register(kind, runner)


lab_jobs.register(HOLD_KIND, _hold)
for _kind in HELD_KINDS:
    _holdable(_kind)

if __name__ == "__main__":
    runpy.run_module("spx_trade_desk.server", run_name="__main__", alter_sys=True)
