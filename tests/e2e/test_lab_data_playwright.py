"""The Strategy Lab "Data & costs" drawer, box 1 (static/js/lab-data.js), in a real browser: the
first-run open, the Data chip, the coverage list, importing a CSV, Fetch from IB and a job that is
still running when the page is reloaded.

Hermetic server (tests/e2e/hermetic_server.py): the history store is a temp dir these tests empty and
fill, saved Lab runs go to another, and IB is down. The server is started through
tests/e2e/lab_test_server.py, which adds test-only jobs that wait for Cancel: ``history_import`` with
``"e2e_hold": true`` (a history job, which the drawer follows) and the kinds ``e2e_hold`` and
``replay`` with that param (jobs that are not history jobs, which the drawer must leave alone), so a
reload can be tested under a running job. All data is invented: flat made-up prices on 2099 weekdays,
far past the exchange calendar."""
import asyncio
import json
import time
import urllib.request
from datetime import date, datetime, time as dtime, timedelta
from types import SimpleNamespace

import pandas as pd
import pytest

pytest.importorskip("playwright.sync_api")

from tests.e2e.hermetic_server import hermetic_server            # noqa: E402
from tests.e2e.render_bench import _proactor_policy              # noqa: E402

DAY1, DAY2, DAY3 = date(2099, 1, 5), date(2099, 1, 6), date(2099, 1, 7)
HELD_IMPORT = {"kind": "history_import", "params": {"e2e_hold": True}}    # a history job that waits for Cancel
FRAMES = "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    from playwright.sync_api import sync_playwright
    history = tmp_path_factory.mktemp("lab_history")
    prev = _proactor_policy()
    with hermetic_server(history_dir=str(history), module="tests.e2e.lab_test_server") as url, \
            sync_playwright() as p:
        yield SimpleNamespace(p=p, url=url, history=history)
    if prev is not None:
        asyncio.set_event_loop_policy(prev)


# ---- invented data ---------------------------------------------------------------------------

def _frame(day, first, bars, base):
    """``bars`` one-minute bars of one made-up session, the first stamped ``first``."""
    start = datetime.combine(day, first)
    stamps = [start + timedelta(minutes=i) for i in range(bars)]
    close = [base + 0.01 * i for i in range(bars)]
    return pd.DataFrame({"ts": [s.strftime("%Y-%m-%d %H:%M:%S") for s in stamps], "open": close,
                         "high": [c + 0.05 for c in close], "low": [c - 0.05 for c in close],
                         "close": close})


def _csv(path, day, base, bars=390):
    """An upload as the Import box takes it by default: stamped at the bar OPEN, 09:30..15:59."""
    _frame(day, dtime(9, 30), bars, base).to_csv(path, index=False)
    return path


def _store_day(root, day, *, spx_bars=390, vix1d=True):
    """One session straight into the store, in its own format: stamped at the bar close."""
    for series, base, bars in (("SPX", 4100.0, spx_bars), ("VIX1D", 14.0, 390 if vix1d else 0)):
        if bars:
            path = root / f"{series}_1m_{day.year}.csv"
            _frame(day, dtime(9, 31), bars, base).to_csv(path, mode="a", header=not path.exists(),
                                                         index=False)


def _reset_store(root, *days):
    """Empty the store, then put one full session per ``days`` back."""
    for stale in root.glob("*_1m_*.csv"):
        stale.unlink()
    for day in days:
        _store_day(root, day)


def _api(url, path, method="GET", body=None):
    req = urllib.request.Request(
        url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read() or b"null")


# ---- browser helpers -------------------------------------------------------------------------

def _open(env, *, tab=None, scheme="dark", width=1600):
    browser = env.p.chromium.launch()
    ctx = browser.new_context(viewport={"width": width, "height": 1000}, color_scheme=scheme)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(env.url + (f"/#{tab}" if tab else ""))
    page.wait_for_function("() => typeof state !== 'undefined' && state.wsConnected === true",
                           timeout=30000)
    return browser, page, errors


