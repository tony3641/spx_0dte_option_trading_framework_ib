// Strategy Lab "Replay" page: re-runs the selected draft on the real days in the price history (the `replay` job
// kind) and shows the result: tiles, an equity curve with the held-out span shaded, the tuned and held-out spans, results
// by year and by VIX1D level, one row per day, and a CSV download; for a strategy with waves also the per-wave table
// (all replayed days) and the waves each day traded. Classic script; needs lab.js, lab-jobs.js, lab-mc.js (the
// per-wave table) and lab-data.js loaded first. The markup lives in index.html (#labReplayPage) and is moved into the Lab's page area the
// first time the page opens.
//
//   LabReplay.showRun(record)  -> show a saved run ({run_id, params, strategy_hash, result}, GET /api/lab/runs/{id}),
//                                 for the Recent runs menu. The page must be open (mounted) first.
//
// The warnings and the caveat come with every result and are shown in a banner above the numbers that has no close
// control and no way to hide it. Nothing here places an order or touches IB: the job only reads the price store.
(function () {
    'use strict';
    const $ = (id) => document.getElementById(id);
    const PAGE_ID = 'replay';

    // The hold-out guard's own caveat (the server sends the engine's warnings and caveats; this one belongs to the page).
    const GUARD_CAVEAT = 'The hold-out reduces over-tuning; it does not remove it. Keeping the last quarter of the days ' +
        'apart lowers the risk of fitting noise but cannot rule it out, and replay stop results are optimistic in both spans.';
    const NOT_HELD_OUT = 'Hold-out is off for this run: every replayed day counts as tuned, so these numbers are not held out.';
    const SKIP_TEXT = {
        run_days: 'not a run day (the strategy\'s schedule)',
        half_day: 'half day (the strategy skips short days)',
        fomc: 'FOMC day (the strategy skips it)',
        nfp: 'NFP day (the strategy skips it)',
        excluded: 'excluded: too little price data',
    };
    const REGIME_TEXT = { '<12': 'Below 12', '12-18': '12 to 18', '18-25': '18 to 25', '>=25': '25 and above' };
    const REGIME_ORDER = ['<12', '12-18', '18-25', '>=25'];
    const CSV_COLUMNS = ['date', 'traded', 'skip_reason', 'entry_time', 'short', 'long', 'width', 'qty', 'fill_credit',
        'exit_reason', 'exit_time', 'exit_debit', 'gross', 'commission', 'net', 'source', 'vix1d_entry'];

    let ctx = null;                       // the shell's page API (getDraft, markRun, isStale, ...)
    let draft = { strategy: null, children: [], hash: null };
    let store = null;                     // the history block of the last GET /api/lab/data answer
    let dataState = 'unknown';            // unknown | ok | error
    let touched = { from: false, to: false };
    let follower = null;                  // the LabJobs follower of the running replay
    let starting = false;                 // the start request is in flight
    let result = null;                    // the replay payload on screen
    let shownJob = '';                    // the job (run) id of that payload
    let drawPending = false;              // the chart could not be drawn (hidden) and is drawn when it shows

    // ---- small helpers ----
    function plural(n, one, many) { return n + ' ' + (n === 1 ? one : (many || one + 's')); }
    function clone(o) { return JSON.parse(JSON.stringify(o)); }
    function words(text) { return String(text == null ? '' : text).replace(/_/g, ' '); }

    function money(v) {
        if (v == null || Number.isNaN(v)) return '-';
        const r = Math.round(v);
        return (r < 0 ? '-' : '') + '$' + Math.abs(r).toLocaleString('en-US');
    }
    function pct(v) { return v == null || Number.isNaN(v) ? '-' : (v * 100).toFixed(1) + '%'; }
    function num(v) { return v == null ? '-' : String(v); }
    function level(v) { return v == null ? '-' : (Number.isInteger(v) ? String(v) : v.toFixed(2)); }
    function signClass(v) { return v > 0 ? 'pos' : (v < 0 ? 'neg' : ''); }

    function addRow(tbody, cells, attrs, cls) {
        const tr = document.createElement('tr');
        if (cls) tr.className = cls;
        Object.keys(attrs || {}).forEach(k => { tr.dataset[k] = attrs[k]; });
        cells.forEach(c => {
            const cell = (c !== null && typeof c === 'object') ? c : { text: c };
            const td = document.createElement('td');
            td.textContent = cell.text == null ? '' : String(cell.text);
            if (cell.cls) td.className = cell.cls;
            tr.appendChild(td);
        });
        tbody.appendChild(tr);
        return tr;
    }

    // ---- the draft and what a run sends ----
    // Rules only: arming state is not part of what a replay uses (the same rule as the server's rules hash).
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
    // Did this run use the rules the draft has now? A run that left the children out only depends on the parent.
    function sameRules(params, d) {
        if (!d.strategy || !params || !params.strategy) return false;
        if (rulesKey(params.strategy) !== rulesKey(d.strategy)) return false;
        if (!params.with_children) return true;
        const a = (params.children || []).map(rulesKey).sort();
        const b = d.children.map(rulesKey).sort();
        return a.length === b.length && a.every((k, i) => k === b[i]);
    }

    // With children is on only when the draft has children and the box is ticked; with it off the children list is
    // empty, so the saved run's hash covers exactly the rules that were replayed.
    function buildParams(d) {
        const withChildren = d.children.length > 0 && $('labRpChildren').checked;
        const params = {
            strategy: d.strategy,
            children: withChildren ? d.children : [],
            with_children: withChildren,
            price_source: 'auto',
            holdout: !$('labRpAllDays').checked,
        };
        const from = $('labRpFrom').value;
        const to = $('labRpTo').value;
        if (from) params.from = from;
        if (to) params.to = to;
        return params;
    }

    // ---- status and controls ----
    function blockedReason() {
        if (!draft.strategy) return 'Select or create a draft first (top left): there is nothing to replay yet.';
        // A child's entries depend on its parent: the replay command and tune refuse a child named on its own, and so does
        // the replay job (in the same words), so Run is off here with that reason.
        const parent = draft.strategy.parent_name;
        if (parent) {
            return '\'' + draft.strategy.name + '\' is a child of \'' + parent + '\'; replay its parent, which runs the whole ' +
                'family. Select or create \'' + parent + '\' (top left).';
        }
        if (dataState === 'unknown') return 'Checking the price history...';
        if (dataState === 'error') return 'The price history status could not be read, so replay is off until the server answers.';
        if (!store || !store.usable) {
            return 'No usable price history yet. Open Data & costs (the Data chip, top right), then fetch or import SPX and VIX1D history first.';
        }
        const from = $('labRpFrom').value;
        const to = $('labRpTo').value;
        if (from && to && from > to) return 'From must not be after To.';
        return '';
    }

    function showStatus(tone, text) {
        const el = $('labRpStatus');
        el.hidden = !text;
        el.dataset.tone = tone || '';
        el.textContent = text || '';
    }

    function renderControls() {
        const busy = starting || !!follower;
        const why = busy ? '' : blockedReason();
        $('labRpRun').disabled = busy || !!why;
        $('labRpCancel').disabled = !follower || follower.cancelling;
        $('labRpWhy').textContent = why;
        $('labRpChildrenRow').hidden = draft.children.length === 0;
        const root = document.querySelector('.lab-rp');
        if (root) root.dataset.run = follower ? (follower.cancelling ? 'cancelling' : 'running') : (starting ? 'starting' : 'idle');
    }

    function renderJob() {
        const f = follower;
        $('labRpJob').hidden = !f;
        if (f) {
            const p = Math.max(0, Math.min(100, Math.round((f.progress || 0) * 100)));
            $('labRpJobTitle').textContent = 'Replaying the draft' + (f.cancelling ? ' (cancelling...)' : '');
            $('labRpJobPct').textContent = p + '%';
            $('labRpJobFill').style.width = p + '%';
            $('labRpJobBar').setAttribute('aria-valuenow', String(p));
            $('labRpJobMsg').textContent = f.message || '';
        }
        renderControls();
    }

    function renderStale() {
        $('labRpStale').hidden = !(result && ctx && ctx.isStale(PAGE_ID));
    }

    // From and To start as the first and last day in the store, until the user types one of them.
    function applyDefaults() {
        if (!store || !store.first) return;
        const from = $('labRpFrom');
        const to = $('labRpTo');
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
        if (!follower && !starting) recover();        // a replay started elsewhere (another window, before a reload)
    }

    function onDraftChanged(d) {
        draft = d;
        renderControls();
        renderStale();
    }

    // ---- the result ----
    function spanOfDate() {
        const h = (result && result.holdout) || {};
        const map = {};
        (h.tuned_dates || []).forEach(d => { map[d] = h.active ? 'tuned' : 'all'; });
        (h.held_out_dates || []).forEach(d => { map[d] = 'held_out'; });
        return map;
    }

    function renderBanner() {
        const banner = $('labRpBanner');
        const list = $('labRpBannerList');
        list.textContent = '';
        const add = (kind, text) => {
            const li = document.createElement('li');
            li.dataset.kind = kind;
            li.textContent = text;
            list.appendChild(li);
        };
        (result.caveats || []).forEach(t => add('caveat', t));
        (result.warnings || []).forEach(t => add('warning', t));
        if (result.holdout && result.holdout.active) add('guard', GUARD_CAVEAT);
        banner.hidden = !result;
    }

    function renderMix() {
        const ps = result.price_sources || {};
        const d = ps.days || {};
        const b = ps.bars || {};
        const n = (v) => Number(v || 0);
        $('labRpMix').textContent = 'Price source: ' + plural(n(d.model), 'day') + ' priced by the model, ' +
            plural(n(d.recorded), 'day') + ' from recorded option chains (' + n(b.model).toLocaleString('en-US') +
            ' model bars, ' + n(b.recorded).toLocaleString('en-US') + ' recorded bars).';
    }

    function renderNotice() {
        const h = result.holdout || {};
        const text = h.notice || (h.active ? '' : NOT_HELD_OUT);
        const el = $('labRpNotice');
        el.hidden = !text;
        el.textContent = text;
    }

    function setTile(name, value, sub, sign) {
        const tile = document.querySelector('.lab-rp-tile[data-tile="' + name + '"]');
        const v = tile.querySelector('.v');
        v.textContent = value;
        v.className = 'v' + (sign ? ' ' + signClass(sign) : '');
        tile.querySelector('.s').textContent = sub || '';
    }

    function renderTiles() {
        const s = result.summary_all || {};
        const worst = (s.worst_days || [])[0];
        setTile('net', money(s.total), 'whole run', s.total);
        setTile('win_rate', pct(s.win_rate), 'of traded days');
        setTile('max_dd', money(s.max_dd), 'peak to trough');
        setTile('stops', num(s.stops), 'stop-loss exits');
        setTile('worst_day', worst ? money(worst.net) : '-',
                worst ? worst.date + (worst.exit_reason ? ' (' + words(worst.exit_reason) + ')' : '') : '', worst && worst.net);
        setTile('cvar5', money(s.cvar5), 'average of the worst 5%', s.cvar5);
        // summary_all counts the replayed days only; the tile's denominator is every session
        // in the day table, so a schedule-skipped or excluded day still shows as skipped.
        const dayRows = Array.isArray(result.days) ? result.days : null;
        const totalDays = dayRows ? dayRows.length : (s.days == null ? null : s.days);
        const skipped = totalDays == null ? 0 : Math.max(0, totalDays - (s.traded || 0));
        setTile('days', (s.traded == null ? '-' : s.traded) + ' of ' + (totalDays == null ? '-' : totalDays),
                skipped ? plural(skipped, 'day') + ' skipped' : 'no day skipped');
    }

    function rangeText(dates) {
        return dates.length ? dates[0] + ' to ' + dates[dates.length - 1] : '';
    }

    function renderSpans() {
        const h = result.holdout || {};
        const block = $('labRpSpansBlock');
        block.hidden = !h.active;
        const body = $('labRpSpans').querySelector('tbody');
        body.textContent = '';
        if (!h.active) return;
        const rows = [
            ['tuned', 'Tuned span (' + rangeText(h.tuned_dates || []) + ')', result.summary_tuned],
            ['held_out', 'Held out (' + rangeText(h.held_out_dates || []) + ')', result.summary_held_out],
            ['all', 'All replayed days', result.summary_all],
        ];
        rows.forEach(([key, label, s]) => {
            s = s || {};
            addRow(body, [label, num(s.traded), { text: money(s.total), cls: signClass(s.total) }, pct(s.win_rate),
                          money(s.max_dd), num(s.stops), money(s.cvar5)], { span: key });
        });
    }

    function renderYears() {
        const body = $('labRpYears').querySelector('tbody');
        body.textContent = '';
        const years = (result.summary_all || {}).by_year || {};
        Object.keys(years).sort().forEach(y => {
            const r = years[y];
            addRow(body, [y, num(r.trades), { text: money(r.net), cls: signClass(r.net) }, pct(r.win_rate)], { year: y });
        });
    }

    function renderRegimes() {
        const body = $('labRpRegimes').querySelector('tbody');
        body.textContent = '';
        const regimes = (result.summary_all || {}).by_regime || {};
        const keys = REGIME_ORDER.filter(k => k in regimes).concat(Object.keys(regimes).filter(k => !REGIME_ORDER.includes(k)));
        keys.forEach(k => {
            const r = regimes[k];
            addRow(body, [REGIME_TEXT[k] || k, num(r.trades), { text: money(r.net), cls: signClass(r.net) }, pct(r.win_rate)],
                   { regime: k });
        });
    }

    // The per-wave table of all replayed days (result.waves), shown only for a strategy with waves.
    function hasWaves() { return !!(result && Array.isArray(result.waves) && result.waves.length); }

    function renderWaves() {
        const shown = typeof LabWaveTable !== 'undefined' && LabWaveTable.fill($('labRpWaves'), result.waves);
        $('labRpWavesBlock').hidden = !shown;
    }

    function renderDays() {
        const table = $('labRpDays');
        const body = table.querySelector('tbody');
        body.textContent = '';
        const days = result.days || [];
        const spans = spanOfDate();
        const waves = hasWaves();
        table.dataset.waves = waves ? 'on' : 'off';      // the Waves column shows only for a strategy with waves
        const frag = document.createDocumentFragment();
        days.forEach(d => {
            const skip = d.skip_reason || '';
            const span = spans[d.date] || '';
            const exit = d.exit_reason ? words(d.exit_reason) + (d.exit_time ? ' ' + d.exit_time : '') : '';
            addRow(frag, [
                d.date,
                d.traded ? 'Traded' : (SKIP_TEXT[skip] || (skip ? words(skip) : 'No trade')),
                d.entry_time || '',
                d.short != null ? level(d.short) + ' / ' + level(d.long) : '',
                d.qty == null ? '' : d.qty,
                d.fill_credit == null ? '' : Number(d.fill_credit).toFixed(2),
                exit,
                d.traded ? { text: money(d.net), cls: signClass(d.net) } : '',
                d.source || '-',
                span === 'held_out' ? 'held out' : (span === 'tuned' ? 'tuned' : ''),
                { text: waves ? (d.waves_traded || '') : '', cls: 'lab-rp-wavecol' },
            ], { date: d.date, skip: skip }, span === 'held_out' ? 'held' : (skip ? 'skipped' : ''));
        });
        body.appendChild(frag);
        const traded = days.filter(d => d.traded).length;
        $('labRpDayCount').textContent = '(' + plural(days.length, 'day') + ', ' + traded + ' traded)';
    }

    // ---- the equity curve ----
    function chartNote() {
        const h = (result && result.holdout) || {};
        const note = $('labRpSpanNote');
        const held = h.active ? (h.held_out_dates || []) : [];
        note.hidden = held.length === 0;
        note.textContent = held.length
            ? 'Held out (shaded): the last ' + plural(held.length, 'replayed day') + ', ' + rangeText(held) + '.'
            : '';
    }

    function drawChart() {
        const gd = $('labRpChart');
        if (!result || !gd) return;
        chartNote();
        if (typeof Plotly === 'undefined') {
            gd.textContent = 'The chart library did not load. The tables hold the same numbers.';
            return;
        }
        if (!gd.clientWidth) { drawPending = true; return; }       // hidden: drawn when it shows (resize observer)
        drawPending = false;
        const c = themeColors();
        const days = result.days || [];
        let run = 0;
        const x = days.map(d => d.date);
        const y = days.map(d => (run += (d.net || 0)));
        const h = result.holdout || {};
        const held = h.active ? (h.held_out_dates || []) : [];
        const tuned = h.tuned_dates || [];
        const shapes = [];
        const notes = [];
        if (held.length) {
            // From the end of the tuned span, so the first held-out day's move is inside the band.
            const from = tuned.length ? tuned[tuned.length - 1] : held[0];
            shapes.push({ type: 'rect', xref: 'x', yref: 'paper', x0: from, x1: held[held.length - 1], y0: 0, y1: 1,
                          fillcolor: c.accentBg, line: { width: 0 }, layer: 'below' });
            notes.push({ xref: 'x', yref: 'paper', x: held[0], y: 1, xanchor: 'left', yanchor: 'top',
                         text: 'Held out', showarrow: false, font: { size: 11, color: c.accent } });
        }
        Plotly.react(gd, [{
            type: 'scatter', mode: 'lines', x: x, y: y, name: 'Cumulative net',
            line: { color: c.info, width: 2 }, hovertemplate: '%{x}<br>%{y:$,.0f}<extra></extra>',
        }], {
            margin: { l: 64, r: 20, t: 10, b: 40 },
            paper_bgcolor: 'rgba(0,0,0,0)', plot_bgcolor: 'rgba(0,0,0,0)',
            font: { color: c.text, size: 11 }, showlegend: false,
            xaxis: { type: 'date', gridcolor: c.border, linecolor: c.border },
            yaxis: { title: { text: 'Cumulative net ($)', font: { size: 11, color: c.textMuted } }, gridcolor: c.border,
                     zeroline: true, zerolinecolor: c.borderStrong, tickprefix: '$', tickformat: ',.0f' },
            shapes: shapes, annotations: notes,
        }, { responsive: true, displayModeBar: false });
        gd.setAttribute('aria-label', 'Equity curve of the replay: ' + plural(days.length, 'day') + ', ending at ' +
                        money(y.length ? y[y.length - 1] : 0) + (held.length ? '. The last ' + held.length + ' days are held out.' : '.'));
    }

    function onChartResize() {
        if (!result) return;
        const gd = $('labRpChart');
        if (drawPending) drawChart();
        else if (typeof Plotly !== 'undefined' && gd.data && gd.clientWidth) Plotly.Plots.resize(gd);
    }

    function renderResult() {
        const has = !!result;
        $('labRpEmpty').hidden = has;
        $('labRpResults').hidden = !has;
        if (!has) return;
        $('labRpResults').dataset.job = shownJob;
        renderBanner();
        renderMix();
        renderNotice();
        renderTiles();
        renderSpans();
        renderYears();
        renderRegimes();
        renderWaves();
        renderDays();
        drawChart();
        renderStale();
    }

    // ---- CSV ----
    function csvCell(v) {
        if (v === null || v === undefined) return '';
        if (typeof v === 'boolean' || typeof v === 'number') return String(v);
        let s = String(v);
        if (/^[=+@\t\r]/.test(s)) s = "'" + s;                      // never let a spreadsheet read a cell as a formula
        return /[",\r\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
    }

    function downloadCsv() {
        if (!result) return;
        const days = result.days || [];
        const spans = spanOfDate();
        const columns = hasWaves() ? CSV_COLUMNS.concat(['waves_traded']) : CSV_COLUMNS;   // waves_traded: wave strategies only
        const lines = [columns.concat(['span']).join(',')];
        days.forEach(d => lines.push(columns.map(c => csvCell(d[c])).concat([csvCell(spans[d.date] || '')]).join(',')));
        const first = days.length ? days[0].date : 'none';
        const last = days.length ? days[days.length - 1].date : 'none';
        const blob = new Blob([lines.join('\r\n') + '\r\n'], { type: 'text/csv;charset=utf-8' });
        const url = URL.createObjectURL(blob);
        const a = document.createElement('a');
        a.href = url;
        a.download = 'replay-days-' + first + '-to-' + last + '.csv';
        document.body.appendChild(a);
        a.click();
        a.remove();
        setTimeout(() => URL.revokeObjectURL(url), 1000);
    }

    // ---- running and following a job ----
    function track(info, runInfo) {
        follower = LabJobs.follow(info, {
            onUpdate: renderJob,
            onEnd: (f, status, res) => ended(f, status, res, runInfo),
            onLost: (f, text) => { follower = null; showStatus('err', text); renderJob(); },
        });
        renderJob();
    }

    // The draft hash this run answers to: the draft's own when the run used these rules, else the run's own. A run whose
    // rules cannot be read answers to a hash no draft has, so it shows as "from an earlier version", never as current.
    const UNKNOWN_RULES = 'unknown rules';
    async function hashOfRun(jobId, runInfo) {
        if (runInfo) return runInfo.hash;
        try {
            const rec = await LabJobs.api('/runs/' + encodeURIComponent(jobId));
            return sameRules(rec.params, draft) ? draft.hash : (rec.strategy_hash || UNKNOWN_RULES);
        } catch (e) {
            return UNKNOWN_RULES;
        }
    }

    async function ended(f, status, res, runInfo) {
        if (status.state === 'done') {
            if (res) {
                const hash = await hashOfRun(f.id, runInfo);
                follower = null;
                result = res;
                shownJob = f.id;
                if (ctx) ctx.markRun(PAGE_ID, hash);
                renderResult();
                const h = res.holdout || {};
                const replayed = (h.tuned_dates || []).length + (h.held_out_dates || []).length;
                showStatus('ok', 'Replay finished: ' + plural(replayed, 'day') + ' replayed' +
                    (h.active ? ' (' + (h.tuned_dates || []).length + ' tuned, ' + (h.held_out_dates || []).length + ' held out).' : '.'));
            } else {
                follower = null;
                showStatus('err', 'The replay finished, but its result could not be read. Run it again.');
            }
        } else if (status.state === 'cancelled') {
            follower = null;
            showStatus('note', result ? 'Cancelled. The numbers below are from the earlier run.' : 'Cancelled. Nothing was saved.');
        } else {
            follower = null;
            showStatus('err', status.message || 'The replay failed.');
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
            const started = await LabJobs.start('replay', params);
            track({ job_id: started.job_id, kind: 'replay', state: 'queued' }, { hash: d.hash });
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

    // A replay that is already running when the page opens (a reload in the middle of a run): follow it again.
    async function recover() {
        if (follower || starting) return;
        let active = null;
        try { active = await LabJobs.active(); } catch (e) { return; }
        if (follower || starting || !active || active.kind !== 'replay') return;
        showStatus('', '');
        track(active, null);
    }

    // A saved run (GET /api/lab/runs/{id}): show it as if it had just finished.
    function showRun(record) {
        if (!record || !record.result || !ctx) return;
        result = record.result;
        shownJob = record.run_id || '';
        ctx.markRun(PAGE_ID, sameRules(record.params, draft) ? draft.hash : (record.strategy_hash || UNKNOWN_RULES));
        showStatus('', '');
        renderResult();
    }

    // ---- wiring ----
    function wire() {
        $('labRpRun').addEventListener('click', run);
        $('labRpCancel').addEventListener('click', cancel);
        $('labRpFrom').addEventListener('input', () => { touched.from = true; renderControls(); });
        $('labRpTo').addEventListener('input', () => { touched.to = true; renderControls(); });
        $('labRpCsv').addEventListener('click', downloadCsv);
        window.addEventListener('themechange', () => { if (result) drawChart(); });
        if (typeof ResizeObserver === 'function') new ResizeObserver(onChartResize).observe($('labRpChart'));
    }

    StrategyLab.registerPage({
        id: PAGE_ID,
        label: 'Replay',
        mount(container, shell) {
            ctx = shell;
            const src = $('labReplayPage');
            while (src.firstChild) container.appendChild(src.firstChild);
            wire();
            if (typeof LabData !== 'undefined') LabData.onData(onData);
            renderJob();
            recover();
        },
        onDraftChanged: onDraftChanged,
    });

    window.LabReplay = { showRun: showRun };
})();
