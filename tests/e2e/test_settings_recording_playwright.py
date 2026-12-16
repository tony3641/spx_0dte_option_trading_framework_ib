"""Gear menu "Data recording" section in a real browser.

The recording endpoints are faked with ``page.route``: a test must never write the repo .env,
start a capture against IB or create a Windows scheduled task. All values are invented."""
import asyncio
import json

import pytest

pytest.importorskip("playwright.sync_api")

from tests.e2e.hermetic_server import hermetic_server            # noqa: E402
from tests.e2e.render_bench import _proactor_policy              # noqa: E402

INPUTS = ("#setRecHost", "#setRecPort", "#setRecClientId")
FAKE_COMMAND = 'cmd /c cd /d "C:\\acme\\desk" && "C:\\acme\\python.exe" -m spx_trade_desk.market.capture'


@pytest.fixture(scope="module")
def browser_env():
    from playwright.sync_api import sync_playwright
    prev = _proactor_policy()
    with hermetic_server() as url, sync_playwright() as p:
        yield p, url
    if prev is not None:
        asyncio.set_event_loop_policy(prev)


class FakeRecorder:
    """In-memory stand-in for the five recording endpoints; records what the page sent."""

    def __init__(self, connection="dashboard", enabled=True, dark=False, exists=False, schedule_ok=True,
                 settings_status=200):
        self.settings = {"enabled": enabled, "connection": connection, "host": "127.0.0.1",
                         "port": 4002, "client_id": 98, "running": False}
        self.status = {"enabled": enabled, "mode": connection, "connected": True, "sweeps_today": 42,
                       "last_record": "2099-01-05T10:15:30-05:00", "dark": dark}
        self.schedule = {"exists": exists, "next_run": "1/6/2099 9:20:00 AM" if exists else None}
        self.schedule_ok = schedule_ok
        self.settings_status = settings_status
        self.posts = []                  # (path, body) of every POST
        self.status_gets = 0

    @staticmethod
    def _json(route, body, status=200):
        route.fulfill(status=status, content_type="application/json", body=json.dumps(body))

    def settings_route(self, route):
        if route.request.method == "POST":
            body = json.loads(route.request.post_data)
            self.posts.append(("settings", body))
            self.settings.update({k: body[k] for k in ("enabled", "connection", "host", "port", "client_id")})
            self.settings["running"] = body["connection"] == "separate"
            self._json(route, {"ok": True, **self.settings, "persisted": True})
        elif self.settings_status != 200:
            self._json(route, {"detail": "Localhost only"}, self.settings_status)
        else:
            self._json(route, self.settings)

    def status_route(self, route):
        self.status_gets += 1
        self._json(route, self.status)

    def schedule_route(self, route):
        if route.request.method == "POST":
            body = json.loads(route.request.post_data)
            self.posts.append(("schedule", body))
            if not self.schedule_ok:
                self._json(route, {"ok": False, "action": body["action"], "command": FAKE_COMMAND,
                                   "error": "ERROR: Access is denied."})
                return
            exists = body["action"] == "create"
            self.schedule = {"exists": exists, "next_run": "1/6/2099 9:20:00 AM" if exists else None}
            self._json(route, {"ok": True, "action": body["action"]})
        else:
            self._json(route, self.schedule)

    def install(self, page):
        page.route("**/api/settings/recording", self.settings_route)
        page.route("**/api/recording/status", self.status_route)
        page.route("**/api/recording/schedule", self.schedule_route)


def _open_modal(p, url, fake, before_open=None):
    browser = p.chromium.launch()
    page = browser.new_page(viewport={"width": 1440, "height": 900})
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    fake.install(page)
    page.goto(f"{url}/#dashboard")
    page.wait_for_function("() => typeof openSettings === 'function'")
    if before_open:
        page.evaluate(before_open)
    page.click("#settingsBtn")
    # loadSettings has finished: only it checks a connection radio (none is checked in the HTML) on a
    # successful load, and only it writes "Failed to load" on a failed one. Each section is filled in
    # the same synchronous step after all five requests settle, so the whole form is in place.
    page.wait_for_function("() => document.querySelector('input[name=setRecConn]:checked') !== null"
                           " || document.getElementById('setRecResult').textContent.startsWith('Failed to load')")
    page.wait_for_function("() => document.getElementById('setRecStatus').textContent !== '-'")
    page.wait_for_function("() => document.getElementById('setRecScheduleHint').textContent !== '-'")
    return browser, page, errors