def _settled(page, action, active=True):
    """Run ``action`` (it shows the Lab) and return once the Lab's data and running-job requests
    have been answered and the page has had time to act on them, so a drawer that was going to open
    itself has done so. This is what makes "it stayed closed" a real check. ``active=False`` for a
    page that is already following a running job: it does not ask for it again."""
    seen = {"data": 0, "active": 0}

    def on_response(response):
        if response.url.endswith("/api/lab/data"):
            seen["data"] += 1
        elif response.url.endswith("/api/lab/jobs/active"):
            seen["active"] += 1

    page.on("response", on_response)
    try:
        action()
        deadline = time.monotonic() + 20
        while not (seen["data"] and (seen["active"] or not active)):
            assert time.monotonic() < deadline, f"the Lab never asked for its data: {seen}"
            page.wait_for_timeout(50)
        page.wait_for_timeout(250)           # a second request from the page's own start-up may follow
        page.evaluate(FRAMES)
    finally:
        page.remove_listener("response", on_response)


def _go_lab(page, active=True):
    """Click the Strategy Lab tab and wait for the page to settle."""
    def click():
        page.click("button.tab-btn[data-tab='lab']")
        page.wait_for_selector("#labTab", state="visible")
    _settled(page, click, active)


def _chip(page):
    return page.evaluate("""() => { const c = document.getElementById('labChipData');
        return {text: c.textContent.trim(),
                tone: ['up', 'accent', 'down'].find(t => c.classList.contains(t)) || ''}; }""")


def _wait_chip(page, text):
    page.wait_for_function(
        "t => document.getElementById('labChipData').textContent.trim() === t", arg=text, timeout=20000)


def _drawer_open(page):
    page.wait_for_selector("#labDataDrawer", state="visible", timeout=10000)


def _drawer_closed(page):
    page.wait_for_selector("#labDataDrawer", state="hidden", timeout=10000)


# ---- first run and the chip ------------------------------------------------------------------

def test_drawer_opens_itself_when_no_history(env):
    _reset_store(env.history)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        _drawer_open(page)
        assert page.is_visible("#labBox1")
        assert "No price history" in page.inner_text("#labHistStatus")
        assert _chip(page) == {"text": "Data: none", "tone": "accent"}
        assert not errors
    finally:
        browser.close()


def test_drawer_does_not_come_back_after_the_user_closes_it(env):
    _reset_store(env.history)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        _drawer_open(page)
        page.click("#labDataClose")
        _drawer_closed(page)
        page.click("button.tab-btn[data-tab='dashboard']")
        _go_lab(page)
        assert not page.is_visible("#labDataDrawer")            # leaving the Lab and returning
        _settled(page, page.reload)
        assert page.evaluate("() => state.activeTab") == "lab"
        assert not page.is_visible("#labDataDrawer")            # a reload in the same session
        assert _chip(page)["tone"] == "accent"                  # the chip still says what is missing
        assert not errors
    finally:
        browser.close()


def test_chip_opens_the_drawer_and_escape_or_the_dimmed_page_closes_it(env):
    _reset_store(env.history, DAY1)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        assert not page.is_visible("#labDataDrawer")            # there is history: no first-run open
        page.click("#labChipData")
        _drawer_open(page)
        assert page.evaluate("() => document.getElementById('labDataDrawer').contains(document.activeElement)")
        page.keyboard.press("Escape")
        _drawer_closed(page)
        assert page.evaluate("() => document.activeElement.id") == "labChipData"
        page.click("#labChipData")
        _drawer_open(page)
        page.mouse.click(40, 500)                                # the dimmed workbench on the left
        _drawer_closed(page)
        assert not errors
    finally:
        browser.close()


def test_data_chip_is_green_with_the_day_count(env):
    _reset_store(env.history, DAY1, DAY2)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        _wait_chip(page, "Data: 2 days")
        assert _chip(page)["tone"] == "up"
        page.click("#labChipData")
        _drawer_open(page)
        status = page.inner_text("#labHistStatus")
        assert "2 usable days" in status and "2099-01-05" in status and "2099-01-06" in status
        assert "0 excluded" in status
        assert page.inner_text("#labHistPill").strip() == "2 days"
        assert not page.is_visible("#labCoverage")               # nothing excluded: nothing to list
        _store_day(env.history, DAY3)                            # more data arrives behind the page's back
        page.keyboard.press("Escape")
        _drawer_closed(page)
        page.click("#labChipData")                               # the drawer re-reads on every open
        _wait_chip(page, "Data: 3 days")
        assert not errors
    finally:
        browser.close()


