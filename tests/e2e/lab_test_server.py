"""Entry point for the hermetic e2e server with ONE extra job kind that exists only in tests.

    python -m tests.e2e.lab_test_server        (what hermetic_server(module=...) starts)

The hermetic server runs with IB down, so no real history job can stay running long enough for a
browser test to reload the page under it: a fetch is refused at once and an import finishes in
milliseconds. ``e2e_hold`` is a stand-in that reports 40% and waits for Cancel, so a test can start
it through the ordinary ``POST /api/lab/jobs`` and check how the page picks it up again.

It is registered here, before the real server module runs as ``__main__``, so no production module
knows about it and nothing outside the test processes that choose this entry point can start it.
``runpy`` runs the server exactly as ``python -m spx_trade_desk.server`` would (same ``__main__``
module, same signal handling); the Lab job registry is the one the server then imports, because
this launcher only imports ``sim.lab_jobs``, never the server.
"""
import runpy
import time

from spx_trade_desk.sim import lab_jobs

HOLD_KIND = "e2e_hold"
HOLD_LIMIT_S = 120.0            # a job nobody cancels still ends, so a crashed test frees the slot


def _hold(params, ctx):
    deadline = time.monotonic() + HOLD_LIMIT_S
    while not ctx.cancelled() and time.monotonic() < deadline:
        ctx.progress(0.4, "Holding for the test: 40% done")
        time.sleep(0.2)
    return {}


lab_jobs.register(HOLD_KIND, _hold)

if __name__ == "__main__":
    runpy.run_module("spx_trade_desk.server", run_name="__main__", alter_sys=True)
