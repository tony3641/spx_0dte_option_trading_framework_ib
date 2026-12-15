# tests/e2e/test_sim_ui_playwright.py
"""UI end-to-end: real server + real browser + real engine (small hermetic run)."""
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time

import pytest

pw = pytest.importorskip("playwright.sync_api")

from tests.e2e.hermetic_server import LAB_DRAWER_SEEN_JS   # noqa: E402

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
FIXTURE = os.path.join(ROOT, "tests", "fixtures", "SPX_1min_10d.csv")
_CFG_DIR = tempfile.mkdtemp(prefix="spx-e2e-sim-config-")   # never the real config/
STRAT_PATH = os.path.join(_CFG_DIR, "strategies.json")


def _plot_info(page, chart_id):
    """Read Plotly's full-data/layout for a chart div via the page's own Plotly object."""
    return page.evaluate(
        """(cid) => {
            const gd = document.getElementById(cid);
            if (!gd || !gd._fullData) return null;
            const xt = gd.layout.xaxis, yt = gd.layout.yaxis;
            return {
                n: gd._fullData.length,
                showlegend: !!(gd.layout.showlegend === true
                               || (gd.layout.showlegend === undefined && gd._fullData.length > 1)),
                names: gd._fullData.map(d => d.name),
                xaxis_title: xt && xt.title ? (xt.title.text || null) : null,
                yaxis_title: yt && yt.title ? (yt.title.text || null) : null,
                ticktext: xt && xt.ticktext ? xt.ticktext : null,
            };
        }""",
        chart_id,
    )


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _ensure_hermetic_strategies() -> bool:
    """Write a minimal strategies.json so the server loads >=1 strategy.

    config/strategies.json is git-ignored and absent in a clean checkout; without it the
    live strategy list is empty and the Lab cannot copy a draft from it. This is the ONLY thing
    that makes the run possible (the run config is otherwise strategy-agnostic). Returns True
    if we wrote it (so the caller removes it in teardown).
    """
    if os.path.exists(STRAT_PATH):
        return False
    os.makedirs(os.path.dirname(STRAT_PATH), exist_ok=True)
    strategies = {
        "Main": {
            "name": "Main", "direction": "bull_put",
            "conditions": [
                {"kind": "short_delta", "enabled": True, "params": {"min": 0.3, "max": 0.45}},
                {"kind": "spread_width", "enabled": True, "params": {"min": 40, "max": 65}},
                {"kind": "credit", "enabled": True, "params": {"min": 3.0}},
                {"kind": "entry_window", "enabled": True, "params": {"start": "09:35", "end": "10:00"}},
            ],
            "exit_rules": {"take_profit": None, "stop_loss": {"multiplier": 6.0}, "hold_to_expire": False},
            "auto_execute": False, "armed": False, "target_expiry": "", "budget": 40000.0,
            "run_days": [0, 1, 2, 3, 4], "short_day_enabled": True,
            "run_on_fomc": True, "run_on_nfp": True, "parent_name": "",
            "subsequent_triggers": [], "trigger_logic": "any",
        }
    }
    with open(STRAT_PATH, "w") as f:
        json.dump(strategies, f, indent=2)
    return True


@pytest.fixture(scope="module")
def server_url():
    wrote_strat = _ensure_hermetic_strategies()
    proc = None
    dotenv = None
    try:
        port = _free_port()
        env = dict(os.environ, SERVER_PORT=str(port), SERVER_HOST="127.0.0.1")
        # Strip Discord secrets: an ambient DISCORD_TOKEN makes the child server spend
        # ~15s on a Discord login (on top of the IB-down connect timeout), which can push
        # boot past the deadline and fail the test spuriously.
        for k in list(env):
            if k.startswith("DISCORD_"):
                env.pop(k, None)
        # ...and the repo .env carries the same token back in: config.load_dotenv() reads
        # it into os.environ at import, so popping the variables above is not enough.
        # Point the child at an empty .env so boot stays hermetic (IB timeout only).
        fd, dotenv = tempfile.mkstemp(suffix=".env")
        os.close(fd)
        env["DOTENV_PATH"] = dotenv
        # Keep the boot hermetic against a live IB gateway too: server.py gates its HTTP
        # listener behind the IB setup (connect_ib + a full chain prefetch), and in an
        # environment where IB is actually reachable that prefetch can blow the 30s deadline.
        # Point IB at a closed port so the connect fails fast (ECONNREFUSED) and the server
        # comes up exactly as it does in CI.
        env["STRATEGIES_PATH"] = STRAT_PATH
        env["LAB_DRAFTS_PATH"] = os.path.join(_CFG_DIR, "lab_drafts.json")
        env["IB_HOST"] = "127.0.0.1"
        env["IB_PORT"] = str(port + 1)
        # Never read the developer's history store or fill calibration (the run's costs
        # resolve it): point the child at a directory that does not exist.
        env["HISTORY_DIR"] = os.path.join(tempfile.gettempdir(), "spx-e2e-no-history")
        proc = subprocess.Popen([sys.executable, "-m", "spx_trade_desk.server"], env=env,
                                stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT)
        url = f"http://127.0.0.1:{port}"
        deadline = time.time() + 60
        import urllib.request
        while time.time() < deadline:
            try:
                urllib.request.urlopen(f"{url}/api/state", timeout=1)
                break
            except Exception:
                time.sleep(0.3)
        else:
            pytest.fail("server did not start within 60s")
        yield url
    finally:
        if proc is not None:
            try:
                proc.send_signal(signal.SIGINT)
            except (ValueError, OSError):
                # Windows: Popen.send_signal does not support SIGINT (signal 2).
                proc.terminate()
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
        if dotenv and os.path.exists(dotenv):
            os.remove(dotenv)
        # Unconditional hermetic cleanup: always run even when boot failed before yield,
        # so a stray config/strategies.json never leaks into later runs.
        shutil.rmtree(_CFG_DIR, ignore_errors=True)