def test_coverage_list_names_excluded_days_and_reasons(env):
    _reset_store(env.history, DAY1)
    _store_day(env.history, DAY2, spx_bars=100)                  # a day short of SPX bars
    _store_day(env.history, DAY3, vix1d=False)                   # a day without VIX1D
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        _wait_chip(page, "Data: 1 day")
        page.click("#labChipData")
        _drawer_open(page)
        assert "1 usable day" in page.inner_text("#labHistStatus")
        assert "2 excluded" in page.inner_text("#labHistStatus")
        assert page.is_visible("#labCoverage")
        assert not page.is_visible("#labCoverageList")           # collapsed until asked for
        page.click("#labCoverage > summary")
        items = page.locator("#labCoverageList li").all_inner_texts()
        assert len(items) == 2
        assert "2099-01-06" in items[0] and "100 of 390 SPX bars" in items[0]
        assert "2099-01-07" in items[1] and "VIX1D" in items[1]
        assert not errors
    finally:
        browser.close()


# ---- Import CSV ------------------------------------------------------------------------------

def test_import_csv_updates_box_and_chip(env, tmp_path):
    _reset_store(env.history)
    spx = _csv(tmp_path / "acme_spx.csv", DAY1, 4100.0)
    vix = _csv(tmp_path / "acme_vix1d.csv", DAY1, 14.0)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        _drawer_open(page)                                       # an empty store: it opened itself
        assert page.input_value("#labSeries") == "SPX"
        assert page.input_value("#labLabel") == "open"            # bar-open stamps by default
        assert page.is_disabled("#labImport")                     # no file chosen yet
        page.set_input_files("#labFile", str(spx))
        assert "acme_spx.csv" in page.inner_text("#labStaged")
        page.click("#labImport")
        page.wait_for_function(
            "() => /390 bars added/.test(document.getElementById('labOutcome').innerText)", timeout=20000)
        outcome = page.inner_text("#labOutcome")
        assert "0 duplicates" in outcome and "0 dropped" in outcome
        assert (env.history / "SPX_1m_2099.csv").exists()
        # One series is not enough to replay: the day is stored but excluded, and the box says why.
        assert "No usable days" in page.inner_text("#labHistStatus")
        assert _chip(page) == {"text": "Data: no usable days", "tone": "accent"}
        assert page.is_enabled("#labImport") is False             # the chosen files were used up
        page.select_option("#labSeries", "VIX1D")
        page.set_input_files("#labFile", str(vix))
        page.click("#labImport")
        _wait_chip(page, "Data: 1 day")
        assert _chip(page)["tone"] == "up"
        assert "1 usable day" in page.inner_text("#labHistStatus")
        assert "2099-01-05" in page.inner_text("#labHistStatus")
        assert page.inner_text("#labHistPill").strip() == "1 day"
        assert _api(env.url, "/api/lab/data")["history"]["usable"] == 1
        assert not errors
    finally:
        browser.close()


def test_import_of_a_bad_file_says_what_is_wrong(env, tmp_path):
    _reset_store(env.history, DAY1)
    bad = tmp_path / "acme_prices.csv"
    bad.write_text("when,price\n2099-01-05 09:30:00,4100\n")
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        page.click("#labChipData")
        _drawer_open(page)
        page.set_input_files("#labFile", str(bad))
        page.click("#labImport")
        page.wait_for_function(
            "() => /missing column/.test(document.getElementById('labOutcome').innerText)", timeout=20000)
        assert "acme_prices.csv" in page.inner_text("#labOutcome")
        assert page.get_attribute("#labOutcome", "data-tone") == "err"
        assert _chip(page) == {"text": "Data: 1 day", "tone": "up"}   # nothing was imported
        assert not page.is_visible("#labJob")                         # and nothing is left running
        assert not errors
    finally:
        browser.close()


def test_a_refused_upload_keeps_the_chosen_files_for_a_retry(env, tmp_path):
    _reset_store(env.history, DAY1)
    empty = tmp_path / "acme_empty.csv"
    empty.write_text("")
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        page.click("#labChipData")
        _drawer_open(page)
        page.set_input_files("#labFile", str(empty))
        page.click("#labImport")
        page.wait_for_function(
            "() => /is empty/.test(document.getElementById('labOutcome').innerText)", timeout=20000)
        assert page.get_attribute("#labOutcome", "data-tone") == "err"
        assert "acme_empty.csv" in page.inner_text("#labOutcome")
        assert "acme_empty.csv" in page.inner_text("#labStaged")      # still chosen
        assert page.is_enabled("#labImport")                           # so the user can retry
        assert not errors
    finally:
        browser.close()


