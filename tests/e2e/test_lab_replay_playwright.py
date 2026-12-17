"""The Strategy Lab Replay page (static/js/lab-replay.js) in a real browser.

Hermetic server (tests/e2e/hermetic_server.py, started through tests/e2e/lab_test_server.py): the history
store is 60 weekdays of invented 1-minute bars (built with the helpers the replay tests use) in a temp
dir, saved Lab runs and drafts go to temp dirs, IB is down, the chain library does not exist (every day
is model-priced, so the engine's caveat is on every run) and ``SIM_WORKERS=1`` keeps a replay in
the server process. Three days sell off after 11:00, so a stop-loss strategy is stopped out on them.

The numbers on the page are compared with the job's own ``/result`` payload, not with figures written
into the test, so a change in the pricing model never breaks a test about the page. All data is
invented (``MyStrategy``, dates in 2031)."""
import asyncio
import csv
import io
import json
import re
import time
import urllib.parse
import urllib.request
from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import pytest

pytest.importorskip("playwright.sync_api")

from tests.e2e.hermetic_server import hermetic_server            # noqa: E402
from tests.e2e.render_bench import _proactor_policy              # noqa: E402
from tests.test_sim_replay import _child, _strategy              # noqa: E402
from tests.test_sim_replay_validate import _import, _stamps      # noqa: E402

HOLD_PARAM = "e2e_hold"                 # makes a job wait for Cancel (tests/e2e/lab_test_server.py)
FIRST_DAY = date(2031, 3, 3)            # a Monday; the store runs 60 weekdays from here
N_DAYS = 60
LAST_DAY = "2031-05-23"                 # the 60th weekday
LAST_TUNED, FIRST_HELD_OUT = "2031-05-02", "2031-05-05"     # 45 tuned days, then 15 held out
CRASH_DAYS = (10, 20, 50)               # positions in the store; 50 is in the held-out span
CRASH_BAR = 89                          # the 11:00 bar (09:31 is bar 0)
RESULT_URL = re.compile(r"/api/lab/jobs/[0-9a-f]+/result$")
CSV_COLUMNS = ["date", "traded", "skip_reason", "entry_time", "short", "long", "width", "qty",
               "fill_credit", "exit_reason", "exit_time", "exit_debit", "gross", "commission", "net",
               "source", "vix1d_entry", "span"]


def _weekdays(n, start=FIRST_DAY):
    out, day = [], start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def _build_store(tmp, root):
    stamps, spx, vix1d = [], [], []
    for i, day in enumerate(_weekdays(N_DAYS)):
        st = _stamps(day)
        close = 4000.0 + 0.5 * np.sin(np.linspace(0.0, 6.0, len(st))) + (i % 7)
        if i in CRASH_DAYS:
            close[CRASH_BAR:] = 3900.0
        stamps += st
        spx.append(close)
        vix1d.append(np.full(len(st), 15.0))
    _import(tmp, root, "all", stamps, np.concatenate(spx), np.concatenate(vix1d))


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    from playwright.sync_api import sync_playwright
    tmp = tmp_path_factory.mktemp("lab_replay_e2e")
    root = tmp / "history"
    _build_store(tmp, root)
    prev = _proactor_policy()
    with hermetic_server(history_dir=str(root), module="tests.e2e.lab_test_server",
                         extra_env={"SIM_WORKERS": "1", "CHAIN_LIBRARY_DIR": str(tmp / "no_library")}) as url, \
            sync_playwright() as p:
        yield SimpleNamespace(p=p, url=url, history=root)
    if prev is not None:
        asyncio.set_event_loop_policy(prev)


def _api(url, path, method="GET", body=None):
    req = urllib.request.Request(
        url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read() or b"null")


@pytest.fixture(autouse=True)
def _no_job_left_behind(env):
    """The Lab runs one heavy job at a time: whatever a test started must be over before the next."""
    yield
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        active = _api(env.url, "/api/lab/jobs/active")
        if active is None:
            return
        _api(env.url, f"/api/lab/jobs/{active['job_id']}/cancel", "POST")
        time.sleep(0.2)


def _put_drafts(env, *strategies):
    """Replace every draft with these strategies (the first is the one the picker selects)."""
    for d in _api(env.url, "/api/lab/drafts")["drafts"]:
        _api(env.url, "/api/lab/drafts/" + urllib.parse.quote(d["name"]), "DELETE")
    for s in strategies:
        _api(env.url, "/api/lab/drafts/" + urllib.parse.quote(s.name), "PUT", s.to_dict())


# ---- browser helpers -------------------------------------------------------------------------

def _open_lab(env, *, scheme="dark", width=1600, drafts=None, prepare=None):
    """The dashboard in a fresh browser with the Lab shown (on its first page, Monte Carlo).
    ``prepare(page)`` runs before the page loads, for a test that rewrites requests from the start."""
    _put_drafts(env, *(drafts if drafts is not None else (_strategy(),)))
    browser = env.p.chromium.launch()
    ctx = browser.new_context(viewport={"width": width, "height": 1000}, color_scheme=scheme,
                              accept_downloads=True)
    page = ctx.new_page()
    page.set_default_timeout(20000)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    if prepare:
        prepare(page)
    page.goto(env.url)
    page.wait_for_function("() => typeof state !== 'undefined' && state.wsConnected === true", timeout=30000)
    page.click("button.tab-btn[data-tab='lab']")
    page.wait_for_selector("#labTab", state="visible")
    page.wait_for_function("() => document.querySelectorAll('#labPicker option').length > 0")
    return browser, page, errors


