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


# ---- waves, short_distance and daily stop cap (spec 5.1 / 5.7); invented values only ----

_MOUNT_JS = """(s) => {
    const host = document.createElement('div'); host.id = 'reTestHost'; document.body.appendChild(host);
    window._reTest = RuleEditor.mount(host, s, {});
    return true;
}"""


def _strategy(**over):
    s = {"name": "WaveTest", "direction": "bull_put", "conditions": [], "run_days": [0, 1, 2, 3, 4],
         "exit_rules": {"take_profit": None, "stop_loss": {"multiplier": 2}}}
    s.update(over)
    return s


def _mount(page, s):
    page.evaluate("() => { const h = document.getElementById('reTestHost'); if (h) h.remove(); }")
    page.evaluate(_MOUNT_JS, s)


def _get(page):
    return page.evaluate("() => window._reTest.getStrategy()")


@pytest.fixture()
def rpage(browser_env):
    p, url = browser_env
    browser, page = _open(p, url)
    try:
        yield page
    finally:
        browser.close()


def test_add_wave_removes_entry_window(rpage):
    page = rpage
    _mount(page, _strategy(conditions=[
        {"kind": "entry_window", "enabled": True, "params": {"start": "10:00", "end": "11:00"}}]))
    page.click("#reTestHost button:has-text('Add wave')")
    assert page.locator("#reTestHost #stratCondList li").count() == 0
    assert page.input_value("#reTestHost #wv_start_0") == "10:00"
    assert page.input_value("#reTestHost #wv_end_0") == "11:00"
    got = _get(page)
    assert not any(c["kind"] == "entry_window" for c in got["conditions"])
    assert len(got["waves"]) == 1
    # entry_window is no longer offered as a condition type while waves exist
    page.click("#reTestHost button:has-text('+ Add Condition')")
    page.click("#reTestHost #stratCondList button:has-text('edit')")
    kinds = page.evaluate("() => [...document.querySelectorAll('#reTestHost #condKind option')].map(o => o.value)")
    assert "entry_window" not in kinds and "short_distance" in kinds
    # removing the last wave restores an entry window seeded from wave 1's times
    page.fill("#reTestHost #wv_end_0", "11:30")
    page.click("#reTestHost #waveTable button[title='Remove wave']")
    got = _get(page)
    assert got["waves"] == []
    ew = [c for c in got["conditions"] if c["kind"] == "entry_window"]
    assert ew and ew[0]["params"] == {"start": "10:00", "end": "11:30"}


def test_wave_row_fields_round_trip(rpage):
    page = rpage
    _mount(page, _strategy(conditions=[
        {"kind": "spread_width", "enabled": True, "params": {"min": 5, "max": 20}}]))
    page.click("#reTestHost button:has-text('Add wave')")
    page.click("#reTestHost button:has-text('Add wave')")
    h = "#reTestHost "
    page.fill(h + "#wv_start_0", "10:00")
    page.fill(h + "#wv_end_0", "10:45")
    page.fill(h + "#wv_budget_0", "4000")
    page.fill(h + "#wv_min_0", "1")
    page.fill(h + "#wv_max_0", "2")
    page.fill(h + "#wv_re_0", "1")
    page.fill(h + "#wv_start_1", "11:00")
    page.fill(h + "#wv_end_1", "12:00")
    page.fill(h + "#wv_budget_1", "")
    page.fill(h + "#wv_min_1", "")
    page.fill(h + "#wv_max_1", "3")
    page.fill(h + "#wv_re_1", "0")
    assert page.is_disabled(h + "#wv_carry_0") and page.is_disabled(h + "#wv_wait_0")
    page.check(h + "#wv_carry_1")
    assert page.is_checked(h + "#wv_wait_1") and page.is_disabled(h + "#wv_wait_1")
    assert _get(page)["waves"] == [
        {"start": "10:00", "end": "10:45", "budget": 4000, "carry_surplus": False, "min_lots": 1,
         "max_lots": 2, "reentries": 1, "wait_for_previous": False},
        {"start": "11:00", "end": "12:00", "budget": None, "carry_surplus": True, "min_lots": None,
         "max_lots": 3, "reentries": 0, "wait_for_previous": True},
    ]
    # computed hint uses the width max: 4,000 / (20 x 100) = 2
    assert "4,000 → up to 2 spreads at 20 wide" in page.inner_text(h + "#wv_hint_0")
    # move wave 2 up: it becomes wave 1, so carry/wait are cleared and locked
    page.click(h + "#waveTable tr[data-wave='1'] button[title='Move up']")
    waves = _get(page)["waves"]
    assert waves[0]["start"] == "11:00" and waves[0]["carry_surplus"] is False
    assert waves[0]["wait_for_previous"] is False
    assert page.is_disabled(h + "#wv_carry_0")


