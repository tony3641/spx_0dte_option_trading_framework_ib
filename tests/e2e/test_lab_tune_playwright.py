"""The Strategy Lab Tune page (static/js/lab-tune.js) and the promote check in the Lab shell.

Hermetic server (tests/e2e/hermetic_server.py, started through tests/e2e/lab_test_server.py):
the history store is 60 weekdays of invented 1-minute bars whose tuned span dips and recovers
(a tight stop is stopped out, a loose stop holds to expiry for the credit) and whose held-out
span sells off and stays down (the loose stop loses far more than the tight one). That makes
the best variant on the tuned span a different variant from the best on the held-out span, so
the ranking, the "best" mark and the promote warning can be checked with real numbers. IB is
down, the chain library does not exist (every day is model-priced) and ``SIM_WORKERS=1`` keeps
a run in the server process. Saved Lab runs go to this test's own temp dir.

All data is invented (``MyStrategy``, ``MyChild``, dates in 2031)."""
import asyncio
import json
import re
import shutil
import time
import urllib.parse
import urllib.request
from datetime import date, timedelta
from types import SimpleNamespace

import numpy as np
import pytest

pytest.importorskip("playwright.sync_api")

from tests.e2e.hermetic_server import LAB_DRAWER_SEEN_JS, hermetic_server   # noqa: E402
from tests.e2e.render_bench import _proactor_policy              # noqa: E402
from tests.test_sim_replay import _child, _strategy              # noqa: E402
from tests.test_sim_replay_validate import _import, _stamps      # noqa: E402

FIRST_DAY = date(2031, 3, 3)            # a Monday; the store runs 60 weekdays from here
N_DAYS = 60
LAST_DAY = "2031-05-23"                 # the 60th weekday
LAST_TUNED, FIRST_HELD_OUT = "2031-05-02", "2031-05-05"     # 45 tuned days, then 15 held out
RESULT_URL = re.compile(r"/api/lab/jobs/[0-9a-f]+/result$")


def _weekdays(n, start=FIRST_DAY):
    out, day = [], start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def _day_close(i):
    """The invented session path: tuned days dip to 3986 then recover; held-out days slide
    to 3950 and stay there. Entries happen at 10:00 (the strategy's entry window)."""
    n = 390
    c = np.full(n, 4000.0)
    if i < 45:
        c[60:151] = np.linspace(4000.0, 3986.0, 91)
        c[150:331] = np.linspace(3986.0, 4000.0, 181)
    else:
        c[60:301] = np.linspace(4000.0, 3950.0, 241)
        c[300:] = 3950.0
    return c


def _build_store(tmp, root):
    stamps, spx, vix1d = [], [], []
    for i, day in enumerate(_weekdays(N_DAYS)):
        st = _stamps(day)
        stamps += st
        spx.append(_day_close(i))
        vix1d.append(np.full(len(st), 15.0))
    _import(tmp, root, "all", stamps, np.concatenate(spx), np.concatenate(vix1d))


@pytest.fixture(scope="module")
def env(tmp_path_factory):
    from playwright.sync_api import sync_playwright
    tmp = tmp_path_factory.mktemp("lab_tune_e2e")
    root = tmp / "history"
    runs = tmp / "lab_runs"
    _build_store(tmp, root)
    prev = _proactor_policy()
    with hermetic_server(history_dir=str(root), module="tests.e2e.lab_test_server",
                         extra_env={"SIM_WORKERS": "1", "CHAIN_LIBRARY_DIR": str(tmp / "no_library"),
                                    "LAB_RUNS_DIR": str(runs)}) as url, sync_playwright() as p:
        yield SimpleNamespace(p=p, url=url, history=root, runs_dir=runs)
    if prev is not None:
        asyncio.set_event_loop_policy(prev)


def _api(url, path, method="GET", body=None):
    req = urllib.request.Request(
        url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read() or b"null")


def _clear_runs(env):
    if env.runs_dir.exists():
        shutil.rmtree(env.runs_dir, ignore_errors=True)


@pytest.fixture(autouse=True)
def _isolated(env):
    """Every test starts with no saved runs and ends with no job left on the shared slot."""
    _clear_runs(env)
    yield
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        active = _api(env.url, "/api/lab/jobs/active")
        if active is None:
            return
        _api(env.url, f"/api/lab/jobs/{active['job_id']}/cancel", "POST")
        time.sleep(0.2)


def _put_drafts(env, *strategies):
    for d in _api(env.url, "/api/lab/drafts")["drafts"]:
        _api(env.url, "/api/lab/drafts/" + urllib.parse.quote(d["name"]), "DELETE")
    for s in strategies:
        _api(env.url, "/api/lab/drafts/" + urllib.parse.quote(s.name), "PUT", s.to_dict())


# ---- browser helpers -------------------------------------------------------------------------

def _open_lab(env, *, scheme="dark", width=1600, drafts=None, prepare=None):
    _put_drafts(env, *(drafts if drafts is not None else (_strategy(),)))
    browser = env.p.chromium.launch()
    ctx = browser.new_context(viewport={"width": width, "height": 1000}, color_scheme=scheme)
    ctx.add_init_script(LAB_DRAWER_SEEN_JS)
    page = ctx.new_page()
    page.set_default_timeout(20000)
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    if prepare:
        prepare(page)
    page.goto(env.url)
    page.wait_for_function("() => typeof state !== 'undefined' && state.wsConnected === true",
                           timeout=30000)
    page.click("button.tab-btn[data-tab='lab']")
    page.wait_for_selector("#labTab", state="visible")
    page.wait_for_function("() => document.querySelectorAll('#labPicker option').length > 0")
    return browser, page, errors


def _open_tune(env, **options):
    browser, page, errors = _open_lab(env, **options)
    page.click("#labSeg button[data-page='tune']")
    page.wait_for_selector("#labTnRun", state="visible")
    page.wait_for_function("() => document.getElementById('labTnFrom').value !== ''")
    return browser, page, errors


def _job_post(request):
    return request.method == "POST" and request.url.endswith("/api/lab/jobs")


def _try_box(page, knob):
    return page.locator(f'#labSummary [data-try-box="{knob}"]')


def _add_try(page, knob, values):
    """Open the Try... editor for ``knob`` (if needed) and add ``values`` through its input."""
    if not _try_box(page, knob).count():
        page.click(f'#labSummary button[data-try-toggle="{knob}"]')
    box = _try_box(page, knob)
    inp = box.locator(f'[data-try-input="{knob}"]')
    kind = page.evaluate("(k) => LabTune.knobInfo(k).kind", knob)
    if kind == "time":
        for v in values:
            inp.fill(v)
            inp.press("Enter")
    elif kind in ("bool", "op"):
        for v in values:
            inp.select_option(str(v).lower() if isinstance(v, bool) else str(v))
            box.locator(f'[data-try-add="{knob}"]').click()
    else:
        inp.fill(", ".join(str(v) for v in values))
        inp.press("Enter")
    page.wait_for_function(
        "([k, n]) => document.querySelectorAll('#labSummary [data-try-box=\"' + k + '\"] [data-try-chip]').length >= n",
        arg=[knob, len(values)])