def _open(env, **options):
    """The dashboard in a fresh browser, the Lab shown on its Replay page."""
    browser, page, errors = _open_lab(env, **options)
    page.click("#labSeg button[data-page='replay']")
    page.wait_for_selector("#labRpRun", state="visible")
    return browser, page, errors


def _ready(page):
    """The page has read the store: dates prefilled and Run available."""
    page.wait_for_function("() => document.getElementById('labRpFrom').value !== ''")
    page.wait_for_function("() => !document.getElementById('labRpRun').disabled")


def _job_post(request):
    return request.method == "POST" and request.url.endswith("/api/lab/jobs")


def _run(page):
    """Click Run; returns (job_id, the job's result payload) once the page shows that result."""
    with page.expect_response(RESULT_URL, timeout=90000) as info:
        page.click("#labRpRun")
    resp = info.value
    job_id = re.search(r"/jobs/([0-9a-f]+)/result", resp.url).group(1)
    payload = resp.json()
    page.wait_for_selector(f"#labRpResults[data-job='{job_id}']", timeout=20000)
    return job_id, payload


def _hold_jobs(page, bodies=None):
    """Rewrite the page's job requests so the job waits for Cancel (see tests/e2e/lab_test_server.py).
    ``bodies`` collects the requests as the page sent them."""
    def handler(route):
        request = route.request
        if request.method != "POST":
            route.continue_()
            return
        body = json.loads(request.post_data)
        if bodies is not None:
            bodies.append(json.loads(request.post_data))
        body["params"][HOLD_PARAM] = True
        route.continue_(post_data=json.dumps(body))
    page.route("**/api/lab/jobs", handler)


def _text(page, selector):
    return page.inner_text(selector).strip()


def _money(v):
    return ("-" if v < 0 else "") + f"${abs(v):,.0f}"


def _pct(v):
    return f"{v * 100:.1f}%"


def _chart(page):
    return page.evaluate("""() => {
        const gd = document.getElementById('labRpChart');
        if (!gd || !gd.layout || !gd.data || !gd.data.length) return null;
        return {points: gd.data[0].x.length, last: gd.data[0].y[gd.data[0].y.length - 1],
                shapes: (gd.layout.shapes || []).map(s => ({type: s.type, x0: s.x0, x1: s.x1,
                                                            fillcolor: s.fillcolor, yref: s.yref})),
                notes: (gd.layout.annotations || []).map(a => a.text),
                token: themeColors().accentBg, line: gd.data[0].line.color, info: themeColors().info}; }""")


def _wait_chart(page):
    page.wait_for_function("""() => { const gd = document.getElementById('labRpChart');
        return !!(gd && gd.layout && gd.data && gd.data.length); }""")


# ---- the page and its first run --------------------------------------------------------------

def test_replay_is_a_page_of_the_lab_and_prefills_the_store_range(env):
    browser, page, errors = _open(env)
    try:
        labels = page.locator("#labSeg button").all_inner_texts()
        assert labels[:2] == ["Monte Carlo", "Replay"]
        assert page.get_attribute("#labSeg button[data-page='replay']", "class") == "active"
        data = _api(env.url, "/api/lab/data")["history"]
        _ready(page)
        assert page.input_value("#labRpFrom") == data["first"] == "2031-03-03"
        assert page.input_value("#labRpTo") == data["last"] == LAST_DAY
        assert page.get_attribute("#labRpFrom", "min") == data["first"]
        assert page.get_attribute("#labRpTo", "max") == data["last"]
        assert page.is_visible("#labRpEmpty") and not page.is_visible("#labRpResults")
        assert page.is_disabled("#labRpCancel")
        assert not page.is_visible("#labDataDrawer")            # there is history: nothing opens by itself
        page.click("#labSeg button[data-page='mc']")             # the simulator is still one click away
        assert page.is_visible("#simRun") and not page.is_visible("#labRpRun")
        assert not errors
    finally:
        browser.close()


def test_run_replay_shows_tiles_banner_and_table(env):
    browser, page, errors = _open(env)
    try:
        _ready(page)
        with page.expect_request(_job_post) as sent:
            job_id, payload = _run(page)
        body = sent.value.post_data_json
        assert body["kind"] == "replay"
        assert body["params"] == {
            "strategy": _strategy().to_dict(), "children": [], "with_children": False,
            "from": "2031-03-03", "to": LAST_DAY, "price_source": "auto", "holdout": True}

        # Tiles: the server's numbers, as the page says them.
        s = payload["summary_all"]
        assert _text(page, "[data-tile='net'] .v") == _money(s["total"])
        assert _text(page, "[data-tile='win_rate'] .v") == _pct(s["win_rate"])
        assert _text(page, "[data-tile='max_dd'] .v") == _money(s["max_dd"])
        assert _text(page, "[data-tile='stops'] .v") == str(s["stops"])
        worst = s["worst_days"][0]
        assert _text(page, "[data-tile='worst_day'] .v") == _money(worst["net"])
        assert worst["date"] in _text(page, "[data-tile='worst_day'] .s")
        assert _text(page, "[data-tile='cvar5'] .v") == _money(s["cvar5"])
        assert _text(page, "[data-tile='days'] .v") == f"{s['traded']} of {s['days']}"
        assert s["stops"] == 3                                    # the three sell-off days
        for tile in page.locator(".lab-rp-tile").all():
            assert tile.locator(".help").count() == 1             # a "?" on every tile

        # The banner: the engine's own warnings and caveat, above the numbers.
        assert page.is_visible("#labRpBanner")
        items = page.locator("#labRpBanner li").all_inner_texts()
        assert payload["caveats"] and all(c in items for c in payload["caveats"])
        assert payload["warnings"] and all(w in items for w in payload["warnings"])
        assert any("stops are under-detected" in i for i in items)
        assert any("no fill calibration" in i for i in items)
        order = page.evaluate("""() => { const pos = (id) => document.getElementById(id).getBoundingClientRect().top;
            return [pos('labRpBanner'), pos('labRpMix'), pos('labRpTiles')]; }""")
        assert order == sorted(order)                             # banner, then the mix line, then the numbers

        # The mix of price sources.
        mix = _text(page, "#labRpMix")
        assert payload["price_sources"]["days"] == {"model": 60, "recorded": 0}
        assert "60 days" in mix and "model" in mix and "recorded" in mix

        # By year and by VIX1D regime.
        year = page.locator("#labRpYears tbody tr").all_inner_texts()
        assert len(year) == 1 and year[0].startswith("2031") and "60" in year[0]
        regimes = page.locator("#labRpRegimes tbody tr")
        assert regimes.count() == 4
        assert "12" in regimes.nth(1).inner_text() and "60" in regimes.nth(1).inner_text()

        # The day table: one row per day, with the way each day was priced.
        rows = page.locator("#labRpDays tbody tr")
        assert rows.count() == 60
        first = rows.first
        assert first.get_attribute("data-date") == "2031-03-03"
        assert "Traded" in first.inner_text() and "model" in first.inner_text()
        assert rows.last.get_attribute("data-date") == LAST_DAY
        stopped = page.locator("#labRpDays tbody tr", has_text="stop")
        assert stopped.count() == 3
        assert not errors
    finally:
        browser.close()