def test_dropping_files_stages_them_like_the_picker(env):
    _reset_store(env.history, DAY1)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        page.click("#labChipData")
        _drawer_open(page)
        dt = page.evaluate_handle("""() => { const dt = new DataTransfer();
            dt.items.add(new File(['ts,open,high,low,close\\n'], 'acme_a.csv', {type: 'text/csv'}));
            dt.items.add(new File(['x'], 'notes.txt', {type: 'text/plain'}));
            return dt; }""")
        page.dispatch_event("#labDrop", "drop", {"dataTransfer": dt})
        staged = page.inner_text("#labStaged")
        assert "acme_a.csv" in staged and "notes.txt" not in staged
        assert "notes.txt" in page.inner_text("#labOutcome")      # skipped, and the box says so
        assert page.is_enabled("#labImport")
        assert not errors
    finally:
        browser.close()


# ---- Fetch from IB ---------------------------------------------------------------------------

def test_fetch_disabled_with_reason_when_ib_disconnected(env):
    _reset_store(env.history, DAY1)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        page.click("#labChipData")
        _drawer_open(page)
        page.wait_for_function("() => document.getElementById('labFetchWhy').innerText.trim() !== ''")
        assert page.is_disabled("#labFetch")
        assert page.is_visible("#labFetchWhy")
        assert "IB is not connected" in page.inner_text("#labFetchWhy")
        assert _api(env.url, "/api/lab/jobs/active") is None      # and nothing was started
        assert not errors
    finally:
        browser.close()


def test_fetch_needs_a_first_day_for_an_empty_store_and_shows_the_refusal(env):
    """With IB reported as connected (the one thing the hermetic server cannot be), an empty store
    asks for a first day, and the job's own refusal reaches the box. The request itself is real."""
    _reset_store(env.history)

    def ib_up(route):
        response = route.fetch()
        body = response.json()
        body["ib_connected"] = True
        route.fulfill(json=body)

    browser, page, errors = _open(env)
    try:
        page.route("**/api/lab/data", ib_up)
        _go_lab(page)
        _drawer_open(page)
        page.wait_for_function("() => document.getElementById('labFetchWhy').innerText.trim() !== ''")
        assert page.is_disabled("#labFetch")
        assert "first day" in page.inner_text("#labFetchWhy")
        page.fill("#labFetchSince", "2099-01-01")
        page.wait_for_function("() => !document.getElementById('labFetch').disabled")
        assert page.inner_text("#labFetchWhy").strip() == ""
        with page.expect_request("**/api/lab/jobs") as sent:
            page.click("#labFetch")
        assert sent.value.post_data_json == {"kind": "history_fetch", "params": {"since": "2099-01-01"}}
        # The server is really not connected, so the job refuses, and its message is shown.
        page.wait_for_function(
            "() => /IB is not connected/.test(document.getElementById('labOutcome').innerText)",
            timeout=20000)
        assert page.get_attribute("#labOutcome", "data-tone") == "err"
        assert not page.is_visible("#labJob")
        assert not errors
    finally:
        browser.close()


# ---- a job that is running when the page loads -----------------------------------------------

def _wait_idle(env, seconds=10):
    """Wait until no Lab job holds the shared slot (a cancelled job ends within a moment)."""
    deadline = time.monotonic() + seconds
    while _api(env.url, "/api/lab/jobs/active") is not None and time.monotonic() < deadline:
        time.sleep(0.1)


def test_active_job_recovered_after_reload(env, tmp_path):
    _reset_store(env.history, DAY1)
    staged = _csv(tmp_path / "acme_waiting.csv", DAY1, 4100.0)
    job_id = _api(env.url, "/api/lab/jobs", "POST", HELD_IMPORT)["job_id"]
    browser, page, errors = _open(env, tab="lab")
    try:
        # The Lab opens on the running job: the drawer shows its progress with Cancel.
        _drawer_open(page)
        page.wait_for_selector("#labJob", state="visible")
        assert "Importing price files" in page.inner_text("#labJobTitle")
        page.wait_for_function(
            "() => /Holding for the test/.test(document.getElementById('labJobMsg').innerText)")
        assert page.get_attribute("#labJobBar", "aria-valuenow") == "40"
        assert page.is_enabled("#labJobCancel")
        # One heavy job at a time: with files chosen, Import still waits, and so does Fetch.
        page.set_input_files("#labFile", str(staged))
        assert page.is_disabled("#labImport") and page.is_disabled("#labFetch")
        # Reloading while it runs finds it again.
        _settled(page, page.reload)
        _drawer_open(page)
        page.wait_for_selector("#labJob", state="visible")
        # Cancel ends it, the box says so and frees the buttons.
        page.click("#labJobCancel")
        page.wait_for_selector("#labJob", state="hidden", timeout=20000)
        assert "Cancelled" in page.inner_text("#labOutcome")
        assert _api(env.url, "/api/lab/jobs/active") is None
        assert not errors
    finally:
        _api(env.url, f"/api/lab/jobs/{job_id}/cancel", "POST")
        _wait_idle(env)
        browser.close()


