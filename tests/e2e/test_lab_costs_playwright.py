"""The Strategy Lab "Data & costs" drawer, boxes 2 (Your costs) and 3 (Check prices), the
Costs chip and the recording status line, in a real browser.

Hermetic server (tests/e2e/hermetic_server.py): the history store is two invented 2030
sessions (the days the invented activity statement's fills fall on), the chain library does
not exist (the Cold default prices the days), saved Lab runs and the validation report go to
temp dirs, and IB is down. All data is invented: the statement comes from
tests/ledger_activity_fixture.write_activity_statement and the store is built with the
helpers of tests/test_sim_replay_validate.py (_stamps, _import)."""
import asyncio
import json
import shutil
import time
import urllib.request
from datetime import date
from types import SimpleNamespace

import numpy as np
import pytest

pytest.importorskip("playwright.sync_api")

from tests.e2e.hermetic_server import hermetic_server            # noqa: E402
from tests.e2e.render_bench import _proactor_policy              # noqa: E402
from tests.ledger_activity_fixture import write_activity_statement  # noqa: E402
from tests.test_sim_replay_validate import _import, _stamps      # noqa: E402

SEED_DAYS = (date(2030, 6, 3), date(2030, 6, 4))
FRAMES = "() => new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))"


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    from playwright.sync_api import sync_playwright
    tmp = tmp_path_factory.mktemp("lab_costs_e2e")
    seed = tmp / "seed_history"
    for i, day in enumerate(SEED_DAYS):
        st = _stamps(day)
        n = len(st)
        _import(tmp, seed, f"s{i}", st,
                5060.0 - 55.0 * i + 3.0 * np.sin(np.arange(n) / 40), np.full(n, 15.0))
    history = tmp / "history"
    history.mkdir()
    reports = tmp / "reports"
    prev = _proactor_policy()
    with hermetic_server(history_dir=str(history),
                         extra_env={"SIM_WORKERS": "1",
                                    "CHAIN_LIBRARY_DIR": str(tmp / "no_library"),
                                    "REPORT_OUTPUT_DIR": str(reports)}) as url, \
            sync_playwright() as p:
        yield SimpleNamespace(p=p, url=url, history=history, seed=seed, reports=reports)
    if prev is not None:
        asyncio.set_event_loop_policy(prev)