def test_caveat_banner_cannot_be_dismissed(env):
    browser, page, errors = _open(env)
    try:
        _ready(page)
        _run(page)
        # No control in it, no way to collapse it natively.
        assert page.evaluate("""() => { const b = document.getElementById('labRpBanner');
            return b.querySelectorAll('button, a, input, select, summary, details, dialog, [role=button], [tabindex], [contenteditable]').length; }""") == 0
        assert page.evaluate("() => document.getElementById('labRpBanner').closest('details, dialog') === null")
        # Anything that changes the banner's own state is recorded from here on.
        page.evaluate("""() => { window.__bannerHidden = 0;
            const b = document.getElementById('labRpBanner');
            const seen = () => { const r = b.getBoundingClientRect();
                if (b.hidden || getComputedStyle(b).display === 'none' || !r.width || !r.height) window.__bannerHidden++; };
            new MutationObserver(seen).observe(b, {attributes: true});
            new MutationObserver(seen).observe(b.parentElement, {attributes: true, childList: true}); }""")
        banner = page.locator("#labRpBanner")
        banner.click()
        banner.dblclick()
        banner.click(button="right")
        for li in page.locator("#labRpBanner li").all():
            li.click()
        page.keyboard.press("Escape")
        page.keyboard.press("Delete")
        page.keyboard.press("Backspace")
        assert page.is_visible("#labRpBanner")
        # Leaving the page and coming back, a run with the guard off, and an edit to the draft.
        page.click("#labSeg button[data-page='mc']")
        page.click("#labSeg button[data-page='replay']")
        assert page.is_visible("#labRpBanner")
        page.click("#labRpSettings > summary")
        page.check("#labRpAllDays")
        _run(page)
        assert page.is_visible("#labRpBanner")
        page.click("#labEditRules")
        page.wait_for_selector("#labRulePanel #slMultiplier", state="visible")
        page.fill("#labRulePanel #slMultiplier", "4")
        page.press("#labRulePanel #slMultiplier", "Tab")
        page.wait_for_selector("#labRpStale", state="visible")
        assert page.is_visible("#labRpBanner")
        assert page.evaluate("() => window.__bannerHidden") == 0
        assert not errors
    finally:
        browser.close()


def test_caveat_banner_has_no_hide_path_in_the_page_code(env):
    """The script that draws the banner never hides it except through "there is no result yet": one
    assignment to ``banner.hidden``, no listener on the banner, nothing that removes or restyles it."""
    with urllib.request.urlopen(env.url + "/static/js/lab-replay.js", timeout=10) as r:
        source = r.read().decode("utf-8")
    assert "labRpBanner" in source, "the banner is not referenced by the page script"
    for forbidden in ("banner.addEventListener", "banner.remove", "banner.style", "banner.classList",
                      "banner.setAttribute", "banner.replaceWith", "banner.parentNode", "dismiss"):
        assert forbidden not in source, forbidden
    assert len(re.findall(r"banner\.hidden\s*=", source)) == 1


def test_held_out_span_labeled_and_shaded(env):
    browser, page, errors = _open(env)
    try:
        _ready(page)
        job_id, payload = _run(page)
        h = payload["holdout"]
        assert h["active"] and h["held_out_dates"][0] == FIRST_HELD_OUT and h["held_out_dates"][-1] == LAST_DAY
        assert len(h["tuned_dates"]) == 45 and len(h["held_out_dates"]) == 15

        # Labeled: the legend line under the chart, and the span table beside the tiles.
        note = _text(page, "#labRpSpanNote")
        assert "Held out" in note and FIRST_HELD_OUT in note and LAST_DAY in note and "15" in note
        spans = page.locator("#labRpSpans tbody tr")
        assert spans.count() == 3
        tuned, held, whole = (spans.nth(i) for i in range(3))
        assert tuned.get_attribute("data-span") == "tuned" and "45" in tuned.inner_text()
        assert held.get_attribute("data-span") == "held_out" and "Held out" in held.inner_text()
        assert _money(payload["summary_held_out"]["total"]) in held.inner_text()
        assert _money(payload["summary_tuned"]["total"]) in tuned.inner_text()
        assert _money(payload["summary_all"]["total"]) in whole.inner_text()
        assert "reduces" in _text(page, "#labRpBanner") and "does not remove" in _text(page, "#labRpBanner")

        # Shaded: a rectangle behind the curve from the end of the tuned span to the last day.
        _wait_chart(page)
        chart = _chart(page)
        assert chart["points"] == 60
        assert chart["last"] == pytest.approx(payload["summary_all"]["total"])
        assert [s["type"] for s in chart["shapes"]] == ["rect"]
        shade = chart["shapes"][0]
        assert (shade["x0"], shade["x1"], shade["yref"]) == (LAST_TUNED, LAST_DAY, "paper")
        assert shade["fillcolor"] == chart["token"]
        assert chart["notes"] == ["Held out"]
        assert not errors
    finally:
        browser.close()


