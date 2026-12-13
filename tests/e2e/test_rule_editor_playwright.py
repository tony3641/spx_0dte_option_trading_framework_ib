"""The shared rule editor (static/js/rule-editor.js) in a real browser, driven through the Strategies tab.
All data is invented. The hermetic server persists strategy_save to config/strategies.json, so the
file is snapshotted and restored around the persistence test."""
import asyncio
import os

import pytest

pytest.importorskip("playwright.sync_api")

from spx_trade_desk.strategy.store import STRATEGIES_PATH       # noqa: E402
from tests.e2e.hermetic_server import hermetic_server            # noqa: E402
from tests.e2e.render_bench import _proactor_policy              # noqa: E402


@pytest.fixture(scope="module")
def browser_env():
    from playwright.sync_api import sync_playwright
    prev = _proactor_policy()
    with hermetic_server() as url, sync_playwright() as p:
        yield p, url
    if prev is not None:
        asyncio.set_event_loop_policy(prev)


@pytest.fixture
def keep_strategies_file():
    existed = os.path.exists(STRATEGIES_PATH)
    before = open(STRATEGIES_PATH, "rb").read() if existed else None
    yield
    if existed:
        with open(STRATEGIES_PATH, "wb") as f:
            f.write(before)
    elif os.path.exists(STRATEGIES_PATH):
        os.remove(STRATEGIES_PATH)


def _open(p, url, tab="strategies"):
    browser = p.chromium.launch()
    page = browser.new_context(viewport={"width": 1600, "height": 1000}).new_page()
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


def test_condition_value_persists_across_reload(browser_env, keep_strategies_file):
    p, url = browser_env
    browser, page = _open(p, url)
    try:
        page.click("text=+ New Strategy")
        page.click("text=+ Add Condition")
        page.click("#stratCondList button:has-text('edit')")
        page.fill("#cf_min", "0.11")
        page.click("#conditionEditor button:has-text('Apply')")
        page.fill("#stratName", "MyStrategy")   # after the condition edits: they re-render the form
        page.click("button:has-text('Save')")
        page.wait_for_function(
            "() => (state.strategies || []).some(s => s.name === 'MyStrategy')", timeout=10000)
        page.wait_for_timeout(800)

        page.reload()
        page.wait_for_function("() => typeof state !== 'undefined' && state.wsConnected === true", timeout=30000)
        page.click("button.tab-btn[data-tab='strategies']")
        page.wait_for_function(
            "() => (state.strategies || []).some(s => s.name === 'MyStrategy')", timeout=10000)
        page.click(".strat-item:has-text('MyStrategy')")
        assert page.input_value("#stratName") == "MyStrategy"
        page.click("#stratCondList button:has-text('edit')")
        assert page.input_value("#cf_min") == "0.11"
    finally:
        browser.close()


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
