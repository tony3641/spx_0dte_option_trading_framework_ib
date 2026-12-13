"""The shared rule editor (static/js/rule-editor.js) in a real browser, driven through the Strategy Lab "Edit all rules" panel.
All data is invented. The hermetic server redirects strategy_save to a temp file (STRATEGIES_PATH), not config/."""
import asyncio
import json
import urllib.parse
import urllib.request

import pytest

pytest.importorskip("playwright.sync_api")

from tests.e2e.hermetic_server import LAB_DRAWER_SEEN_JS, hermetic_server   # noqa: E402
from tests.e2e.render_bench import _proactor_policy              # noqa: E402


@pytest.fixture(scope="module")
def browser_env():
    from playwright.sync_api import sync_playwright
    prev = _proactor_policy()
    with hermetic_server() as url, sync_playwright() as p:
        yield p, url
    if prev is not None:
        asyncio.set_event_loop_policy(prev)


def _open(p, url, tab="lab"):
    browser = p.chromium.launch()
    ctx = browser.new_context(viewport={"width": 1600, "height": 1000})
    ctx.add_init_script(LAB_DRAWER_SEEN_JS)          # an empty history store would pop the Data drawer open
    page = ctx.new_page()
    page.goto(url)
    page.wait_for_function("() => typeof state !== 'undefined' && state.wsConnected === true", timeout=30000)
    page.click(f"button.tab-btn[data-tab='{tab}']")
    page.wait_for_timeout(800)
    return browser, page


def test_rule_editor_global_exists(browser_env):
    p, url = browser_env
    browser, page = _open(p, url)
    try:
        assert page.evaluate("() => typeof RuleEditor.mount") == "function"
        assert page.evaluate("() => Object.keys(RuleEditor.CONDITION_DEFS).includes('short_delta')")
    finally:
        browser.close()


def _drafts(url):
    with urllib.request.urlopen(url + "/api/lab/drafts", timeout=10) as r:
        return {d["name"]: d for d in json.loads(r.read())["drafts"]}


def test_condition_value_persists_across_reload(browser_env):
    p, url = browser_env
    browser, page = _open(p, url, tab="lab")
    try:
        page.click("#labNew")
        page.wait_for_function("() => document.querySelectorAll('#labPicker option').length >= 1")
        name = page.input_value("#labPicker")
        page.click("#labEditRules")
        page.wait_for_selector("#labRulePanel #stratName", state="visible")
        page.click("#labRulePanel button:has-text('+ Add Condition')")
        page.click("#labRulePanel #stratCondList button:has-text('edit')")
        page.fill("#cf_min", "0.11")
        page.click("#labRulePanel #conditionEditor button:has-text('Apply')")
        page.wait_for_function(
            "(n) => (StrategyLab.getDraft().strategy.conditions || []).length === 1", arg=name, timeout=10000)
        page.wait_for_timeout(800)
        conds = _drafts(url)[name]["strategy"]["conditions"]
        assert conds[0]["params"]["min"] == 0.11

        page.reload()
        page.wait_for_function("() => typeof state !== 'undefined' && state.wsConnected === true", timeout=30000)
        page.click("button.tab-btn[data-tab='lab']")
        page.wait_for_function("() => document.querySelectorAll('#labPicker option').length >= 1", timeout=10000)
        page.select_option("#labPicker", name)
        page.click("#labEditRules")
        page.wait_for_selector("#labRulePanel #stratName", state="visible")
        assert page.input_value("#labRulePanel #stratName") == name
        page.click("#labRulePanel #stratCondList button:has-text('edit')")
        assert page.input_value("#cf_min") == "0.11"
    finally:
        _api_delete(url, name)
        browser.close()


def _api_delete(url, name):
    req = urllib.request.Request(url + "/api/lab/drafts/" + urllib.parse.quote(name), method="DELETE")
    try:
        urllib.request.urlopen(req, timeout=10).read()
    except Exception:
        pass


def test_mount_api_reads_and_validates(browser_env):
    p, url = browser_env
    browser, page = _open(p, url)
    try:
        out = page.evaluate("""() => {
            const host = document.createElement('div'); document.body.appendChild(host);
            let changes = 0;
            const s = { name: 'MyStrategy', direction: 'bull_put', conditions: [], run_days: [0, 1],
                        exit_rules: { take_profit: null, stop_loss: { multiplier: 3 } } };
            const ed = RuleEditor.mount(host, s, { onChange: () => { changes++; }, nameLocked: true });
            const locked = host.querySelector('#stratName').disabled;
            host.querySelector('#slMultiplier').value = '4';
            const got = ed.getStrategy();
            host.querySelector('#slMultiplier').value = '-1';
            const errs = ed.validate();
            ed.destroy();
            return { locked, sl: got.exit_rules.stop_loss.multiplier, errs, empty: host.innerHTML === '' };
        }""")
        assert out["locked"] is True
        assert out["sl"] == 4
        assert out["errs"] == ["Stop loss multiplier must be a positive number"]
        assert out["empty"] is True
    finally:
        browser.close()