def _reset_store(env, *, days=True):
    """Empty the history store (the calibration lives in it too) and the report dir; with
    ``days`` put the two invented sessions back."""
    for p in list(env.history.iterdir()):
        if p.is_file():
            p.unlink()
        elif p.is_dir():
            shutil.rmtree(p, ignore_errors=True)
    if days:
        for p in env.seed.glob("*_1m_*.csv"):
            shutil.copy2(p, env.history / p.name)
    if env.reports.exists():
        shutil.rmtree(env.reports, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolated(env):
    _reset_store(env)
    yield
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        active = _api(env.url, "/api/lab/jobs/active")
        if active is None:
            break
        _api(env.url, f"/api/lab/jobs/{active['job_id']}/cancel", "POST")
        time.sleep(0.1)
    _reset_store(env)


def _api(url, path, method="GET", body=None):
    req = urllib.request.Request(
        url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read() or b"null")


def _upload(url, path, purpose):
    boundary = "----acmeLabBoundary"
    data = path.read_bytes()
    head = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"files\"; "
            f"filename=\"{path.name}\"\r\nContent-Type: text/csv\r\n\r\n").encode()
    tail = (f"\r\n--{boundary}\r\nContent-Disposition: form-data; name=\"purpose\"\r\n\r\n"
            f"{purpose}\r\n--{boundary}--\r\n").encode()
    req = urllib.request.Request(
        url + "/api/lab/uploads", method="POST", data=head + data + tail,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def _wait_job(env, job_id, timeout=30):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = _api(env.url, f"/api/lab/jobs/{job_id}")
        if status["state"] in ("done", "error", "cancelled"):
            return status
        time.sleep(0.1)
    raise AssertionError("Lab job never finished")


def _fit_calibration(env, statement):
    """Fit the fill calibration through the real API routes (no browser) for a test that
    starts with one already present."""
    upload = _upload(env.url, statement, "statements")
    started = _api(env.url, "/api/lab/jobs", "POST",
                   {"kind": "fillcal",
                    "params": {"upload_id": upload["upload_id"], "holdout": "odd-months"}})
    status = _wait_job(env, started["job_id"])
    assert status["state"] == "done", status
    return _api(env.url, f"/api/lab/jobs/{started['job_id']}/result")


# ---- browser helpers -------------------------------------------------------------------------

def _open(env, *, scheme="dark", width=1600, prepare=None):
    browser = env.p.chromium.launch()
    ctx = browser.new_context(viewport={"width": width, "height": 1000}, color_scheme=scheme)
    page = ctx.new_page()
    page.set_default_timeout(20000)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    if prepare:
        prepare(page)
    page.goto(env.url)
    page.wait_for_function("() => typeof state !== 'undefined' && state.wsConnected === true",
                           timeout=30000)
    return browser, page, errors


def _settled(page, action, active=True):
    """Run ``action`` (it shows the Lab) and wait until the Lab's data and running-job
    requests have been answered and the page has acted on them."""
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
        page.wait_for_timeout(250)
        page.evaluate(FRAMES)
    finally:
        page.remove_listener("response", on_response)


def _go_lab(page, active=True):
    def click():
        page.click("button.tab-btn[data-tab='lab']")
        page.wait_for_selector("#labTab", state="visible")
    _settled(page, click, active)


def _chip(page, chip_id):
    return page.evaluate("""(id) => { const c = document.getElementById(id);
        return {text: c.textContent.trim(),
                tone: ['up', 'accent', 'down'].find(t => c.classList.contains(t)) || ''}; }""",
                         chip_id)


def _wait_chip(page, chip_id, text):
    page.wait_for_function(
        "([id, t]) => document.getElementById(id).textContent.trim() === t",
        arg=[chip_id, text], timeout=20000)


def _drawer_open(page):
    page.wait_for_selector("#labDataDrawer", state="visible", timeout=10000)


def _drawer_closed(page):
    page.wait_for_selector("#labDataDrawer", state="hidden", timeout=10000)


# ---- tests -----------------------------------------------------------------------------------

def test_costs_upload_fits_and_chip_turns_green(env, tmp_path):
    stmt = write_activity_statement(tmp_path)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        _wait_chip(page, "labChipCosts", "Costs: not calibrated")
        assert _chip(page, "labChipCosts")["tone"] == "accent"
        assert not page.is_visible("#labDataDrawer")
        page.click("#labChipCosts")                              # the Costs chip opens the drawer too
        _drawer_open(page)
        assert page.is_visible("#labBox2")
        box_text = page.inner_text("#labBox2")
        assert "not kept" in box_text or "deleted" in box_text
        assert page.inner_text("#labCostsPill").strip().lower() == "not calibrated"
        assert not page.is_visible("#labCostsSummary")
        assert page.is_disabled("#labCostsFit")
        assert page.is_disabled("#labCostsRemove")
        assert not page.is_checked("#labCostsAllMonths")         # hold-out on by default

        page.set_input_files("#labCostsFile", str(stmt))
        assert stmt.name in page.inner_text("#labCostsStaged")
        assert page.is_enabled("#labCostsFit")
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/api/lab/jobs")) as sent:
            page.click("#labCostsFit")
        body = sent.value.post_data_json
        assert body["kind"] == "fillcal"
        assert set(body["params"]) == {"upload_id", "holdout"}
        assert isinstance(body["params"]["upload_id"], str) and body["params"]["upload_id"]
        assert body["params"]["holdout"] == "odd-months"
        _wait_chip(page, "labChipCosts", "Costs: calibrated")
        assert _chip(page, "labChipCosts")["tone"] == "up"
        page.wait_for_function(
            "() => document.getElementById('labCostsOutcome').dataset.tone === 'ok'", timeout=20000)
        page.wait_for_selector("#labCostsSummary", state="visible")
        cal = _api(env.url, "/api/lab/data")["calibration"]
        assert cal["present"] is True
        assert page.inner_text("#labCostsCommOpen").strip() == "$" + f"{cal['commission_open']:.2f}"
        assert page.inner_text("#labCostsCommClose").strip() == "$" + f"{cal['commission_close']:.2f}"
        assert page.inner_text("#labCostsSlip").strip() == f"{cal['slippage_ticks']:.1f} ticks"
        assert page.inner_text("#labCostsMonthsFit").strip() == str(cal["months_fit"])
        assert page.inner_text("#labCostsMonthsHeld").strip() == str(cal["months_held_out"])
        assert page.inner_text("#labCostsPill").strip().lower() == "calibrated"
        assert page.is_enabled("#labCostsRemove")
        assert not page.is_visible("#labCostsJob")
        assert "No statement files chosen" in page.inner_text("#labCostsStaged")
        assert (env.history / "fill_calibration.json").exists()
        assert not (env.history / "activity_statement.csv").exists()

        # The "Use all months" toggle sends holdout "none" on the next fit.
        page.set_input_files("#labCostsFile", str(stmt))
        page.check("#labCostsAllMonths")
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/api/lab/jobs")) as sent2:
            page.click("#labCostsFit")
        assert sent2.value.post_data_json["params"]["holdout"] == "none"
        page.wait_for_function(
            "() => document.getElementById('labCostsOutcome').dataset.tone === 'ok'"
            " && /Costs fitted/.test(document.getElementById('labCostsOutcome').innerText)",
            timeout=20000)
        assert _chip(page, "labChipCosts") == {"text": "Costs: calibrated", "tone": "up"}
        assert not errors
    finally:
        browser.close()


def test_check_disabled_until_ready(env, tmp_path):
    _reset_store(env, days=False)
    stmt = write_activity_statement(tmp_path)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        _drawer_open(page)                                       # an empty store opens it itself
        assert page.is_visible("#labBox3")
        assert page.is_disabled("#labCheckRun")
        why = page.inner_text("#labCheckWhy")
        assert "box 1" in why and "box 2" in why
        assert page.get_attribute("#labCheckDrop", "aria-disabled") == "true"
        assert page.is_disabled("#labCheckFile")
        assert "not kept" in page.inner_text("#labBox3")

        # History arrives, but box 2 (costs) is still missing: still off, and says why.
        for p in env.seed.glob("*_1m_*.csv"):
            shutil.copy2(p, env.history / p.name)
        page.evaluate("() => LabData.refreshChips()")
        page.wait_for_function("() => document.getElementById('labCheckWhy').innerText.includes('box 2')")
        why = page.inner_text("#labCheckWhy")
        assert "box 2" in why and "box 1" not in why
        assert page.is_disabled("#labCheckRun") and page.is_disabled("#labCheckFile")

        # Both prerequisites met: statements can be chosen now, Run needs them.
        _fit_calibration(env, stmt)
        page.evaluate("() => LabData.refreshChips()")
        page.wait_for_function("() => document.getElementById('labCheckWhy').innerText.trim() === ''")
        assert page.is_enabled("#labCheckFile")
        assert page.get_attribute("#labCheckDrop", "aria-disabled") == "false"
        assert page.is_disabled("#labCheckRun")
        page.set_input_files("#labCheckFile", str(stmt))
        assert stmt.name in page.inner_text("#labCheckStaged")
        assert page.is_enabled("#labCheckRun")
        assert not errors
    finally:
        browser.close()


def test_check_shows_pills_and_report_link(env, tmp_path):
    stmt = write_activity_statement(tmp_path)
    _fit_calibration(env, stmt)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        _wait_chip(page, "labChipCosts", "Costs: calibrated")
        page.click("#labChipData")
        _drawer_open(page)
        assert page.is_visible("#labCostsSummary")
        page.wait_for_function("() => document.getElementById('labCheckWhy').innerText.trim() === ''")
        assert page.is_enabled("#labCheckFile")
        page.set_input_files("#labCheckFile", str(stmt))
        assert stmt.name in page.inner_text("#labCheckStaged")
        assert page.is_enabled("#labCheckRun")
        with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/api/lab/jobs")) as info:
            page.click("#labCheckRun")
        response = info.value
        body = response.request.post_data_json
        assert body["kind"] == "validate"
        assert set(body["params"]) == {"upload_id"}
        job_id = response.json()["job_id"]
        status = _wait_job(env, job_id)
        assert status["state"] == "done", status
        result = _api(env.url, f"/api/lab/jobs/{job_id}/result")
        pills = result["pills"]
        page.wait_for_selector("#labCheckResult", state="visible")
        page.wait_for_function(
            "() => document.getElementById('labCheckOutcome').dataset.tone === 'ok'")

        tries = page.inner_text("#labCheckTries")
        assert "Tries priced" in tries and str(pills["tries"]) in tries
        assert f"in sample {pills['tries_in_sample']}" in tries
        assert f"held out {pills['tries_held_out']}" in tries
        credit = page.inner_text("#labCheckCredit")
        assert "Credit buckets" in credit and "held out" in credit
        assert f"{pills['credit_buckets_passing']} / {pills['credit_buckets_held_out']}" in credit
        stop = page.inner_text("#labCheckStop")
        assert "Stop error" in stop and "held out" in stop
        if pills["stop_error_held_out_n"]:
            assert f"{pills['stop_error_held_out']:+.2f}" in stop
            assert ("pass" if pills["stop_error_pass"] else "fail") in stop
        else:
            assert "no sample" in stop
        slip = page.inner_text("#labCheckSlip")
        assert "Calibrated slippage" in slip
        assert f"{pills['slippage_ticks']:.1f} ticks" in slip

        link = page.locator("#labCheckReportLink")
        assert link.get_attribute("href") == "/api/lab/reports/replay_validation.html"
        assert link.get_attribute("target") == "_blank"
        assert "noopener" in link.get_attribute("rel")
        report_path = env.reports / result["report"]
        assert report_path.is_file()
        with urllib.request.urlopen(env.url + "/api/lab/reports/" + result["report"], timeout=20) as r:
            html = r.read().decode("utf-8")
            assert r.status == 200 and "text/html" in r.headers.get("Content-Type", "")
        assert "Replay pricing validation" in html
        assert not page.is_visible("#labCheckJob")
        assert "No statement files chosen" in page.inner_text("#labCheckStaged")

        # A validate job that fails (the calibration disappeared behind the page) shows the
        # server's plain error message.
        _api(env.url, "/api/lab/calibration", "DELETE")
        page.set_input_files("#labCheckFile", str(stmt))
        with page.expect_response(
                lambda r: r.request.method == "POST" and r.url.endswith("/api/lab/jobs")) as info2:
            page.click("#labCheckRun")
        job2 = info2.value.json()["job_id"]
        status2 = _wait_job(env, job2)
        assert status2["state"] == "error" and "no fill calibration" in status2["message"]
        page.wait_for_function(
            "() => /no fill calibration/.test(document.getElementById('labCheckOutcome').innerText)")
        assert page.get_attribute("#labCheckOutcome", "data-tone") == "err"
        assert not page.is_visible("#labCheckResult")
        assert page.is_disabled("#labCheckRun")
        assert not errors
    finally:
        browser.close()


def test_remove_calibration_turns_chip_amber(env, tmp_path):
    stmt = write_activity_statement(tmp_path)
    fitted = _fit_calibration(env, stmt)
    browser, page, errors = _open(env)
    try:
        _go_lab(page)
        _wait_chip(page, "labChipCosts", "Costs: calibrated")
        assert _chip(page, "labChipCosts")["tone"] == "up"
        page.click("#labChipCosts")
        _drawer_open(page)
        # A calibration already present is shown from /api/lab/data, without an upload.
        page.wait_for_selector("#labCostsSummary", state="visible")
        cal = _api(env.url, "/api/lab/data")["calibration"]
        assert cal["present"] is True and cal["commission_open"] == fitted["commission_open"]
        assert page.inner_text("#labCostsCommOpen").strip() == "$" + f"{cal['commission_open']:.2f}"
        assert page.inner_text("#labCostsMonthsFit").strip() == str(cal["months_fit"])
        assert page.is_enabled("#labCostsRemove")
        page.click("#labCostsRemove")
        _wait_chip(page, "labChipCosts", "Costs: not calibrated")
        assert _chip(page, "labChipCosts")["tone"] == "accent"
        page.wait_for_selector("#labCostsSummary", state="hidden")
        assert page.inner_text("#labCostsPill").strip().lower() == "not calibrated"
        assert page.is_disabled("#labCostsRemove")
        assert "removed" in page.inner_text("#labCostsOutcome").lower()
        assert _api(env.url, "/api/lab/data")["calibration"] == {"present": False}
        assert not (env.history / "fill_calibration.json").exists()
        page.wait_for_function(
            "() => /box 2/.test(document.getElementById('labCheckWhy').innerText)")
        assert page.is_disabled("#labCheckRun") and page.is_disabled("#labCheckFile")
        assert not errors
    finally:
        browser.close()


def test_recording_line_links_to_gear_menu(env):
    fake_status = {"enabled": True, "mode": "separate", "connected": True, "sweeps_today": 42,
                   "last_record": "2099-01-05T10:15:30-05:00", "dark": True}
    fake_settings = {"enabled": True, "connection": "separate", "host": "127.0.0.1",
                     "port": 4002, "client_id": 98, "running": True}

    def prepare(page):
        page.route("**/api/recording/status", lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(fake_status)))
        page.route("**/api/settings/recording", lambda route: route.fulfill(
            status=200, content_type="application/json", body=json.dumps(fake_settings)))
        page.route("**/api/recording/schedule", lambda route: route.fulfill(
            status=200, content_type="application/json",
            body=json.dumps({"exists": False, "next_run": None})))

    browser, page, errors = _open(env, prepare=prepare)
    try:
        _go_lab(page)
        page.click("#labChipData")
        _drawer_open(page)
        page.wait_for_function(
            "() => /42 sweeps today/.test(document.getElementById('labRecordingText').innerText)")
        text = page.inner_text("#labRecordingText")
        assert "dark" in text and "separate login" in text and "connected" in text
        assert "42 sweeps today" in text and "last 10:15:30 ET" in text
        assert page.is_visible("#labRecording")
        page.click("#labRecordingLink")
        page.wait_for_selector("#settingsModalBackdrop", state="visible")
        _drawer_closed(page)
        page.wait_for_function(
            "() => document.activeElement && document.activeElement.id === 'settingsRecording'")
        box = page.evaluate("""() => { const s = document.getElementById('settingsRecording');
            const m = document.querySelector('.settings-modal');
            const sr = s.getBoundingClientRect(), mr = m.getBoundingClientRect();
            return {title: s.querySelector('.settings-section-title').innerText,
                    top: sr.top, bottom: sr.bottom, mtop: mr.top, mbottom: mr.bottom}; }""")
        assert "data recording" in box["title"].lower()
        assert box["top"] >= box["mtop"] - 2 and box["top"] < box["mbottom"] - 20
        assert not errors
    finally:
        browser.close()