def _run_tune(page):
    with page.expect_response(RESULT_URL, timeout=120000) as info:
        page.click("#labTnRun")
    resp = info.value
    job_id = re.search(r"/jobs/([0-9a-f]+)/result", resp.url).group(1)
    payload = resp.json()
    page.wait_for_selector(f"#labTnResults[data-job='{job_id}']", timeout=20000)
    return job_id, payload


def _money(v):
    if v is None:
        return "-"
    r = round(v)
    return ("-" if r < 0 else "") + "$" + f"{abs(r):,}"


def _pct(v):
    return "-" if v is None else f"{v * 100:.1f}%"


def _cell(page, variant, col):
    return page.locator(f'#labTnTable tbody tr[data-variant="{variant}"] td[data-col="{col}"]')


def _chart(page):
    return page.evaluate("""() => {
        const gd = document.getElementById('labTnCurve');
        if (!gd || !gd.layout || !gd.data || !gd.data.length) return null;
        return {traces: gd.data.map(t => ({name: t.name, x: t.x, y: t.y, mode: t.mode,
                                           color: t.line ? t.line.color : null})),
                xaxis: (gd.layout.xaxis && gd.layout.xaxis.title) ? gd.layout.xaxis.title.text : '',
                yaxis: (gd.layout.yaxis && gd.layout.yaxis.title) ? gd.layout.yaxis.title.text : '',
                info: themeColors().info, accent: themeColors().accent}; }""")


def _wait_chart(page):
    page.wait_for_function("""() => { const gd = document.getElementById('labTnCurve');
        return !!(gd && gd.layout && gd.data && gd.data.length); }""")


def _start_job(env, kind, params):
    return _api(env.url, "/api/lab/jobs", "POST", {"kind": kind, "params": params})["job_id"]


def _wait_job(env, job_id, timeout=120):
    deadline = time.time() + timeout
    while time.time() < deadline:
        status = _api(env.url, f"/api/lab/jobs/{job_id}")
        if status["state"] in ("done", "error", "cancelled"):
            return status
        time.sleep(0.2)
    raise AssertionError("tune job never finished")


# ---- tests -----------------------------------------------------------------------------------

def test_try_values_runs_variants_and_pins_baseline(env):
    browser, page, errors = _open_tune(env)
    try:
        assert page.locator("#labSeg button").all_inner_texts() == ["Monte Carlo", "Replay", "Tune"]
        # Tunable rules in the selected draft get a Try... control; the others do not.
        knobs = page.evaluate("""() => [...document.querySelectorAll('#labSummary [data-try-toggle]')]
            .map(b => b.dataset.tryToggle)""")
        for knob in ("short_delta.min", "short_delta.max", "spread_width.min", "spread_width.max",
                     "credit.min", "credit.max", "entry_window.start", "entry_window.end",
                     "exit.stop_multiplier", "take_profit.pct", "budget"):
            assert knob in knobs, knob
        assert not any(k.startswith("volatility.") for k in knobs)   # no VIX condition in this draft
        assert page.locator("#labSummary .rs-row", has_text="Direction").locator("button").count() == 0
        assert page.locator("#labSummary .rs-row", has_text="Run days").locator("button").count() == 0

        _add_try(page, "exit.stop_multiplier", [1, 4])
        chips = page.locator('#labSummary [data-try-box="exit.stop_multiplier"] [data-try-chip]')
        assert chips.count() == 2
        assert "1" in chips.nth(0).inner_text() and "4" in chips.nth(1).inner_text()
        # The tried rule is highlighted, and the Run button shows the run count.
        assert page.locator('#labSummary .trying[data-knob="exit.stop_multiplier"]').count() == 1
        assert _text(page, "#labTnRun") == "Run 2 variants"
        assert not page.is_disabled("#labTnRun")
        assert not page.is_checked("#labTnAllDays")                    # guard on by default

        with page.expect_request(_job_post) as sent:
            job_id, payload = _run_tune(page)
        body = sent.value.post_data_json
        assert body["kind"] == "tune"
        assert body["params"] == {
            "strategy": _strategy().to_dict(), "children": [], "evaluate_on": "replay",
            "tries": [{"knob": "exit.stop_multiplier", "values": [1, 4]}],
            "mode": "one_at_a_time", "from": "2031-03-03", "to": LAST_DAY, "holdout": True}

        names = [v["name"] for v in payload["variants"]]
        assert names[0] == "baseline" and len(names) == 3
        baseline = payload["variants"][0]
        assert baseline["summary_tuned"]["total"] < 0                 # the baseline is not the best

        # Baseline is pinned first even though it is sorted last on the tuned span.
        rows = page.locator("#labTnTable tbody tr")
        assert rows.count() == 3
        assert rows.nth(0).get_attribute("data-baseline") == "1"
        assert rows.nth(0).get_attribute("data-variant") == "baseline"
        assert [r.get_attribute("data-variant") for r in rows.all()] == [
            "baseline", names[2], names[1]]                          # tuned net, descending
        for v in payload["variants"]:
            s = v["summary_tuned"]
            assert _text(page, f'#labTnTable tbody tr[data-variant="{v["name"]}"] td[data-col="tuned_net"] .v') == _money(s["total"])
            assert _pct(s["win_rate"]) in _cell(page, v["name"], "tuned_win").inner_text()
            assert str(s["stops"]) in _cell(page, v["name"], "tuned_stops").inner_text()
            assert _money(s["max_dd"]) in _cell(page, v["name"], "tuned_dd").inner_text()
            assert _money(s["cvar5"]) in _cell(page, v["name"], "tuned_cvar").inner_text()

        # The banner: the engine's warnings and caveats from the variants, plus the over-tuning
        # caveat, in a banner with no control that can hide it.
        assert page.is_visible("#labTnBanner")
        items = page.locator("#labTnBanner li").all_inner_texts()
        caveats = sorted({c for v in payload["variants"] for c in (v["replay_meta"].get("caveats") or [])})
        warnings = sorted({w for v in payload["variants"] for w in (v["replay_meta"].get("warnings") or [])})
        assert caveats and all(c in items for c in caveats)
        assert warnings and all(w in items for w in warnings)
        text = " ".join(items)
        assert "reduces" in text and "does not remove" in text and "over-fitting" in text
        assert "optimistic" in text
        assert page.evaluate("""() => { const b = document.getElementById('labTnBanner');
            return b.querySelectorAll('button, a, input, select, summary, details, dialog, [role=button], [tabindex], [contenteditable]').length; }""") == 0
        assert page.evaluate("() => document.getElementById('labTnBanner').closest('details, dialog') === null")
        page.evaluate("""() => { window.__tnBannerHidden = 0;
            const b = document.getElementById('labTnBanner');
            const seen = () => { const r = b.getBoundingClientRect();
                if (b.hidden || getComputedStyle(b).display === 'none' || !r.width || !r.height) window.__tnBannerHidden++; };
            new MutationObserver(seen).observe(b, {attributes: true});
            new MutationObserver(seen).observe(b.parentElement, {attributes: true, childList: true}); }""")
        banner = page.locator("#labTnBanner")
        banner.click(); banner.dblclick(); banner.click(button="right")
        for li in page.locator("#labTnBanner li").all():
            li.click()
        page.keyboard.press("Escape")
        page.click("#labSeg button[data-page='replay']")
        page.click("#labSeg button[data-page='tune']")
        assert page.is_visible("#labTnBanner")
        assert page.evaluate("() => window.__tnBannerHidden") == 0

        # Every control on the Tune page has a "?" help chip beside it; so do the Try controls in
        # the rules column (the stop-loss editor is open here).
        bare = page.evaluate("""() => [...document.querySelectorAll(
                '[data-page-host="tune"] button, [data-page-host="tune"] input, [data-page-host="tune"] select')]
            .filter(el => { const t = el.closest('label') || el; const n = t.nextElementSibling;
                            return !(n && n.classList.contains('help')); })
            .map(el => el.id || el.outerHTML.slice(0, 60))""")
        assert bare == []
        bare = page.evaluate("""() => [...document.querySelectorAll('#labSummary button, #labSummary input, #labSummary select')]
            .filter(el => { const t = el.closest('label') || el; const n = t.nextElementSibling;
                            return !(n && n.classList.contains('help')); })
            .map(el => el.outerHTML.slice(0, 80))""")
        assert bare == []

        # The Apply-column "?" tooltip is positioned relative to its chip and stays on screen.
        tip = page.evaluate("""() => {
            const btn = document.querySelector('#labTnTable button.lab-tn-apply');
            const help = btn && btn.nextElementSibling;
            if (!help || !help.classList.contains('help')) return null;
            help.focus();
            const hr = help.getBoundingClientRect();
            const el = help.querySelector('.tooltip');
            const tr = el.getBoundingClientRect();
            return {display: getComputedStyle(el).display,
                    hr: {left: hr.left, right: hr.right, bottom: hr.bottom},
                    tr: {left: tr.left, right: tr.right, top: tr.top, bottom: tr.bottom},
                    vw: window.innerWidth}; }""")
        assert tip and tip["display"] != "none"
        assert tip["tr"]["left"] >= -1 and tip["tr"]["right"] <= tip["vw"] + 1
        assert abs(tip["tr"]["right"] - tip["hr"]["right"]) <= 2
        assert 0 <= tip["tr"]["top"] - tip["hr"]["bottom"] <= 8

        # A form-row "?" tooltip still anchors to its row and spans the row's width.
        row_tip = page.evaluate("""() => {
            const chip = document.querySelector('#labTnReplayRange .lab-tn-row .help');
            if (!chip) return null;
            chip.focus();
            const row = chip.closest('.lab-tn-row');
            const el = chip.querySelector('.tooltip');
            const rr = row.getBoundingClientRect();
            const tr = el.getBoundingClientRect();
            return {display: getComputedStyle(el).display,
                    rr: {left: rr.left, right: rr.right},
                    tr: {left: tr.left, right: tr.right, top: tr.top}}; }""")
        assert row_tip and row_tip["display"] != "none"
        assert abs(row_tip["tr"]["left"] - row_tip["rr"]["left"]) <= 2
        assert abs(row_tip["tr"]["right"] - row_tip["rr"]["right"]) <= 2
        assert row_tip["tr"]["right"] - row_tip["tr"]["left"] > 100

        # The banner script has no hide path: one assignment to hidden, no listener on the banner.
        with urllib.request.urlopen(env.url + "/static/js/lab-tune.js", timeout=10) as r:
            source = r.read().decode("utf-8")
        assert "labTnBanner" in source
        for forbidden in ("banner.addEventListener", "banner.remove", "banner.style", "banner.classList",
                          "banner.setAttribute", "banner.replaceWith", "banner.parentNode", "dismiss"):
            assert forbidden not in source, forbidden
        assert len(re.findall(r"banner\.hidden\s*=", source)) == 1
        assert not errors
    finally:
        browser.close()


