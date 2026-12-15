"""The Strategy Lab shell (static/js/lab.js) in a real browser: draft picker, rules column,
copy from live and promote. Hermetic server: Lab drafts and strategy saves go to a temp dir.
All data is invented."""
import asyncio
import json
import re
import time
import urllib.parse
import urllib.request
from datetime import date, timedelta

import numpy as np
import pytest

pytest.importorskip("playwright.sync_api")

from tests.e2e.hermetic_server import LAB_DRAWER_SEEN_JS, hermetic_server   # noqa: E402
from tests.e2e.render_bench import _proactor_policy              # noqa: E402
from tests.test_sim_replay_validate import _import, _stamps      # noqa: E402

LIVE = {
    "MyStrategy": {
        "name": "MyStrategy", "direction": "bull_put",
        "conditions": [{"kind": "credit", "enabled": True, "params": {"min": 1.0}}],
        "exit_rules": {"take_profit": None, "stop_loss": {"multiplier": 3.0}, "hold_to_expire": False},
        "auto_execute": True, "armed": True, "target_expiry": "", "budget": None,
        "run_days": [0, 1, 2, 3, 4], "short_day_enabled": True, "run_on_fomc": True,
        "run_on_nfp": True, "parent_name": "", "subsequent_triggers": [], "trigger_logic": "any",
    }
}


FIRST_DAY = date(2031, 3, 3)            # a Monday; the invented store runs N_DAYS weekdays
N_DAYS = 12


def _weekdays(n, start=FIRST_DAY):
    out, day = [], start
    while len(out) < n:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


STORE_DAYS = _weekdays(N_DAYS)
LAST_DAY = STORE_DAYS[-1].isoformat()


def _build_store(tmp, root):
    """N_DAYS invented 1-minute sessions (SPX around 4000, VIX1D 15) in 2031."""
    stamps, spx, vix1d = [], [], []
    for i, day in enumerate(STORE_DAYS):
        st = _stamps(day)
        close = 4000.0 + 0.5 * np.sin(np.linspace(0.0, 6.0, len(st))) + (i % 7)
        stamps += st
        spx.append(close)
        vix1d.append(np.full(len(st), 15.0))
    _import(tmp, root, "all", stamps, np.concatenate(spx), np.concatenate(vix1d))


@pytest.fixture(scope="module")
def browser_env(tmp_path_factory):
    from playwright.sync_api import sync_playwright
    tmp = tmp_path_factory.mktemp("lab_shell_e2e")
    root = tmp / "history"
    _build_store(tmp, root)
    prev = _proactor_policy()
    with hermetic_server(seed_strategies=LIVE, history_dir=str(root),
                         extra_env={"SIM_WORKERS": "1",
                                    "CHAIN_LIBRARY_DIR": str(tmp / "no_library")}) as url, \
            sync_playwright() as p:
        yield p, url
    if prev is not None:
        asyncio.set_event_loop_policy(prev)


def _api(url, path, method="GET", body=None):
    req = urllib.request.Request(
        url + path, method=method, data=json.dumps(body).encode() if body is not None else None,
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read() or b"null")


def _drafts(url):
    return {d["name"]: d for d in _api(url, "/api/lab/drafts")["drafts"]}


def _open(p, url, width=1600, init_script=None):
    # Start every test from an empty draft file.
    for name in list(_drafts(url)):
        _api(url, "/api/lab/drafts/" + urllib.parse.quote(name), "DELETE")
    browser = p.chromium.launch()
    ctx = browser.new_context(viewport={"width": width, "height": 1000})
    ctx.add_init_script(LAB_DRAWER_SEEN_JS)          # an empty history store would pop the Data drawer open
    if init_script:
        ctx.add_init_script(init_script)
    page = ctx.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    page.goto(url)
    page.wait_for_function("() => typeof state !== 'undefined' && state.wsConnected === true", timeout=30000)
    page.wait_for_function("() => (state.strategies || []).some(s => s.name === 'MyStrategy')", timeout=15000)
    return browser, page, errors


def _go_lab(page):
    page.click("button.tab-btn[data-tab='lab']")
    page.wait_for_selector("#labTab", state="visible")


def test_tab_is_named_strategy_lab(browser_env):
    p, url = browser_env
    browser, page, errors = _open(p, url)
    try:
        assert page.inner_text("button.tab-btn[data-tab='lab']").strip() == "Strategy Lab"
        assert page.locator("button.tab-btn[data-tab='sim']").count() == 0
        _go_lab(page)
        assert page.evaluate("() => typeof StrategyLab.registerPage") == "function"
        assert not errors
    finally:
        browser.close()