def test_using_all_days_turns_the_guard_off_and_says_so(env):
    browser, page, errors = _open(env)
    try:
        _ready(page)
        page.click("#labRpSettings > summary")
        assert not page.is_checked("#labRpAllDays")                # the guard is on by default
        page.check("#labRpAllDays")
        with page.expect_request(_job_post) as sent:
            _, payload = _run(page)
        assert sent.value.post_data_json["params"]["holdout"] is False
        assert payload["holdout"]["active"] is False and payload["holdout"]["notice"] is None
        assert page.is_visible("#labRpNotice") and "not held out" in _text(page, "#labRpNotice").lower()
        assert not page.is_visible("#labRpSpans")
        assert "reduces" not in _text(page, "#labRpBanner")        # no guard, no guard caveat
        _wait_chart(page)
        chart = _chart(page)
        assert chart["shapes"] == [] and chart["notes"] == []
        assert not page.is_visible("#labRpSpanNote")
        assert page.is_visible("#labRpBanner")                      # the engine's caveats stay
        assert not errors
    finally:
        browser.close()


def test_notice_when_too_few_days(env):
    browser, page, errors = _open(env)
    try:
        _ready(page)
        page.fill("#labRpTo", "2031-04-11")                         # 30 weekdays from the first day
        _, payload = _run(page)
        notice = payload["holdout"]["notice"]
        assert notice and "30" in notice and "40" in notice
        assert payload["holdout"]["active"] is False
        assert page.is_visible("#labRpNotice")
        assert _text(page, "#labRpNotice") == notice
        assert not page.is_visible("#labRpSpans")                   # nothing was held out
        assert "reduces" not in _text(page, "#labRpBanner")
        _wait_chart(page)
        chart = _chart(page)
        assert chart["points"] == 30 and chart["shapes"] == []
        assert _text(page, "[data-tile='days'] .v") == "30 of 30"
        assert page.is_visible("#labRpBanner")
        assert not errors
    finally:
        browser.close()


def test_csv_download_has_one_row_per_day(env):
    browser, page, errors = _open(env)
    try:
        _ready(page)
        _, payload = _run(page)
        with page.expect_download() as dl:
            page.click("#labRpCsv")
        download = dl.value
        assert re.fullmatch(r"replay-days-2031-03-03-to-2031-05-23\.csv", download.suggested_filename)
        with open(download.path(), encoding="utf-8", newline="") as f:
            rows = list(csv.reader(f))
        assert rows[0] == CSV_COLUMNS
        body = rows[1:]
        assert len(body) == len(payload["days"]) == 60
        assert [r[0] for r in body] == [d["date"] for d in payload["days"]]
        col = {name: i for i, name in enumerate(CSV_COLUMNS)}
        net_total = sum(float(r[col["net"]]) for r in body)
        assert net_total == pytest.approx(payload["summary_all"]["total"])
        assert {r[col["span"]] for r in body} == {"tuned", "held_out"}
        assert sum(r[col["span"]] == "held_out" for r in body) == 15
        assert {r[col["source"]] for r in body} == {"model"}
        assert {r[col["traded"]] for r in body} == {"true"}
        assert not errors
    finally:
        browser.close()


def test_skipped_days_stay_in_the_table_and_the_csv_with_their_reason(env):
    monday_only = _strategy(run_days=[0])
    browser, page, errors = _open(env, drafts=(monday_only,))
    try:
        _ready(page)
        _, payload = _run(page)
        assert len(payload["days"]) == 60
        skipped = [d for d in payload["days"] if d["skip_reason"]]
        assert len(skipped) == 48 and {d["skip_reason"] for d in skipped} == {"run_days"}
        rows = page.locator("#labRpDays tbody tr")
        assert rows.count() == 60
        skip_row = page.locator("#labRpDays tbody tr[data-skip='run_days']").first
        assert "run_days" not in skip_row.inner_text()              # the reason is in words
        assert "not a run day" in skip_row.inner_text().lower()
        assert page.locator("#labRpDays tbody tr[data-skip='run_days']").count() == 48
        assert _text(page, "[data-tile='days'] .v") == "12 of 60"
        assert page.is_visible("#labRpNotice")                      # 12 replayed days: too few to hold any out
        with page.expect_download() as dl:
            page.click("#labRpCsv")
        with open(dl.value.path(), encoding="utf-8", newline="") as f:
            body = list(csv.reader(f))[1:]
        assert len(body) == 60
        assert sum(r[2] == "run_days" for r in body) == 48
        assert not errors
    finally:
        browser.close()


# ---- what a run sends ------------------------------------------------------------------------