def test_run_count_and_cap(env):
    browser, page, errors = _open_tune(env)
    try:
        assert page.is_disabled("#labTnRun")
        assert _text(page, "#labTnRun") == "Run"
        assert "Try..." in _text(page, "#labTnWhy")
        assert page.input_value("#labTnEvaluateOn") == "replay"
        assert page.input_value("#labTnMode") == "one_at_a_time"
        assert page.locator("#labSeg button").all_inner_texts() == ["Monte Carlo", "Replay", "Tune"]

        # The entry window uses time inputs, and a chip can be removed again.
        page.click('#labSummary button[data-try-toggle="entry_window.start"]')
        time_input = page.locator('#labSummary [data-try-box="entry_window.start"] [data-try-input]')
        assert time_input.get_attribute("type") == "time"
        time_input.fill("10:15")
        time_input.press("Enter")
        page.wait_for_function("() => document.querySelectorAll('#labSummary [data-try-box=\"entry_window.start\"] [data-try-chip]').length === 1")
        assert _text(page, "#labTnRun") == "Run 1 variant"
        assert "10:15" in page.locator('#labSummary [data-try-box="entry_window.start"] [data-try-chip]').inner_text()
        page.click('#labSummary [data-try-box="entry_window.start"] [data-try-remove]')
        page.wait_for_function("() => document.getElementById('labTnRun').textContent.trim() === 'Run'")
        page.click('#labSummary button[data-try-toggle="entry_window.start"]')       # close that editor

        _add_try(page, "exit.stop_multiplier", [1, 4])
        assert _text(page, "#labTnRun") == "Run 2 variants"
        assert not page.is_disabled("#labTnRun")
        _add_try(page, "credit.min", [0.5, 1, 2])
        assert _text(page, "#labTnRun") == "Run 5 variants"              # sum: 2 + 3
        page.select_option("#labTnMode", "combine")
        assert _text(page, "#labTnRun") == "Run 6 variants"              # product: 2 * 3
        _add_try(page, "short_delta.min", [0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.35, 0.4, 0.45, 0.5, 0.55])
        assert _text(page, "#labTnRun") == "Run 66 variants"             # 2 * 3 * 11
        assert page.is_disabled("#labTnRun")
        why = _text(page, "#labTnWhy")
        assert "66" in why and "limit is 60" in why
        page.select_option("#labTnMode", "one_at_a_time")
        assert _text(page, "#labTnRun") == "Run 16 variants"             # 2 + 3 + 11
        assert not page.is_disabled("#labTnRun")
        assert _text(page, "#labTnWhy") == ""

        # Monte Carlo settings: minimal fields with the Monte Carlo page's defaults; replay dates hide.
        page.select_option("#labTnEvaluateOn", "mc")
        assert page.is_visible("#labTnMcRows") and not page.is_visible("#labTnReplayRange")
        assert page.input_value("#labTnMcSource") == "auto"
        assert page.input_value("#labTnMcCsv") == ""
        assert page.input_value("#labTnMcPaths") == "10000"
        assert page.input_value("#labTnMcSeed") == "42"
        assert page.is_visible("#labTnMcRows") and not page.is_visible("#labTnFrom")
        page.select_option("#labTnEvaluateOn", "replay")
        assert page.is_visible("#labTnReplayRange") and not page.is_visible("#labTnMcRows")
        assert not errors
    finally:
        browser.close()


