// Rule editor: the reusable strategy-rule form (conditions, triggers, exit rules, schedule gates,
// budget, parent/children). Used by the Strategies tab; the Strategy Lab mounts the same form on
// draft rules. Classic script: exposes one global, `RuleEditor`. Must load before strategy-ui.js.
//
//   const ed = RuleEditor.mount(container, strategy, { onChange(strategy) {}, nameLocked: false });
//   ed.getStrategy()   -> a copy of the strategy with the current form values applied
//   ed.validate()      -> string[] of problems ([] when the form is valid)
//   ed.setStrategy(s)  -> re-render the form for another strategy object
//   ed.destroy()       -> empty the container and drop the instance
//
// Structural edits (conditions, triggers, run days) mutate the strategy object that was passed in,
// exactly as the Strategies tab always did; scalar fields are read from the form by getStrategy().
const RuleEditor = (function () {
    const COND_OPS = ['below', 'above', 'range'];
    const DAY_LABELS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri'];

    // Per-condition-type field schema. `optional` fields are blank or "n/a" =>
    // the bound is dropped (i.e. unbounded on that side); `required` fields must
    // be filled and cannot be "n/a". The engine maps op 'above'->hi, 'below'->lo,
    // 'range'->[lo,hi], so op-driven levels expose a single `value` for
    // above/below and `low`+`high` for range.
    const CONDITION_DEFS = {
        entry_window: {
            help: 'Time-of-day window (ET) you are willing to enter.',
            opDriven: false,
            fields: [
                { key: 'start', label: 'Start (HH:MM)', type: 'text', default: '09:30', required: true },
                { key: 'end', label: 'End (HH:MM)', type: 'text', default: '15:30', required: true },
            ],
        },
        short_delta: {
            help: 'Abs delta range for the short leg. Leave a side blank/n-a for no bound.',
            opDriven: false,
            fields: [
                { key: 'min', label: 'Min delta', type: 'number', step: '0.01', default: 0.05, optional: true },
                { key: 'max', label: 'Max delta', type: 'number', step: '0.01', default: 0.35, optional: true },
            ],
        },
        spread_width: {
            help: 'Strike distance (points) between the legs.',
            opDriven: false,
            fields: [
                { key: 'min', label: 'Min width', type: 'number', step: '1', default: 5, optional: true },
                { key: 'max', label: 'Max width', type: 'number', step: '1', default: 50, optional: true },
            ],
        },
        credit: {
            help: 'Net credit per spread (points). Leave a side blank/n-a for no bound.',
            opDriven: false,
            fields: [
                { key: 'min', label: 'Min credit', type: 'number', step: '0.05', default: 0.30, optional: true },
                { key: 'max', label: 'Max credit', type: 'number', step: '0.05', default: null, optional: true },
            ],
        },
        short_distance: {
            help: 'Distance of the short strike from spot, out of the money (below spot for a bull put, above for a bear call), in VIX1D-implied standard moves of the time left today. Replay reads the raw 1-minute VIX1D of the day; Monte Carlo derives VIX1D from the ATM IV of each path and the library ATM/VIX1D ratio (a warning when there is none). A bar without VIX1D takes no entry.',
            opDriven: false,
            keepNull: true,   // blank bounds are saved as null (unbounded), matching the server shape
            fields: [
                { key: 'min_sd', label: 'Min moves (VIX1D)', type: 'number', step: '0.1', default: null, optional: true },
                { key: 'max_sd', label: 'Max moves (VIX1D)', type: 'number', step: '0.1', default: null, optional: true },
                { key: 'min_points', label: 'Min points out of the money', type: 'number', step: '1', default: null, optional: true },
            ],
        },
        trend: {
            help: 'RSI (rsi) or % move (pmove) over price history. Range uses low/high; above/below use Level.',
            opDriven: true,
            config: [
                { key: 'indicator', label: 'Indicator', type: 'enum', options: ['rsi', 'pmove'], default: 'rsi' },
                { key: 'period', label: 'Period (rsi)', type: 'number', default: 14, optional: true },
                { key: 'minutes', label: 'Minutes (pmove)', type: 'number', default: 5, optional: true },
            ],
            opKey: 'op',
            defaultOp: 'range',
            levels: [
                { key: 'value', label: 'Level', type: 'number', step: '0.1', optional: true },
                { key: 'low', label: 'Low', type: 'number', step: '0.1', optional: true },
                { key: 'high', label: 'High', type: 'number', step: '0.1', optional: true },
            ],
            levelsForOp: { below: ['value'], above: ['value'], range: ['low', 'high'] },
        },
        volatility: {
            help: 'VIX and/or ATM-IV buckets. Enable a bucket, then set op + level(s).',
            opDriven: true,
            config: [],   // each bucket group renders its own enabled toggle + op + levels
            buckets: [
                { prefix: 'vix', label: 'VIX', opKey: 'vix_op', defaultOp: 'below' },
                { prefix: 'atm_iv', label: 'ATM IV', opKey: 'atm_iv_op', defaultOp: 'below' },
            ],
            levels: [
                { key: 'value', label: 'Level', type: 'number', step: '0.1', optional: true },
                { key: 'low', label: 'Low', type: 'number', step: '0.1', optional: true },
                { key: 'high', label: 'High', type: 'number', step: '0.1', optional: true },
            ],
            levelsForOp: { below: ['value'], above: ['value'], range: ['low', 'high'] },
        },
    };

    // Per-trigger-type field schema for subsequent strategies. A subsequent
    // strategy fires its follow-up triggers after its parent closes.
    const TRIGGER_DEFS = {
        time_of_day: {
            help: 'Time window (ET) in which the follow-up may fire after the parent closes.',
            opDriven: false,
            fields: [
                { key: 'start', label: 'Start (HH:MM)', type: 'text', default: '09:30', required: false },
                { key: 'end', label: 'End (HH:MM)', type: 'text', default: '15:30', required: false },
            ],
        },
        parent_exit_reason: {
            help: 'Fire when the parent closes for this reason.',
            opDriven: false,
            fields: [
                { key: 'reason', label: 'Parent exit', type: 'enum', options: ['stop_loss', 'take_profit'], default: 'stop_loss', required: true },
            ],
        },
        parent_unrealized_pnl: {
            help: 'Fire when the parent trade was up gain_multiple× or down loss_multiple× the credit it actually collected (position P&L over credit × 100 × spreads). The child still waits until the parent has closed.',
            opDriven: false,
            fields: [
                { key: 'gain_multiple', label: 'Gain × credit', type: 'number', step: '0.1', optional: true },
                { key: 'loss_multiple', label: 'Loss × credit', type: 'number', step: '0.1', optional: true },
            ],
        },
    };

    // ---- pure helpers (no DOM, no instance) ----
    function esc(s) { return String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }

    function formatExcess() {
        const v = typeof state !== 'undefined' && state.accountSummary && state.accountSummary.ExcessLiquidity;
        return (v != null && isFinite(v)) ? '$' + Number(v).toLocaleString() : 'unknown';
    }

    function toast(msg, kind) {
        if (typeof showOrderToast === 'function') showOrderToast(msg, kind);
    }

    function _condFieldHtml(f, val, dflt, prefix, onChange) {
        prefix = prefix || '';
        onChange = onChange || '';
        const id = 'cf_' + prefix + f.key;
        const value = (val !== undefined && val !== null) ? val : dflt;
        const ph = f.optional ? 'n/a' : '';
        if (f.type === 'bool') {
            return `<div class="cond-field"><label><input type="checkbox" id="${id}" ${value ? 'checked' : ''}/> ${esc(f.label)}</label></div>`;
        }
        if (f.type === 'enum') {
            return `<div class="cond-field"><label>${esc(f.label)}</label><select id="${id}"${onChange ? ` onchange="${onChange}"` : ''}>${f.options.map(o => `<option ${o === value ? 'selected' : ''}>${esc(o)}</option>`).join('')}</select></div>`;
        }
        return `<div class="cond-field"><label>${esc(f.label)}${f.required ? ' <span class="cond-required">*</span>' : ''}</label><input id="${id}" type="${f.type}" ${f.step ? `step="${f.step}"` : ''} ${ph ? `placeholder="${ph}"` : ''} value="${value == null ? '' : value}" /></div>`;
    }

    // ---- waves (spec 5.1). Messages are copied verbatim from spx_trade_desk/strategy/rules.py ----
    const HHMM = /^([01]\d|2[0-3]):[0-5]\d$/;
    const MAX_REENTRIES = 10;
    const NO_ENTRY_WINDOW = 'a strategy with waves has no entry window condition (each wave has its own window)';
    const DISTANCE_ORDER = 'distance: max moves must not be below min moves';
    const STOP_CAP = 'daily stop cap must be a whole number of at least 1';
    const isWhole = (v) => typeof v === 'number' && Number.isInteger(v);
    const asNumber = (v) => (typeof v === 'number' && Number.isFinite(v)) ? v : null;

    function _oneWave(n, w) {
        const out = [];
        if (!(typeof w.start === 'string' && typeof w.end === 'string' && HHMM.test(w.start) && HHMM.test(w.end))) {
            out.push(`wave ${n}: start and end must be HH:MM`);
        } else {
            if (w.start > w.end) out.push(`wave ${n}: start must not be after end`);
            if (w.start < '09:30' || w.end > '16:00') out.push(`wave ${n}: times must be within 09:30-16:00`);
        }
        if (w.budget != null && !(asNumber(w.budget) !== null && w.budget > 0)) {
            out.push(`wave ${n}: budget must be greater than 0`);
        }
        const minOk = w.min_lots == null || (isWhole(w.min_lots) && w.min_lots >= 1);
        const maxOk = w.max_lots == null || (isWhole(w.max_lots) && w.max_lots >= 1);
        if (!minOk) out.push(`wave ${n}: min spreads must be a whole number of at least 1`);
        if (!maxOk) out.push(`wave ${n}: max spreads must be a whole number of at least 1`);
        if (minOk && maxOk && w.min_lots != null && w.max_lots != null && w.min_lots > w.max_lots) {
            out.push(`wave ${n}: min spreads must not exceed max spreads`);
        }
        if (!(isWhole(w.reentries) && w.reentries >= 0 && w.reentries <= MAX_REENTRIES)) {
            out.push(`wave ${n}: re-entries must be a whole number from 0 to 10`);
        }
        return out;
    }

    // Mirror of rules.wave_problems (the live-only stop/family rules stay server-side).
    function waveProblems(s) {
        const out = [];
        const waves = s.waves || [];
        waves.forEach((w, i) => out.push(..._oneWave(i + 1, w)));
        if (waves.length && (s.conditions || []).some(c => c.kind === 'entry_window')) out.push(NO_ENTRY_WINDOW);
        for (const c of (s.conditions || [])) {
            if (c.kind !== 'short_distance') continue;
            const p = c.params || {};
            const lo = asNumber(p.min_sd), hi = asNumber(p.max_sd);
            if (lo !== null && hi !== null && hi < lo) out.push(DISTANCE_ORDER);
        }
        const cap = s.daily_stop_cap;
        if (cap != null && !(isWhole(cap) && cap >= 1)) out.push(STOP_CAP);
        return out;
    }

    // Wave 1 never waits or carries; carrying the surplus forces waiting (spec 5.1).
    function normalizeWaves(waves) {
        return (waves || []).map((w, i) => {
            const carry = i > 0 && !!w.carry_surplus;
            return Object.assign({}, w, { carry_surplus: carry, wait_for_previous: i > 0 && (carry || !!w.wait_for_previous) });
        });
    }

    // Strict overlap: windows that only touch at one minute are not reported.
    function waveOverlaps(waves) {
        const pairs = [];
        for (let i = 0; i < waves.length; i++) {
            for (let j = i + 1; j < waves.length; j++) {
                const a = waves[i], b = waves[j];
                if (![a.start, a.end, b.start, b.end].every(t => typeof t === 'string' && HHMM.test(t))) continue;
                if (a.start < b.end && b.start < a.end) pairs.push([i + 1, j + 1]);
            }
        }
        return pairs;
    }

    function fmtMoney(v) { return Number(v).toLocaleString('en-US'); }

    // "B -> up to N spreads at W wide", W = the enabled spread_width max (approximate margin W x 100).
    function waveHint(s, w) {
        const own = asNumber(w.budget);
        const base = own !== null ? own : asNumber(s.budget);
        const surplus = w.carry_surplus ? ' + surplus' : '';
        const label = base !== null ? fmtMoney(base) + (own === null ? ' (strategy budget)' : '') + surplus
                                    : 'no budget' + surplus;
        const sw = (s.conditions || []).find(c => c.kind === 'spread_width' && c.enabled !== false);
        const width = sw ? asNumber((sw.params || {}).max) : null;
        const maxLots = isWhole(w.max_lots) && w.max_lots >= 1 ? w.max_lots : null;
        const where = width !== null && width > 0 ? `at ${width} wide` : 'at the chosen width';
        if (base === null) {
            // Spec 5.3: with no budget anywhere a wave opens max spreads, or 1 when that is blank.
            const n = maxLots !== null ? maxLots : 1;
            return `${label} → ${n} spread${n === 1 ? '' : 's'} ${where}`;
        }
        if (width !== null && width > 0) {
            let n = Math.floor(base / (width * 100));
            if (maxLots !== null) n = Math.min(n, maxLots);
            return `${label} → up to ${n} spread${n === 1 ? '' : 's'} at ${width} wide`;
        }
        if (maxLots !== null) return `${label} → up to ${maxLots} spread${maxLots === 1 ? '' : 's'} ${where}`;
        return `${label} → as many spreads as fit ${where}`;
    }

    // Blank -> null, a number -> that number, anything else -> the raw text (so validation reports it).
    function numOrRaw(raw) {
        if (raw === '') return null;
        const n = Number(raw);
        return Number.isFinite(n) ? n : raw;
    }

    // Descendant check over a strategy list (prevents parent = own child cycles in the dropdown).
    function isDescendant(list, name, maybeChild) {
        if (!list) return false;
        let cur = list.find(x => x.name === maybeChild);
        while (cur && cur.parent_name) {
            if (cur.parent_name === name) return true;
            const pn = cur.parent_name;
            cur = list.find(x => x.name === pn);
        }
        return false;
    }

    // ---- instances ----
    let _nextUid = 1;
    const _instances = {};

    function mount(container, strategy, opts) {
        opts = opts || {};
        const uid = _nextUid++;
        let S = strategy;
        let condEditing = null;      // {index, kind} while a condition editor is open
        let alive = true;

        const q = (id) => container.querySelector('#' + id);
        const call = (fn, args) => `RuleEditor._do(${uid},'${fn}'${args !== undefined ? ',' + args : ''})`;
        const allStrategies = () => (opts.allStrategies ? opts.allStrategies() : (typeof state !== 'undefined' ? state.strategies : [])) || [];
        const changed = () => { if (opts.onChange && alive) opts.onChange(read().strategy); };

        function render() {
            const s = S;
            if (!s) { container.innerHTML = ''; return; }
            s.conditions = s.conditions || [];
            s.exit_rules = s.exit_rules || { take_profit: null, stop_loss: null, hold_to_expire: false };
            container.innerHTML = `
            <label>Name</label><input id="stratName" value="${esc(s.name)}" ${opts.nameLocked ? 'disabled' : ''} />
            <label>Direction</label>
            <select id="stratDirection">
              <option value="bull_put" ${s.direction === 'bull_put' ? 'selected' : ''}>Bull Put</option>
              <option value="bear_call" ${s.direction === 'bear_call' ? 'selected' : ''}>Bear Call</option>
            </select>
            <label>Conditions (priority order)</label>
            <ol id="stratCondList">${s.conditions.map((c, i) => `<li>${esc(c.kind)} ${c.enabled ? '' : '(disabled)'}
                <button onclick="${call('removeCondition', i)}">x</button>
                <button onclick="${call('moveCondition', i + ',-1')}">up</button>
                <button onclick="${call('moveCondition', i + ',1')}">down</button>
                <button onclick="${call('editCondition', i)}">edit</button></li>`).join('')}</ol>
            <button onclick="${call('addCondition')}">+ Add Condition</button>
            <div id="conditionEditor"></div>
            ${wavesHtml(s)}
            <hr/>
            <label class="caps"><input type="checkbox" id="isSubsequent" ${s.parent_name ? 'checked' : ''} onchange="${call('toggleSubsequent')}"> This is a subsequent strategy</label>
            <div id="subsequentPanel" style="${s.parent_name ? '' : 'display:none'}">
              <label>Parent strategy</label>
              <select id="subParent">${allStrategies().filter(x => x.name !== s.name && !isDescendant(allStrategies(), s.name, x.name))
                  .map(x => `<option value="${x.name}" ${s.parent_name === x.name ? 'selected' : ''}>${esc(x.name)}</option>`).join('')}</select>
              <label>Trigger logic</label>
              <select id="subLogic">
                <option value="any" ${s.trigger_logic === 'any' ? 'selected' : ''}>Any</option>
                <option value="all" ${s.trigger_logic === 'all' ? 'selected' : ''}>All</option>
              </select>
              <label>Subsequent triggers</label>
              <ol id="subTriggerList">${(s.subsequent_triggers || []).map((t, i) =>
                  `<li>${esc(t.kind)} ${t.enabled ? '' : '(disabled)'}
                     <button onclick="${call('removeTrigger', i)}">x</button>
                     <button onclick="${call('editTrigger', i)}">edit</button></li>`).join('')}</ol>
              <button onclick="${call('addTrigger')}">+ Add Trigger</button>
              <div id="triggerEditor"></div>
            </div>
            <label>Exit rules</label>
            <div>
              <label><input type="checkbox" id="tpEnabled" onchange="${call('toggleTp')}"> Take profit at fraction of credit (0-1)</label>
              <input id="tpValue" type="number" step="0.05" min="0" max="1" placeholder="0.5 = close at half the credit" />
              <label><input type="checkbox" id="slEnabled"> Stop Loss (multiplier of credit)</label>
              <input id="slMultiplier" type="number" step="0.1" placeholder="multiplier (e.g. 5 = 5x credit)" />
            </div>
            <label>Budget (per-trade margin cap)</label>
            <input id="stratBudget" type="number" step="0.01" placeholder="n/a" value="${s.budget != null ? s.budget : ''}" />
            <div class="budget-liquidity">Excess liquidity: <span id="excessLiquidity">${formatExcess()}</span></div>
            <label>Daily stop cap (no new entries after this many stops today; blank = off)</label>
            <input id="stratStopCap" type="number" step="1" min="1" placeholder="off" value="${s.daily_stop_cap != null ? esc(s.daily_stop_cap) : ''}" />
            <label>Run days</label>
            <div class="run-days" id="runDayRow">${[0,1,2,3,4].map(d => `<button class="day-btn ${(s.run_days || []).includes(d) ? 'active' : ''}" onclick="${call('toggleRunDay', d)}">${DAY_LABELS[d]}</button>`).join('')}</div>
            <label class="caps"><input type="checkbox" id="shortDayEnabled" ${s.short_day_enabled ? 'checked' : ''}> Short/half trading day</label>
            <label class="caps"><input type="checkbox" id="runOnFomc" ${s.run_on_fomc ? 'checked' : ''}> Execute on FOMC</label>
            <label class="caps"><input type="checkbox" id="runOnNfp" ${s.run_on_nfp ? 'checked' : ''}> Execute on NFP</label>
            <label class="caps"><input type="checkbox" id="gthEnabled" ${s.gth ? 'checked' : ''} title="Submit orders (entry, stop-loss, take-profit) with outsideRth=true and tif GTC"> Global Trading Hours (GTH)</label>
            <label class="caps"><input type="checkbox" id="autoExec" ${s.auto_execute ? 'checked' : ''}> Auto-execute</label>`;
            if (s.exit_rules.take_profit) { q('tpEnabled').checked = true; q('tpValue').value = s.exit_rules.take_profit.value; }
            if (s.exit_rules.stop_loss) { q('slEnabled').checked = true; q('slMultiplier').value = s.exit_rules.stop_loss.multiplier; }
            api.toggleTp();
            refreshWaveInfo();
        }

        function rerender() { render(); changed(); }

        // ---- waves ----
        function wavesHtml(s) {
            const waves = s.waves || [];
            const cell = (id, val, type, ph, extra) =>
                `<td><input id="${id}" type="${type}" ${type === 'number' && !/step=/.test(extra || '') ? 'step="1"' : ''} placeholder="${ph}" value="${val == null ? '' : esc(val)}" ${extra || ''}/></td>`;
            const rows = waves.map((w, i) => `
                <tr data-wave="${i}">
                  <td class="wave-n">${i + 1}</td>
                  ${cell('wv_start_' + i, w.start, 'text', 'HH:MM')}
                  ${cell('wv_end_' + i, w.end, 'text', 'HH:MM')}
                  ${cell('wv_budget_' + i, w.budget, 'number', '-', 'step="0.01"')}
                  <td><input type="checkbox" id="wv_carry_${i}" ${i > 0 && w.carry_surplus ? 'checked' : ''} ${i === 0 ? 'disabled' : ''} onchange="${call('waveCarryChanged', i)}" title="+ previous wave's surplus"/></td>
                  ${cell('wv_min_' + i, w.min_lots, 'number', '1', 'min="1"')}
                  ${cell('wv_max_' + i, w.max_lots, 'number', 'any', 'min="1"')}
                  ${cell('wv_re_' + i, w.reentries != null ? w.reentries : 0, 'number', '0', 'min="0" max="10"')}
                  <td><input type="checkbox" id="wv_wait_${i}" ${i > 0 && (w.wait_for_previous || w.carry_surplus) ? 'checked' : ''} ${i === 0 || w.carry_surplus ? 'disabled' : ''} title="wait for previous"/></td>
                  <td class="wave-actions"><button title="Move up" onclick="${call('moveWave', i + ',-1')}">↑</button><button title="Move down" onclick="${call('moveWave', i + ',1')}">↓</button><button title="Remove wave" onclick="${call('removeWave', i)}">×</button></td>
                </tr>
                <tr class="wave-hint-row"><td></td><td colspan="9" id="wv_hint_${i}" class="wave-hint"></td></tr>`).join('');
            const table = waves.length ? `
            <div class="wave-wrap"><table id="waveTable" class="wave-table">
              <thead><tr><th>#</th><th>Start</th><th>End</th><th>Budget</th><th title="+ previous wave's surplus">+ previous wave's surplus</th>
                <th>Min spreads</th><th>Max spreads</th><th>Re-entries</th><th>Wait for previous</th><th></th></tr></thead>
              <tbody>${rows}</tbody></table></div>
            <div id="waveOverlap" class="wave-note"></div>` : '';
            return `<label>Waves</label>
            <div class="cond-help">${waves.length
                ? 'Each wave has its own entry window, budget and re-entries. Blank budget = the strategy budget.'
                : 'No waves: one entry inside the entry_window condition. Adding a wave replaces that condition.'}</div>
            ${table}
            <button onclick="${call('addWave')}">+ Add wave</button>`;
        }

        // Read the wave rows from the form (falls back to the strategy object when no table is shown).
        function readWaves() {
            const waves = S.waves || [];
            if (!q('waveTable')) return normalizeWaves(waves);
            const v = (id) => { const el = q(id); return el ? String(el.value).trim() : ''; };
            const ck = (id) => { const el = q(id); return !!(el && el.checked); };
            return normalizeWaves(waves.map((w, i) => {
                const re = v('wv_re_' + i);
                return {
                    start: v('wv_start_' + i),
                    end: v('wv_end_' + i),
                    budget: numOrRaw(v('wv_budget_' + i)),
                    carry_surplus: ck('wv_carry_' + i),
                    min_lots: numOrRaw(v('wv_min_' + i)),
                    max_lots: numOrRaw(v('wv_max_' + i)),
                    reentries: re === '' ? 0 : numOrRaw(re),
                    wait_for_previous: ck('wv_wait_' + i),
                };
            }));
        }

        function syncWaves() { if (S) S.waves = readWaves(); }

        // Write the form-only values (waves, daily stop cap) back into S before a structural edit
        // re-renders the form, so the re-render (and the save that follows) keeps them.
        function syncForm() {
            if (!S) return;
            syncWaves();
            const cap = q('stratStopCap');
            if (cap) S.daily_stop_cap = numOrRaw(String(cap.value).trim());
        }

        // Per-row hints and the overlap note; cheap, so it runs on every form change.
        function refreshWaveInfo() {
            if (!S || !q('waveTable')) return;
            const s = read().strategy;
            s.waves.forEach((w, i) => { const el = q('wv_hint_' + i); if (el) el.textContent = waveHint(s, w); });
            const note = q('waveOverlap');
            if (note) {
                const pairs = waveOverlaps(s.waves);
                note.textContent = pairs.length
                    ? pairs.map(([a, b]) => `Waves ${a} and ${b} overlap in time.`).join(' ') +
                      ' That is allowed: each wave keeps its own budget and re-entries.'
                    : '';
            }
        }

        // ---- form -> strategy ----
        function read() {
            const s = S;
            if (!s) return { strategy: null, errors: ['No selected strategy'] };
            const errors = [];
            const name = q('stratName').value.trim() || s.name;
            const direction = q('stratDirection').value;
            const tpEnabled = q('tpEnabled').checked;
            const slEnabled = q('slEnabled').checked;
            let tp = null, sl = null, budget = null;

            if (tpEnabled) {
                const raw = q('tpValue').value.trim();
                const v = Number(raw);
                // The same message as strategy/rules.py TP_FRACTION.
                if (!raw || !Number.isFinite(v) || v <= 0 || v >= 1) {
                    errors.push('take profit: the fraction of credit must be greater than 0 and less than 1 (0.5 = close at half the credit)');
                } else tp = { mode: 'pct_credit', value: v };
            }
            if (slEnabled) {
                const raw = q('slMultiplier').value.trim();
                const v = Number(raw);
                if (!raw || !Number.isFinite(v) || v <= 0) errors.push('Stop loss multiplier must be a positive number');
                else sl = { multiplier: v };
            }
            const budgetRaw = q('stratBudget').value.trim();
            if (budgetRaw !== '' && !/^n\/?a$/i.test(budgetRaw)) {
                const v = Number(budgetRaw);
                if (!Number.isFinite(v) || v < 0) errors.push('Budget must be a non-negative number or n/a');
                else {
                    budget = v;
                    const excess = typeof state !== 'undefined' && state.accountSummary && state.accountSummary.ExcessLiquidity;
                    if (excess != null && isFinite(excess) && v > Number(excess)) {
                        errors.push(`Budget $${Number(v).toLocaleString()} exceeds excess liquidity $${Number(excess).toLocaleString()}`);
                    }
                }
            }
            const run_days = (s.run_days || []).slice().sort((a, b) => a - b);
            if (run_days.length === 0) errors.push('Select at least one run day');
            const capEl = q('stratStopCap');
            const daily_stop_cap = capEl ? numOrRaw(String(capEl.value).trim()) : (s.daily_stop_cap != null ? s.daily_stop_cap : null);
            const waves = readWaves();
            const sub = q('isSubsequent');
            const strategy = Object.assign({}, s, {
                name, direction,
                conditions: s.conditions,
                exit_rules: { take_profit: tp, stop_loss: sl, hold_to_expire: false },
                auto_execute: q('autoExec').checked,
                budget,
                run_days,
                short_day_enabled: q('shortDayEnabled').checked,
                run_on_fomc: q('runOnFomc').checked,
                run_on_nfp: q('runOnNfp').checked,
                gth: q('gthEnabled').checked,
                parent_name: sub && sub.checked ? (q('subParent').value || '') : '',
                subsequent_triggers: (s.subsequent_triggers || []).map(t => Object.assign({}, t)),
                trigger_logic: q('subLogic') ? q('subLogic').value : 'any',
                waves,
                daily_stop_cap,
            });
            errors.push(...waveProblems(strategy));
            return { strategy, errors };
        }

        // ---- conditions ----
        function _condBucketHtml(bucket, p, def) {
            const enabled = !!p[bucket.prefix + '_enabled'];
            const opVal = (p[bucket.opKey] != null) ? p[bucket.opKey] : bucket.defaultOp;
            let html = `<div class="cond-group"><h4>${esc(bucket.label)}</h4>`;
            html += `<div class="cond-field"><label><input type="checkbox" id="cf_${bucket.prefix}_enabled" ${enabled ? 'checked' : ''}/> Enabled</label></div>`;
            html += `<div class="cond-field"><label>Op</label><select id="cf_${bucket.opKey}" onchange="${call('condOpChanged', `'${bucket.prefix}'`)}">${COND_OPS.map(o => `<option ${o === opVal ? 'selected' : ''}>${o}</option>`).join('')}</select></div>`;
            html += `<div class="cond-levels" id="cf_${bucket.prefix}_levels">`;
            html += def.levelsForOp[opVal].map(k => {
                const lv = def.levels.find(l => l.key === k);
                return _condFieldHtml(lv, p[`${bucket.prefix}_${k}`], lv.default, bucket.prefix + '_');
            }).join('');
            html += '</div></div>';
            return html;
        }

        function renderCondFields(i, kind, params) {
            const fc = q('condFields');
            const def = CONDITION_DEFS[kind];
            if (!fc || !def) return;
            const p = params || {};
            let html = def.help ? `<div class="cond-help">${esc(def.help)}</div>` : '';

            if (!def.opDriven) {
                html += def.fields.map(f => _condFieldHtml(f, p[f.key], f.default)).join('');
                fc.innerHTML = html;
                return;
            }

            html += (def.config || []).map(f => _condFieldHtml(f, p[f.key], f.default)).join('');

            if (def.buckets) {
                html += def.buckets.map(b => _condBucketHtml(b, p, def)).join('');
                fc.innerHTML = html;
                return;
            }

            // Single op-driven bucket (trend).
            const opVal = (p[def.opKey] != null) ? p[def.opKey] : def.defaultOp;
            html += `<div class="cond-field"><label>Op</label><select id="cf_${def.opKey}" onchange="${call('condOpChanged')}">${COND_OPS.map(o => `<option ${o === opVal ? 'selected' : ''}>${o}</option>`).join('')}</select></div>`;
            html += `<div class="cond-levels" id="condLevels">${def.levelsForOp[opVal].map(k => {
                const lv = def.levels.find(l => l.key === k);
                return _condFieldHtml(lv, p[k], lv.default);
            }).join('')}</div>`;
            fc.innerHTML = html;
        }

        const api = {
            toggleRunDay(day) {
                // Mutate run_days in place and repaint only the day row; re-rendering the whole
                // editor would wipe in-progress fields.
                const s = S;
                if (!s) return;
                if (!s.run_days) s.run_days = [0, 1, 2, 3, 4];
                const i = s.run_days.indexOf(day);
                if (i >= 0) s.run_days.splice(i, 1); else s.run_days.push(day);
                s.run_days.sort((a, b) => a - b);
                const row = q('runDayRow');
                if (row) row.innerHTML = [0, 1, 2, 3, 4].map(d =>
                    `<button class="day-btn ${s.run_days.includes(d) ? 'active' : ''}" onclick="${call('toggleRunDay', d)}">${DAY_LABELS[d]}</button>`).join('');
                changed();
            },
            addCondition() {
                if (!S) return;
                syncForm();
                S.conditions.push({ kind: 'short_delta', enabled: true, params: { min: 0.05, max: 0.35 } });
                rerender();
            },
            condKindChanged(i) {
                const kind = q('condKind').value;
                if (!S) return;
                condEditing = { index: i, kind };
                renderCondFields(i, kind, S.conditions[i] && S.conditions[i].params);
            },
            condOpChanged(prefix) {
                if (!condEditing || !S) return;
                const c = S.conditions[condEditing.index];
                if (!c) return;
                const def = CONDITION_DEFS[condEditing.kind];
                if (!def || !def.opDriven) return;
                if (prefix) {
                    const bucket = def.buckets.find(b => b.prefix === prefix);
                    if (!bucket) return;
                    const opVal = q('cf_' + bucket.opKey).value;
                    const lvC = q('cf_' + prefix + '_levels');
                    if (lvC) lvC.innerHTML = def.levelsForOp[opVal].map(k => {
                        const lv = def.levels.find(l => l.key === k);
                        return _condFieldHtml(lv, c.params[`${prefix}_${k}`], lv.default, prefix + '_');
                    }).join('');
                } else {
                    const opVal = q('cf_' + def.opKey).value;
                    const lvC = q('condLevels');
                    if (lvC) lvC.innerHTML = def.levelsForOp[opVal].map(k => {
                        const lv = def.levels.find(l => l.key === k);
                        return _condFieldHtml(lv, c.params[k], lv.default);
                    }).join('');
                }
            },
            editCondition(i) {
                if (!S) return;
                const c = S.conditions[i];
                const el = q('conditionEditor');
                if (!c || !el) return;
                condEditing = { index: i, kind: c.kind };
                el.innerHTML = `
                <label>Condition type</label>
                <select id="condKind" onchange="${call('condKindChanged', i)}">
                  ${Object.keys(CONDITION_DEFS)
                      // With waves, each wave is the entry window: the condition type is not offered.
                      .filter(k => k !== 'entry_window' || c.kind === 'entry_window' || !(S.waves || []).length)
                      .map(k => `<option value="${k}" ${c.kind === k ? 'selected' : ''}>${esc(k)}</option>`).join('')}
                </select>
                <div><label>Enabled</label><input type="checkbox" id="condEnabled" ${c.enabled ? 'checked' : ''} /></div>
                <div id="condFields"></div>
                <button onclick="${call('applyCondition', i)}">Apply</button>`;
                renderCondFields(i, c.kind, c.params);
            },
            applyCondition(i) {
                if (!S) return;
                syncForm();
                const c = S.conditions[i];
                if (!c) return;
                const kind = q('condKind').value;
                const def = CONDITION_DEFS[kind];
                if (!def) { toast('Unknown condition type', 'err'); return; }
                const params = {};

                function readField(key, label, o) {
                    const el = q('cf_' + key);
                    if (!el) return true;
                    const raw = String(el.value || '').trim();
                    if (o.bool) { params[key] = el.checked; return true; }
                    if (raw === '' || /^n\/?a$/i.test(raw)) {
                        if (o.required) { toast(label + ' is required', 'err'); return false; }
                        if (def.keepNull) params[key] = null;   // saved as an explicit null bound
                        return true;   // dropped => unbounded / engine default
                    }
                    if (o.number) {
                        const n = Number(raw);
                        if (!Number.isFinite(n)) { toast(label + ' must be a number or n/a', 'err'); return false; }
                        params[key] = n;
                    } else {
                        params[key] = raw;
                    }
                    return true;
                }

                if (!def.opDriven) {
                    for (const f of def.fields) {
                        if (readField(f.key, f.label, { required: f.required, number: f.type === 'number' }) === false) return;
                    }
                } else {
                    for (const f of (def.config || [])) {
                        if (f.type === 'bool') { params[f.key] = q('cf_' + f.key).checked; continue; }
                        if (readField(f.key, f.label, { required: f.required, number: f.type === 'number' }) === false) return;
                    }
                    if (def.buckets) {
                        for (const bucket of def.buckets) {
                            params[bucket.prefix + '_enabled'] = q('cf_' + bucket.prefix + '_enabled').checked;
                            params[bucket.opKey] = q('cf_' + bucket.opKey).value;
                            const opVal = params[bucket.opKey];
                            for (const k of def.levelsForOp[opVal]) {
                                const lv = def.levels.find(l => l.key === k);
                                if (readField(bucket.prefix + '_' + k, `${bucket.label} ${lv.label}`, { number: true }) === false) return;
                            }
                        }
                    } else {
                        params[def.opKey] = q('cf_' + def.opKey).value;
                        const opVal = params[def.opKey];
                        for (const k of def.levelsForOp[opVal]) {
                            const lv = def.levels.find(l => l.key === k);
                            if (readField(k, lv.label, { required: lv.required, number: lv.type === 'number' }) === false) return;
                        }
                    }
                }

                c.kind = kind;
                c.enabled = q('condEnabled').checked;
                c.params = params;
                condEditing = null;
                rerender();
            },
            removeCondition(i) {
                if (!S) return;
                syncForm();
                S.conditions.splice(i, 1);
                rerender();
            },
            moveCondition(i, dir) {
                if (!S) return;
                syncForm();
                const j = i + dir;
                if (j < 0 || j >= S.conditions.length) return;
                const tmp = S.conditions[i];
                S.conditions[i] = S.conditions[j];
                S.conditions[j] = tmp;
                rerender();
            },

            // ---- waves ----
            addWave() {
                if (!S) return;
                syncForm();
                const waves = S.waves;
                let start = '09:30', end = '15:30';
                if (!waves.length) {
                    // The first wave takes over the entry_window condition's times and replaces it.
                    const ew = S.conditions.find(c => c.kind === 'entry_window');
                    if (ew) {
                        const p = ew.params || {};
                        if (p.start) start = p.start;
                        if (p.end) end = p.end;
                    }
                    S.conditions = S.conditions.filter(c => c.kind !== 'entry_window');
                    condEditing = null;
                } else {
                    const prev = waves[waves.length - 1];
                    if (HHMM.test(prev.end || '')) { start = prev.end; end = prev.end > end ? prev.end : end; }
                }
                waves.push({ start, end, budget: null, carry_surplus: false, min_lots: null, max_lots: null,
                             reentries: 0, wait_for_previous: false });
                rerender();
            },
            removeWave(i) {
                if (!S) return;
                syncForm();
                const w = S.waves[i];
                if (!w) return;
                if (S.waves.length === 1) {
                    // Back to the single implicit wave: restore its window as the entry_window condition.
                    S.conditions.unshift({ kind: 'entry_window', enabled: true, params: { start: w.start, end: w.end } });
                }
                S.waves.splice(i, 1);
                S.waves = normalizeWaves(S.waves);
                rerender();
            },
            moveWave(i, dir) {
                if (!S) return;
                syncForm();
                const j = i + dir;
                if (j < 0 || j >= S.waves.length) return;
                const tmp = S.waves[i];
                S.waves[i] = S.waves[j];
                S.waves[j] = tmp;
                S.waves = normalizeWaves(S.waves);
                rerender();
            },
            waveCarryChanged(i) {
                // Carrying the surplus needs the previous wave settled first: tick and lock "wait".
                const carry = q('wv_carry_' + i), wait = q('wv_wait_' + i);
                if (!carry || !wait) return;
                if (carry.checked) wait.checked = true;
                wait.disabled = carry.checked;
            },

            // ---- subsequent triggers ----
            toggleSubsequent() {
                const on = q('isSubsequent').checked;
                const panel = q('subsequentPanel');
                if (panel) panel.style.display = on ? '' : 'none';
            },
            addTrigger() {
                if (!S) return;
                syncForm();
                S.subsequent_triggers = S.subsequent_triggers || [];
                S.subsequent_triggers.push({ kind: 'time_of_day', enabled: true, params: { start: '09:30', end: '15:30' } });
                rerender();
            },
            removeTrigger(i) {
                if (!S) return;
                syncForm();
                S.subsequent_triggers.splice(i, 1);
                rerender();
            },
            renderTriggerFields(i, kind, params) {
                const fc = q('triggerFields');
                const def = TRIGGER_DEFS[kind];
                if (!fc || !def) return;
                const p = params || {};
                let html = def.help ? `<div class="cond-help">${esc(def.help)}</div>` : '';
                html += def.fields.map(f => _condFieldHtml(f, p[f.key], f.default, 'trg_')).join('');
                fc.innerHTML = html;
            },
            editTrigger(i) {
                if (!S) return;
                const t = S.subsequent_triggers[i];
                const el = q('triggerEditor');
                if (!t || !el) return;
                el.innerHTML = `
                <label>Trigger type</label>
                <select id="trgKind" onchange="${call('triggerKindChanged', i)}">
                  ${Object.keys(TRIGGER_DEFS).map(k => `<option value="${k}" ${t.kind === k ? 'selected' : ''}>${esc(k)}</option>`).join('')}
                </select>
                <div><label>Enabled</label><input type="checkbox" id="trgEnabled" ${t.enabled ? 'checked' : ''} /></div>
                <div id="triggerFields"></div>
                <button onclick="${call('applyTrigger', i)}">Apply</button>`;
                api.renderTriggerFields(i, t.kind, t.params);
            },
            triggerKindChanged(i) {
                const kind = q('trgKind').value;
                if (!S) return;
                api.renderTriggerFields(i, kind, S.subsequent_triggers[i].params);
            },
            applyTrigger(i) {
                if (!S) return;
                syncForm();
                const t = S.subsequent_triggers[i];
                if (!t) return;
                const kind = q('trgKind').value;
                const def = TRIGGER_DEFS[kind];
                if (!def) return;
                const params = {};
                for (const f of def.fields) {
                    const el = q('cf_trg_' + f.key);
                    if (el) {
                        const raw = String(el.value || '').trim();
                        if (raw === '' || /^n\/?a$/i.test(raw)) continue;
                        params[f.key] = (f.type === 'number') ? Number(raw) : raw;
                    }
                }
                t.kind = kind;
                t.enabled = q('trgEnabled').checked;
                t.params = params;
                rerender();
            },

            toggleTp() {
                const cb = q('tpEnabled');
                const inp = q('tpValue');
                if (!inp || !cb) return;
                inp.disabled = !cb.checked;
                if (!cb.checked) inp.value = '';
            },
        };

        // Scalar edits in the main form notify the host (structural edits call changed() themselves).
        const onInput = (e) => {
            if (e.target && e.target.closest && e.target.closest('#conditionEditor, #triggerEditor')) return;
            refreshWaveInfo();
            changed();
        };
        container.addEventListener('change', onInput);
        const onType = () => refreshWaveInfo();   // live hints while typing (no host notification)
        container.addEventListener('input', onType);

        const instance = {
            getStrategy() { return read().strategy; },
            setStrategy(obj) { S = obj; condEditing = null; render(); },
            validate() { return read().errors; },
            destroy() {
                alive = false;
                container.removeEventListener('change', onInput);
                container.removeEventListener('input', onType);
                container.innerHTML = '';
                delete _instances[uid];
            },
        };
        _instances[uid] = api;
        render();
        return instance;
    }

    // Knobs from sim.tune.KNOB_WHITELIST by condition kind and param key, so the rules column can
    // put a Try... control on each tunable rule. Non-whitelisted rules get nothing.
    const COND_KNOBS = {
        short_delta: { min: 'short_delta.min', max: 'short_delta.max' },
        spread_width: { min: 'spread_width.min', max: 'spread_width.max' },
        credit: { min: 'credit.min', max: 'credit.max' },
        entry_window: { start: 'entry_window.start', end: 'entry_window.end' },
        volatility: { vix_enabled: 'volatility.vix_enabled', vix_op: 'volatility.vix_op',
                      vix_value: 'volatility.vix_value' },
        short_distance: { min_sd: 'short_distance.min_sd', max_sd: 'short_distance.max_sd',
                          min_points: 'short_distance.min_points' },
    };
    const WAVE_KNOB_FIELDS = ['start', 'end', 'budget', 'carry_surplus', 'min_lots', 'max_lots',
        'reentries', 'wait_for_previous'];

    // "3 waves: 13:00-13:45 (1 re-entry), 13:30-14:30 x2, ..." (xN = max spreads, when set).
    function wavesSummary(waves) {
        const parts = waves.map(w => {
            let t = `${w.start}-${w.end}`;
            if (w.max_lots != null) t += ` x${w.max_lots}`;
            const r = Number(w.reentries) || 0;
            if (r) t += ` (${r} re-entr${r === 1 ? 'y' : 'ies'})`;
            return t;
        });
        return `${waves.length} wave${waves.length === 1 ? '' : 's'}: ${parts.join(', ')}`;
    }

    // Read-only compact summary of a strategy (pure: no DOM, every text escaped). `children` is an
    // optional list of child strategies to list underneath. Used by the Lab rules column and the
    // Strategies tab. With `opts.knobs` (a map of knob name -> {html, tried}) the Tune-enabled Lab
    // rules column adds a Try... control to each tunable rule and highlights tried rules.
    function summaryHtml(strategy, children, opts) {
        const s = strategy || {};
        const K = (opts && opts.knobs) ? opts.knobs : null;
        const slot = (knob) => (K && knob && K[knob]) ? K[knob] : null;
        const fmtParams = (p) => Object.entries(p || {})
            .filter(([, v]) => v !== null && v !== undefined && v !== '')
            .map(([k, v]) => `${k}=${v}`).join(', ');
        const row = (k, v, knob) => {
            const sp = slot(knob);
            if (!sp) return `<div class="rs-row"><span class="rs-k">${esc(k)}</span><span class="rs-v">${v}</span></div>`;
            return `<div class="rs-row${sp.tried ? ' trying' : ''}" data-knob="${esc(knob)}">` +
                `<span class="rs-k">${esc(k)}</span><span class="rs-v">${v}${sp.html || ''}</span></div>`;
        };
        const list = (items) => items.length
            ? `<ul class="rs-list">${items.map(i => `<li>${i}</li>`).join('')}</ul>` : '<span class="rs-none">none</span>';
        const exit = s.exit_rules || {};
        const tp = exit.take_profit, sl = exit.stop_loss;
        const days = (s.run_days || []).map(d => DAY_LABELS[d] || d).join(', ');
        const gates = [s.short_day_enabled ? '' : 'skips short days', s.run_on_fomc ? '' : 'skips FOMC',
                       s.run_on_nfp ? '' : 'skips NFP', s.gth ? 'GTH' : ''].filter(Boolean).join(', ');
        let html = '<div class="rule-summary">';
        html += row('Direction', esc(s.direction === 'bear_call' ? 'Bear call' : 'Bull put'));
        html += row('Run days', esc(days || 'none') + (gates ? ' (' + esc(gates) + ')' : ''));
        html += row('Budget', s.budget != null ? '$' + esc(Number(s.budget).toLocaleString()) : 'n/a', 'budget');
        html += row('Take profit', tp ? esc(tp.value) + (tp.mode === 'pct_credit' ? ' x credit (fraction)' : '') : 'none',
                    'take_profit.pct');
        html += row('Stop loss', sl ? esc(sl.multiplier) + 'x credit' : 'none', 'exit.stop_multiplier');
        // With Try... controls the cap shows even when off: an unset cap is still worth trying.
        if (s.daily_stop_cap != null || slot('daily_stop_cap')) {
            html += row('Daily stop cap', s.daily_stop_cap != null ? esc(s.daily_stop_cap) + ' stops' : 'off',
                        'daily_stop_cap');
        }
        if ((s.waves || []).length) html += row('Waves', esc(wavesSummary(s.waves)));
        if (K) {
            (s.waves || []).forEach((w, i) => {
                const n = i + 1;
                const parts = WAVE_KNOB_FIELDS.map(f => {
                    const knob = `wave${n}.${f}`;
                    const v = w[f];
                    const text = `${f}=${v === null || v === undefined ? 'unset' : v}`;
                    const sp = slot(knob);
                    if (!sp) return `<span class="rs-param">${esc(text)}</span>`;
                    return `<span class="rs-param-wrap${sp.tried ? ' trying' : ''}" data-knob="${esc(knob)}">` +
                        `<span class="rs-param">${esc(text)}</span>${sp.html || ''}</span>`;
                });
                const tried = WAVE_KNOB_FIELDS.some(f => { const sp = slot(`wave${n}.${f}`); return sp && sp.tried; });
                html += `<div class="rs-row${tried ? ' trying' : ''}" data-wave-row="${n}"><span class="rs-k">Wave ${n}</span>` +
                    `<span class="rs-v"><span class="rs-params">${parts.join('')}</span></span></div>`;
            });
        }
        html += `<div class="rs-h">Conditions</div>` + list((s.conditions || []).map(c => {
            if (!K) {
                const p = fmtParams(c.params);
                return `${c.enabled ? '' : '(disabled) '}${esc(c.kind)}${p ? ': ' + esc(p) : ''}`;
            }
            const knobs = COND_KNOBS[c.kind] || {};
            const entries = Object.entries(c.params || {})
                .filter(([, v]) => v !== null && v !== undefined && v !== '');
            // A tunable optional bound that is not set yet is still a rule worth trying.
            const present = new Set(entries.map(([k]) => k));
            Object.keys(knobs).forEach(k => {
                if (!present.has(k)) entries.push([k, null]);
            });
            const slots = entries.map(([k]) => slot(knobs[k])).filter(Boolean);
            if (!slots.length) {
                const p = fmtParams(c.params);
                return `${c.enabled ? '' : '(disabled) '}${esc(c.kind)}${p ? ': ' + esc(p) : ''}`;
            }
            const tried = slots.some(sp => sp.tried);
            const inner = entries.map(([k, v]) => {
                const knob = knobs[k];
                const sp = slot(knob);
                const text = `${k}=${v === null || v === undefined ? 'unset' : v}`;
                if (!sp) return `<span class="rs-param">${esc(text)}</span>`;
                return `<span class="rs-param-wrap${sp.tried ? ' trying' : ''}" data-knob="${esc(knob)}">` +
                    `<span class="rs-param">${esc(text)}</span>${sp.html || ''}</span>`;
            }).join('');
            return `<span class="rs-cond${tried ? ' trying' : ''}">${c.enabled ? '' : '(disabled) '}${esc(c.kind)}</span>` +
                `<span class="rs-params">${inner}</span>`;
        }));
        if (s.parent_name || (s.subsequent_triggers || []).length) {
            html += `<div class="rs-h">Triggers${s.parent_name ? ' (after ' + esc(s.parent_name) + ', ' + esc(s.trigger_logic || 'any') + ')' : ''}</div>`
                + list((s.subsequent_triggers || []).map(t => {
                    const p = fmtParams(t.params);
                    return `${t.enabled ? '' : '(disabled) '}${esc(t.kind)}${p ? ': ' + esc(p) : ''}`;
                }));
        }
        if (children && children.length) {
            html += '<div class="rs-h">Children</div>' + list(children.map(c => esc(c.name)));
        }
        return html + '</div>';
    }

    return {
        mount,
        // Inline onclick/onchange handlers in the rendered form route through here.
        _do(uid, fn, ...args) { const inst = _instances[uid]; if (inst && inst[fn]) inst[fn](...args); },
        // Pure helpers and schemas for other views (e.g. a read-only summary).
        summaryHtml, waveProblems, esc, formatExcess, isDescendant, DAY_LABELS, COND_OPS, CONDITION_DEFS, TRIGGER_DEFS,
    };
})();