def test_with_children_off_sends_an_empty_children_list(env):
    browser, page, errors = _open(env, drafts=(_strategy(), _child()))
    try:
        _ready(page)
        assert page.is_visible("#labRpChildrenRow") and page.is_checked("#labRpChildren")
        with page.expect_request(_job_post) as sent:
            _, family = _run(page)
        on = sent.value.post_data_json["params"]
        assert on["with_children"] is True
        assert [c["name"] for c in on["children"]] == ["MyChild"]
        assert on["strategy"]["name"] == "MyStrategy"
        assert family["days"]                                        # the server accepted what the page sent
        page.uncheck("#labRpChildren")
        with page.expect_request(_job_post) as sent:
            _run(page)
        off = sent.value.post_data_json["params"]
        assert off["with_children"] is False and off["children"] == []
        assert not errors
    finally:
        browser.close()


def test_children_toggle_is_hidden_for_a_draft_without_children(env):
    browser, page, errors = _open(env)
    try:
        _ready(page)
        assert not page.is_visible("#labRpChildrenRow")
        bodies = []
        _hold_jobs(page, bodies)
        page.click("#labRpRun")
        page.wait_for_selector("#labRpJob", state="visible")
        assert bodies[0]["params"]["with_children"] is False and bodies[0]["params"]["children"] == []
        page.click("#labRpCancel")
        page.wait_for_selector("#labRpJob", state="hidden")
        assert not errors
    finally:
        browser.close()


def test_run_is_off_with_a_reason_without_usable_history_or_a_draft(env):
    browser, page, errors = _open(env)
    try:
        _ready(page)
        # No usable days: the store says so, and the page says what to do.
        page.route("**/api/lab/data", lambda route: route.fulfill(json={
            "history": {"days": 0, "usable": 0, "missing": 0, "first": None, "last": None, "excluded": []},
            "calibration": {"present": False}, "ib_connected": False}))
        page.evaluate("() => LabData.refreshChips()")
        page.wait_for_function("() => document.getElementById('labRpRun').disabled")
        why = _text(page, "#labRpWhy")
        assert "No usable price history" in why and "Data" in why
        assert page.is_disabled("#labRpCancel")
        page.unroute("**/api/lab/data")
        page.evaluate("() => LabData.refreshChips()")
        page.wait_for_function("() => !document.getElementById('labRpRun').disabled")
        assert _text(page, "#labRpWhy") == ""
        # No draft: nothing to replay.
        for d in _api(env.url, "/api/lab/drafts")["drafts"]:
            _api(env.url, "/api/lab/drafts/" + urllib.parse.quote(d["name"]), "DELETE")
        page.click("#labSeg button[data-page='mc']")
        page.evaluate("() => StrategyLab.onShow()")
        page.click("#labSeg button[data-page='replay']")
        page.wait_for_function("() => document.getElementById('labRpRun').disabled")
        assert "draft" in _text(page, "#labRpWhy").lower()
        assert not errors
    finally:
        browser.close()


def test_a_child_draft_is_not_replayed_on_its_own(env):
    """A child's entries depend on its parent. The replay command and tune refuse a child named on its
    own, so the page turns Run off with the same reason instead of showing numbers for it."""
    browser, page, errors = _open(env, drafts=(_strategy(), _child()))
    try:
        _ready(page)
        starts = []
        page.on("request", lambda r: starts.append(r.url) if _job_post(r) else None)
        page.select_option("#labPicker", "MyChild")
        page.wait_for_function("() => document.getElementById('labRpRun').disabled")
        why = _text(page, "#labRpWhy")
        assert "'MyChild' is a child of 'MyStrategy'" in why
        assert "replay its parent, which runs the whole family" in why
        page.click("#labRpRun", force=True)                          # a disabled Run sends nothing
        page.wait_for_timeout(300)
        assert starts == []
        # The parent is replayed with its children as before.
        page.select_option("#labPicker", "MyStrategy")
        page.wait_for_function("() => !document.getElementById('labRpRun').disabled")
        assert _text(page, "#labRpWhy") == ""
        assert page.is_visible("#labRpChildrenRow")
        assert not errors
    finally:
        browser.close()


def test_an_unreadable_store_status_turns_run_off_and_says_so(env):
    def down(page):
        page.route("**/api/lab/data", lambda route: route.fulfill(
            status=500, json={"detail": "the store is down"}))

    browser, page, errors = _open_lab(env, prepare=down)
    try:
        # The read has already failed by the time the page opens: it must not wait for an answer
        # that is not coming.
        page.wait_for_function("() => document.getElementById('labChipData').textContent.includes('unavailable')")
        page.click("#labSeg button[data-page='replay']")
        page.wait_for_selector("#labRpRun", state="visible")
        page.wait_for_function("() => document.getElementById('labRpWhy').textContent.includes('could not be read')")
        assert page.is_disabled("#labRpRun")
        assert page.input_value("#labRpFrom") == ""
        # The server answers again: the next read fills the dates and turns Run on.
        page.unroute("**/api/lab/data")
        page.evaluate("() => LabData.refreshChips()")
        _ready(page)
        assert _text(page, "#labRpWhy") == ""
        assert not errors
    finally:
        browser.close()


def test_from_after_to_is_refused_before_anything_is_sent(env):
    browser, page, errors = _open(env)
    try:
        _ready(page)
        page.fill("#labRpFrom", "2031-05-01")
        page.fill("#labRpTo", "2031-04-01")
        page.wait_for_function("() => document.getElementById('labRpRun').disabled")
        assert "From" in _text(page, "#labRpWhy") and "after" in _text(page, "#labRpWhy")
        page.fill("#labRpFrom", "2031-03-03")
        page.wait_for_function("() => !document.getElementById('labRpRun').disabled")
        assert not errors
    finally:
        browser.close()