def test_held_out_columns_and_best_mark_use_tuned_span(env):
    browser, page, errors = _open_tune(env)
    try:
        _add_try(page, "exit.stop_multiplier", [1, 4])
        _, payload = _run_tune(page)
        assert payload["holdout"]["active"] is True
        assert len(payload["holdout"]["tuned_dates"]) == 45 and len(payload["holdout"]["held_out_dates"]) == 15
        variants = {v["name"]: v for v in payload["variants"]}
        loose = next(n for n in variants if n != "baseline" and variants[n]["knobs"]["exit.stop_multiplier"] == 4)
        tight = next(n for n in variants if n != "baseline" and variants[n]["knobs"]["exit.stop_multiplier"] == 1)
        # The store makes the tuned-span winner differ from the held-out winner.
        assert variants[loose]["summary_tuned"]["total"] == max(
            v["summary_tuned"]["total"] for v in variants.values())
        assert variants[tight]["summary_held_out"]["total"] == max(
            v["summary_held_out"]["total"] for v in variants.values())
        assert variants[tight]["summary_held_out"]["total"] > variants[loose]["summary_held_out"]["total"]

        # Both spans are shown in separate columns, with the payload's own numbers.
        assert page.locator('#labTnTable thead th[data-col="held_net"]').count() == 1
        assert page.locator('#labTnTable thead th[data-col="held_win"]').count() == 1
        for name, v in variants.items():
            assert _text(page, f'#labTnTable tbody tr[data-variant="{name}"] td[data-col="held_net"] .v') == _money(
                v["summary_held_out"]["total"])
            assert _pct(v["summary_held_out"]["win_rate"]) in _cell(page, name, "held_win").inner_text()

        # Baseline pinned first; non-baseline sorted by the tuned span; "best" from the tuned span only.
        order = [r.get_attribute("data-variant") for r in page.locator("#labTnTable tbody tr").all()]
        assert order == ["baseline", loose, tight]
        assert page.locator("#labTnTable tbody tr[data-baseline]").count() == 1
        assert page.locator('#labTnTable tbody tr[data-baseline="1"]').get_attribute("data-variant") == "baseline"
        assert page.locator("#labTnTable tbody tr[data-best]").count() == 1
        assert page.locator('#labTnTable tbody tr[data-best="1"]').get_attribute("data-variant") == loose
        assert page.locator(f'#labTnTable tbody tr[data-variant="{tight}"] .lab-tn-best').count() == 0

        # Change versus baseline beside the net numbers.
        base = variants["baseline"]
        delta = variants[loose]["summary_tuned"]["total"] - base["summary_tuned"]["total"]
        cell_text = _cell(page, loose, "tuned_net").inner_text()
        assert ("+" if delta > 0 else "-") in cell_text and _money(delta) in cell_text
        held_delta = variants[loose]["summary_held_out"]["total"] - base["summary_held_out"]["total"]
        assert ("+" if held_delta > 0 else "-") in _cell(page, loose, "held_net").inner_text()
        assert _money(held_delta) in _cell(page, loose, "held_net").inner_text()
        assert page.locator('#labTnTable thead th[data-sort="tuned_net"]').get_attribute("aria-sort") == "descending"

        # Guard off: "Use all days for ranking" runs once on all days and labels the results not held out.
        page.check("#labTnAllDays")
        with page.expect_request(_job_post) as sent:
            _, off = _run_tune(page)
        assert sent.value.post_data_json["params"]["holdout"] is False
        assert off["holdout"]["active"] is False
        assert page.is_visible("#labTnNotice") and "not held out" in _text(page, "#labTnNotice").lower()
        assert page.locator('#labTnTable thead th[data-col^="held"]').count() == 0
        off_variants = {v["name"]: v for v in off["variants"]}
        for name, v in off_variants.items():
            assert _text(page, f'#labTnTable tbody tr[data-variant="{name}"] td[data-col="tuned_net"] .v') == _money(
                v["summary"]["total"])
        assert page.locator("#labTnTable tbody tr").count() == 3
        assert "not held out" in _text(page, "#labTnResults").lower() or "not held out" in _text(page, "#labTnNotice").lower()
        assert not errors
    finally:
        browser.close()


def test_curve_view_for_three_values(env):
    browser, page, errors = _open_tune(env)
    try:
        _add_try(page, "exit.stop_multiplier", [1, 2, 4])
        assert _text(page, "#labTnRun") == "Run 3 variants"
        assert not page.is_visible("#labTnCurveBlock")
        _, payload = _run_tune(page)
        variants = {v["name"]: v for v in payload["variants"] if v["name"] != "baseline"}
        by_value = {v["knobs"]["exit.stop_multiplier"]: v for v in variants.values()}
        assert sorted(by_value) == [1, 2, 4]

        assert page.is_visible("#labTnCurveBlock")
        _wait_chart(page)
        chart = _chart(page)
        assert [t["name"] for t in chart["traces"]] == ["Tuned", "Held out"]
        for trace in chart["traces"]:
            assert trace["x"] == [1, 2, 4]
        tuned = chart["traces"][0]
        held = chart["traces"][1]
        assert tuned["y"] == [by_value[v]["summary_tuned"]["total"] for v in (1, 2, 4)]
        assert held["y"] == [by_value[v]["summary_held_out"]["total"] for v in (1, 2, 4)]
        assert tuned["color"] == chart["info"] and held["color"] == chart["accent"]
        assert "exit.stop_multiplier" in chart["xaxis"]
        assert page.locator("#labTnTable tbody tr").count() == 4        # the table is still there

        # Without Plotly the chart says so and the table keeps its numbers.
        net_before = _text(page, '#labTnTable tbody tr[data-variant="baseline"] td[data-col="tuned_net"] .v')
        page.evaluate("() => { window.Plotly = undefined; window.dispatchEvent(new Event('themechange')); }")
        page.wait_for_function(
            "() => /did not load/i.test(document.getElementById('labTnCurve').textContent)")
        assert page.locator("#labTnTable tbody tr").count() == 4
        assert _text(page, '#labTnTable tbody tr[data-variant="baseline"] td[data-col="tuned_net"] .v') == net_before
        assert not errors
    finally:
        browser.close()