def test_legacy_sim_tab_preference_opens_lab(browser_env):
    p, url = browser_env
    browser, page, errors = _open(
        p, url, init_script="try { localStorage.setItem('spx0dte.activeTab', 'sim'); } catch (e) {}")
    try:
        page.wait_for_selector("#labTab", state="visible", timeout=10000)
        assert page.evaluate("() => state.activeTab") == "lab"
        assert page.locator("button.tab-btn.active").get_attribute("data-tab") == "lab"
    finally:
        browser.close()


def test_create_draft_and_edit_rules(browser_env):
    p, url = browser_env
    browser, page, errors = _open(p, url)
    try:
        _go_lab(page)
        page.click("#labNew")
        page.wait_for_function("() => document.querySelectorAll('#labPicker option').length === 1")
        name = page.input_value("#labPicker")
        assert name in _drafts(url)
        assert "draft" in page.inner_text("#labDraftTag").lower()
        page.click("#labEditRules")
        page.wait_for_selector("#labRulePanel #slEnabled", state="visible")
        page.check("#labRulePanel #slEnabled")
        page.fill("#labRulePanel #slMultiplier", "4")
        page.press("#labRulePanel #slMultiplier", "Tab")
        page.wait_for_function(
            "() => /stop loss/i.test(document.getElementById('labSummary').innerText) "
            "&& document.getElementById('labSummary').innerText.includes('4')", timeout=10000)
        sl = _drafts(url)[name]["strategy"]["exit_rules"]["stop_loss"]
        assert sl == {"multiplier": 4.0}
        assert page.evaluate("() => StrategyLab.getDraft().strategy.exit_rules.stop_loss.multiplier") == 4
        assert not errors
    finally:
        browser.close()


def test_copy_from_live_makes_disarmed_draft(browser_env):
    p, url = browser_env
    browser, page, errors = _open(p, url)
    try:
        _go_lab(page)
        page.select_option("#labCopySelect", "MyStrategy")
        page.click("#labCopy")
        page.wait_for_function("() => document.querySelectorAll('#labPicker option').length >= 1")
        d = _drafts(url)["MyStrategy"]
        assert d["source"] == "MyStrategy"
        assert d["strategy"]["armed"] is False and d["strategy"]["auto_execute"] is False
        assert "MyStrategy" in page.inner_text("#labPicker")
        # The live one is untouched.
        assert page.evaluate("() => state.strategies.find(s => s.name === 'MyStrategy').armed") is True
    finally:
        browser.close()


def test_promote_flow_with_name_clash(browser_env):
    p, url = browser_env
    browser, page, errors = _open(p, url)
    try:
        _go_lab(page)
        page.select_option("#labCopySelect", "MyStrategy")
        page.click("#labCopy")
        page.wait_for_function("() => document.querySelectorAll('#labPicker option').length >= 1")
        page.click("#labPromote")
        page.wait_for_selector("#labPromoteModal", state="visible")
        assert "already exists" in page.inner_text("#labPromoteModal")
        page.check("#labPromoteRename")
        page.fill("#labPromoteName", "MyStrategyB")
        page.click("#labPromoteConfirm")
        page.wait_for_function(
            "() => (state.strategies || []).some(s => s.name === 'MyStrategyB')", timeout=10000)
        promoted = page.evaluate("() => state.strategies.find(s => s.name === 'MyStrategyB')")
        assert promoted["armed"] is False and promoted["auto_execute"] is False
        page.click("button.tab-btn[data-tab='strategies']")
        page.wait_for_selector(".strat-item:has-text('MyStrategyB')", timeout=10000)
    finally:
        browser.close()


def test_promote_over_armed_live_disables_overwrite_with_reason(browser_env):
    p, url = browser_env
    browser, page, errors = _open(p, url)
    try:
        _go_lab(page)
        page.select_option("#labCopySelect", "MyStrategy")
        page.click("#labCopy")
        page.wait_for_function("() => document.querySelectorAll('#labPicker option').length >= 1")
        page.click("#labPromote")
        page.wait_for_selector("#labPromoteModal", state="visible")
        assert page.is_disabled("#labPromoteOverwrite")
        assert "armed" in page.inner_text("#labPromoteOverwriteWhy")
        assert "MyStrategy" in page.inner_text("#labPromoteOverwriteWhy")
        assert page.is_checked("#labPromoteRename")
        assert not errors
    finally:
        browser.close()