def _api(url, path, method="GET", body=None):
    import urllib.request
    req = urllib.request.Request(
        url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read() or b"null")


def _fresh_draft_of_main(url, multiplier=None):
    """Replace all drafts with one copy of the live ``Main`` (optionally with its own stop)."""
    import urllib.parse
    for d in _api(url, "/api/lab/drafts")["drafts"]:
        _api(url, "/api/lab/drafts/" + urllib.parse.quote(d["name"]), "DELETE")
    name = _api(url, "/api/lab/drafts/copy", "POST", {"live_name": "Main"})["names"][0]
    if multiplier is not None:
        d = {x["name"]: x for x in _api(url, "/api/lab/drafts")["drafts"]}[name]["strategy"]
        d["exit_rules"]["stop_loss"] = {"multiplier": multiplier}
        _api(url, "/api/lab/drafts/" + urllib.parse.quote(name), "PUT", d)
    return name


def _open_mc(page, url, multiplier=None):
    """Make one draft of the live ``Main`` (the live list loads over the websocket), open the Lab
    on its Monte Carlo page and expand the run settings."""
    page.add_init_script(LAB_DRAWER_SEEN_JS)         # no price history here: keep the Data drawer shut
    page.goto(f"{url}/#lab")
    page.wait_for_function("() => (state.strategies || []).some(s => s.name === 'Main')",
                           timeout=30_000)
    name = _fresh_draft_of_main(url, multiplier)
    page.click('button[data-tab="lab"]')
    page.wait_for_function(
        "document.querySelectorAll('#labPicker option').length > 0", timeout=30_000)
    page.click("#simRunSettings > summary")
    page.wait_for_selector("#simSource", state="visible")
    return name


def _small_run_settings(page):
    page.select_option("#simSource", "csv")
    page.fill("#simCsvPath", FIXTURE)
    page.select_option("#simBarSize", "1m")
    page.fill("#simLookback", "10")
    page.fill("#simPaths", "40")
    page.fill("#simSeed", "7")
    page.fill("#simEquity", "100000")