def test_apply_to_draft_marks_stale_and_does_not_promote(env):
    browser, page, errors = _open_tune(env)
    try:
        _add_try(page, "exit.stop_multiplier", [4])
        _, payload = _run_tune(page)
        variant = next(v["name"] for v in payload["variants"] if v["name"] != "baseline")
        assert page.locator("#labTnTable .lab-tn-apply").count() == 1      # baseline has no apply
        assert page.locator('#labTnTable tbody tr[data-baseline="1"] .lab-tn-apply').count() == 0
        assert not page.is_visible("#labTnStale")
        promote_calls = []
        page.on("request", lambda r: promote_calls.append(r.url)
                if r.method == "POST" and r.url.endswith("/promote") else None)

        with page.expect_response(lambda r: r.request.method == "PUT"
                                  and "/api/lab/drafts/" in r.url) as put_info:
            page.click(f'#labTnTable button.lab-tn-apply[data-apply-variant="{variant}"]')
        assert put_info.value.ok
        page.wait_for_selector("#labTnStale", state="visible", timeout=10000)
        assert "earlier version" in _text(page, "#labTnStale")

        draft = [d for d in _api(env.url, "/api/lab/drafts")["drafts"] if d["name"] == "MyStrategy"][0]
        assert draft["strategy"]["exit_rules"]["stop_loss"]["multiplier"] == 4
        assert draft["promoted"] is None
        assert promote_calls == []
        live = _api(env.url, "/api/state").get("strategies", [])
        assert not any(s.get("name") == "MyStrategy" for s in live)
        assert page.locator("#labTnTable tbody tr").count() == 2           # the numbers stay visible
        assert _text(page, "#labTnStatus") != ""
        assert not errors
    finally:
        browser.close()


def test_apply_is_off_for_a_result_from_another_draft_or_earlier_rules(env):
    """A result may only be applied to the draft (at the same rules) it was run on: switching
    drafts leaves the stale table visible but disables Apply, and editing the draft after an
    Apply disables it again. Selecting the run's unchanged draft re-enables it."""
    other = _strategy(name="OtherDraft")
    browser, page, errors = _open_tune(env, drafts=(_strategy(), other))
    try:
        _add_try(page, "exit.stop_multiplier", [4])
        _, payload = _run_tune(page)
        variant = next(v["name"] for v in payload["variants"] if v["name"] != "baseline")
        btn = page.locator(f'#labTnTable button.lab-tn-apply[data-apply-variant="{variant}"]')
        assert not btn.is_disabled()
        puts = []
        page.on("request", lambda r: puts.append(r.url)
                if r.method == "PUT" and "/api/lab/drafts/" in r.url else None)

        page.select_option("#labPicker", "OtherDraft")
        page.wait_for_selector("#labTnStale", state="visible")
        assert btn.is_disabled()
        assert page.locator("#labTnTable tbody tr").count() == 2
        btn.click(force=True)
        page.wait_for_timeout(300)
        assert puts == []                                               # nothing written to any draft
        drafts = {d["name"]: d for d in _api(env.url, "/api/lab/drafts")["drafts"]}
        assert drafts["OtherDraft"]["strategy"]["exit_rules"]["stop_loss"]["multiplier"] == 2
        assert drafts["MyStrategy"]["strategy"]["exit_rules"]["stop_loss"]["multiplier"] == 2

        page.select_option("#labPicker", "MyStrategy")
        page.wait_for_function("() => !document.querySelector('#labTnTable button.lab-tn-apply').disabled")
        assert not page.is_visible("#labTnStale")
        with page.expect_response(lambda r: r.request.method == "PUT"
                                  and "/api/lab/drafts/" in r.url) as put:
            btn.click()
        assert put.value.ok
        page.wait_for_selector("#labTnStale", state="visible", timeout=10000)
        assert btn.is_disabled()                                         # the applied edit changed the hash
        drafts = {d["name"]: d for d in _api(env.url, "/api/lab/drafts")["drafts"]}
        assert drafts["MyStrategy"]["strategy"]["exit_rules"]["stop_loss"]["multiplier"] == 4
        assert drafts["OtherDraft"]["strategy"]["exit_rules"]["stop_loss"]["multiplier"] == 2
        assert not errors
    finally:
        browser.close()


def test_failed_run_keeps_the_old_result_stale(env):
    """A new run that fails leaves the old result on screen; it must keep answering to its own
    draft hash, so the stale banner stays truthful after the draft was edited before the run."""
    browser, page, errors = _open_tune(env)
    try:
        _add_try(page, "exit.stop_multiplier", [4])
        _run_tune(page)
        rows_before = page.locator("#labTnTable tbody tr").count()
        assert rows_before == 2
        page.click("#labEditRules")
        page.wait_for_selector("#labRulePanel #slMultiplier", state="visible")
        page.fill("#labRulePanel #slMultiplier", "3")
        page.press("#labRulePanel #slMultiplier", "Tab")
        page.wait_for_selector("#labTnStale", state="visible", timeout=10000)
        page.click("#labRuleDone")

        def on_jobs(route):
            if route.request.method != "POST":
                route.continue_()
                return
            route.fulfill(json={"job_id": "err123"})

        page.route(re.compile(r"/api/lab/jobs$"), on_jobs)
        page.route(re.compile(r"/api/lab/jobs/err123$"),
                   lambda route: route.fulfill(json={"state": "error", "progress": 0.0,
                                                     "message": "invented tune failure"}))
        page.click("#labTnRun")
        page.wait_for_function(
            "() => /invented tune failure/.test(document.getElementById('labTnStatus').innerText)",
            timeout=15000)
        page.wait_for_selector("#labTnJob", state="hidden")
        assert page.get_attribute("#labTnStatus", "data-tone") == "err"
        assert page.is_visible("#labTnResults")
        assert page.locator("#labTnTable tbody tr").count() == rows_before
        assert page.is_visible("#labTnStale")
        assert "earlier version" in _text(page, "#labTnStale")
        assert not errors
    finally:
        browser.close()


def test_family_notice(env):
    browser, page, errors = _open_tune(env, drafts=(_strategy(), _child()))
    try:
        notice = page.locator("#labTnFamilyNotice")
        assert notice.is_visible()
        assert "tuning runs the parent without its children" in notice.inner_text().lower()
        assert page.locator("#labSummary button[data-try-toggle]").count() > 0
        # Children are listed under Children, never as tunable rules.
        children_block = page.locator("#labSummary", has_text="Children")
        assert "MyChild" in children_block.inner_text()

        # A child draft itself cannot be tuned: Run is off and there are no Try controls on its rules.
        page.select_option("#labPicker", "MyChild")
        page.wait_for_function("() => document.getElementById('labTnRun').disabled")
        why = _text(page, "#labTnWhy")
        assert "'MyChild' is a child of 'MyStrategy'" in why and "tune its parent" in why
        assert page.locator("#labSummary button[data-try-toggle]").count() == 0
        assert not notice.is_visible()
        page.select_option("#labPicker", "MyStrategy")
        page.wait_for_function("() => document.querySelectorAll('#labSummary button[data-try-toggle]').length > 0")
        assert notice.is_visible()

        _add_try(page, "exit.stop_multiplier", [4])
        with page.expect_request(_job_post) as sent:
            _, payload = _run_tune(page)
        params = sent.value.post_data_json["params"]
        assert [c["name"] for c in params["children"]] == ["MyChild"]
        assert payload["parent_only"] is True
        baseline = page.locator('#labTnTable tbody tr[data-baseline="1"]')
        assert baseline.count() == 1
        assert "baseline" in baseline.inner_text().lower()
        assert "parent only" in baseline.inner_text().lower()
        assert not errors
    finally:
        browser.close()