def test_promote_posts_the_draft_the_dialog_was_opened_for(browser_env):
    """Changing the header picker behind the open promote dialog must not promote the other
    draft: the dialog posts to the draft it was opened for."""
    p, url = browser_env
    browser, page, errors = _open(p, url)
    try:
        _go_lab(page)
        page.select_option("#labCopySelect", "MyStrategy")
        page.click("#labCopy")
        page.wait_for_function("() => document.querySelectorAll('#labPicker option').length === 1")
        page.click("#labCopy")
        page.wait_for_function("() => document.querySelectorAll('#labPicker option').length === 2")
        page.select_option("#labPicker", "MyStrategy")
        page.click("#labPromote")
        page.wait_for_selector("#labPromoteModal", state="visible")
        assert page.input_value("#labPromoteName") == "MyStrategy-live"
        # Keyboard/programmatic picker change while the modal is open.
        page.evaluate(
            "() => { const s = document.getElementById('labPicker'); s.value = 'MyStrategy-2';"
            " s.dispatchEvent(new Event('change', { bubbles: true })); }")
        page.wait_for_function("() => document.getElementById('labPicker').value === 'MyStrategy-2'")
        page.click("#labPromoteConfirm")
        page.wait_for_function(
            "() => (state.strategies || []).some(s => s.name === 'MyStrategy-live')",
            timeout=10000)
        drafts = _drafts(url)
        assert drafts["MyStrategy"]["promoted"] == "MyStrategy-live"
        assert drafts["MyStrategy-2"]["promoted"] is None
        assert not errors
    finally:
        browser.close()


def test_delete_draft_asks_for_confirmation(browser_env):
    p, url = browser_env
    browser, page, errors = _open(p, url)
    try:
        _go_lab(page)
        page.click("#labNew")
        page.wait_for_function("() => document.querySelectorAll('#labPicker option').length === 1")
        name = page.input_value("#labPicker")
        page.click("#labDelete")
        page.wait_for_selector("#labConfirm", state="visible")
        page.click("#labConfirmNo")
        assert name in _drafts(url)
        page.click("#labDelete")
        page.click("#labConfirmYes")
        page.wait_for_function("() => document.querySelectorAll('#labPicker option').length === 0")
        assert name not in _drafts(url)
    finally:
        browser.close()


def test_rules_column_collapses_on_narrow_viewport(browser_env):
    p, url = browser_env
    browser, page, errors = _open(p, url, width=900)
    try:
        _go_lab(page)
        page.click("#labNew")
        page.wait_for_function("() => document.querySelectorAll('#labPicker option').length === 1")
        assert not page.is_visible("#labRules")
        assert page.is_visible("#labRulesToggle")
        page.click("#labRulesToggle")
        page.wait_for_selector("#labRules", state="visible")
        assert page.is_visible("#labSummary")
    finally:
        browser.close()


def test_rules_column_is_inline_on_wide_viewport(browser_env):
    p, url = browser_env
    browser, page, errors = _open(p, url, width=1600)
    try:
        _go_lab(page)
        assert page.is_visible("#labRules")
        assert not page.is_visible("#labRulesToggle")
    finally:
        browser.close()


ROW = ".strat-item[onclick=\"selectStrategy('MyStrategy')\"]"   # exact name: MyStrategyB may exist


def _go_strategies(page):
    page.click("button.tab-btn[data-tab='strategies']")
    page.wait_for_selector(ROW, timeout=10000)


def test_strategies_tab_has_no_editor(browser_env):
    p, url = browser_env
    browser, page, errors = _open(p, url)
    try:
        _go_strategies(page)
        page.click(ROW)
        page.wait_for_selector("#strategyRules .rule-summary", timeout=10000)
        assert page.locator("#strategiesTab #stratName").count() == 0
        assert page.locator("#strategiesTab #ruleEditorMount").count() == 0
        assert page.locator("#strategiesTab button:has-text('New')").count() == 0
        assert page.locator("#strategiesTab button:has-text('Save')").count() == 0
        assert page.locator("#strategiesTab button:has-text('Validate')").count() == 0
        assert page.locator("#stratValidateBackdrop").count() == 0
        assert "stop loss" in page.inner_text("#strategyRules").lower()
        assert page.evaluate("() => typeof _ruleEditor") == "undefined"
        assert not errors
    finally:
        browser.close()