def _disabled(page):
    return [page.is_disabled(s) for s in INPUTS]


def test_inputs_are_disabled_for_the_dashboard_login_and_enabled_for_a_separate_one(browser_env):
    p, url = browser_env
    browser, page, errors = _open_modal(p, url, FakeRecorder(connection="dashboard"))
    try:
        assert page.is_checked("#setRecConnDashboard") and not page.is_checked("#setRecConnSeparate")
        assert page.is_checked("#setRecEnabled")
        assert page.input_value("#setRecPort") == "4002" and page.input_value("#setRecClientId") == "98"
        assert _disabled(page) == [True, True, True]
        page.check("#setRecConnSeparate")
        assert _disabled(page) == [False, False, False]
        page.check("#setRecConnDashboard")
        assert _disabled(page) == [True, True, True]
        assert errors == []
    finally:
        browser.close()


def test_a_saved_separate_login_loads_with_its_inputs_enabled(browser_env):
    p, url = browser_env
    browser, page, _errors = _open_modal(p, url, FakeRecorder(connection="separate"))
    try:
        assert page.is_checked("#setRecConnSeparate")
        assert _disabled(page) == [False, False, False]
    finally:
        browser.close()


def test_apply_posts_the_form(browser_env):
    p, url = browser_env
    fake = FakeRecorder(connection="dashboard")
    browser, page, errors = _open_modal(p, url, fake)
    try:
        page.check("#setRecConnSeparate")
        page.fill("#setRecHost", "10.0.0.7")
        page.fill("#setRecPort", "7496")
        page.fill("#setRecClientId", "55")
        page.uncheck("#setRecEnabled")
        page.check("#setRecEnabled")
        page.click("#setRecApplyBtn")
        page.wait_for_function("() => document.getElementById('setRecResult').textContent.startsWith('Applied')")
        assert fake.posts == [("settings", {"enabled": True, "connection": "separate", "host": "10.0.0.7",
                                            "port": 7496, "client_id": 55})]
        assert "10.0.0.7:7496" in page.text_content("#setRecResult")
        assert "ok" in page.get_attribute("#setRecResult", "class").split()
        assert page.text_content("#setRecApplyBtn") == "Apply Recording" and page.is_enabled("#setRecApplyBtn")
        assert errors == []
    finally:
        browser.close()


def test_a_bad_port_is_refused_without_a_request(browser_env):
    p, url = browser_env
    fake = FakeRecorder(connection="separate")
    browser, page, _errors = _open_modal(p, url, fake)
    try:
        page.fill("#setRecPort", "70000")
        page.click("#setRecApplyBtn")
        assert "Port must be" in page.text_content("#setRecResult")
        assert fake.posts == []
    finally:
        browser.close()


@pytest.mark.parametrize("dark,classes,prefix", [(True, {"off", "warn"}, "● Dark"),
                                                  (False, {"ok"}, "● Recording")])
def test_the_status_line_is_off_when_dark(browser_env, dark, classes, prefix):
    p, url = browser_env
    browser, page, _errors = _open_modal(p, url, FakeRecorder(dark=dark))
    try:
        text = page.text_content("#setRecStatus")
        assert text.startswith(prefix), text
        assert "42 sweeps today" in text and "last 10:15:30 ET" in text and "connected" in text
        assert set(page.get_attribute("#setRecStatus", "class").split()) == {"settings-status"} | classes
    finally:
        browser.close()


def test_the_status_polls_only_while_the_modal_is_open(browser_env):
    p, url = browser_env
    fake = FakeRecorder()
    browser, page, _errors = _open_modal(p, url, fake, before_open="() => { recStatusPollMs = 150; }")
    try:
        page.wait_for_timeout(900)
        assert fake.status_gets >= 4, fake.status_gets                  # the open read plus the polls
        page.click(".settings-section:has(#setRecApplyBtn) .order-modal-footer .order-modal-cancel")
        assert page.evaluate("() => document.getElementById('settingsModalBackdrop').classList.contains('hidden')")
        page.wait_for_timeout(200)                                      # a request already in flight lands
        stopped = fake.status_gets
        page.wait_for_timeout(900)
        assert fake.status_gets == stopped                              # no interval left behind
        assert page.evaluate("() => recStatusTimer") is None
    finally:
        browser.close()