def test_promote_warns_and_needs_ack_after_bad_held_out(env):
    """A real replay tune on the invented store makes the best tuned variant lose on the held-out
    span. Promote then warns, shows the numbers, and needs the acknowledgement before it sends."""
    _put_drafts(env, _strategy())            # the draft the run hashes over (no stale family tree)
    params = {
        "strategy": _strategy().to_dict(), "children": [], "evaluate_on": "replay",
        "tries": [{"knob": "exit.stop_multiplier", "values": [4]}], "mode": "one_at_a_time",
        "from": FIRST_DAY.isoformat(), "to": LAST_DAY, "holdout": True}
    job_id = _start_job(env, "tune", params)
    status = _wait_job(env, job_id)
    assert status["state"] == "done", status
    check = _api(env.url, "/api/lab/drafts/MyStrategy/promote-check")
    assert check["status"] == "warn" and check["held_out_net"] < 0

    browser, page, errors = _open_lab(env, drafts=(_strategy(),))
    try:
        assert page.evaluate("() => !(state.strategies || []).some(s => s.name === 'MyStrategy')")
        page.click("#labPromote")
        page.wait_for_selector("#labPromoteModal", state="visible")
        body_text = page.inner_text("#labPromoteBody")
        assert check["message"] in body_text or "held-out net" in body_text.lower()
        assert (str(int(round(abs(check["held_out_net"])))) in body_text.replace(",", "")
                or f"{check['held_out_net']:.2f}" in body_text)
        assert page.is_disabled("#labPromoteConfirm")
        assert page.locator("#labPromoteAck").count() == 1
        page.check("#labPromoteAck")
        assert not page.is_disabled("#labPromoteConfirm")
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/promote")) as req:
            page.click("#labPromoteConfirm")
        assert req.value.post_data_json.get("acknowledged") is True
        page.wait_for_selector("#labPromoteModal", state="hidden", timeout=10000)
        page.wait_for_function("() => (state.strategies || []).some(s => s.name === 'MyStrategy')",
                               timeout=10000)
        promoted = page.evaluate("() => state.strategies.find(s => s.name === 'MyStrategy')")
        assert promoted["armed"] is False and promoted["auto_execute"] is False
        assert not errors
    finally:
        browser.close()


def test_promote_unchecked_label_with_no_run(env):
    fresh = _strategy(name="MyStrategyFresh")        # no clash with a live strategy left by another test
    browser, page, errors = _open_lab(env, drafts=(fresh,))
    try:
        assert page.evaluate("() => !(state.strategies || []).some(s => s.name === 'MyStrategyFresh')")
        page.wait_for_function(
            "() => document.getElementById('labPromote').textContent.trim() === 'Promote (unchecked)'")
        page.click("#labPromote")
        page.wait_for_selector("#labPromoteModal", state="visible")
        body_text = page.inner_text("#labPromoteBody")
        assert "unchecked" in body_text.lower()
        assert "already exists" not in body_text
        assert page.locator("#labPromoteAck").count() == 0
        assert not page.is_disabled("#labPromoteConfirm")
        assert "unchecked" in page.inner_text("#labPromoteConfirm").lower()
        with page.expect_request(lambda r: r.method == "POST" and r.url.endswith("/promote")) as req:
            with page.expect_response(lambda r: r.request.method == "POST" and r.url.endswith("/promote")) as resp:
                page.click("#labPromoteConfirm")
        sent = req.value.post_data_json
        assert sent.get("acknowledged") is None and sent.get("on_clash") == "refuse"
        assert resp.value.json() == {"promoted": ["MyStrategyFresh"]}
        page.wait_for_selector("#labPromoteModal", state="hidden", timeout=10000)
        page.wait_for_function(
            "() => (state.strategies || []).some(s => s.name === 'MyStrategyFresh')", timeout=10000)
        promoted = page.evaluate("() => state.strategies.find(s => s.name === 'MyStrategyFresh')")
        assert promoted["armed"] is False and promoted["auto_execute"] is False
        assert not errors
    finally:
        browser.close()


def test_refused_tune_shows_the_servers_plain_message(env):
    """A VIX variant without 1-minute VIX in the store is refused by the job with the command
    line's own words; the page shows that message and keeps no results."""
    vix_gated = _strategy(extra=(("volatility", {"vix_enabled": True, "vix_op": "below",
                                                  "vix_value": 25}),))
    browser, page, errors = _open_tune(env, drafts=(vix_gated,))
    try:
        _add_try(page, "exit.stop_multiplier", [4])
        page.click("#labTnRun")
        page.wait_for_function(
            "() => /1-minute VIX/.test(document.getElementById('labTnStatus').innerText)", timeout=30000)
        assert page.get_attribute("#labTnStatus", "data-tone") == "err"
        assert "Import 1-minute VIX" in _text(page, "#labTnStatus")
        # The refusal names the baseline's own enabled VIX gate (the try is not a VIX knob).
        assert "strategy 'MyStrategy' has an enabled VIX gate" in _text(page, "#labTnStatus")
        assert not page.is_visible("#labTnResults")
        assert not page.is_visible("#labTnJob")
        assert not errors
    finally:
        browser.close()


def test_removing_a_rule_drops_its_tried_values_and_updates_the_run_count(env):
    """A Try value belongs to a rule on the draft: removing the rule (here the VIX gate)
    drops its orphaned values so the Run button's count follows the draft and the job never
    sends a knob whose rule is gone; other rules' tries stay."""
    vix_gated = _strategy(extra=(("volatility", {"vix_enabled": True, "vix_op": "below",
                                                  "vix_value": 25}),))
    browser, page, errors = _open_tune(env, drafts=(vix_gated,))
    try:
        _add_try(page, "exit.stop_multiplier", [4])
        _add_try(page, "volatility.vix_enabled", [False])
        assert _text(page, "#labTnRun") == "Run 2 variants"
        assert "VIX gate" in _text(page, "#labTnTries")

        page.click("#labEditRules")
        page.wait_for_selector("#labRulePanel #stratCondList li", state="visible")
        cond = page.locator("#labRulePanel #stratCondList li", has_text="volatility")
        assert cond.count() == 1
        cond.locator("button:has-text('x')").click()
        page.click("#labRuleDone")

        page.wait_for_function(
            "() => document.getElementById('labTnRun').textContent.trim() === 'Run 1 variant'",
            timeout=10000)
        tries = page.evaluate("() => LabTune.getTries()")
        assert tries == [{"knob": "exit.stop_multiplier", "values": [4]}]
        assert not page.locator('#labSummary button[data-try-toggle="volatility.vix_enabled"]').count()
        assert page.locator('#labSummary [data-try-chip="exit.stop_multiplier"]').count() == 1
        assert "VIX gate" not in _text(page, "#labTnTries")
        assert not page.is_disabled("#labTnRun")
        assert not errors
    finally:
        browser.close()