def test_edit_in_lab_opens_a_disarmed_copy(browser_env):
    p, url = browser_env
    browser, page, errors = _open(p, url)
    try:
        _go_strategies(page)
        page.click(ROW)
        page.click("#stratEditInLab")
        page.wait_for_selector("#labTab", state="visible", timeout=10000)
        page.wait_for_function("() => document.querySelectorAll('#labPicker option').length >= 1")
        names = list(_drafts(url))
        assert len(names) == 1 and names[0].startswith("MyStrategy")
        d = _drafts(url)[names[0]]
        assert d["strategy"]["armed"] is False and d["strategy"]["auto_execute"] is False
        assert page.input_value("#labPicker") == names[0]
        live = page.evaluate("() => state.strategies.find(s => s.name === 'MyStrategy')")
        assert live["armed"] is True and live["auto_execute"] is True
        assert not errors
    finally:
        browser.close()


def test_delete_and_arm_still_work(browser_env):
    p, url = browser_env
    browser, page, errors = _open(p, url)
    try:
        _go_strategies(page)
        row = ROW
        page.click(f"{row} button:has-text('Disarm')")
        page.wait_for_selector(f"{row} button:has-text('Arm')")
        page.wait_for_function("() => state.strategies.find(s => s.name === 'MyStrategy').armed === false")
        page.click(f"{row} button:has-text('Arm')")
        page.wait_for_function("() => state.strategies.find(s => s.name === 'MyStrategy').armed === true")
        # Delete has no confirmation in the live desk; restore the seed afterwards.
        page.click(f"{row} button:has-text('Del')")
        page.wait_for_selector(row, state="detached", timeout=10000)
        page.wait_for_timeout(800)
        page.reload()
        page.wait_for_function("() => typeof state !== 'undefined' && state.wsConnected === true", timeout=30000)
        page.wait_for_timeout(1500)
        assert page.evaluate("() => !state.strategies.some(s => s.name === 'MyStrategy')")
        page.evaluate("(s) => sendWsMessage('strategy_save:', s)", LIVE["MyStrategy"])
        page.wait_for_function("() => state.strategies.some(s => s.name === 'MyStrategy')", timeout=10000)
        assert not errors
    finally:
        browser.close()


# ---- Recent runs menu ------------------------------------------------------------------------

def _wait_job(url, job_id, timeout=120):
    deadline = time.monotonic() + timeout
    status = None
    while time.monotonic() < deadline:
        status = _api(url, f"/api/lab/jobs/{job_id}")
        if status["state"] in ("done", "error", "cancelled"):
            return status
        time.sleep(0.2)
    return status


@pytest.fixture(scope="module")
def recent_replay(browser_env):
    """One real saved replay run on the invented store (MyStrategy, 2031 dates)."""
    p, url = browser_env
    params = {"strategy": LIVE["MyStrategy"], "children": [], "with_children": False,
              "from": FIRST_DAY.isoformat(), "to": LAST_DAY,
              "price_source": "auto", "holdout": True}
    job_id = _api(url, "/api/lab/jobs", "POST", {"kind": "replay", "params": params})["job_id"]
    status = _wait_job(url, job_id)
    assert status["state"] == "done", status
    return {"job_id": job_id, "record": _api(url, f"/api/lab/runs/{job_id}")}


@pytest.fixture(scope="module")
def recent_tune(browser_env):
    """One real saved replay tune run (two credit.min values) on the invented store."""
    p, url = browser_env
    params = {"strategy": LIVE["MyStrategy"], "children": [], "evaluate_on": "replay",
              "tries": [{"knob": "credit.min", "values": [0.5, 1.5]}],
              "mode": "one_at_a_time", "from": FIRST_DAY.isoformat(), "to": LAST_DAY,
              "holdout": True}
    job_id = _api(url, "/api/lab/jobs", "POST", {"kind": "tune", "params": params})["job_id"]
    status = _wait_job(url, job_id)
    assert status["state"] == "done", status
    return {"job_id": job_id, "record": _api(url, f"/api/lab/runs/{job_id}")}


def _money(v):
    return ("-" if v < 0 else "") + f"${abs(v):,.0f}"


def _create_draft(url, strategy):
    _api(url, "/api/lab/drafts/" + urllib.parse.quote(strategy["name"]), "PUT", strategy)


