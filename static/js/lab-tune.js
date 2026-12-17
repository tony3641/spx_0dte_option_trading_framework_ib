// Strategy Lab "Tune" page: tries a few values for the rules picked with Try... in the rules column
// (the `tune` job kind) over the replay days or the Monte Carlo, and shows the variants against the
// baseline with the tuned and held-out columns, a curve view for one rule with three or more values,
// a warnings/caveats banner with no control that can hide it, and Apply to draft (a normal draft
// edit; never promotes).
// Classic script; needs lab.js, lab-jobs.js and lab-data.js loaded first. The markup lives in
// index.html (#labTunePage) and is moved into the Lab's page area the first time the page opens.
//
// The rules column (lab.js) reads the tried values through the small API below:
//   LabTune.KNOB_ORDER, knobsFor(strategy), knobInfo(knob), getKnobValues(knob), getTries(),
//   countRuns(tries, mode),
//   parseValues(knob, raw), addKnobValues(knob, raw), removeKnobValue(knob, index),
//   setKnobValues(knob, values), onTriesChange(cb), applyKnobs(strategy, knobs)
//   LabTune.showRun(record) -> show a saved run ({run_id, params, strategy_hash, result},
//                              GET /api/lab/runs/{id}) as if it had just finished. The page must
//                              be open (mounted) first.
// The knob list and value types match spx_trade_desk/sim/tune.py KNOB_WHITELIST and apply_knobs,
// plus the per-wave knobs wave{N}.<field> offered for the draft's own waves (knobsFor); a draft
// with waves has no entry_window condition, so it is offered no entry_window.* knob.
(function () {
    'use strict';
    const $ = (id) => document.getElementById(id);
    const esc = (s) => RuleEditor.esc(s);
    const PAGE_ID = 'tune';
    const MAX_RUNS = 60;
    const UNKNOWN_RULES = 'unknown rules';

    // Exactly sim.tune.KNOB_WHITELIST, in its order, with the value type apply_knobs expects.
    const KNOBS = {
        'short_delta.min': { kind: 'number', label: 'Short delta min', min: 0, max: 1 },
        'short_delta.max': { kind: 'number', label: 'Short delta max', min: 0, max: 1 },
        'spread_width.min': { kind: 'number', label: 'Spread width min', min: 0 },
        'spread_width.max': { kind: 'number', label: 'Spread width max', min: 0 },
        'credit.min': { kind: 'number', label: 'Credit min', min: 0 },
        'credit.max': { kind: 'number', label: 'Credit max', min: 0 },
        'entry_window.start': { kind: 'time', label: 'Entry window start' },
        'entry_window.end': { kind: 'time', label: 'Entry window end' },
        'volatility.vix_enabled': { kind: 'bool', label: 'VIX gate' },
        'volatility.vix_op': { kind: 'op', label: 'VIX gate op', options: ['above', 'below', 'range'] },
        'volatility.vix_value': { kind: 'number', label: 'VIX gate level', min: 0 },
        'exit.stop_multiplier': { kind: 'number', label: 'Stop-loss multiplier', min: 0, positive: true },
        'take_profit.pct': { kind: 'number', label: 'Take-profit fraction of credit (0-1)', min: 0, positive: true, belowOne: true },
        'budget': { kind: 'number', label: 'Budget', min: 0 },
        'short_distance.min_sd': { kind: 'number', label: 'Distance min moves (VIX1D)', min: 0 },
        'short_distance.max_sd': { kind: 'number', label: 'Distance max moves (VIX1D)', min: 0 },
        'short_distance.min_points': { kind: 'number', label: 'Distance min points out of the money', min: 0 },
        'daily_stop_cap': { kind: 'number', label: 'Daily stop cap', min: 1, integer: true },
    };
    // Per-wave knobs wave{N}.<field> (N = 1..the draft's number of waves), as tune.apply_knobs.
    const WAVE_FIELDS = ['start', 'end', 'budget', 'carry_surplus', 'min_lots', 'max_lots',
        'reentries', 'wait_for_previous'];
    const WAVE_KNOB_RE = /^wave([1-9][0-9]?)\.(start|end|budget|carry_surplus|min_lots|max_lots|reentries|wait_for_previous)$/;
    const WAVE_FIELD_DEFS = {
        start: { kind: 'time', label: 'start' },
        end: { kind: 'time', label: 'end' },
        budget: { kind: 'number', label: 'budget', min: 0, positive: true },
        carry_surplus: { kind: 'bool', label: "+ previous wave's surplus" },
        min_lots: { kind: 'number', label: 'min spreads', min: 1, integer: true },
        max_lots: { kind: 'number', label: 'max spreads', min: 1, integer: true },
        reentries: { kind: 'number', label: 're-entries', min: 0, max: 10, integer: true },
        wait_for_previous: { kind: 'bool', label: 'waits for the previous wave' },
    };
    function knobDef(knob) {
        if (KNOBS[knob]) return KNOBS[knob];
        const m = WAVE_KNOB_RE.exec(String(knob));
        if (!m) return null;
        const def = WAVE_FIELD_DEFS[m[2]];
        return Object.assign({}, def, { label: 'Wave ' + m[1] + ' ' + def.label, wave: Number(m[1]), field: m[2] });
    }
    const KNOB_ORDER = [
        'short_delta.min', 'short_delta.max', 'spread_width.min', 'spread_width.max',
        'credit.min', 'credit.max', 'entry_window.start', 'entry_window.end',
        'volatility.vix_enabled', 'volatility.vix_op', 'volatility.vix_value',
        'exit.stop_multiplier', 'take_profit.pct', 'budget',
        'short_distance.min_sd', 'short_distance.max_sd', 'short_distance.min_points', 'daily_stop_cap',
    ];
    // The knobs a strategy can be offered, in order: the base knobs (no entry_window.* when it
    // has waves) and then each wave's knobs (wave 1 has no previous wave to carry from or wait for).
    function knobsFor(strategy) {
        const waves = (strategy && Array.isArray(strategy.waves)) ? strategy.waves : [];
        const out = KNOB_ORDER.filter(k => !(waves.length && k.indexOf('entry_window.') === 0));
        waves.forEach((w, i) => {
            WAVE_FIELDS.forEach(f => {
                if (i === 0 && (f === 'carry_surplus' || f === 'wait_for_previous')) return;
                out.push('wave' + (i + 1) + '.' + f);
            });
        });
        return out;
    }
    function waveKnobRank(knob) {
        const m = WAVE_KNOB_RE.exec(knob);
        return m ? Number(m[1]) * 100 + WAVE_FIELDS.indexOf(m[2]) : -1;
    }

    const OVERFIT_REPLAY = 'Tuning many values can over-fit: the hold-out reduces, but does not remove, ' +
        'over-fitting. Replay stop results are optimistic in both spans.';
    const OVERFIT_MC = 'Tuning many values can over-fit: the seed guard reduces, but does not remove, over-fitting.';
    const NOT_HELD_OUT = 'Hold-out is off for this run: the results are not held out.';
    const NOT_HELD_OUT_MC = 'Hold-out is off for this run: one seed ranks and the results are not held out.';
    const CHART_MISSING = 'The chart library did not load. The table holds the same numbers.';

    let ctx = null;                       // the shell's page API (getDraft, saveDraft, markRun, isStale, ...)
    let draft = { strategy: null, children: [], hash: null };
    let store = null;                     // the history block of the last GET /api/lab/data answer
    let dataState = 'unknown';            // unknown | ok | error
    let touched = { from: false, to: false };
    let follower = null;                  // the LabJobs follower of the running tune
    let starting = false;                 // the start request is in flight
    let result = null;                    // the tune payload on screen
    let shownJob = '';                    // the job id of that payload
    let shownParams = null;               // the params that produced it (evaluate_on / mode / tries)
    let shownHash = null;                 // the draft hash the displayed result answers to
    let shownDraftName = '';              // the draft the displayed result was run on
    let drawPending = false;              // the curve could not be drawn (hidden) and is drawn when it shows
    let sort = null;                      // {job, kind, key, dir} of the results table

    // ---- tries state (also read by the rules column in lab.js) ----
    const knobValues = {};                // knob -> sorted values
    const triesListeners = [];

    function sameValue(a, b) { return a === b || (typeof a === 'number' && typeof b === 'number' && a === b); }

    function normalizeTime(raw) {
        const m = /^(\d{1,2}):(\d{2})(?::\d{2})?$/.exec(String(raw == null ? '' : raw).trim());
        if (!m) return null;
        const h = Number(m[1]), mi = Number(m[2]);
        if (h > 23 || mi > 59) return null;
        return String(h).padStart(2, '0') + ':' + String(mi).padStart(2, '0');
    }

    function parseValues(knob, raw) {
        const info = knobDef(knob);
        if (!info) return { error: 'Unknown knob.' };
        const text = String(raw == null ? '' : raw).trim();
        if (!text) return { error: 'Enter a value first.' };
        if (info.kind === 'time') {
            const t = normalizeTime(text);
            return t ? { values: [t] } : { error: 'Enter a time as HH:MM.' };
        }
        if (info.kind === 'bool') {
            const s = text.toLowerCase();
            if (s === 'true' || s === '1' || s === 'enabled') return { values: [true] };
            if (s === 'false' || s === '0' || s === 'disabled') return { values: [false] };
            return { error: 'Use true or false.' };
        }
        if (info.kind === 'op') {
            const s = text.toLowerCase();
            if (info.options.includes(s)) return { values: [s] };
            return { error: 'Use one of ' + info.options.join(', ') + '.' };
        }
        const tokens = text.split(/[,\s]+/).filter(Boolean);
        const out = [];
        for (const tok of tokens) {
            if (!/^[-+]?(\d+\.?\d*|\.\d+)$/.test(tok)) {
                return { error: 'Enter a number (several values separated by commas).' };
            }
            const n = Number(tok);
            if (!Number.isFinite(n)) return { error: 'Enter a number.' };
            if (info.integer && !Number.isInteger(n)) return { error: info.label + ' must be a whole number.' };
            if (info.min != null && n < info.min) return { error: info.label + ' must be at least ' + info.min + '.' };
            if (info.positive && n <= 0) return { error: info.label + ' must be greater than 0.' };
            if (info.max != null && n > info.max) return { error: info.label + ' must be at most ' + info.max + '.' };
            if (info.belowOne && n >= 1) return { error: info.label + ' must be less than 1 (0.5 = close at half the credit).' };
            out.push(n);
        }
        return out.length ? { values: out } : { error: 'Enter a value first.' };
    }

    function sortKnobValues(knob, values) {
        const info = knobDef(knob);
        const copy = values.slice();
        if (info.kind === 'number') copy.sort((a, b) => a - b);
        else if (info.kind === 'time') copy.sort();
        return copy;
    }

    function getKnobValues(knob) { return (knobValues[knob] || []).slice(); }

    function setKnobValues(knob, values) {
        if (!knobDef(knob)) return;
        const clean = [];
        (values || []).forEach(raw => {
            const info = knobDef(knob);
            const parsed = parseValues(knob, info.kind === 'bool' ? String(raw) : String(raw));
            if (parsed.error) return;
            parsed.values.forEach(v => { if (!clean.some(x => sameValue(x, v))) clean.push(v); });
        });
        if (clean.length) knobValues[knob] = sortKnobValues(knob, clean);
        else delete knobValues[knob];
        emitTries();
    }

    function addKnobValues(knob, raw) {
        const parsed = parseValues(knob, raw);
        if (parsed.error) return parsed;
        setKnobValues(knob, (knobValues[knob] || []).concat(parsed.values));
        return { ok: true, values: parsed.values };
    }

    function removeKnobValue(knob, index) {
        const cur = (knobValues[knob] || []).slice();
        if (index < 0 || index >= cur.length) return;
        cur.splice(index, 1);
        setKnobValues(knob, cur);
    }

    function getTries() {
        const waveKnobs = Object.keys(knobValues).filter(k => WAVE_KNOB_RE.test(k))
            .sort((a, b) => waveKnobRank(a) - waveKnobRank(b));
        return KNOB_ORDER.concat(waveKnobs).filter(k => (knobValues[k] || []).length)
            .map(k => ({ knob: k, values: knobValues[k].slice() }));
    }

    function countRuns(tries, mode) {
        if (!tries || !tries.length) return 0;
        if (mode === 'combine') return tries.reduce((total, t) => total * t.values.length, 1);
        return tries.reduce((total, t) => total + t.values.length, 0);
    }

    function onTriesChange(cb) { if (typeof cb === 'function') triesListeners.push(cb); }

    function emitTries() {
        triesListeners.slice().forEach(cb => { try { cb(getTries()); } catch (e) { console.error(e); } });
        renderTriesSummary();
        renderControls();
    }

    // Apply tune knobs to a strategy copy, with the same value types and shapes as tune.apply_knobs.
    function setConditionParam(strategy, kind, key, value) {
        if (!Array.isArray(strategy.conditions)) strategy.conditions = [];
        let cond = strategy.conditions.find(c => c && c.kind === kind);
        if (!cond) {
            cond = { kind: kind, enabled: true, params: {} };
            strategy.conditions.push(cond);
        }
        if (!cond.params || typeof cond.params !== 'object') cond.params = {};
        if (value === null || value === undefined) delete cond.params[key];
        else cond.params[key] = value;
    }
    function ensureExit(strategy) {
        if (!strategy.exit_rules || typeof strategy.exit_rules !== 'object') {
            strategy.exit_rules = { take_profit: null, stop_loss: null, hold_to_expire: false };
        }
        return strategy.exit_rules;
    }
    function applyKnobs(strategy, knobs) {
        const s = strategy;
        Object.keys(knobs || {}).forEach(name => {
            const value = knobs[name];
            if (!knobDef(name)) return;
            const info = knobDef(name);
            if (name === 'short_delta.min') setConditionParam(s, 'short_delta', 'min', value);
            else if (name === 'short_delta.max') setConditionParam(s, 'short_delta', 'max', value);
            else if (name === 'spread_width.min') setConditionParam(s, 'spread_width', 'min', value);
            else if (name === 'spread_width.max') setConditionParam(s, 'spread_width', 'max', value);
            else if (name === 'credit.min') setConditionParam(s, 'credit', 'min', value);
            else if (name === 'credit.max') setConditionParam(s, 'credit', 'max', value === null ? null : value);
            else if (name === 'entry_window.start') setConditionParam(s, 'entry_window', 'start', String(value));
            else if (name === 'entry_window.end') setConditionParam(s, 'entry_window', 'end', String(value));
            else if (name === 'volatility.vix_enabled') setConditionParam(s, 'volatility', 'vix_enabled', !!value);
            else if (name === 'volatility.vix_op') setConditionParam(s, 'volatility', 'vix_op', String(value));
            else if (name === 'volatility.vix_value') setConditionParam(s, 'volatility', 'vix_value', value);
            else if (name === 'exit.stop_multiplier') {
                const exit = ensureExit(s);
                if (!exit.stop_loss || typeof exit.stop_loss !== 'object') exit.stop_loss = { multiplier: value };
                else exit.stop_loss.multiplier = value;
            } else if (name === 'take_profit.pct') {
                const exit = ensureExit(s);
                exit.take_profit = value === null ? null : { mode: 'pct_credit', value: value };
            } else if (name === 'budget') {
                s.budget = value;
            } else if (name.indexOf('short_distance.') === 0) {
                // a blank bound is kept as null (unbounded), as the Rule editor saves it
                const key = name.split('.')[1];
                setConditionParam(s, 'short_distance', key, 0);
                s.conditions.find(c => c && c.kind === 'short_distance').params[key] =
                    value === undefined ? null : value;
            } else if (name === 'daily_stop_cap') {
                s.daily_stop_cap = value === undefined ? null : value;
            } else if (info.wave) {
                const w = (s.waves || [])[info.wave - 1];
                if (!w) return;                      // the server refuses a wave the draft lacks
                w[info.field] = info.kind === 'bool' ? !!value : (info.kind === 'time' ? String(value) : value);
                if (w.carry_surplus) w.wait_for_previous = true;   // as WaveSpec.from_dict
            }
        });
        return s;
    }

    // ---- small helpers ----
    function plural(n, one, many) { return n + ' ' + (n === 1 ? one : (many || one + 's')); }
    function clone(o) { return JSON.parse(JSON.stringify(o)); }
    function money(v) {
        if (v == null || Number.isNaN(v)) return '-';
        const r = Math.round(v);
        return (r < 0 ? '-' : '') + '$' + Math.abs(r).toLocaleString('en-US');
    }
    function pct(v) { return v == null || Number.isNaN(v) ? '-' : (v * 100).toFixed(1) + '%'; }
    function intText(v) { return v == null || Number.isNaN(v) ? '-' : String(Math.round(v)); }
    function numOrNull(v) { return (typeof v === 'number' && Number.isFinite(v)) ? v : null; }
    function signClass(v) { return v > 0 ? 'pos' : (v < 0 ? 'neg' : ''); }
    function signedMoney(v) { return v == null ? '' : (v > 0 ? '+' : '') + money(v); }
    function pctDelta(v) {
        if (v == null) return '';
        return (v > 0 ? '+' : '') + (v * 100).toFixed(1) + ' pts';
    }
    function intDelta(v) { return v == null ? '' : (v > 0 ? '+' : '') + String(Math.round(v)); }
    function words(text) { return String(text == null ? '' : text).replace(/_/g, ' '); }

    // ---- the draft and what a run sends ----
    function stable(v) {
        if (Array.isArray(v)) return '[' + v.map(stable).join(',') + ']';
        if (v && typeof v === 'object') {
            return '{' + Object.keys(v).sort().map(k => JSON.stringify(k) + ':' + stable(v[k])).join(',') + '}';
        }
        return JSON.stringify(v);
    }
    function rulesKey(s) {
        const c = clone(s);
        delete c.armed;
        delete c.auto_execute;
        return stable(c);
    }
    // Tune sends the selected draft's children even though it tunes the parent alone, so the stored
    // run's hash covers the whole family draft (the promote check matches a family draft's hash).
    function sameRules(params, d) {
        if (!d.strategy || !params || !params.strategy) return false;
        if (rulesKey(params.strategy) !== rulesKey(d.strategy)) return false;
        const a = (params.children || []).map(rulesKey).sort();
        const b = d.children.map(rulesKey).sort();
        return a.length === b.length && a.every((k, i) => k === b[i]);
    }

    // The rules column draws Try... only on rules the draft has (Budget, Take profit and Stop
    // loss always exist; a condition's knobs exist while the draft has that condition). A tried
    // value for a rule that was removed from the draft is orphaned: drop it so the Run count
    // and the job's tries follow the draft instead of sending a knob whose rule is gone.
    const CONDITION_KNOBS = {
        short_delta: ['short_delta.min', 'short_delta.max'],
        spread_width: ['spread_width.min', 'spread_width.max'],
        credit: ['credit.min', 'credit.max'],
        entry_window: ['entry_window.start', 'entry_window.end'],
        volatility: ['volatility.vix_enabled', 'volatility.vix_op', 'volatility.vix_value'],
        short_distance: ['short_distance.min_sd', 'short_distance.max_sd', 'short_distance.min_points'],
    };
    function applicableKnobs(strategy) {
        const live = { budget: true, 'take_profit.pct': true, 'exit.stop_multiplier': true, daily_stop_cap: true };
        ((strategy && strategy.conditions) || []).forEach(c => {
            (CONDITION_KNOBS[c && c.kind] || []).forEach(k => { live[k] = true; });
        });
        // Only the knobs the draft can be offered: its own waves, no entry_window.* with waves.
        const offered = new Set(knobsFor(strategy));
        Object.keys(live).forEach(k => { if (!offered.has(k)) delete live[k]; });
        offered.forEach(k => { if (WAVE_KNOB_RE.test(k)) live[k] = true; });
        return live;
    }
    function pruneOrphanedTries() {
        if (!draft || !draft.strategy || draft.strategy.parent_name) return;   // child: no Try controls
        const live = applicableKnobs(draft.strategy);
        let dropped = false;
        Object.keys(knobValues).forEach(k => {
            if (!live[k]) { delete knobValues[k]; dropped = true; }
        });
        if (dropped) emitTries();
    }

    function numInput(id, fallback) {
        const raw = $(id).value.trim();
        if (raw === '') return fallback;
        const n = Number(raw);
        return Number.isFinite(n) ? n : NaN;
    }

    function buildParams(d) {
        const evaluateOn = $('labTnEvaluateOn').value;
        const params = {
            strategy: d.strategy,
            children: d.children,
            evaluate_on: evaluateOn,
            tries: getTries(),
            mode: $('labTnMode').value,
            holdout: !$('labTnAllDays').checked,
        };
        if (evaluateOn === 'replay') {
            const from = $('labTnFrom').value;
            const to = $('labTnTo').value;
            if (from) params.from = from;
            if (to) params.to = to;
        } else {
            const mc = {
                source: $('labTnMcSource').value,
                n_paths: Math.trunc(numInput('labTnMcPaths', 10000)),
                seed: Math.trunc(numInput('labTnMcSeed', 42)),
            };
            const csv = $('labTnMcCsv').value.trim();
            if (csv) mc.csv_path = csv;
            params.mc = mc;
        }
        return params;
    }

    // ---- status and controls ----
    function blockedReason() {
        if (!draft.strategy) return 'Select or create a draft first (top left): there is nothing to tune yet.';
        const parent = draft.strategy.parent_name;
        if (parent) {
            return '\'' + draft.strategy.name + '\' is a child of \'' + parent + '\'; tune its parent, which runs the ' +
                'whole family. Select or create \'' + parent + '\' (top left).';
        }
        const tries = getTries();
        const count = countRuns(tries, $('labTnMode').value);
        if (!tries.length) return 'No values tried yet. Add a value with Try... on a rule in the Rules column.';
        if (count > MAX_RUNS) return 'this would run ' + count + ' variants; the limit is ' + MAX_RUNS;
        if ($('labTnEvaluateOn').value === 'mc') {
            const paths = numInput('labTnMcPaths', 10000);
            const seed = numInput('labTnMcSeed', 42);
            if (!Number.isInteger(paths) || paths <= 0) return 'Paths must be a whole number greater than zero.';
            if (!Number.isInteger(seed)) return 'Seed must be a whole number.';
            if ($('labTnMcSource').value === 'csv' && !$('labTnMcCsv').value.trim()) {
                return 'Choose a CSV path for the CSV data source, or switch the data source to Auto.';
            }
            return '';
        }
        if (dataState === 'unknown') return 'Checking the price history...';
        if (dataState === 'error') return 'The price history status could not be read, so tuning on replay is off until the server answers.';
        if (!store || !store.usable) {
            return 'No usable price history yet. Open Data & costs (the Data chip, top right), then fetch or import SPX and VIX1D history first.';
        }
        const from = $('labTnFrom').value;
        const to = $('labTnTo').value;
        if (from && to && from > to) return 'From must not be after To.';
        return '';
    }

    function showStatus(tone, text) {
        const el = $('labTnStatus');
        if (!el) return;
        el.hidden = !text;
        el.dataset.tone = tone || '';
        el.textContent = text || '';
    }

    function renderControls() {
        if (!$('labTnRun')) return;
        const busy = starting || !!follower;
        const why = busy ? '' : blockedReason();
        const evaluateOn = $('labTnEvaluateOn').value;
        const count = countRuns(getTries(), $('labTnMode').value);
        $('labTnReplayRange').hidden = evaluateOn !== 'replay';
        $('labTnMcRows').hidden = evaluateOn !== 'mc';
        const run = $('labTnRun');
        run.textContent = count > 0 ? 'Run ' + count + (count === 1 ? ' variant' : ' variants') : 'Run';
        run.disabled = busy || !!why;
        $('labTnCancel').disabled = !follower || follower.cancelling;
        $('labTnWhy').textContent = why;
        const root = document.querySelector('.lab-tn');
        if (root) root.dataset.run = follower ? (follower.cancelling ? 'cancelling' : 'running') : (starting ? 'starting' : 'idle');
    }

    function renderFamilyNotice() {
        const el = $('labTnFamilyNotice');
        if (!el) return;
        el.hidden = !(draft.strategy && draft.children && draft.children.length > 0);
    }

    function renderTriesSummary() {
        const el = $('labTnTries');
        if (!el) return;
        const tries = getTries();
        if (!tries.length) {
            el.textContent = 'No values tried yet: use Try... on a rule in the Rules column to add values.';
            return;
        }
        el.textContent = 'Trying: ' + tries.map(t => {
            const info = knobDef(t.knob);
            return (info ? info.label : t.knob) + ' [' + t.values.map(String).join(', ') + ']';
        }).join(' · ');
    }

    function renderJob() {
        if (!$('labTnJob')) return;
        const f = follower;
        $('labTnJob').hidden = !f;
        if (f) {
            const p = Math.max(0, Math.min(100, Math.round((f.progress || 0) * 100)));
            $('labTnJobTitle').textContent = 'Tuning the draft' + (f.cancelling ? ' (cancelling...)' : '');
            $('labTnJobPct').textContent = p + '%';
            $('labTnJobFill').style.width = p + '%';
            $('labTnJobBar').setAttribute('aria-valuenow', String(p));
            $('labTnJobMsg').textContent = f.message || '';
        }
        renderControls();
    }

    function renderStale() {
        const el = $('labTnStale');
        if (!el) return;
        el.hidden = !(result && ctx && ctx.isStale(PAGE_ID));
    }

    // From and To start as the first and last day in the store, until the user types one of them.
    function applyDefaults() {
        if (!store || !store.first) return;
        const from = $('labTnFrom');
        const to = $('labTnTo');
        from.min = to.min = store.first;
        from.max = to.max = store.last;
        if (!touched.from) from.value = store.first;
        if (!touched.to) to.value = store.last;
    }

    function onData(payload) {
        dataState = payload ? 'ok' : 'error';
        if (payload) store = payload.history;
        applyDefaults();
        renderControls();
        if (!follower && !starting) recover();
    }

    function onDraftChanged(d) {
        draft = d;
        pruneOrphanedTries();
        renderFamilyNotice();
        renderControls();
        renderStale();
        updateApplyButtons();
    }

    function paramsFromResult(res) {
        const meta = res.meta || {};
        const evaluateOn = meta.source === 'replay' ? 'replay' : 'mc';
        const vars = res.variants || [];
        const mode = vars.some(v => Object.keys(v.knobs || {}).length > 1) ? 'combine' : 'one_at_a_time';
        const map = {};
        vars.forEach(v => Object.entries(v.knobs || {}).forEach(([k, val]) => {
            if (!map[k]) map[k] = [];
            if (!map[k].some(x => String(x) === String(val))) map[k].push(val);
        }));
        return { evaluate_on: evaluateOn, mode: mode,
                 tries: Object.keys(map).map(k => ({ knob: k, values: map[k] })) };
    }

    function evaluateOnUsed() {
        if (shownParams && shownParams.evaluate_on) return shownParams.evaluate_on;
        if (result && result.meta && result.meta.source === 'replay') return 'replay';
        return result ? 'mc' : 'replay';
    }

    function guardActive() {
        return !!(result && result.holdout && result.holdout.active);
    }

    function isMc() { return evaluateOnUsed() === 'mc'; }

    // ---- the result: banner, notice and heading ----
    function collectNotes() {
        const warnings = [], caveats = [];
        const seenW = new Set(), seenC = new Set();
        const add = (arr, seen, text) => {
            if (typeof text === 'string' && text && !seen.has(text)) { seen.add(text); arr.push(text); }
        };
        (result.variants || []).forEach(v => {
            const rm = v.replay_meta || {};
            (rm.warnings || []).forEach(t => add(warnings, seenW, t));
            (rm.caveats || []).forEach(t => add(caveats, seenC, t));
            const m = v.run_meta || {};
            ['warnings', 'garch_warnings', 'data_warnings', 'config_warnings'].forEach(k => {
                (m[k] || []).forEach(t => add(warnings, seenW, t));
            });
        });
        const meta = result.meta || {};
        (meta.warnings || []).forEach(t => add(warnings, seenW, t));
        (meta.caveats || []).forEach(t => add(caveats, seenC, t));
        return { warnings: warnings, caveats: caveats };
    }

    function renderBanner() {
        const banner = $('labTnBanner');
        const list = $('labTnBannerList');
        list.textContent = '';
        const add = (kind, text) => {
            const li = document.createElement('li');
            li.dataset.kind = kind;
            li.textContent = text;
            list.appendChild(li);
        };
        const notes = collectNotes();
        notes.caveats.forEach(t => add('caveat', t));
        notes.warnings.forEach(t => add('warning', t));
        add('guard', isMc() ? OVERFIT_MC : OVERFIT_REPLAY);
        banner.hidden = !result;
    }

    function renderNotice() {
        const h = result.holdout || {};
        const offText = isMc() ? NOT_HELD_OUT_MC : NOT_HELD_OUT;
        const text = h.notice || (h.active ? '' : offText);
        const el = $('labTnNotice');
        el.hidden = !text;
        el.textContent = text;
    }

    function rangeText(dates) {
        return dates && dates.length ? dates[0] + ' to ' + dates[dates.length - 1] : '';
    }

    function renderSummaryText() {
        const el = $('labTnInfo');
        if (!el) return;
        const h = result.holdout || {};
        const n = (result.variants || []).length;
        if (isMc()) {
            const seeds = h.seeds || [];
            const ranking = h.ranking_seed != null ? h.ranking_seed : seeds[0];
            const held = h.held_out_seeds || [];
            el.textContent = 'Evaluated on Monte Carlo: ' + plural(n, 'variant run') +
                (h.active ? '; ranking seed ' + ranking + ', held-out seed' +
                            (held.length === 1 ? ' ' : 's ') + held.join(', ') + '.' : '; one seed (' + ranking + '), not held out.');
        } else if (h.active) {
            el.textContent = 'Evaluated on Replay: ' + plural(n, 'variant') + '. Tuned span ' +
                plural((h.tuned_dates || []).length, 'day') + ' (' + rangeText(h.tuned_dates) + '); held out ' +
                plural((h.held_out_dates || []).length, 'day') + ' (' + rangeText(h.held_out_dates) + ').';
        } else {
            el.textContent = 'Evaluated on Replay: ' + plural(n, 'variant') + ', not held out.';
        }
    }

    // ---- the results table ----
    function helpSpan(text) {
        const span = document.createElement('span');
        span.className = 'help';
        span.tabIndex = 0;
        span.setAttribute('aria-label', 'Apply to draft explanation');
        span.textContent = '?';
        const tip = document.createElement('span');
        tip.className = 'tooltip';
        tip.setAttribute('role', 'tooltip');
        tip.textContent = text;
        span.appendChild(tip);
        return span;
    }

    function makeVariantCell(name, bestName) {
        const td = document.createElement('td');
        td.dataset.col = 'variant';
        const label = document.createElement('span');
        label.className = 'lab-tn-name';
        label.textContent = name;
        td.appendChild(label);
        if (name === 'baseline' && result.parent_only) {
            const tag = document.createElement('span');
            tag.className = 'lab-tn-tag';
            tag.textContent = 'parent only';
            td.appendChild(document.createTextNode(' '));
            td.appendChild(tag);
        }
        if (name === bestName) {
            const badge = document.createElement('span');
            badge.className = 'lab-tn-best best';
            badge.textContent = 'best';
            td.appendChild(document.createTextNode(' '));
            td.appendChild(badge);
        }
        return td;
    }

    // opts.valueColor: 'sign' (positive good, negative bad), 'neg' (a loss/drawdown magnitude,
    // never green) or 'none'; opts.better: 'higher' or 'lower' - the direction that is better,
    // so the delta is painted green when it moves the right way (more net good; more stops or a
    // larger drawdown bad).
    function numberCell(col, value, fmt, deltaValue, deltaFmt, opts) {
        const o = opts || {};
        const td = document.createElement('td');
        td.dataset.col = col;
        const v = document.createElement('span');
        let vCls = '';
        if (o.valueColor === 'sign') vCls = signClass(value);
        else if (o.valueColor === 'neg') vCls = (value != null && value > 0) ? 'neg' : '';
        v.className = 'v' + (vCls ? ' ' + vCls : '');
        v.textContent = value == null ? '-' : fmt(value);
        td.appendChild(v);
        if (deltaValue != null && Number.isFinite(deltaValue)) {
            const d = document.createElement('span');
            const good = o.better === 'lower' ? -deltaValue : deltaValue;
            const dCls = signClass(good);
            d.className = 'd' + (dCls ? ' ' + dCls : '');
            d.textContent = deltaFmt(deltaValue);
            td.appendChild(d);
        }
        return td;
    }

    function applyCell(name) {
        const td = document.createElement('td');
        td.dataset.col = 'apply';
        if (name !== 'baseline') {
            const btn = document.createElement('button');
            btn.type = 'button';
            btn.className = 'lab-tn-apply';
            btn.dataset.applyVariant = name;
            btn.textContent = 'Apply to draft';
            td.appendChild(btn);
            td.appendChild(helpSpan('Copy this variant\'s values into the selected draft\'s rules. It is a normal draft edit: ' +
                'the results above become stale, and nothing is promoted or armed.'));
        }
        return td;
    }

    // A result may only be applied to the draft (at the same rules) it was run on: switching the
    // draft picker or editing the draft's rules leaves the table visible (stale), never a live
    // Apply button that would write this run's knobs into a different draft.
    function applyBlockedMessage() {
        if (!result) return '';
        if (!draft.strategy) return 'Select a draft first.';
        if (shownDraftName && draft.strategy.name !== shownDraftName) {
            return 'These results are from draft \'' + shownDraftName + '\'; select it again to apply a variant.';
        }
        return 'These results are from an earlier version of this draft\'s rules; select the draft unchanged or run the tune again to apply a variant.';
    }

    function applyAllowed() {
        if (!result || !ctx || typeof ctx.getDraft !== 'function') return false;
        const d = ctx.getDraft();
        if (!d.strategy || !d.hash) return false;
        if (shownDraftName && d.strategy.name !== shownDraftName) return false;
        if (!shownHash || d.hash !== shownHash) return false;
        return true;
    }

    function updateApplyButtons() {
        const ok = applyAllowed();
        document.querySelectorAll('#labTnTable button.lab-tn-apply').forEach(btn => {
            btn.disabled = !ok;
            if (ok) btn.removeAttribute('title'); else btn.title = applyBlockedMessage();
        });
    }

    function buildHead(cols, state) {
        const thead = $('labTnTable').querySelector('thead');
        thead.textContent = '';
        const tr = document.createElement('tr');
        cols.forEach(c => {
            const th = document.createElement('th');
            th.dataset.col = c.key;
            th.textContent = c.label;
            if (c.sortable) {
                th.classList.add('sortable');
                th.dataset.sort = c.key;
                th.tabIndex = 0;
                th.setAttribute('aria-sort', state.key === c.key ? (state.dir > 0 ? 'ascending' : 'descending') : 'none');
            }
            tr.appendChild(th);
        });
        thead.appendChild(tr);
    }

    function compareNullable(a, b, dir) {
        if (a == null && b == null) return 0;
        if (a == null) return 1;
        if (b == null) return -1;
        if (a === b) return 0;
        return (a - b) * dir;
    }

    function replayStats(v) {
        return (guardActive() && v.summary_tuned) ? v.summary_tuned : (v.summary_tuned || v.summary || {});
    }
    function heldStats(v) { return v.summary_held_out || {}; }

    function replayMetric(v, key) {
        const s = replayStats(v);
        if (key === 'tuned_net') return numOrNull(s.total);
        if (key === 'tuned_win') return numOrNull(s.win_rate);
        if (key === 'tuned_stops') return numOrNull(s.stops);
        if (key === 'tuned_dd') return numOrNull(s.max_dd);
        if (key === 'tuned_cvar') return numOrNull(s.cvar5);
        return null;
    }

    function renderReplayTable() {
        const guarded = guardActive();
        const cols = [
            { key: 'variant', label: 'Variant' },
            { key: 'tuned_net', label: guarded ? 'Net (tuned)' : 'Net', sortable: true },
            { key: 'tuned_win', label: guarded ? 'Win rate (tuned)' : 'Win rate', sortable: true },
            { key: 'tuned_stops', label: 'Stops', sortable: true },
            { key: 'tuned_dd', label: 'Max DD', sortable: true },
            { key: 'tuned_cvar', label: 'CVaR 5%', sortable: true },
        ];
        if (guarded) {
            cols.push({ key: 'held_net', label: 'Held-out net' });
            cols.push({ key: 'held_win', label: 'Held-out win rate' });
        }
        cols.push({ key: 'apply', label: 'Apply' });
        buildHead(cols, sort);

        const variants = result.variants || [];
        const baseline = variants.find(v => v.name === 'baseline') || null;
        const others = variants.filter(v => v.name !== 'baseline');
        const key = sort.key;
        const sorted = others.slice().sort((a, b) =>
            compareNullable(replayMetric(a, key), replayMetric(b, key), sort.dir));
        let bestName = null, bestVal = null;
        variants.forEach(v => {
            const n = replayMetric(v, 'tuned_net');
            if (n != null && (bestVal == null || n > bestVal)) { bestVal = n; bestName = v.name; }
        });
        const baseTuned = baseline ? replayStats(baseline) : {};
        const baseHeld = baseline ? heldStats(baseline) : {};
        const rows = (baseline ? [baseline] : []).concat(sorted);
        const tbody = $('labTnTable').querySelector('tbody');
        tbody.textContent = '';
        rows.forEach(v => {
            const tr = document.createElement('tr');
            tr.dataset.variant = v.name;
            if (baseline && v.name === 'baseline') tr.dataset.baseline = '1';
            if (bestName != null && v.name === bestName) tr.dataset.best = '1';
            tr.appendChild(makeVariantCell(v.name, bestName));
            const s = replayStats(v);
            const isBase = baseline && v === baseline;
            const diff = (metric) => {
                if (isBase) return null;
                const a = numOrNull(s[metric]), b = numOrNull(baseTuned[metric]);
                return (a != null && b != null) ? a - b : null;
            };
            tr.appendChild(numberCell('tuned_net', numOrNull(s.total), money, diff('total'), signedMoney,
                { valueColor: 'sign', better: 'higher' }));
            tr.appendChild(numberCell('tuned_win', numOrNull(s.win_rate), pct, diff('win_rate'), pctDelta,
                { valueColor: 'none', better: 'higher' }));
            tr.appendChild(numberCell('tuned_stops', numOrNull(s.stops), intText, diff('stops'), intDelta,
                { valueColor: 'none', better: 'lower' }));
            tr.appendChild(numberCell('tuned_dd', numOrNull(s.max_dd), money, diff('max_dd'), signedMoney,
                { valueColor: 'neg', better: 'lower' }));
            tr.appendChild(numberCell('tuned_cvar', numOrNull(s.cvar5), money, diff('cvar5'), signedMoney,
                { valueColor: 'sign', better: 'higher' }));
            if (guarded) {
                const hs = heldStats(v);
                const hdiff = (metric) => {
                    if (isBase) return null;
                    const a = numOrNull(hs[metric]), b = numOrNull(baseHeld[metric]);
                    return (a != null && b != null) ? a - b : null;
                };
                tr.appendChild(numberCell('held_net', numOrNull(hs.total), money, hdiff('total'), signedMoney,
                    { valueColor: 'sign', better: 'higher' }));
                tr.appendChild(numberCell('held_win', numOrNull(hs.win_rate), pct, hdiff('win_rate'), pctDelta,
                    { valueColor: 'none', better: 'higher' }));
            }
            tr.appendChild(applyCell(v.name));
            tbody.appendChild(tr);
        });
    }

    function mcRows() {
        const byName = new Map();
        (result.variants || []).forEach(p => {
            let g = byName.get(p.name);
            if (!g) { g = { name: p.name, knobs: p.knobs || {}, bySeed: {} }; byName.set(p.name, g); }
            g.bySeed[p.seed] = p;
        });
        return Array.from(byName.values());
    }

    function mcMetric(payload, key) {
        if (!payload) return null;
        const cell = payload.cell || {};
        const stats = cell.stats || {};
        const breakdown = cell.breakdown || {};
        const dd = cell.dd || {};
        if (key === 'mean') return numOrNull(stats.mean);
        if (key === 'win') return numOrNull(stats.win_rate);
        if (key === 'stops') return numOrNull(breakdown.stop);
        if (key === 'dd') return numOrNull(dd.p95);
        if (key === 'cvar') return numOrNull(stats.cvar5);
        return null;
    }

    function renderMcTable() {
        const h = result.holdout || {};
        const meta = result.meta || {};
        const seeds = h.seeds || meta.seeds || [];
        const rankingSeed = h.ranking_seed != null ? h.ranking_seed : seeds[0];
        const heldSeeds = guardActive() ? (h.held_out_seeds || seeds.slice(1)) : [];
        const cols = [
            { key: 'variant', label: 'Variant' },
            { key: 'mean', label: 'Mean (seed ' + rankingSeed + ')', sortable: true },
            { key: 'win', label: 'Win rate (seed ' + rankingSeed + ')', sortable: true },
            { key: 'stops', label: 'Stops (seed ' + rankingSeed + ')', sortable: true },
            { key: 'dd', label: 'Max DD p95 (seed ' + rankingSeed + ')', sortable: true },
            { key: 'cvar', label: 'CVaR 5% (seed ' + rankingSeed + ')', sortable: true },
        ];
        heldSeeds.forEach(seed => {
            cols.push({ key: 'held_mean_' + seed, label: 'Held-out mean (seed ' + seed + ')' });
            cols.push({ key: 'held_win_' + seed, label: 'Held-out win rate (seed ' + seed + ')' });
        });
        cols.push({ key: 'apply', label: 'Apply' });
        buildHead(cols, sort);

        const groups = mcRows();
        const baseline = groups.find(g => g.name === 'baseline') || null;
        const others = groups.filter(g => g.name !== 'baseline');
        const rankOf = (g) => g.bySeed[rankingSeed];
        const sorted = others.slice().sort((a, b) =>
            compareNullable(mcMetric(rankOf(a), sort.key), mcMetric(rankOf(b), sort.key), sort.dir));
        let bestName = null, bestVal = null;
        groups.forEach(g => {
            const n = mcMetric(rankOf(g), 'mean');
            if (n != null && (bestVal == null || n > bestVal)) { bestVal = n; bestName = g.name; }
        });
        const baseRank = baseline ? rankOf(baseline) : null;
        const rows = (baseline ? [baseline] : []).concat(sorted);
        const tbody = $('labTnTable').querySelector('tbody');
        tbody.textContent = '';
        rows.forEach(g => {
            const tr = document.createElement('tr');
            tr.dataset.variant = g.name;
            if (baseline && g.name === 'baseline') tr.dataset.baseline = '1';
            if (bestName != null && g.name === bestName) tr.dataset.best = '1';
            tr.appendChild(makeVariantCell(g.name, bestName));
            const p = rankOf(g);
            const isBase = baseline && g === baseline;
            const diff = (key) => {
                if (isBase) return null;
                const a = mcMetric(p, key), b = mcMetric(baseRank, key);
                return (a != null && b != null) ? a - b : null;
            };
            tr.appendChild(numberCell('mean', mcMetric(p, 'mean'), money, diff('mean'), signedMoney,
                { valueColor: 'sign', better: 'higher' }));
            tr.appendChild(numberCell('win', mcMetric(p, 'win'), pct, diff('win'), pctDelta,
                { valueColor: 'none', better: 'higher' }));
            tr.appendChild(numberCell('stops', mcMetric(p, 'stops'), intText, diff('stops'), intDelta,
                { valueColor: 'none', better: 'lower' }));
            tr.appendChild(numberCell('dd', mcMetric(p, 'dd'), money, diff('dd'), signedMoney,
                { valueColor: 'neg', better: 'lower' }));
            tr.appendChild(numberCell('cvar', mcMetric(p, 'cvar'), money, diff('cvar'), signedMoney,
                { valueColor: 'sign', better: 'higher' }));
            heldSeeds.forEach(seed => {
                const hp = g.bySeed[seed];
                const baseHp = baseline ? baseline.bySeed[seed] : null;
                const mean = mcMetric(hp, 'mean');
                const baseMean = mcMetric(baseHp, 'mean');
                tr.appendChild(numberCell('held_mean_' + seed, mean, money,
                    isBase || mean == null || baseMean == null ? null : mean - baseMean, signedMoney,
                    { valueColor: 'sign', better: 'higher' }));
                const win = mcMetric(hp, 'win');
                const baseWin = mcMetric(baseHp, 'win');
                tr.appendChild(numberCell('held_win_' + seed, win, pct,
                    isBase || win == null || baseWin == null ? null : win - baseWin, pctDelta,
                    { valueColor: 'none', better: 'higher' }));
            });
            tr.appendChild(applyCell(g.name));
            tbody.appendChild(tr);
        });
    }

    function renderTable() {
        if (!result) return;
        const kind = isMc() ? 'mc' : 'replay';
        if (!sort || sort.job !== shownJob || sort.kind !== kind) {
            sort = { job: shownJob, kind: kind, key: kind === 'mc' ? 'mean' : 'tuned_net', dir: -1 };
        }
        if (kind === 'mc') renderMcTable(); else renderReplayTable();
        updateApplyButtons();
    }

    function toggleSort(key) {
        if (!sort || sort.kind !== (isMc() ? 'mc' : 'replay')) return;
        if (sort.key === key) sort.dir = -sort.dir;
        else { sort.key = key; sort.dir = -1; }
        renderTable();
    }

    function onTableClick(e) {
        const applyBtn = e.target.closest('button.lab-tn-apply');
        if (applyBtn) { applyVariant(applyBtn.dataset.applyVariant); return; }
        const th = e.target.closest('th[data-sort]');
        if (th) toggleSort(th.dataset.sort);
    }

    function onTableKey(e) {
        if (e.key !== 'Enter' && e.key !== ' ') return;
        const th = e.target.closest('th[data-sort]');
        if (th) { e.preventDefault(); toggleSort(th.dataset.sort); }
    }

    // ---- curve view ----
    function curvePoints() {
        if (!result) return null;
        const mode = (shownParams && shownParams.mode) ||
            ((result.variants || []).some(v => Object.keys(v.knobs || {}).length > 1) ? 'combine' : 'one_at_a_time');
        if (mode !== 'one_at_a_time') return null;
        const variants = result.variants || [];
        if (isMc()) {
            const grouped = mcRows();
            const knobVals = new Map();
            grouped.forEach(g => {
                if (g.name === 'baseline') return;
                const keys = Object.keys(g.knobs || {});
                if (keys.length !== 1) return;
                const k = keys[0];
                if (!knobVals.has(k)) knobVals.set(k, []);
                const val = g.knobs[k];
                if (!knobVals.get(k).some(x => String(x) === String(val))) knobVals.get(k).push(val);
            });
            const big = Array.from(knobVals.entries()).filter(([, vals]) => vals.length >= 3);
            if (big.length !== 1) return null;
            const knob = big[0][0];
            const h = result.holdout || {};
            const allSeeds = h.seeds || (result.meta && result.meta.seeds) || [];
            const ranking = h.ranking_seed != null ? h.ranking_seed : allSeeds[0];
            const held = guardActive() ? (h.held_out_seeds || allSeeds.slice(1)) : [];
            const byVal = new Map();
            grouped.forEach(g => {
                if (g.name === 'baseline') return;
                const keys = Object.keys(g.knobs || {});
                if (keys.length === 1 && keys[0] === knob) byVal.set(String(g.knobs[knob]), g);
            });
            const values = orderedValues(knob, big[0][1], byVal);
            const tuned = values.map(v => {
                const g = byVal.get(String(v));
                return mcMetric(g && g.bySeed[ranking], 'mean');
            });
            const meanHeld = values.map(v => {
                const g = byVal.get(String(v));
                if (!g || !held.length) return null;
                const xs = held.map(seed => mcMetric(g.bySeed[seed], 'mean')).filter(x => x != null);
                return xs.length ? xs.reduce((a, b) => a + b, 0) / xs.length : null;
            });
            return { knob: knob, evaluate: 'mc', values: values, x: xAxis(knob, values),
                     tuned: tuned, held: meanHeld, hasHeld: held.length > 0,
                     heldNames: held.map(s => 'seed ' + s).join(', ') };
        }

        const knobVals = new Map();
        variants.forEach(v => {
            if (v.name === 'baseline') return;
            const keys = Object.keys(v.knobs || {});
            if (keys.length !== 1) return;
            const k = keys[0];
            if (!knobVals.has(k)) knobVals.set(k, []);
            const val = v.knobs[k];
            if (!knobVals.get(k).some(x => String(x) === String(val))) knobVals.get(k).push(val);
        });
        const big = Array.from(knobVals.entries()).filter(([, vals]) => vals.length >= 3);
        if (big.length !== 1) return null;
        const knob = big[0][0];
        const byVal = new Map();
        variants.forEach(v => {
            if (v.name === 'baseline') return;
            const keys = Object.keys(v.knobs || {});
            if (keys.length === 1 && keys[0] === knob) byVal.set(String(v.knobs[knob]), v);
        });
        const values = orderedValues(knob, big[0][1], byVal);
        const tuned = values.map(v => numOrNull(replayStats(byVal.get(String(v)) || {}).total));
        const held = guardActive() ? values.map(v => numOrNull(heldStats(byVal.get(String(v)) || {}).total)) : [];
        return { knob: knob, evaluate: 'replay', values: values, x: xAxis(knob, values),
                 tuned: tuned, held: held, hasHeld: guardActive() };
    }

    function orderedValues(knob, seenValues, byVal) {
        const tried = (shownParams && shownParams.tries || []).find(t => t.knob === knob);
        let values;
        if (tried && tried.values.length) {
            values = tried.values.filter(v => byVal.has(String(v)));
        } else {
            values = seenValues.slice();
        }
        const info = knobDef(knob);
        if (info && info.kind === 'number') values.sort((a, b) => Number(a) - Number(b));
        else if (info && info.kind === 'time') values.sort((a, b) => String(a).localeCompare(String(b)));
        return values;
    }

    function xAxis(knob, values) {
        const info = knobDef(knob);
        return info && info.kind === 'number' ? values.map(Number) : values.map(String);
    }

    function drawCurve() {
        const gd = $('labTnCurve');
        const block = $('labTnCurveBlock');
        if (!result || !gd || !block) return;
        const plan = curvePoints();
        if (!plan) { block.hidden = true; drawPending = false; return; }
        block.hidden = false;
        const info = knobDef(plan.knob);
        $('labTnCurveTitle').textContent = info ? info.label : plan.knob;
        if (typeof Plotly === 'undefined') {
            gd.textContent = CHART_MISSING;
            return;
        }
        if (!gd.clientWidth) { drawPending = true; return; }
        drawPending = false;
        const c = themeColors();
        const traces = [];
        if (plan.evaluate === 'mc') {
            const h = result.holdout || {};
            const ranking = h.ranking_seed != null ? h.ranking_seed :
                ((h.seeds || (result.meta && result.meta.seeds) || [])[0]);
            traces.push({ type: 'scatter', mode: 'lines+markers', x: plan.x, y: plan.tuned,
                name: 'Ranking seed' + (ranking != null ? ' (' + ranking + ')' : ''),
                line: { color: c.info, width: 2 }, hovertemplate: '%{x}<br>%{y:$,.0f}<extra></extra>' });
            if (plan.hasHeld) traces.push({ type: 'scatter', mode: 'lines+markers', x: plan.x, y: plan.held,
                name: 'Held-out ' + plan.heldNames,
                line: { color: c.accent, width: 2, dash: 'dot' }, hovertemplate: '%{x}<br>%{y:$,.0f}<extra></extra>' });
        } else {
            traces.push({ type: 'scatter', mode: 'lines+markers', x: plan.x, y: plan.tuned, name: 'Tuned',
                line: { color: c.info, width: 2 }, hovertemplate: '%{x}<br>%{y:$,.0f}<extra></extra>' });
            if (plan.hasHeld) traces.push({ type: 'scatter', mode: 'lines+markers', x: plan.x, y: plan.held,
                name: 'Held out', line: { color: c.accent, width: 2 },
                hovertemplate: '%{x}<br>%{y:$,.0f}<extra></extra>' });
        }
        const numeric = info && info.kind === 'number';
        const layout = {
            margin: { l: 64, r: 20, t: 10, b: 56 },
            paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)',
            font: { color: c.text, size: 11 }, showlegend: true,
            legend: { orientation: 'h', y: -0.22, x: 0.5, xanchor: 'center', font: { size: 10, color: c.text } },
            xaxis: { title: { text: plan.knob, font: { size: 11, color: c.textMuted } },
                     type: numeric ? 'linear' : 'category', gridcolor: c.border, linecolor: c.border },
            yaxis: { title: { text: plan.evaluate === 'mc' ? 'Mean PnL ($)' : 'Net ($)',
                              font: { size: 11, color: c.textMuted } },
                     gridcolor: c.border, zeroline: true, zerolinecolor: c.borderStrong,
                     tickprefix: '$', tickformat: ',.0f' },
        };
        Plotly.react(gd, traces, layout, { responsive: true, displayModeBar: false });
        gd.setAttribute('aria-label', 'Curve of ' + plan.knob + ' over ' + plural(plan.values.length, 'value') +
            (plan.hasHeld ? ', with the held-out span as a separate series.' : '.'));
    }

    function onChartResize() {
        if (!result) return;
        const gd = $('labTnCurve');
        if (!gd) return;
        if (drawPending) drawCurve();
        else if (typeof Plotly !== 'undefined' && gd.data && gd.clientWidth) Plotly.Plots.resize(gd);
    }

    function renderResult() {
        const has = !!result;
        $('labTnEmpty').hidden = has;
        $('labTnResults').hidden = !has;
        if (!has) return;
        const h = result.holdout || {};
        $('labTnResults').dataset.job = shownJob;
        $('labTnResults').dataset.heldout = h.active ? '1' : '0';
        $('labTnResults').dataset.evaluate = evaluateOnUsed();
        renderBanner();
        renderNotice();
        renderSummaryText();
        drawCurve();
        renderTable();
        renderStale();
    }

    // ---- Apply to draft ----
    async function applyVariant(name) {
        if (!result || !ctx || !ctx.getDraft) return;
        if (!applyAllowed()) { showStatus('err', applyBlockedMessage()); return; }
        const variant = (result.variants || []).find(v => v.name === name);
        if (!variant) return;
        const d = ctx.getDraft();
        const updated = applyKnobs(clone(d.strategy), variant.knobs || {});
        try {
            await ctx.saveDraft(updated);
            showStatus('ok', 'Applied ' + name + ' to the draft. It is a normal draft edit: the results above are now stale. Nothing was promoted.');
            renderStale();
            updateApplyButtons();
        } catch (e) {
            showStatus('err', e.message);
        }
    }

    // A failed/cancelled/lost run leaves the old result on screen: markRun must go back to the hash
    // that old result answers to, so its stale banner stays truthful.
    function restoreShownMark() {
        if (!ctx) return;
        ctx.markRun(PAGE_ID, result ? shownHash : null);
        renderStale();
    }

    // ---- running and following a job ----
    function track(info, runInfo) {
        follower = LabJobs.follow(info, {
            onUpdate: renderJob,
            onEnd: (f, status, res) => ended(f, status, res, runInfo),
            onLost: (f, text) => {
                follower = null;
                showStatus('err', text);
                restoreShownMark();
                renderJob();
            },
        });
        renderJob();
    }

    async function fetchRun(jobId) {
        try { return await LabJobs.api('/runs/' + encodeURIComponent(jobId)); } catch (e) { return null; }
    }

    function hashOfRun(runInfo, rec) {
        if (runInfo) return runInfo.hash;
        return (rec && sameRules(rec.params, draft)) ? draft.hash : ((rec && rec.strategy_hash) || UNKNOWN_RULES);
    }

    async function ended(f, status, res, runInfo) {
        if (status.state === 'done') {
            if (res) {
                const rec = runInfo ? null : await fetchRun(f.id);
                const hash = hashOfRun(runInfo, rec);
                const params = (runInfo && runInfo.params) || (rec && rec.params) || paramsFromResult(res);
                follower = null;
                result = res;
                shownJob = f.id;
                shownParams = params;
                shownHash = hash;
                shownDraftName = (params && params.strategy && params.strategy.name)
                    || (draft.strategy && draft.strategy.name) || '';
                sort = null;
                if (ctx) ctx.markRun(PAGE_ID, hash);
                renderResult();
                const h = res.holdout || {};
                const n = (res.variants || []).length;
                if (h.active) {
                    if (evaluateOnUsed() === 'replay') {
                        const tuned = (h.tuned_dates || []).length, held = (h.held_out_dates || []).length;
                        showStatus('ok', 'Tune finished: ' + plural(n, 'variant') + ' on ' + plural(tuned + held, 'day') +
                            ' (' + tuned + ' tuned, ' + held + ' held out).');
                    } else {
                        showStatus('ok', 'Tune finished: ' + plural(n, 'variant') + '; ranking seed ' + h.ranking_seed +
                            ', held out on seed(s) ' + (h.held_out_seeds || []).join(', ') + '.');
                    }
                } else {
                    showStatus('ok', 'Tune finished: ' + plural(n, 'variant') + ' (not held out).');
                }
            } else {
                follower = null;
                showStatus('err', 'The tune finished, but its result could not be read. Run it again.');
                restoreShownMark();
            }
        } else if (status.state === 'cancelled') {
            follower = null;
            showStatus('note', result ? 'Cancelled. The numbers below are from the earlier run.' : 'Cancelled. Nothing was saved.');
            restoreShownMark();
        } else {
            follower = null;
            showStatus('err', status.message || 'The tune failed.');
            restoreShownMark();
        }
        renderJob();
    }

    async function run() {
        if (starting || follower || blockedReason()) return;
        const d = draft;                       // what this run uses, whatever happens to the draft meanwhile
        const params = buildParams(d);
        starting = true;
        showStatus('', '');
        renderControls();
        try {
            const started = await LabJobs.start('tune', params);
            if (ctx) ctx.markRun(PAGE_ID, d.hash);
            track({ job_id: started.job_id, kind: 'tune', state: 'queued' }, { hash: d.hash, params: params });
        } catch (e) {
            showStatus('err', e.message);
        } finally {
            starting = false;
            renderControls();
        }
    }

    function cancel() {
        if (!follower) return;
        follower.cancel().catch(e => showStatus('err', e.message));
    }

    async function recover() {
        if (follower || starting) return;
        let active = null;
        try { active = await LabJobs.active(); } catch (e) { return; }
        if (follower || starting || !active || active.kind !== 'tune') return;
        showStatus('', '');
        track(active, null);
    }

    // A saved tune (GET /api/lab/runs/{id}): show it as if it had just finished. The page must be open first.
    function showRun(record) {
        if (!record || !record.result || !ctx) return;
        const params = record.params && typeof record.params === 'object' ? record.params : {};
        const hash = sameRules(params, draft) ? draft.hash : (record.strategy_hash || UNKNOWN_RULES);
        result = record.result;
        shownJob = record.run_id || '';
        shownParams = params;
        shownHash = hash;
        shownDraftName = (params.strategy && params.strategy.name)
            || (draft.strategy && draft.strategy.name) || '';
        sort = null;
        ctx.markRun(PAGE_ID, hash);
        showStatus('', '');
        renderResult();
    }

    // ---- wiring ----
    function wire() {
        $('labTnRun').addEventListener('click', run);
        $('labTnCancel').addEventListener('click', cancel);
        $('labTnFrom').addEventListener('input', () => { touched.from = true; renderControls(); });
        $('labTnTo').addEventListener('input', () => { touched.to = true; renderControls(); });
        $('labTnEvaluateOn').addEventListener('change', renderControls);
        $('labTnMode').addEventListener('change', renderControls);
        $('labTnAllDays').addEventListener('change', renderControls);
        $('labTnMcSource').addEventListener('change', renderControls);
        $('labTnMcCsv').addEventListener('input', renderControls);
        $('labTnMcPaths').addEventListener('input', renderControls);
        $('labTnMcSeed').addEventListener('input', renderControls);
        $('labTnTable').addEventListener('click', onTableClick);
        $('labTnTable').addEventListener('keydown', onTableKey);
        window.addEventListener('themechange', () => { if (result) drawCurve(); });
        if (typeof ResizeObserver === 'function') new ResizeObserver(onChartResize).observe($('labTnCurve'));
    }

    StrategyLab.registerPage({
        id: PAGE_ID,
        label: 'Tune',
        mount(container, shell) {
            ctx = shell;
            const src = $('labTunePage');
            while (src.firstChild) container.appendChild(src.firstChild);
            wire();
            if (typeof LabData !== 'undefined') LabData.onData(onData);
            renderTriesSummary();
            renderFamilyNotice();
            renderJob();
            renderStale();
            recover();
        },
        onDraftChanged: onDraftChanged,
    });

    window.LabTune = {
        KNOB_ORDER: KNOB_ORDER.slice(),
        knobsFor: knobsFor,
        knobInfo: (knob) => {
            const info = knobDef(knob);
            if (!info) return null;
            return { kind: info.kind, label: info.label, options: info.options ? info.options.slice() : undefined };
        },
        getKnobValues: getKnobValues,
        setKnobValues: setKnobValues,
        addKnobValues: addKnobValues,
        removeKnobValue: removeKnobValue,
        parseValues: parseValues,
        getTries: getTries,
        countRuns: countRuns,
        onTriesChange: onTriesChange,
        applyKnobs: applyKnobs,
        showRun: showRun,
    };
})();