def test_wave_overlap_note(rpage):
    page = rpage
    _mount(page, _strategy(waves=[
        {"start": "10:00", "end": "11:00", "budget": None, "carry_surplus": False, "min_lots": None,
         "max_lots": None, "reentries": 0, "wait_for_previous": False},
        {"start": "10:30", "end": "11:30", "budget": None, "carry_surplus": False, "min_lots": None,
         "max_lots": None, "reentries": 0, "wait_for_previous": False}]))
    assert "overlap" in page.inner_text("#reTestHost #waveOverlap")
    page.fill("#reTestHost #wv_start_1", "11:15")
    page.dispatch_event("#reTestHost #wv_start_1", "change")
    assert page.inner_text("#reTestHost #waveOverlap").strip() == ""


def test_wave_validation_messages_match_server(rpage):
    page = rpage
    _mount(page, _strategy())
    page.click("#reTestHost button:has-text('Add wave')")
    page.fill("#reTestHost #wv_start_0", "12:00")
    page.fill("#reTestHost #wv_end_0", "11:00")
    page.fill("#reTestHost #wv_min_0", "3")
    page.fill("#reTestHost #wv_max_0", "2")
    page.fill("#reTestHost #wv_re_0", "11")
    errs = page.evaluate("() => window._reTest.validate()")
    assert "wave 1: start must not be after end" in errs
    assert "wave 1: min spreads must not exceed max spreads" in errs
    assert "wave 1: re-entries must be a whole number from 0 to 10" in errs
    page.fill("#reTestHost #wv_start_0", "9:00")
    errs = page.evaluate("() => window._reTest.validate()")
    assert "wave 1: start and end must be HH:MM" in errs
    page.fill("#reTestHost #wv_start_0", "09:00")
    page.fill("#reTestHost #wv_budget_0", "-5")
    errs = page.evaluate("() => window._reTest.validate()")
    assert "wave 1: times must be within 09:30-16:00" in errs
    assert "wave 1: budget must be greater than 0" in errs


def test_short_distance_condition_fields(rpage):
    page = rpage
    _mount(page, _strategy())
    h = "#reTestHost "
    page.click(h + "button:has-text('+ Add Condition')")
    page.click(h + "#stratCondList button:has-text('edit')")
    page.select_option(h + "#condKind", "short_distance")
    assert "VIX1D-implied standard moves" in page.inner_text(h + "#condFields")
    page.fill(h + "#cf_min_sd", "2")
    page.fill(h + "#cf_min_points", "25")
    page.click(h + "#conditionEditor button:has-text('Apply')")
    conds = _get(page)["conditions"]
    assert conds == [{"kind": "short_distance", "enabled": True,
                      "params": {"min_sd": 2, "max_sd": None, "min_points": 25}}]
    # max below min mirrors the server message
    page.click(h + "#stratCondList button:has-text('edit')")
    page.fill(h + "#cf_max_sd", "1")
    page.click(h + "#conditionEditor button:has-text('Apply')")
    assert "distance: max moves must not be below min moves" in page.evaluate(
        "() => window._reTest.validate()")


def test_daily_stop_cap_blank_is_null(rpage):
    page = rpage
    _mount(page, _strategy(daily_stop_cap=2))
    assert page.input_value("#reTestHost #stratStopCap") == "2"
    assert _get(page)["daily_stop_cap"] == 2
    page.fill("#reTestHost #stratStopCap", "")
    assert _get(page)["daily_stop_cap"] is None
    assert page.evaluate("() => window._reTest.validate()") == []
    page.fill("#reTestHost #stratStopCap", "0")
    assert "daily stop cap must be a whole number of at least 1" in page.evaluate(
        "() => window._reTest.validate()")


def test_no_waves_form_unchanged(rpage):
    page = rpage
    _mount(page, _strategy(conditions=[
        {"kind": "entry_window", "enabled": True, "params": {"start": "10:00", "end": "11:00"}}]))
    items = page.locator("#reTestHost #stratCondList li")
    assert items.count() == 1 and "entry_window" in items.first.inner_text()
    assert page.locator("#reTestHost #waveTable tr[data-wave]").count() == 0
    got = _get(page)
    assert got["waves"] == [] and got["daily_stop_cap"] is None
    assert got["conditions"][0]["params"] == {"start": "10:00", "end": "11:00"}
    assert page.evaluate("() => window._reTest.validate()") == []