def test_recent_runs_lists_and_reloads_a_replay_run(browser_env, recent_replay):
    p, url = browser_env
    browser, page, errors = _open(p, url)
    try:
        _create_draft(url, LIVE["MyStrategy"])
        _go_lab(page)
        page.wait_for_function("() => document.getElementById('labPicker').value === 'MyStrategy'")
        page.click("#labRunsBtn")
        page.wait_for_selector("#labRunsMenu", state="visible")
        job_id = recent_replay["job_id"]
        entry = page.locator(f"#labRunsMenu .lab-runs-item[data-run-id='{job_id}']")
        entry.wait_for(state="visible")
        assert entry.get_attribute("data-kind") == "replay"
        assert entry.locator(".lab-runs-kind").text_content() == "Replay"
        assert entry.locator(".lab-runs-name").text_content() == "MyStrategy"
        assert re.search(r"\d{1,2}:\d{2}", entry.locator(".lab-runs-time").text_content())
        s = recent_replay["record"]["result"]["summary_all"]
        headline = f"net {s['total']:+.2f} · {s['traded']} day" + ("" if s["traded"] == 1 else "s")
        assert entry.locator(".lab-runs-headline").text_content() == headline
        kinds = page.evaluate(
            "() => [...document.querySelectorAll('#labRunsMenu .lab-runs-item')].map(e => e.dataset.kind)")
        assert kinds and set(kinds) <= {"replay", "tune"}

        entry.click()
        page.wait_for_selector("#labRunsMenu", state="hidden")
        page.wait_for_selector(f"#labRpResults[data-job='{job_id}']", timeout=10000)
        assert page.get_attribute("#labSeg button[data-page='replay']", "class") == "active"
        assert page.inner_text("[data-tile='net'] .v") == _money(s["total"])
        days = recent_replay["record"]["result"]["days"]
        assert page.locator("#labRpDays tbody tr").count() == len(days) == N_DAYS
        assert not page.is_visible("#labRpStale")
        assert not errors
    finally:
        browser.close()


def test_reloaded_run_with_changed_rules_is_stale(browser_env, recent_replay):
    p, url = browser_env
    changed = json.loads(json.dumps(LIVE["MyStrategy"]))
    changed["exit_rules"]["stop_loss"]["multiplier"] = 4.0
    browser, page, errors = _open(p, url)
    try:
        _create_draft(url, changed)
        _go_lab(page)
        page.wait_for_function("() => document.getElementById('labPicker').value === 'MyStrategy'")
        page.click("#labRunsBtn")
        page.wait_for_selector("#labRunsMenu", state="visible")
        job_id = recent_replay["job_id"]
        entry = page.locator(f"#labRunsMenu .lab-runs-item[data-run-id='{job_id}']")
        entry.wait_for(state="visible")
        entry.click()
        page.wait_for_selector(f"#labRpResults[data-job='{job_id}']", timeout=10000)
        page.wait_for_selector("#labRpStale", state="visible")
        assert "earlier version" in page.inner_text("#labRpStale")
        s = recent_replay["record"]["result"]["summary_all"]
        assert page.inner_text("[data-tile='net'] .v") == _money(s["total"])
        assert not errors
    finally:
        browser.close()


def test_recent_runs_reloads_a_tune_run(browser_env, recent_tune):
    p, url = browser_env
    browser, page, errors = _open(p, url)
    try:
        _create_draft(url, LIVE["MyStrategy"])
        _go_lab(page)
        page.wait_for_function("() => document.getElementById('labPicker').value === 'MyStrategy'")
        page.click("#labRunsBtn")
        page.wait_for_selector("#labRunsMenu", state="visible")
        job_id = recent_tune["job_id"]
        entry = page.locator(f"#labRunsMenu .lab-runs-item[data-run-id='{job_id}']")
        entry.wait_for(state="visible")
        assert entry.get_attribute("data-kind") == "tune"
        assert entry.locator(".lab-runs-kind").text_content() == "Tune"
        variants = recent_tune["record"]["result"]["variants"]
        names = sorted({v["name"] for v in variants})
        headline = entry.locator(".lab-runs-headline").text_content()
        assert headline.startswith("best tuned ")
        assert headline.endswith(f" · {len(names)} variants")

        entry.click()
        page.wait_for_selector("#labRunsMenu", state="hidden")
        page.wait_for_selector(f"#labTnResults[data-job='{job_id}']", timeout=10000)
        assert page.get_attribute("#labSeg button[data-page='tune']", "class") == "active"
        assert page.locator("#labTnTable tbody tr").count() == len(names)
        first = variants[1]
        s = first.get("summary_tuned") or first["summary"]
        cell = page.locator(
            f'#labTnTable tbody tr[data-variant="{first["name"]}"] td[data-col="tuned_net"] .v')
        assert cell.inner_text() == _money(s["total"])
        assert not page.is_visible("#labTnStale")
        assert not errors
    finally:
        browser.close()