def test_tune_page_offers_wave_knobs(env):
    """A two-wave draft is offered wave1.* and wave2.* Try... controls (wave 1 has no previous
    wave to carry from or wait for) and no entry_window.* knob: each wave has its own window."""
    from spx_trade_desk.strategy.models import WaveSpec
    waved = _strategy(name="WaveTest")
    waved.conditions = [c for c in waved.conditions if c.kind != "entry_window"]
    waved.waves = [WaveSpec(start="10:00", end="10:30"),
                   WaveSpec(start="11:00", end="11:30", reentries=1)]
    browser, page, errors = _open_tune(env, drafts=(waved,))
    try:
        page.wait_for_selector('#labSummary button[data-try-toggle="wave2.reentries"]')
        offered = page.eval_on_selector_all(
            "#labSummary button[data-try-toggle]", "els => els.map(e => e.dataset.tryToggle)")
        for field in ("start", "end", "budget", "min_lots", "max_lots", "reentries"):
            assert f"wave1.{field}" in offered and f"wave2.{field}" in offered
        assert "wave2.carry_surplus" in offered and "wave2.wait_for_previous" in offered
        assert "wave1.carry_surplus" not in offered and "wave1.wait_for_previous" not in offered
        assert not any(k.startswith("entry_window.") for k in offered)
        assert not any(k.startswith("wave3.") for k in offered)
        assert "daily_stop_cap" in offered
        _add_try(page, "wave2.reentries", [0, 2])
        assert _text(page, "#labTnRun") == "Run 2 variants"
        assert page.evaluate("() => LabTune.getTries()") == [
            {"knob": "wave2.reentries", "values": [0, 2]}]
        assert "Wave 2 re-entries" in _text(page, "#labTnTries")
        assert not errors
    finally:
        browser.close()


# ---- Monte Carlo evaluate ---------------------------------------------------------------------

def _mc_result():
    def _cell(mean, win, stop, dd, cvar):
        return {"stats": {"mean": mean, "win_rate": win, "cvar5": cvar},
                "breakdown": {"stop": stop}, "dd": {"p95": dd}}
    spec = [
        ("baseline", {},
         {41: (120.0, 0.60, 2, 50.0, -80.0), 42: (90.0, 0.55, 3, 60.0, -90.0),
          43: (80.0, 0.50, 2, 55.0, -85.0)}),
        ("credit.min=2", {"credit.min": 2},
         {41: (300.0, 0.70, 1, 40.0, -60.0), 42: (10.0, 0.50, 4, 70.0, -100.0),
          43: (5.0, 0.45, 3, 65.0, -95.0)}),
    ]
    variants = []
    for name, knobs, by_seed in spec:
        for seed, vals in by_seed.items():
            variants.append({"name": name, "seed": seed, "knobs": knobs,
                             "cell": _cell(*vals),
                             "run_meta": {"garch_warnings": ["invented GARCH warning"],
                                          "data_warnings": [], "config_warnings": []}})
    return {"meta": {"strategy": "MyStrategy", "seeds": [41, 42, 43]},
            "variants": variants, "parent_only": False,
            "holdout": {"active": True, "seeds": [41, 42, 43], "ranking_seed": 41,
                        "held_out_seeds": [42, 43]}}


def test_mc_evaluate_sends_mc_options_and_shows_seed_columns(env):
    """The Monte Carlo evaluation sends the minimal mc options and renders the ranking-seed
    columns beside the held-out seed columns, one row per variant (the polling/result routes
    are answered in the browser so the job does not spend seconds calibrating)."""
    bodies = []
    payload = _mc_result()

    def on_jobs(route):
        if route.request.method != "POST":
            route.continue_()
            return
        bodies.append(json.loads(route.request.post_data))
        route.fulfill(json={"job_id": "abc123"})

    browser, page, errors = _open_tune(env)
    try:
        page.route(re.compile(r"/api/lab/jobs$"), on_jobs)
        page.route(re.compile(r"/api/lab/jobs/abc123$"),
                   lambda route: route.fulfill(json={"state": "done", "progress": 1.0,
                                                     "message": "Tune finished"}))
        page.route(re.compile(r"/api/lab/jobs/abc123/result$"),
                   lambda route: route.fulfill(json=payload))
        page.select_option("#labTnEvaluateOn", "mc")
        assert page.is_visible("#labTnMcRows") and not page.is_visible("#labTnReplayRange")
        _add_try(page, "credit.min", [2])
        page.click("#labTnRun")
        page.wait_for_function(
            "() => document.getElementById('labTnResults').dataset.job === 'abc123'", timeout=15000)

        assert len(bodies) == 1
        assert bodies[0]["kind"] == "tune"
        params = bodies[0]["params"]
        assert params["evaluate_on"] == "mc"
        assert params["children"] == []
        assert "from" not in params and "to" not in params
        assert params["mc"] == {"source": "auto", "n_paths": 10000, "seed": 42}
        assert params["tries"] == [{"knob": "credit.min", "values": [2]}]
        assert params["holdout"] is True

        headers = page.locator("#labTnTable thead th").all_inner_texts()
        assert any("Mean (seed 41)" in h for h in headers)
        assert any("Held-out mean (seed 42)" in h for h in headers)
        assert any("Held-out mean (seed 43)" in h for h in headers)
        assert page.locator("#labTnTable tbody tr").count() == 2
        assert page.locator('#labTnTable tbody tr[data-baseline="1"]').get_attribute("data-variant") == "baseline"
        assert page.locator('#labTnTable tbody tr[data-best="1"]').get_attribute("data-variant") == "credit.min=2"
        assert _text(page, '#labTnTable tbody tr[data-variant="baseline"] td[data-col="mean"] .v') == _money(120.0)
        assert _text(page, '#labTnTable tbody tr[data-variant="credit.min=2"] td[data-col="mean"] .v') == _money(300.0)
        assert _pct(0.70) in _cell(page, "credit.min=2", "win").inner_text()
        assert _money(40.0) in _cell(page, "credit.min=2", "dd").inner_text()
        assert _money(-60.0) in _cell(page, "credit.min=2", "cvar").inner_text()
        assert _text(page, '#labTnTable tbody tr[data-variant="credit.min=2"] td[data-col="held_mean_42"] .v') == _money(10.0)
        assert _text(page, '#labTnTable tbody tr[data-variant="baseline"] td[data-col="held_mean_42"] .v') == _money(90.0)
        assert _text(page, '#labTnTable tbody tr[data-variant="credit.min=2"] td[data-col="held_mean_43"] .v') == _money(5.0)
        assert "invented GARCH warning" in " ".join(page.locator("#labTnBanner li").all_inner_texts())
        assert "reduces" in " ".join(page.locator("#labTnBanner li").all_inner_texts())
        assert page.is_visible("#labTnBanner")

        # "Use all days for ranking" turns the guard off for the Monte Carlo too.
        page.check("#labTnAllDays")
        with page.expect_request(_job_post) as sent:
            page.click("#labTnRun")
        assert sent.value.post_data_json["params"]["holdout"] is False
        assert not errors
    finally:
        browser.close()