def test_summary_lists_waves(rpage):
    page = rpage
    w = {"budget": None, "carry_surplus": False, "min_lots": None, "max_lots": None,
         "reentries": 0, "wait_for_previous": False}
    s = _strategy(daily_stop_cap=2, waves=[
        dict(w, start="13:00", end="13:45", reentries=1), dict(w, start="13:30", end="14:30"),
        dict(w, start="14:30", end="15:15")])
    html = page.evaluate("(s) => RuleEditor.summaryHtml(s, [])", s)
    assert "3 waves: 13:00-13:45 (1 re-entry), 13:30-14:30, 14:30-15:15" in html
    assert "Daily stop cap" in html


def test_condition_edits_keep_wave_and_stop_cap_values(browser_env):
    """Structural edits (conditions, triggers) re-render the form: typed wave times and the daily
    stop cap must survive it and be what is saved to the draft."""
    p, url = browser_env
    browser, page = _open(p, url, tab="lab")
    name = None
    try:
        page.click("#labNew")
        page.wait_for_function("() => document.querySelectorAll('#labPicker option').length >= 1")
        name = page.input_value("#labPicker")
        page.click("#labEditRules")
        page.wait_for_selector("#labRulePanel #stratName", state="visible")
        r = "#labRulePanel "
        page.click(r + "button:has-text('+ Add wave')")
        page.fill(r + "#wv_start_0", "10:15")
        page.fill(r + "#wv_end_0", "11:45")
        page.fill(r + "#wv_max_0", "2")
        page.fill(r + "#stratStopCap", "3")
        page.click(r + "button:has-text('+ Add Condition')")
        assert page.input_value(r + "#wv_start_0") == "10:15"
        assert page.input_value(r + "#wv_end_0") == "11:45"
        assert page.input_value(r + "#stratStopCap") == "3"
        page.click(r + "#stratCondList button:has-text('edit')")
        page.click(r + "#conditionEditor button:has-text('Apply')")
        page.click(r + "#stratCondList button:has-text('x')")
        assert page.input_value(r + "#wv_end_0") == "11:45"
        page.wait_for_function(
            "() => (StrategyLab.getDraft().strategy.waves || []).length === 1"
            " && StrategyLab.getDraft().strategy.waves[0].end === '11:45'"
            " && (StrategyLab.getDraft().strategy.conditions || []).length === 0", timeout=10000)
        page.wait_for_timeout(800)
        saved = _drafts(url)[name]["strategy"]
        assert saved["waves"][0]["start"] == "10:15" and saved["waves"][0]["end"] == "11:45"
        assert saved["waves"][0]["max_lots"] == 2
        assert saved["daily_stop_cap"] == 3
    finally:
        if name:
            _api_delete(url, name)
        browser.close()


def test_wave_hint_without_any_budget(rpage):
    page = rpage
    _mount(page, _strategy(conditions=[
        {"kind": "spread_width", "enabled": True, "params": {"min": 5, "max": 20}}]))
    page.click("#reTestHost button:has-text('Add wave')")
    assert "no budget → 1 spread at 20 wide" in page.inner_text("#reTestHost #wv_hint_0")
    page.fill("#reTestHost #wv_max_0", "3")
    assert "no budget → 3 spreads at 20 wide" in page.inner_text("#reTestHost #wv_hint_0")



def test_take_profit_is_a_fraction_of_credit(browser_env):
    """The field reads as a fraction of the credit and validate() refuses 0, 1 and above."""
    p, url = browser_env
    browser, page = _open(p, url)
    try:
        out = page.evaluate("""() => {
            const host = document.createElement('div'); document.body.appendChild(host);
            const s = { name: 'MyStrategy', direction: 'bull_put', conditions: [], run_days: [0],
                        exit_rules: { take_profit: { mode: 'pct_credit', value: 0.5 },
                                      stop_loss: { multiplier: 3 } } };
            const ed = RuleEditor.mount(host, s, {});
            const label = host.querySelector('#tpEnabled').parentElement.textContent.trim();
            const res = {};
            for (const v of ['0.5', '50', '1', '0']) {
                host.querySelector('#tpValue').value = v;
                res[v] = ed.validate();
            }
            host.querySelector('#tpValue').value = '0.4';
            const tp = ed.getStrategy().exit_rules.take_profit;
            ed.destroy();
            return { label, res, tp };
        }""")
        msg = ("take profit: the fraction of credit must be greater than 0 and less than 1 "
               "(0.5 = close at half the credit)")
        assert out["label"] == "Take profit at fraction of credit (0-1)"
        assert out["res"] == {"0.5": [], "50": [msg], "1": [msg], "0": [msg]}
        assert out["tp"] == {"mode": "pct_credit", "value": 0.4}
    finally:
        browser.close()