# ---- Help tooltips ---------------------------------------------------------------------------

# The plan's explicit allowlist of plain page action buttons that do not need a "?" chip
# (id -> label). Everything else inside #labTab or the Data & costs drawer must have a .help chip.
PLAIN_ACTION_BUTTONS = {
    "simRun": "Run",            # Monte Carlo page
    "simCancel": "Cancel",
    "simClear": "Clear",       # has a help chip too; allowed without one
    "simExport": "Export report",
}

HELP_AUDIT_JS = """(allowed) => {
  const allow = new Set(allowed);
  const roots = [document.getElementById('labTab'), document.getElementById('labDataDrawer')].filter(Boolean);
  const seen = new Set();
  const missing = [];
  const weak = [];
  const hasHelp = (el) => {
    const next = el.nextElementSibling;
    if (next && next.classList.contains('help')) return next;
    const label = el.closest('label');
    if (label) {
      const after = label.nextElementSibling;
      if (after && after.classList.contains('help')) return after;
      const inside = label.querySelector('.help');
      if (inside) return inside;
    }
    return null;
  };
  for (const root of roots) {
    for (const el of root.querySelectorAll('button, input, select, a[href]')) {
      if (seen.has(el)) continue;
      seen.add(el);
      if (el.tagName === 'INPUT' && el.type === 'hidden') continue;
      if (allow.has(el.id)) continue;
      // Recent-runs menu entries are list choices, explained by the Recent runs button's own chip.
      if (el.matches('#labRunsMenu .lab-runs-item')) continue;
      const help = hasHelp(el);
      if (!help) {
        missing.push(el.id || el.getAttribute('aria-label')
            || (el.tagName + ':' + (el.textContent || '').trim().slice(0, 30)));
      }
    }
    for (const chip of root.querySelectorAll('.help')) {
      if (seen.has(chip)) continue;
      seen.add(chip);
      const tip = chip.querySelector('.tooltip');
      if (!tip || tip.textContent.trim().length <= 20) {
        weak.push(chip.getAttribute('aria-label') || chip.textContent.trim().slice(0, 30));
      }
    }
  }
  return {missing: missing, weak: weak};
}"""


def test_every_lab_control_has_help(browser_env, recent_tune):
    """Every control the Lab renders has a "?" help chip (with real tooltip text).

    Scans the rendered DOM of #labTab and the Data & costs drawer, including the hidden pages
    (Replay, Tune), the results table of a reloaded tune run (Apply buttons), the Try... controls
    the rules column adds while Tune is open, and the promote dialog's clash controls. The shared
    RuleEditor form (#labRulePanel) is pre-existing editor code outside the Lab scripts' audit.
    """
    p, url = browser_env
    browser, page, errors = _open(p, url)
    try:
        _create_draft(url, LIVE["MyStrategy"])
        _go_lab(page)
        page.wait_for_function("() => document.getElementById('labPicker').value === 'MyStrategy'")

        # Reload the saved tune run: mounts the Tune page (table with Apply to draft buttons) and
        # turns the rules column's Try... buttons on.
        page.click("#labRunsBtn")
        page.wait_for_selector("#labRunsMenu", state="visible")
        job_id = recent_tune["job_id"]
        page.locator(f"#labRunsMenu .lab-runs-item[data-run-id='{job_id}']").click()
        page.wait_for_selector(f"#labTnResults[data-job='{job_id}']", timeout=10000)
        page.wait_for_selector("#labTnTable tbody tr button.lab-tn-apply")

        # Open one Try... editor and add a value, so its input, Add button and chip remove button exist.
        page.click('#labSummary [data-try-toggle="budget"]')
        page.fill('#labSummary [data-try-input="budget"]', "9000")
        page.click('#labSummary [data-try-add="budget"]')
        page.wait_for_selector('#labSummary [data-try-chip="budget"] .lab-try-chip-x')

        # Open the promote dialog on a name clash: its radio choices and new-name input exist now.
        page.click("#labPromote")
        page.wait_for_selector("#labPromoteRename", state="visible")
        assert "already exists" in page.inner_text("#labPromoteBody")

        report = page.evaluate(HELP_AUDIT_JS, sorted(PLAIN_ACTION_BUTTONS))
        assert report["missing"] == []
        assert report["weak"] == []
        assert not errors
    finally:
        browser.close()