def test_a_typed_date_survives_a_refresh_of_the_store_status(env):
    browser, page, errors = _open(env)
    try:
        _ready(page)
        page.fill("#labRpFrom", "2031-04-07")
        data = page.evaluate("() => LabData.refreshChips()")        # resolves with the status payload
        assert data["history"]["first"] == "2031-03-03" and data["history"]["usable"] == 60
        assert page.input_value("#labRpFrom") == "2031-04-07"       # a typed date is kept
        assert page.input_value("#labRpTo") == LAST_DAY
        assert not errors
    finally:
        browser.close()


# ---- a job that is running ---------------------------------------------------------------------

def test_cancel_ends_a_running_replay_and_frees_the_page(env):
    browser, page, errors = _open(env)
    try:
        _ready(page)
        _hold_jobs(page)
        page.click("#labRpRun")
        page.wait_for_selector("#labRpJob", state="visible")
        page.wait_for_function(
            "() => /Holding for the test/.test(document.getElementById('labRpJobMsg').innerText)")
        assert page.get_attribute("#labRpJobBar", "aria-valuenow") == "40"
        assert page.is_disabled("#labRpRun") and page.is_enabled("#labRpCancel")
        assert not page.is_visible("#labDataDrawer")                # a replay never opens the history drawer
        page.click("#labRpCancel")
        page.wait_for_selector("#labRpJob", state="hidden", timeout=20000)
        assert "Cancelled" in _text(page, "#labRpStatus")
        assert page.is_enabled("#labRpRun") and page.is_disabled("#labRpCancel")
        assert not page.is_visible("#labRpResults")                  # nothing to show: it never finished
        assert _api(env.url, "/api/lab/jobs/active") is None
        assert not errors
    finally:
        browser.close()


def test_running_replay_is_found_again_after_a_reload(env):
    _put_drafts(env, _strategy())
    job_id = _api(env.url, "/api/lab/jobs", "POST", {"kind": "replay", "params": {
        "strategy": _strategy().to_dict(), "children": [], "with_children": False, HOLD_PARAM: True}})["job_id"]
    browser, page, errors = _open(env)
    try:
        page.wait_for_selector("#labRpJob", state="visible")
        assert page.is_disabled("#labRpRun") and page.is_enabled("#labRpCancel")
        assert not page.is_visible("#labDataDrawer")                 # the drawer leaves a replay alone
        page.reload()
        page.wait_for_function("() => typeof state !== 'undefined' && state.wsConnected === true")
        page.click("button.tab-btn[data-tab='lab']")
        page.wait_for_function("() => document.querySelectorAll('#labPicker option').length > 0")
        page.click("#labSeg button[data-page='replay']")
        page.wait_for_selector("#labRpJob", state="visible")
        assert not page.is_visible("#labDataDrawer")
        page.click("#labRpCancel")
        page.wait_for_selector("#labRpJob", state="hidden", timeout=20000)
        assert "Cancelled" in _text(page, "#labRpStatus")
        assert _api(env.url, "/api/lab/jobs/active") is None
        assert not errors
    finally:
        _api(env.url, f"/api/lab/jobs/{job_id}/cancel", "POST")
        browser.close()


@pytest.mark.parametrize("case", ["same rules", "other rules", "rules unreadable"])
def test_a_replay_found_running_that_then_finishes_shows_its_result(env, case):
    """A run started before a reload (or from another window) is found, followed and shown when it ends.
    It counts as the draft's own result only while its saved rules are the draft's; a run whose rules
    cannot be read never does."""
    ran = _strategy(mult=3.0 if case == "other rules" else 2.0)
    job_id = _api(env.url, "/api/lab/jobs", "POST", {"kind": "replay", "params": {
        "strategy": ran.to_dict(), "children": [], "with_children": False}})["job_id"]
    deadline = time.monotonic() + 60
    while _api(env.url, f"/api/lab/jobs/{job_id}")["state"] != "done" and time.monotonic() < deadline:
        time.sleep(0.3)
    assert _api(env.url, f"/api/lab/jobs/{job_id}")["state"] == "done"
    result = _api(env.url, f"/api/lab/jobs/{job_id}/result")
    running = {"job_id": job_id, "kind": "replay", "state": "running", "progress": 0.5,
               "message": "Replaying days: chunk 2/3"}

    telling = {"running": True}

    def active(route):
        if telling["running"]:
            route.fulfill(json=running)
        else:
            route.fulfill(body="null", content_type="application/json")

    def prepare(page):
        # The job is over by now; the page is told it is still running, so it follows it to its end.
        page.route("**/api/lab/jobs/active", active)
        if case == "rules unreadable":
            page.route("**/api/lab/runs/*", lambda route: route.fulfill(status=500, json={"detail": "gone"}))

    browser, page, errors = _open(env, prepare=prepare)
    try:
        page.wait_for_function("""() => !document.getElementById('labRpJob').hidden
                                       || document.getElementById('labRpResults').dataset.job""")
        telling["running"] = False                      # found: from here on the server's own answer stands
        page.wait_for_selector(f"#labRpResults[data-job='{job_id}']", timeout=30000)
        page.wait_for_selector("#labRpJob", state="hidden")
        assert "Replay finished" in _text(page, "#labRpStatus")
        assert _text(page, "[data-tile='net'] .v") == _money(result["summary_all"]["total"])
        assert page.locator("#labRpDays tbody tr").count() == 60
        assert page.locator("#labRpBanner li").count() >= 1          # the warnings come back with the result
        if case == "same rules":
            assert not page.is_visible("#labRpStale")
        else:
            page.wait_for_selector("#labRpStale", state="visible")
            assert "earlier version" in _text(page, "#labRpStale")
        assert page.is_enabled("#labRpRun") and page.is_disabled("#labRpCancel")
        assert not errors
    finally:
        browser.close()