def test_job_found_when_the_lab_is_opened_later_and_a_toast_when_it_ends(env):
    _reset_store(env.history, DAY1)
    job_id = _api(env.url, "/api/lab/jobs", "POST", HELD_IMPORT)["job_id"]
    browser, page, errors = _open(env)                    # the dashboard: the Lab has not been shown yet
    try:
        assert not page.is_visible("#labDataDrawer")
        _go_lab(page, active=False)                       # the page found the job at load: no second ask
        _drawer_open(page)                                # the running job opens it, though there is history
        page.wait_for_selector("#labJob", state="visible")
        page.click("#labDataClose")
        _drawer_closed(page)
        _api(env.url, f"/api/lab/jobs/{job_id}/cancel", "POST")
        page.wait_for_function(                           # nobody is looking at the drawer: a toast says it ended
            "() => /Cancelled/.test(document.getElementById('orderToast').textContent)", timeout=20000)
        assert not page.is_visible("#labDataDrawer")      # and the drawer stays shut
        assert not errors
    finally:
        _api(env.url, f"/api/lab/jobs/{job_id}/cancel", "POST")
        _wait_idle(env)
        browser.close()


@pytest.mark.parametrize("kind", ["e2e_hold", "replay"])
def test_a_job_that_is_not_a_history_job_leaves_the_drawer_alone(env, kind, tmp_path):
    """The drawer follows only the kinds it owns (history, costs fit, price check). Another Lab job
    (a replay or e2e_hold, say) never opens it, never shows a Cancel in it, never ends with a toast
    from it; Fetch and Import just wait, and say why."""
    _reset_store(env.history, DAY1)
    staged = _csv(tmp_path / "acme_staged.csv", DAY1, 4100.0)
    job_id = _api(env.url, "/api/lab/jobs", "POST", {"kind": kind, "params": {"e2e_hold": True}})["job_id"]

    def ib_up(route):
        response = route.fetch()
        body = response.json()
        body["ib_connected"] = True
        route.fulfill(json=body)

    browser, page, errors = _open(env)
    try:
        page.route("**/api/lab/data", ib_up)
        _go_lab(page)
        assert not page.is_visible("#labDataDrawer")            # a running job used to open it, whatever its kind
        page.click("#labChipData")
        _drawer_open(page)
        page.wait_for_function("() => document.getElementById('labBusyWhy').innerText.trim() !== ''")
        assert not page.is_visible("#labJob")                    # no progress block, so no Cancel for it either
        assert page.is_visible("#labBusyWhy") and "running" in page.inner_text("#labBusyWhy")
        assert page.is_disabled("#labFetch") and "Another job is running" in page.inner_text("#labFetchWhy")
        page.set_input_files("#labFile", str(staged))
        assert page.is_disabled("#labImport")                    # one heavy job at a time
        page.click("#labDataClose")
        _drawer_closed(page)
        _api(env.url, f"/api/lab/jobs/{job_id}/cancel", "POST")
        _wait_idle(env)
        page.click("#labChipData")                               # opened again: the page has noticed it ended
        _drawer_open(page)
        page.wait_for_function("() => document.getElementById('labBusyWhy').innerText.trim() === ''")
        page.wait_for_function("() => !document.getElementById('labImport').disabled")
        assert not page.is_disabled("#labFetch")
        toast = page.evaluate("() => document.getElementById('orderToast').textContent")
        assert "Cancelled" not in toast and "finished" not in toast   # the drawer does not report other jobs' ends
        assert not errors
    finally:
        _api(env.url, f"/api/lab/jobs/{job_id}/cancel", "POST")
        _wait_idle(env)
        browser.close()


def test_a_running_replay_is_not_cancelled_from_the_drawer(env):
    _reset_store(env.history, DAY1)
    job_id = _api(env.url, "/api/lab/jobs", "POST", {"kind": "replay", "params": {"e2e_hold": True}})["job_id"]
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        page.click("#labChipData")
        _drawer_open(page)
        assert page.locator("#labJobCancel").is_visible() is False
        assert _api(env.url, "/api/lab/jobs/active")["job_id"] == job_id     # and it is still running
        assert not errors
    finally:
        _api(env.url, f"/api/lab/jobs/{job_id}/cancel", "POST")
        _wait_idle(env)
        browser.close()