def test_simulation_tab_runs_and_renders(server_url):
    # Earlier modules in the suite import server.py, which switches the asyncio
    # event-loop policy to Selector on Windows (needed by the IB client). Playwright's
    # sync API spawns a Node subprocess, which requires a Proactor loop on Windows
    # (a Selector loop raises NotImplementedError on subprocess transports) — so flip
    # the policy for the Playwright session and restore it afterwards.
    import asyncio
    prev_policy = None
    if os.name == "nt":
        prev_policy = asyncio.get_event_loop_policy()
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch()
            context = browser.new_context(accept_downloads=True)
            page = context.new_page()
            _open_mc(page, server_url)
            _small_run_settings(page)
            page.click("#simRun")
            page.wait_for_selector(".sim-tile", timeout=180_000)
            tiles = page.locator(".sim-tile").count()
            assert tiles >= 6
            assert page.locator("#simSweep tr[data-i]").count() >= 1
            # Plotly emits more than one .main-svg per chart in the bundled version, so
            # just assert the histogram actually drew (>=1) rather than an exact count.
            assert page.locator("#simHist .main-svg").count() >= 1

            # --- report readability: per-metric help chips, chart headers, chart anatomy ---
            assert page.locator(".sim-tile .help").count() >= 6     # "?" chip on each tile
            assert page.locator(".sim-chart-head").count() == 4     # header above each chart
            hist = _plot_info(page, "simHist")
            fan = _plot_info(page, "simFan")
            dd = _plot_info(page, "simDD")
            spot = _plot_info(page, "simSpotFan")
            # axis titles on every chart
            assert hist and hist["xaxis_title"] and hist["yaxis_title"]
            assert dd and dd["xaxis_title"] and dd["yaxis_title"]
            assert fan and fan["xaxis_title"] and fan["yaxis_title"]
            # fan: named percentile traces + a legend + clock-tick labels (time of day)
            assert len(fan["names"]) == 5
            assert fan["showlegend"] is True
            assert fan["ticktext"] and any(":" in t for t in fan["ticktext"])
            # SPX fan (top): 20 every-5% percentile curves p0..p95, median anchored, legended
            assert spot and spot["xaxis_title"] and spot["yaxis_title"]
            assert len(spot["names"]) == 20
            assert spot["names"][10] == "p50"
            assert spot["showlegend"] is True
            assert spot["ticktext"] and any(":" in t for t in spot["ticktext"])

            page.screenshot(path=os.path.join(ROOT, "docs", "screenshot_sim.png"), full_page=False)

            # --- export report: one AI-readable JSON holding everything on the page ---
            with page.expect_download() as dl_info:
                page.click("#simExport")
            with open(dl_info.value.path(), encoding="utf-8") as f:
                report = json.load(f)
            assert report["report_kind"] == "spx_0dte_sim"
            for key in ("schema_version", "exported_at", "run_config", "meta",
                        "spx_fan", "cells", "glossary"):
                assert key in report, f"missing report key: {key}"
            assert report["run_config"]["n_paths"] == 40            # config captured at run time
            assert len(report["cells"]) >= 1
            assert len(report["spx_fan"]["values"]) == 20
            assert report["glossary"]["tiles"]                      # tile help text captured

            # --- force clear: report back to its initial blank state ---
            page.click("#simClear")
            assert page.locator(".sim-tile").count() == 0
            assert page.locator("#simHist .main-svg").count() == 0
            assert page.locator("#simSpotFan .main-svg").count() == 0
            assert page.locator("#simExport[disabled]").count() == 1
            browser.close()
    finally:
        if prev_policy is not None:
            asyncio.set_event_loop_policy(prev_policy)


def test_settings_modal_exposes_sim_workers(server_url):
    """Gear modal: sim worker field renders, is prefilled from the server, and Apply
    posts the value. The POST is intercepted — the live endpoint writes the repo .env,
    which a UI test must not mutate (that contract is covered in test_settings_api.py).
    """
    import asyncio
    prev_policy = None
    if os.name == "nt":
        prev_policy = asyncio.get_event_loop_policy()
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            posted = {}

            def handle(route):
                if route.request.method == "POST":
                    posted.update(json.loads(route.request.post_data))
                    route.fulfill(status=200, content_type="application/json",
                                  body=json.dumps({"ok": True, "workers": 2,
                                                   "cpu_count": 8, "persisted": True}))
                else:
                    route.continue_()

            page.route("**/api/settings/sim", handle)
            page.goto(server_url)
            page.click("#settingsBtn")
            page.wait_for_selector("#setSimWorkers", state="visible")
            assert page.input_value("#setSimWorkers").isdigit()      # prefilled from server
            assert "auto" in page.inner_text("#setSimWorkersHint").lower()
            page.fill("#setSimWorkers", "2")
            page.click("#setSimApplyBtn")
            page.wait_for_function(
                "() => document.getElementById('setSimResult').textContent.includes('Applied')",
                timeout=10_000)
            assert posted == {"workers": 2}
            assert "2 process" in page.inner_text("#setSimResult")
            browser.close()
    finally:
        if prev_policy is not None:
            asyncio.set_event_loop_policy(prev_policy)


def test_sim_tab_posts_its_stop_slippage_as_stop_extra(server_url):
    """The "Stop slippage (pts)" field is the Monte Carlo's stop slippage: the run request
    carries it as stop_extra and leaves stop_slippage to the server's default ("auto" =
    stop_extra on the Monte Carlo). The POST is intercepted: no run starts."""
    import asyncio
    prev_policy = None
    if os.name == "nt":
        prev_policy = asyncio.get_event_loop_policy()
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            posted = {}

            def handle(route):
                posted.update(json.loads(route.request.post_data))
                route.fulfill(status=400, content_type="application/json",
                              body=json.dumps({"detail": "intercepted"}))

            page.route("**/api/sim/run", handle)
            _open_mc(page, server_url)
            page.fill("#simStopExtra", "0.35")
            page.click("#simRun")
            page.wait_for_function(
                "() => document.getElementById('simStatus').textContent.includes('intercepted')",
                timeout=10_000)
            assert posted["stop_extra"] == 0.35
            assert "stop_slippage" not in posted
            help_text = page.locator("#simStopExtra").locator("xpath=..").text_content()
            assert "trigger + this" not in help_text            # the pre-mark fill rule
            assert "mark" in help_text and "width" in help_text
            browser.close()
    finally:
        if prev_policy is not None:
            asyncio.set_event_loop_policy(prev_policy)