def test_a_second_job_is_refused_in_plain_words(env):
    browser, page, errors = _open(env)
    job_id = None
    try:
        _ready(page)
        job_id = _api(env.url, "/api/lab/jobs", "POST", {
            "kind": "history_import", "params": {HOLD_PARAM: True}})["job_id"]
        page.click("#labRpRun")
        page.wait_for_function("() => document.getElementById('labRpStatus').innerText.trim() !== ''")
        status = _text(page, "#labRpStatus")
        assert "history import job is already running" in status.lower()
        assert "history_import" not in status                        # not the raw job name
        assert page.get_attribute("#labRpStatus", "data-tone") == "err"
        assert page.is_enabled("#labRpRun")                          # nothing started: try again later
        assert not errors
    finally:
        if job_id:
            _api(env.url, f"/api/lab/jobs/{job_id}/cancel", "POST")
        browser.close()


def test_a_refused_replay_shows_the_servers_message(env):
    """A range with no day in the store is the job's own refusal; the page shows its words."""
    browser, page, errors = _open(env)
    try:
        _ready(page)
        page.fill("#labRpFrom", "2035-01-03")
        page.fill("#labRpTo", "2035-02-03")
        page.click("#labRpRun")
        page.wait_for_function("() => /No price history/.test(document.getElementById('labRpStatus').innerText)")
        assert "Data & costs" in _text(page, "#labRpStatus")
        assert page.get_attribute("#labRpStatus", "data-tone") == "err"
        assert page.is_enabled("#labRpRun") and not page.is_visible("#labRpJob")
        assert not page.is_visible("#labRpResults")
        assert not errors
    finally:
        browser.close()


# ---- the shell around the page -----------------------------------------------------------------

def test_edit_marks_the_replay_stale_until_the_next_run(env):
    browser, page, errors = _open(env)
    try:
        _ready(page)
        assert not page.is_visible("#labRpStale")
        _run(page)
        assert not page.is_visible("#labRpStale")
        tiles = _text(page, "[data-tile='net'] .v")
        page.click("#labEditRules")
        page.wait_for_selector("#labRulePanel #slMultiplier", state="visible")
        page.fill("#labRulePanel #slMultiplier", "4")
        page.press("#labRulePanel #slMultiplier", "Tab")
        page.wait_for_selector("#labRpStale", state="visible", timeout=10000)
        assert "earlier version" in _text(page, "#labRpStale")
        assert _text(page, "[data-tile='net'] .v") == tiles            # the old numbers stay
        assert page.locator("#labRpDays tbody tr").count() == 60
        _run(page)
        assert not page.is_visible("#labRpStale")
        assert not errors
    finally:
        browser.close()


def test_server_text_is_shown_as_text_not_html(env):
    injected = "<img src=x onerror=\"window.__pwned=1\"> <b>bold</b>"

    def tamper(route):
        response = route.fetch()
        body = response.json()
        body["warnings"] = [injected] + body["warnings"]
        body["caveats"] = [injected]
        route.fulfill(response=response, json=body)

    browser, page, errors = _open(env)
    try:
        _ready(page)
        page.route(RESULT_URL, tamper)
        _run(page)
        items = page.locator("#labRpBanner li").all_inner_texts()
        assert injected in items
        assert page.locator("#labRpBanner img, #labRpBanner b").count() == 0
        assert page.evaluate("() => window.__pwned === undefined")
        assert not errors
    finally:
        browser.close()


def test_every_replay_control_has_a_help_chip(env):
    browser, page, errors = _open(env, drafts=(_strategy(), _child()))
    try:
        _ready(page)
        bare = page.evaluate("""() => [...document.querySelectorAll(
                '[data-page-host="replay"] button, [data-page-host="replay"] input, [data-page-host="replay"] select')]
            .filter(el => { const t = el.closest('label') || el; const n = t.nextElementSibling;
                            return !(n && n.classList.contains('help')); })
            .map(el => el.id || el.outerHTML.slice(0, 60))""")
        assert bare == []
        tips = page.evaluate("""() => [...document.querySelectorAll('[data-page-host="replay"] .help .tooltip')]
            .map(t => t.textContent.trim().length)""")
        assert len(tips) >= 14 and min(tips) > 20
        _run(page)
        bare = page.evaluate("""() => [...document.querySelectorAll(
                '[data-page-host="replay"] button, [data-page-host="replay"] input, [data-page-host="replay"] select')]
            .filter(el => { const t = el.closest('label') || el; const n = t.nextElementSibling;
                            return !(n && n.classList.contains('help')); })
            .map(el => el.id || el.outerHTML.slice(0, 60))""")
        assert bare == []                                           # nor does the result area add a bare control
        assert not errors
    finally:
        browser.close()


@pytest.mark.parametrize("scheme", ["dark", "light"])
def test_equity_chart_colors_come_from_the_theme_tokens(env, scheme):
    browser, page, errors = _open(env, scheme=scheme)
    try:
        _ready(page)
        _run(page)
        _wait_chart(page)
        before = _chart(page)
        assert before["shapes"][0]["fillcolor"] == before["token"]
        assert before["line"] == before["info"]
        page.click("#themeToggle")                                   # flip the theme: the chart is redrawn in place
        page.wait_for_function(
            "(tok) => themeColors().accentBg !== tok", arg=before["token"])
        page.wait_for_function(
            "(tok) => { const gd = document.getElementById('labRpChart'); "
            "return gd.layout.shapes[0].fillcolor === themeColors().accentBg; }", arg=before["token"])
        after = _chart(page)
        assert after["token"] != before["token"]
        assert after["shapes"][0]["fillcolor"] == after["token"]
        assert not errors
    finally:
        browser.close()


# ---- per-wave tables (a result with "waves") ---------------------------------------------------