def test_refresh_chips_resolves_with_the_status_and_tells_listeners(env):
    _reset_store(env.history, DAY1, DAY2)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        _wait_chip(page, "Data: 2 days")
        data = page.evaluate("() => LabData.refreshChips()")
        assert data["history"]["usable"] == 2 and data["history"]["first"] == "2099-01-05"
        assert data["history"]["last"] == "2099-01-06" and data["ib_connected"] is False
        # A page that wants first and last reads them from the same answer instead of asking again: a
        # listener hears the answer on subscribing and again after every read.
        heard = page.evaluate("""async () => { const seen = [];
            LabData.onData(d => seen.push(d && d.history.usable));
            await LabData.refreshChips(); return seen; }""")
        assert heard == [2, 2]
        _store_day(env.history, DAY3)
        assert page.evaluate("() => LabData.refreshChips().then(d => d.history.usable)") == 3
        assert not errors
    finally:
        browser.close()


# ---- the drawer itself -----------------------------------------------------------------------

def test_boxes_two_and_three_are_built_in_order(env):
    _reset_store(env.history, DAY1)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        page.click("#labChipData")
        _drawer_open(page)
        for box in ("labBox1", "labBox2", "labBox3"):
            assert page.locator(f"#{box}").count() == 1
            assert page.is_visible(f"#{box}")
        order = page.evaluate("() => [...document.querySelectorAll('#labDataDrawer [data-box]')].map(b => b.dataset.box)")
        assert order == ["1", "2", "3"]
        assert "Your costs" in page.inner_text("#labBox2")
        assert "Check prices" in page.inner_text("#labBox3")
        # The Costs chip is a button that opens the same drawer as the Data chip.
        assert page.get_attribute("#labChipCosts", "aria-haspopup") == "dialog"
        assert not errors
    finally:
        browser.close()


def test_tab_key_stays_inside_the_open_drawer(env):
    _reset_store(env.history, DAY1)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        page.click("#labChipData")
        _drawer_open(page)
        inside = "() => document.getElementById('labDataDrawer').contains(document.activeElement)"
        for key in ("Tab", "Shift+Tab"):
            for _ in range(45):                           # more presses than the drawer has stops: it wraps
                page.keyboard.press(key)
                assert page.evaluate(inside), key
        assert not errors
    finally:
        browser.close()


def test_every_drawer_control_has_a_help_chip(env):
    _reset_store(env.history, DAY1)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        page.click("#labChipData")
        _drawer_open(page)
        bare = page.evaluate("""() => [...document.querySelectorAll(
                '#labDataDrawer button, #labDataDrawer input, #labDataDrawer select')]
            .filter(el => { const t = el.closest('label') || el; const n = t.nextElementSibling;
                            return !(n && n.classList.contains('help')); })
            .map(el => el.id || el.outerHTML.slice(0, 60))""")
        assert bare == []
        tips = page.evaluate("""() => [...document.querySelectorAll('#labDataDrawer .help .tooltip')]
            .map(t => t.textContent.trim().length)""")
        assert tips and min(tips) > 20                           # every "?" says something
        assert page.get_attribute("#labChipData", "aria-haspopup") == "dialog"
        assert not errors
    finally:
        browser.close()


@pytest.mark.parametrize("scheme,panel", [("dark", "rgb(13, 17, 23)"), ("light", "rgb(255, 255, 255)")])
def test_drawer_uses_the_theme_tokens(env, scheme, panel):
    _reset_store(env.history)
    browser, page, errors = _open(env, scheme=scheme)
    try:
        _go_lab(page)
        _drawer_open(page)
        page.wait_for_function("() => document.getElementById('labDataDrawer').classList.contains('open')")
        assert page.evaluate(
            "() => getComputedStyle(document.getElementById('labDataDrawer')).backgroundColor") == panel
        # The dimmed workbench is the scrim token, and it covers the page.
        scrim = page.evaluate("""() => { const s = document.getElementById('labDataScrim');
            const r = s.getBoundingClientRect();
            return {w: r.width, h: r.height, bg: getComputedStyle(s).backgroundColor}; }""")
        assert scrim["w"] == 1600 and scrim["h"] == 1000 and scrim["bg"] != "rgba(0, 0, 0, 0)"
        assert not errors
    finally:
        browser.close()