def test_the_schedule_button_creates_and_removes_the_task(browser_env):
    p, url = browser_env
    fake = FakeRecorder(exists=False)
    browser, page, errors = _open_modal(p, url, fake)
    try:
        assert page.text_content("#setRecScheduleBtn") == "Create daily schedule"
        assert "09:20 ET" in page.text_content("#setRecScheduleHint")
        page.click("#setRecScheduleBtn")
        page.wait_for_function("() => document.getElementById('setRecScheduleBtn').textContent === 'Remove schedule'")
        assert "1/6/2099 9:20:00 AM" in page.text_content("#setRecScheduleHint")
        assert page.text_content("#setRecResult") == "Daily schedule created."
        page.click("#setRecScheduleBtn")
        page.wait_for_function("() => document.getElementById('setRecScheduleBtn').textContent === 'Create daily schedule'")
        assert page.text_content("#setRecResult") == "Daily schedule removed."
        assert [b for path, b in fake.posts if path == "schedule"] == [{"action": "create"}, {"action": "delete"}]
        assert errors == []
    finally:
        browser.close()


def test_an_existing_task_offers_removal(browser_env):
    p, url = browser_env
    browser, page, _errors = _open_modal(p, url, FakeRecorder(exists=True))
    try:
        assert page.text_content("#setRecScheduleBtn") == "Remove schedule"
        assert "next run 1/6/2099 9:20:00 AM" in page.text_content("#setRecScheduleHint")
    finally:
        browser.close()


def test_a_failed_schedule_shows_the_command_to_run_by_hand(browser_env):
    p, url = browser_env
    fake = FakeRecorder(exists=False, schedule_ok=False)
    browser, page, errors = _open_modal(p, url, fake)
    try:
        page.click("#setRecScheduleBtn")
        page.wait_for_selector("#setRecCommand")
        result = page.text_content("#setRecResult")
        assert "Access is denied" in result and "cmd.exe" in result
        assert page.text_content("#setRecCommand") == FAKE_COMMAND
        assert "err" in page.get_attribute("#setRecResult", "class").split()
        assert page.text_content("#setRecScheduleBtn") == "Create daily schedule"   # still absent
        assert page.is_enabled("#setRecScheduleBtn")
        assert errors == []
    finally:
        browser.close()


def test_a_section_that_failed_to_load_keeps_apply_disabled(browser_env):
    p, url = browser_env
    browser, page, _errors = _open_modal(p, url, FakeRecorder(settings_status=403))
    try:
        assert page.is_disabled("#setRecApplyBtn")
        assert "Failed to load settings" in page.text_content("#setRecResult")
    finally:
        browser.close()


def test_the_help_tooltip_stays_inside_the_modal(browser_env):
    p, url = browser_env
    browser, page, _errors = _open_modal(p, url, FakeRecorder())
    try:
        page.focus(".settings-section:has(#setRecApplyBtn) .settings-section-title .help")
        tip = ".settings-section:has(#setRecApplyBtn) .help .tooltip"
        page.evaluate("s => document.querySelector(s).scrollIntoView({block: 'nearest'})", tip)
        box = page.evaluate("""s => { const t = document.querySelector(s).getBoundingClientRect();
            const m = document.querySelector('.settings-modal').getBoundingClientRect();
            return {t: [t.left, t.right], m: [m.left, m.right],
                    text: getComputedStyle(document.querySelector(s)).textTransform}; }""", tip)
        assert box["m"][0] <= box["t"][0] and box["t"][1] <= box["m"][1], box
        assert box["text"] == "none"                     # the uppercase section title does not leak into the help
        text = page.text_content(tip)
        assert "10197" in text and "more than 5 minutes" in text and "09:20 ET" in text
    finally:
        browser.close()