WAVES = [{"wave": 1, "entries": 12, "stops": 3, "reentries": 2, "net": 1234.5, "avg_credit": 1.15},
         {"wave": 2, "entries": 0, "stops": 0, "reentries": 0, "net": 0.0, "avg_credit": None}]
WAVE_HEAD = ["Wave", "Entries", "Stops", "Re-entries", "Net", "Avg credit"]


def _wave_rows(page, table):
    return page.evaluate("""(sel) => [...document.querySelectorAll(sel + ' tbody tr')]
        .map(tr => [...tr.cells].map(td => td.textContent.trim()))""", table)


def _wave_head(page, table):
    return page.evaluate("""(sel) => [...document.querySelectorAll(sel + ' thead th')]
        .map(th => th.textContent.trim())""", table)


def test_replay_shows_wave_table(env):
    def add_waves(route):
        response = route.fetch()
        body = response.json()
        body["waves"] = WAVES
        for i, d in enumerate(body["days"]):
            d["waves_traded"] = "1,2" if i == 0 else ("1" if d.get("traded") else "")
        route.fulfill(response=response, json=body)

    browser, page, errors = _open(env)
    try:
        _ready(page)
        page.route(RESULT_URL, add_waves)
        _run(page)
        assert page.is_visible("#labRpWavesBlock")
        assert _wave_head(page, "#labRpWaves") == WAVE_HEAD
        assert _wave_rows(page, "#labRpWaves") == [
            ["1", "12", "3", "2", "$1,235", "1.15"],
            ["2", "0", "0", "0", "$0", "-"]]                         # no entries: no average credit
        assert page.is_visible("#labRpWavesBlock .help")
        # The day table names the waves each day traded.
        assert page.is_visible("#labRpDays th.lab-rp-wavecol")
        first = page.locator("#labRpDays tbody tr").first
        assert first.locator("td.lab-rp-wavecol").inner_text().strip() == "1,2"
        assert not errors
    finally:
        browser.close()


def test_replay_hides_wave_table_without_waves(env):
    browser, page, errors = _open(env)
    try:
        _ready(page)
        _, payload = _run(page)
        assert payload["waves"] is None
        assert page.locator("#labRpWavesBlock").count() == 1        # in the page, but hidden
        assert not page.is_visible("#labRpWavesBlock")
        assert page.locator("#labRpWaves tbody tr").count() == 0
        assert not page.is_visible("#labRpDays th.lab-rp-wavecol")    # no Waves column either
        assert not errors
    finally:
        browser.close()


def _mc_cell(sl, waves):
    return {"sl_multiplier": sl, "k": None, "waves": waves,
            "stats": {"mean": 10.0, "win_rate": 0.8, "cvar1": -500.0, "worst_day": -900.0,
                      "never_entered_pct": 0.0, "n": 50, "entered": 0},
            "breakdown": {"stop": 5}, "dd": {"p95": 100.0}, "ruin_prob": 0.0,
            "hist": {}, "fan": {}, "dd_hist": {}}


def test_mc_shows_wave_table(env):
    second = [dict(w, net=-50.0, stops=4) for w in WAVES]
    result = {"cells": [_mc_cell(2.0, WAVES), _mc_cell(3.0, second)], "waves": WAVES, "spx_fan": None,
              "meta": {"source": "synthetic", "bar_size": "1m", "steps_per_day": 390, "workers": 1,
                       "garch": {"converged": True}}}

    def prepare(page):
        page.route("**/api/sim/run", lambda route: route.fulfill(json={"job_id": "wavejob"}))
        page.route("**/api/sim/status/wavejob",
                   lambda route: route.fulfill(json={"state": "done", "progress": 1, "message": ""}))
        page.route("**/api/sim/result/wavejob", lambda route: route.fulfill(json=result))

    browser, page, errors = _open_lab(env, prepare=prepare)
    try:
        assert not page.is_visible("#simWavesBlock")                 # nothing before a run
        page.click("#simRun")
        page.wait_for_selector("#simWavesBlock", state="visible")
        assert _wave_head(page, "#simWaves") == WAVE_HEAD
        assert _wave_rows(page, "#simWaves") == [
            ["1", "12", "3", "2", "$1,235", "1.15"],
            ["2", "0", "0", "0", "$0", "-"]]
        page.click("#simSweep tr[data-i='1']")                       # the selected sweep row's own table
        assert _wave_rows(page, "#simWaves")[0][2] == "4"
        assert _wave_rows(page, "#simWaves")[0][4] == "-$50"
        page.click("#simClear")
        assert not page.is_visible("#simWavesBlock")
        assert not errors
    finally:
        browser.close()


def test_mc_hides_wave_table_without_waves(env):
    result = {"cells": [_mc_cell(2.0, None)], "waves": None, "spx_fan": None,
              "meta": {"source": "synthetic", "bar_size": "1m", "steps_per_day": 390, "workers": 1,
                       "garch": {"converged": True}}}

    def prepare(page):
        page.route("**/api/sim/run", lambda route: route.fulfill(json={"job_id": "plainjob"}))
        page.route("**/api/sim/status/plainjob",
                   lambda route: route.fulfill(json={"state": "done", "progress": 1, "message": ""}))
        page.route("**/api/sim/result/plainjob", lambda route: route.fulfill(json=result))

    browser, page, errors = _open_lab(env, prepare=prepare)
    try:
        page.click("#simRun")
        page.wait_for_selector("#simSweep tr[data-i]")
        assert page.locator("#simWavesBlock").count() == 1
        assert not page.is_visible("#simWavesBlock")
        assert page.locator("#simWaves tbody tr").count() == 0
        assert not errors
    finally:
        browser.close()