def test_table_coloring_treats_more_stops_and_larger_drawdown_as_worse(env):
    """Green means better: for stops and max drawdown a lower number is better, drawdown magnitudes
    are never painted green, and net/mean keeps its higher-is-better sign. Checked in both tables."""
    def replay_stats(total, win, stops, dd, cvar):
        return {"total": total, "win_rate": win, "stops": stops, "max_dd": dd, "cvar5": cvar}
    replay_variants = [
        {"name": "baseline", "knobs": {}, "summary": replay_stats(100, 0.5, 5, 200, -50),
         "summary_tuned": replay_stats(100, 0.5, 5, 200, -50),
         "summary_held_out": replay_stats(10, 0.5, 1, 20, -10),
         "replay_meta": {"warnings": [], "caveats": []}},
        {"name": "exit.stop_multiplier=1", "knobs": {"exit.stop_multiplier": 1},
         "summary": replay_stats(300, 0.6, 2, 100, -10),
         "summary_tuned": replay_stats(300, 0.6, 2, 100, -10),
         "summary_held_out": replay_stats(20, 0.6, 1, 10, -5),
         "replay_meta": {"warnings": [], "caveats": []}},
        {"name": "exit.stop_multiplier=4", "knobs": {"exit.stop_multiplier": 4},
         "summary": replay_stats(-50, 0.4, 9, 350, -90),
         "summary_tuned": replay_stats(-50, 0.4, 9, 350, -90),
         "summary_held_out": replay_stats(-10, 0.4, 2, 40, -20),
         "replay_meta": {"warnings": [], "caveats": []}},
    ]
    replay_payload = {
        "meta": {"strategy": "MyStrategy", "source": "replay",
                 "knob_whitelist": ["exit.stop_multiplier"]},
        "variants": replay_variants, "parent_only": False,
        "holdout": {"active": True, "fraction": 0.25,
                    "tuned_dates": [FIRST_DAY.isoformat()],
                    "held_out_dates": [FIRST_HELD_OUT], "notice": None}}

    def mc_cell(mean, win, stop, dd, cvar):
        return {"stats": {"mean": mean, "win_rate": win, "cvar5": cvar},
                "breakdown": {"stop": stop}, "dd": {"p95": dd}}
    mc_spec = [
        ("baseline", {},
         {41: (100.0, 0.5, 2, 50.0, -50.0), 42: (90.0, 0.5, 2, 50.0, -50.0),
          43: (80.0, 0.5, 2, 50.0, -50.0)}),
        ("exit.stop_multiplier=1", {"exit.stop_multiplier": 1},
         {41: (300.0, 0.6, 1, 30.0, -10.0), 42: (10.0, 0.5, 1, 30.0, -10.0),
          43: (5.0, 0.5, 1, 30.0, -10.0)}),
        ("exit.stop_multiplier=4", {"exit.stop_multiplier": 4},
         {41: (-10.0, 0.4, 6, 90.0, -90.0), 42: (-10.0, 0.5, 6, 90.0, -90.0),
          43: (-10.0, 0.5, 6, 90.0, -90.0)}),
    ]
    mc_variants = []
    for name, knobs, by_seed in mc_spec:
        for seed, vals in by_seed.items():
            mc_variants.append({"name": name, "seed": seed, "knobs": knobs,
                                "cell": mc_cell(*vals),
                                "run_meta": {"warnings": [], "garch_warnings": [],
                                             "data_warnings": [], "config_warnings": []}})
    mc_payload = {
        "meta": {"strategy": "MyStrategy", "seeds": [41, 42, 43]},
        "variants": mc_variants, "parent_only": False,
        "holdout": {"active": True, "seeds": [41, 42, 43], "ranking_seed": 41,
                    "held_out_seeds": [42, 43]}}

    browser, page, errors = _open_tune(env)
    try:
        bodies = []
        _route_synthetic_jobs(page, {"replay": replay_payload, "mc": mc_payload}, bodies)
        _add_try(page, "exit.stop_multiplier", [1, 4])
        page.click("#labTnRun")
        page.wait_for_function(
            "() => document.getElementById('labTnResults').dataset.job === 'abc123'", timeout=15000)

        def classes(selector):
            return page.get_attribute(selector, "class").split()

        good = '#labTnTable tbody tr[data-variant="exit.stop_multiplier=1"] '
        bad = '#labTnTable tbody tr[data-variant="exit.stop_multiplier=4"] '
        for row, delta_cls in ((good, "pos"), (bad, "neg")):
            assert delta_cls in classes(row + 'td[data-col="tuned_net"] .d')
            assert delta_cls in classes(row + 'td[data-col="tuned_net"] .v')
            assert delta_cls in classes(row + 'td[data-col="tuned_stops"] .d')
            assert delta_cls in classes(row + 'td[data-col="tuned_dd"] .d')
            assert "neg" in classes(row + 'td[data-col="tuned_dd"] .v')
            assert "pos" not in classes(row + 'td[data-col="tuned_dd"] .v')
            assert "pos" not in classes(row + 'td[data-col="tuned_stops"] .v')

        page.select_option("#labTnEvaluateOn", "mc")
        page.click("#labTnRun")
        page.wait_for_function(
            "() => { const r = document.getElementById('labTnResults'); "
            "return r.dataset.job === 'abc123' && r.dataset.evaluate === 'mc'; }", timeout=15000)
        assert len(bodies) == 2
        assert [b["params"]["evaluate_on"] for b in bodies] == ["replay", "mc"]
        for row, delta_cls in ((good, "pos"), (bad, "neg")):
            assert delta_cls in classes(row + 'td[data-col="mean"] .d')
            assert delta_cls in classes(row + 'td[data-col="mean"] .v')
            assert delta_cls in classes(row + 'td[data-col="stops"] .d')
            assert delta_cls in classes(row + 'td[data-col="dd"] .d')
            assert "neg" in classes(row + 'td[data-col="dd"] .v')
            assert "pos" not in classes(row + 'td[data-col="dd"] .v')
            assert "pos" not in classes(row + 'td[data-col="stops"] .v')
        assert not errors
    finally:
        browser.close()


# ---- small helpers ---------------------------------------------------------------------------

def _route_synthetic_jobs(page, payloads, bodies):
    """Answer the Lab job endpoints in the browser: POST /jobs -> id abc123, status done, and the
    result payload chosen by the request's evaluate_on. Lets a test drive the result table in
    either evaluation without calibration or replay compute."""
    current = {"payload": None}

    def on_jobs(route):
        if route.request.method != "POST":
            route.continue_()
            return
        body = json.loads(route.request.post_data)
        bodies.append(body)
        current["payload"] = payloads[body["params"]["evaluate_on"]]
        route.fulfill(json={"job_id": "abc123"})

    page.route(re.compile(r"/api/lab/jobs$"), on_jobs)
    page.route(re.compile(r"/api/lab/jobs/abc123$"),
               lambda route: route.fulfill(json={"state": "done", "progress": 1.0,
                                                 "message": "Tune finished"}))
    page.route(re.compile(r"/api/lab/jobs/abc123/result$"),
               lambda route: route.fulfill(json=current["payload"]))


def _text(page, selector):
    return page.inner_text(selector).strip()