def _proactor():
    import asyncio
    prev = None
    if os.name == "nt":
        prev = asyncio.get_event_loop_policy()
        asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())
    return prev


def _restore(prev):
    import asyncio
    if prev is not None:
        asyncio.set_event_loop_policy(prev)


def test_run_uses_draft_not_live(server_url):
    """A live strategy and a same-named draft with a different stop: the run posts the draft's
    rules (strategy + children), not the live ones. Observable chosen: the POST /api/sim/run body
    (cells report sl_multiplier null when the sweep is blank, so the result cannot show the stop);
    the real run is let through and must complete."""
    prev = _proactor()
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            posted = {}

            def handle(route):
                posted.update(json.loads(route.request.post_data))
                route.continue_()

            page.route("**/api/sim/run", handle)
            assert _open_mc(page, server_url, multiplier=2.5) == "Main"
            assert page.locator("#simStrategy").count() == 0      # the strategy picker is gone
            assert page.locator("#simMode").count() == 0
            assert not page.is_visible("#simWithChildren")        # draft has no children
            _small_run_settings(page)
            page.click("#simRun")
            page.wait_for_selector(".sim-tile", timeout=180_000)
            assert posted["strategy_name"] == "Main"
            assert posted["strategy"]["exit_rules"]["stop_loss"] == {"multiplier": 2.5}
            assert posted["children"] == [] and posted["mode"] == "single"
            browser.close()
    finally:
        _restore(prev)


def test_a_child_draft_is_not_run_on_its_own(server_url):
    """A child's entries depend on its parent. Replay and Tune refuse a child draft named on
    its own; the Monte Carlo page turns Run off with the same kind of reason and hint."""
    prev = _proactor()
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            _open_mc(page, server_url)
            drafts = {d["name"]: d for d in _api(server_url, "/api/lab/drafts")["drafts"]}
            child = json.loads(json.dumps(drafts["Main"]["strategy"]))
            child["name"] = "MainChild"
            child["parent_name"] = "Main"
            _api(server_url, "/api/lab/drafts/MainChild", "PUT", child)
            page.evaluate("() => StrategyLab.onShow()")
            page.wait_for_function(
                "() => document.querySelectorAll('#labPicker option').length >= 2", timeout=10_000)
            starts = []
            page.on("request", lambda r: starts.append(r.url)
                    if r.method == "POST" and r.url.endswith("/api/sim/run") else None)
            page.select_option("#labPicker", "MainChild")
            page.wait_for_function("() => document.getElementById('simRun').disabled")
            why = page.inner_text("#simWhy")
            assert "'MainChild' is a child of 'Main'" in why
            assert "run its parent, which runs the whole family" in why
            assert "Select or create 'Main' (top left)" in why
            tip = page.locator("#simRun + .help .tooltip").text_content()
            assert "child draft cannot be run on its own" in tip
            page.click("#simRun", force=True)
            page.wait_for_timeout(300)
            assert starts == []
            # Selecting the parent turns Run back on and clears the reason.
            page.select_option("#labPicker", "Main")
            page.wait_for_function("() => !document.getElementById('simRun').disabled")
            assert page.inner_text("#simWhy").strip() == ""
            assert not errors
            browser.close()
    finally:
        _restore(prev)


def test_edit_marks_results_stale(server_url):
    prev = _proactor()
    try:
        with pw.sync_playwright() as p:
            browser = p.chromium.launch()
            page = browser.new_page()
            _open_mc(page, server_url, multiplier=3.0)
            _small_run_settings(page)
            assert not page.is_visible("#simStale")
            page.click("#simRun")
            page.wait_for_selector(".sim-tile", timeout=180_000)
            assert not page.is_visible("#simStale")
            tiles = page.locator(".sim-tile").count()
            # Edit the draft's stop through the Lab's rule editor.
            page.click("#labEditRules")
            page.wait_for_selector("#labRulePanel #slMultiplier", state="visible")
            page.fill("#labRulePanel #slMultiplier", "4")
            page.press("#labRulePanel #slMultiplier", "Tab")
            page.wait_for_selector("#simStale", state="visible", timeout=10_000)
            assert "earlier version" in page.inner_text("#simStale")
            assert page.locator(".sim-tile").count() == tiles      # old numbers stay visible
            page.click("#simRun")
            page.wait_for_function(
                "() => !document.querySelector('#simStale').offsetParent", timeout=10_000)
            page.wait_for_selector(".sim-tile", timeout=180_000)
            assert not page.is_visible("#simStale")
            browser.close()
    finally:
        _restore(prev)
