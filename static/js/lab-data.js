// Strategy Lab "Data & costs" drawer: box 1 (price history), box 2 (your costs), box 3
// (check prices), the recording status line, and the Data and Costs chips in the Lab header.
// Classic script, one global: LabData.
//
//   LabData.open()          -> slide the drawer in from the right and re-read what it shows
//   LabData.close()
//   LabData.refreshChips()  -> Promise of the GET /api/lab/data payload (null when it cannot be read): re-read it and
//                              repaint the two header chips and the three boxes
//   LabData.onData(cb)      -> cb(payload) now (once a read has finished; null when it failed) and after every later
//                              read, so a page that needs the store's first and last day (the Replay page) never reads the
//                              endpoint itself and never waits for an answer that is not coming
//   LabData.onShow()        -> called by lab.js whenever the Lab tab is shown: refresh, pick up a job that is
//                              already running, and open the drawer by itself when it is needed (maybeAutoOpen)
//
// Box 1 shows the history store's status and its excluded days, Fetch from IB (the history_fetch job) and
// Import CSV (an upload, then the history_import job). Box 2 fits the fill calibration from IBKR
// Activity Statement CSV files (the fillcal job) and shows or removes the stored calibration. Box 3
// checks replay's model prices against statements dropped again (the validate job), shows the headline
// numbers as pills and links to the full validation report. The statements are never kept: the server
// deletes them when the job ends.
//
// Every job runs as a Lab job on the shared heavy-job slot, followed through LabJobs (lab-jobs.js): one
// job at a time, and a job that was already running when the page loaded is found through
// GET /api/lab/jobs/active. Only the history, fillcal and validate kinds belong to this drawer: it opens
// for them, shows their progress and Cancel inside the right box, and ends them with an outcome (or a
// toast when it is closed). Any other Lab job (a replay, a tune) is only noticed, so the drawer's actions
// wait and say why; it is shown and cancelled on its own page. Nothing here places an order.
const LabData = (function () {
    'use strict';
    const SEEN_KEY = 'spx0dte.labDataSeen';       // sessionStorage: this tab has had the drawer open
    const SERIES = ['SPX', 'VIX1D', 'VIX'];
    const HISTORY_KINDS = ['history_fetch', 'history_import'];
    const OWNED_KINDS = ['history_fetch', 'history_import', 'fillcal', 'validate'];
    const JOB_TITLES = {
        history_fetch: 'Fetching history from IB',
        history_import: 'Importing price files',
        fillcal: 'Fitting fill costs',
        validate: 'Checking prices',
    };
    const JOB_BLOCKS = {
        history: { box: 'labJob', title: 'labJobTitle', pct: 'labJobPct', bar: 'labJobBar',
                   fill: 'labJobFill', msg: 'labJobMsg', cancel: 'labJobCancel', hint: 'labJobHint' },
        costs: { box: 'labCostsJob', title: 'labCostsJobTitle', pct: 'labCostsJobPct', bar: 'labCostsJobBar',
                 fill: 'labCostsJobFill', msg: 'labCostsJobMsg', cancel: 'labCostsJobCancel',
                 hint: 'labCostsJobHint' },
        check: { box: 'labCheckJob', title: 'labCheckJobTitle', pct: 'labCheckJobPct', bar: 'labCheckJobBar',
                 fill: 'labCheckJobFill', msg: 'labCheckJobMsg', cancel: 'labCheckJobCancel',
                 hint: 'labCheckJobHint' },
    };
    const OUTCOME_ELS = { history: 'labOutcome', costs: 'labCostsOutcome', check: 'labCheckOutcome' };

    const $ = (id) => document.getElementById(id);

    let data = null;            // the last GET /api/lab/data answer; null until the first one arrives
    let dataError = false;      // the last read failed
    let job = null;             // the job this drawer follows (a LabJobs follower), or null
    let foreign = null;         // {id, kind} of a running job that is not drawer-owned: noticed, never followed
    let watch = null;           // the quiet follower that clears `foreign` when that job ends
    const dataListeners = [];
    let staged = [];            // history CSV files chosen for the next import
    let costsStaged = [];       // statement CSV files chosen for the next fit
    let checkStaged = [];       // statement CSV files chosen for the next price check
    let checkResult = null;     // {pills, report} of the last finished check; null when none (or stale)
    let recording = null;       // the last GET /api/recording/status answer
    let recordingError = false;
    let sending = false;        // an upload or a job request is in flight
    const outcomes = { history: null, costs: null, check: null };   // {tone, text} per box
    let attention = false;      // a job was already running when the page loaded: open the drawer once
    let isOpen = false;
    let lastFocus = null;
    let seenInMemory = false;   // stands in for sessionStorage when the browser blocks it

    function plural(n, one, many) { return n + ' ' + (n === 1 ? one : (many || one + 's')); }

    async function uploadFiles(files, purpose) {
        const form = new FormData();
        files.forEach(f => form.append('files', f, f.name));
        form.append('purpose', purpose || 'history');
        const resp = await fetch('/api/lab/uploads', { method: 'POST', body: form });
        const payload = await resp.json().catch(() => null);
        if (!resp.ok) throw new Error(LabJobs.detailText(payload && payload.detail) || ('Upload failed (' + resp.status + ')'));
        return payload.upload_id;
    }

    function seenFirstRun() {
        try { return sessionStorage.getItem(SEEN_KEY) === '1'; } catch (e) { return seenInMemory; }
    }

    function markSeen() {
        seenInMemory = true;
        try { sessionStorage.setItem(SEEN_KEY, '1'); } catch (e) { /* blocked: the in-memory flag lasts until a reload */ }
    }

    const busyJob = () => !!job && !LabJobs.TERMINAL.includes(job.state);
    const labShown = () => typeof state !== 'undefined' && state.activeTab === 'lab';
    const jobTitle = (kind) => JOB_TITLES[kind] || 'Lab job';
    const kindName = (kind) => String(kind || 'unknown').replace(/_/g, ' ');
    const calPresent = () => !!(data && data.calibration && data.calibration.present);

    function jobArea(kind) {
        if (HISTORY_KINDS.includes(kind)) return 'history';
        if (kind === 'fillcal') return 'costs';
        if (kind === 'validate') return 'check';
        return null;
    }

    // ---- what the store holds -> text ----
    function reasonText(reason) {
        const m = /^spx bars (\d+)\/(\d+)$/.exec(reason || '');
        if (m) {
            return Number(m[1]) === 0 ? 'no SPX prices stored for this session'
                                      : 'only ' + m[1] + ' of ' + m[2] + ' SPX bars';
        }
        if (reason === 'no vix1d') return 'no VIX1D prices';
        return reason || 'excluded';
    }

    function statusText() {
        if (dataError) return 'Could not read the history status. Check that the dashboard server is running.';
        if (!data) return 'Checking the history store...';
        const h = data.history;
        if (!h.days) return 'No price history yet. Fetch it from Interactive Brokers or import 1-minute CSV files below.';
        const span = h.first === h.last ? h.first : h.first + ' to ' + h.last;
        if (!h.usable) {
            return 'No usable days yet: ' + plural(h.days, 'stored day') + ' (' + span + ') ' +
                (h.days === 1 ? 'is' : 'are') + ' excluded. The list below says why.';
        }
        return plural(h.usable, 'usable day') + ', ' + span + ', ' + h.excluded.length + ' excluded' +
            (h.missing ? ' (' + h.missing + ' with no SPX prices stored at all)' : '') + '.';
    }

    function seriesText() {
        const s = data && !dataError && data.history.days ? data.history.series : null;
        if (!s) return '';
        return Object.keys(s).map(name => {
            const c = s[name];
            if (!c.days) return name + ': none';
            return name + ': ' + (c.first === c.last ? c.first : c.first + ' to ' + c.last) +
                ' (' + plural(c.days, 'day') + ')';
        }).join(' · ');
    }

    // ---- painting ----
    function setChip(el, tone, text) {
        el.className = 'lab-chip chip' + (tone ? ' ' + tone : '');
        el.textContent = text;
    }

    function renderChip() {
        const chip = $('labChipData');
        const pill = $('labHistPill');
        const costsChip = $('labChipCosts');
        if (dataError) {
            setChip(chip, 'down', 'Data: unavailable');
            setChip(pill, 'down', 'unavailable');
            setChip(costsChip, 'accent', 'Costs: unavailable');
            return;
        }
        if (!data) {
            setChip(chip, '', 'Data: ...');
            setChip(pill, '', '...');
            setChip(costsChip, '', 'Costs: ...');
            return;
        }
        const h = data.history;
        if (h.usable > 0) {
            setChip(chip, 'up', 'Data: ' + plural(h.usable, 'day'));
            setChip(pill, 'up', plural(h.usable, 'day'));
        } else {
            setChip(chip, 'accent', h.days > 0 ? 'Data: no usable days' : 'Data: none');
            setChip(pill, 'accent', h.days > 0 ? 'no usable days' : 'none');
        }
        if (calPresent()) setChip(costsChip, 'up', 'Costs: calibrated');
        else setChip(costsChip, 'accent', 'Costs: not calibrated');
    }

    function renderCoverage() {
        const rows = (data && data.history.excluded) || [];
        $('labCoverageRow').hidden = rows.length === 0;
        $('labCoverageCount').textContent = rows.length ? '(' + rows.length + ')' : '';
        const list = $('labCoverageList');
        list.textContent = '';
        rows.forEach(r => {
            const li = document.createElement('li');
            const day = document.createElement('span');
            day.className = 'lab-date';
            day.textContent = r.date;
            li.appendChild(day);
            li.appendChild(document.createTextNode(' ' + reasonText(r.reason)));
            list.appendChild(li);
        });
    }

    function renderJob() {
        const j = busyJob() ? job : null;
        const area = j ? (jobArea(j.kind) || 'history') : null;
        Object.keys(JOB_BLOCKS).forEach(name => {
            const el = $(JOB_BLOCKS[name].box);
            if (el) el.hidden = !(j && area === name);
        });
        if (!j || !area) return;
        const b = JOB_BLOCKS[area];
        const pct = Math.max(0, Math.min(100, Math.round((j.progress || 0) * 100)));
        $(b.title).textContent = jobTitle(j.kind) + (j.cancelling ? ' (cancelling...)' : '');
        $(b.pct).textContent = pct + '%';
        $(b.fill).style.width = pct + '%';
        $(b.bar).setAttribute('aria-valuenow', String(pct));
        $(b.msg).textContent = j.message || '';
        $(b.cancel).disabled = !!j.cancelling;
        $(b.hint).textContent = 'The Lab runs one heavy job at a time, so other Lab work waits until this one ends.';
    }

    // Another Lab job (not one this drawer owns) holds the shared slot: say so, so the drawer's
    // buttons being off is explained.
    function renderBusy() {
        $('labBusyWhy').textContent = foreign
            ? 'Another Lab job (' + kindName(foreign.kind) + ') is running, so Fetch, Import, Fit and Check wait for it. ' +
              'It is shown, and can be cancelled, on its own page.'
            : '';
    }

    function renderOutcome(area) {
        const el = $(OUTCOME_ELS[area]);
        const o = outcomes[area];
        el.hidden = !o;
        el.dataset.tone = o ? o.tone : '';
        el.textContent = o ? o.text : '';
    }

    function renderOutcomes() {
        Object.keys(OUTCOME_ELS).forEach(renderOutcome);
    }

    function bytesText(n) {
        if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + ' MB';
        return Math.max(1, Math.round(n / 1024)) + ' KB';
    }

    function filesText(files, emptyText) {
        if (!files.length) return emptyText;
        const total = files.reduce((sum, f) => sum + f.size, 0);
        return plural(files.length, 'file') + ' chosen (' + bytesText(total) + '): ' +
            files.map(f => f.name).join(', ');
    }

    function renderStaged() {
        $('labStaged').textContent = filesText(staged, 'No files chosen yet.');
        $('labCostsStaged').textContent = filesText(costsStaged, 'No statement files chosen yet.');
        $('labCheckStaged').textContent = filesText(checkStaged, 'No statement files chosen yet.');
    }

    function fmtDollars(v) {
        return (typeof v === 'number' && isFinite(v)) ? '$' + v.toFixed(2) : 'no sample';
    }

    function fmtTicks(v) {
        return (typeof v === 'number' && isFinite(v)) ? v.toFixed(1) + ' ticks' : 'no sample';
    }

    function fmtInt(v) {
        return (typeof v === 'number' && isFinite(v)) ? String(v) : '—';
    }

    function fmtSigned(v, dec) {
        if (typeof v !== 'number' || !isFinite(v)) return '—';
        return (v >= 0 ? '+' : '') + v.toFixed(dec);
    }

    // Box 2: the calibration summary, the pill, and its buttons.
    function renderCosts() {
        const present = calPresent();
        setChip($('labCostsPill'),
            dataError ? 'down' : (!data ? '' : (present ? 'up' : 'accent')),
            dataError ? 'unavailable' : (!data ? '...' : (present ? 'calibrated' : 'not calibrated')));
        $('labCostsSummary').hidden = !present;
        if (present) {
            const c = data.calibration;
            $('labCostsCommOpen').textContent = fmtDollars(c.commission_open);
            $('labCostsCommClose').textContent = fmtDollars(c.commission_close);
            $('labCostsSlip').textContent = fmtTicks(c.slippage_ticks);
            $('labCostsMonthsFit').textContent = fmtInt(c.months_fit);
            $('labCostsMonthsHeld').textContent = fmtInt(c.months_held_out);
        }
        const running = busyJob() || !!foreign;
        $('labCostsFit').disabled = !costsStaged.length || sending || running;
        $('labCostsRemove').disabled = !present || sending || running;
        let why = '';
        if (busyJob()) why = 'Another job is running; fitting waits for it.';
        else if (foreign) why = 'Another job is running (' + kindName(foreign.kind) + '); fitting waits for it.';
        else if (!costsStaged.length) why = 'Choose one or more statement CSV files to fit the costs.';
        $('labCostsWhy').textContent = why;
    }

    // Box 3: why the check is off, or '' when it can run. Prerequisites first (box 1, then box 2).
    function checkPrereqsReady() {
        return !dataError && !!data && data.history.usable > 0 && calPresent();
    }

    function checkReason() {
        if (dataError) return 'The data status could not be read, so the check is off until the server answers.';
        if (!data) return 'Checking whether box 1 and box 2 are ready...';
        const usable = data.history.usable > 0;
        const present = calPresent();
        if (!usable && !present) return 'Needs usable price history in box 1 and a fitted calibration in box 2 first.';
        if (!usable) return 'Needs at least one usable price history day in box 1 first.';
        if (!present) return 'Needs a fitted fill calibration in box 2 first.';
        if (busyJob()) return 'Another job is running; the check waits for it.';
        if (foreign) return 'Another job is running (' + kindName(foreign.kind) + '); the check waits for it.';
        return '';
    }

    function renderCheckResult() {
        const wrap = $('labCheckResult');
        wrap.hidden = !checkResult;
        if (!checkResult || !checkResult.pills) return;
        const p = checkResult.pills;
        $('labCheckTriesV').textContent = fmtInt(p.tries);
        $('labCheckTriesS').textContent = 'in sample ' + fmtInt(p.tries_in_sample) +
            ', held out ' + fmtInt(p.tries_held_out);
        $('labCheckCreditV').textContent = fmtInt(p.credit_buckets_passing) + ' / ' +
            fmtInt(p.credit_buckets_held_out);
        $('labCheckStopV').textContent = fmtSigned(p.stop_error_held_out, 2);
        const stopSub = $('labCheckStopS');
        const hasStop = (p.stop_error_held_out_n || 0) > 0;
        const verdict = hasStop ? (p.stop_error_pass ? 'pass' : 'fail') : 'no sample';
        stopSub.textContent = 'n ' + fmtInt(p.stop_error_held_out_n) + ' · ' + verdict;
        stopSub.className = 'lab-pill-s' + (hasStop ? (p.stop_error_pass ? ' pass' : ' fail') : '');
        $('labCheckSlipV').textContent = fmtTicks(p.slippage_ticks);
        const stress = [];
        if (typeof p.stress_beta === 'number' && isFinite(p.stress_beta)) {
            stress.push('stress beta ' + p.stress_beta.toFixed(3));
        }
        if (typeof p.stress_gamma === 'number' && isFinite(p.stress_gamma)) {
            stress.push('gamma ' + fmtSigned(p.stress_gamma, 3));
        }
        $('labCheckSlipS').textContent = stress.join(', ');
        if (checkResult.report) {
            $('labCheckReportLink').setAttribute('href', '/api/lab/reports/' + encodeURIComponent(checkResult.report));
        }
    }

    function renderCheck() {
        const ready = checkPrereqsReady();
        const why = checkReason();
        $('labCheckWhy').textContent = why;
        setChip($('labCheckPill'),
            dataError ? 'down' : (!data ? '' : (!ready ? 'accent' : (checkResult ? '' : 'up'))),
            dataError ? 'unavailable' : (!data ? '...' : (!ready ? 'not ready' : (checkResult ? 'checked' : 'ready'))));
        const drop = $('labCheckDrop');
        drop.setAttribute('aria-disabled', ready ? 'false' : 'true');
        drop.classList.toggle('off', !ready);
        drop.tabIndex = ready ? 0 : -1;
        $('labCheckFile').disabled = !ready;
        $('labCheckRun').disabled = !ready || !checkStaged.length || sending || busyJob() || !!foreign;
        renderCheckResult();
    }

    function renderRecording() {
        const el = $('labRecordingText');
        if (!el) return;
        if (recordingError) { el.textContent = 'Chain recording status unavailable.'; return; }
        if (!recording) { el.textContent = 'Checking recording status...'; return; }
        const s = recording;
        if (!s.enabled) { el.textContent = 'Chain recording: off.'; return; }
        const parts = [
            s.dark ? 'dark (nothing recorded for over 5 min)' : 'recording',
            s.mode === 'separate' ? 'separate login' : 'dashboard login',
            s.connected ? 'connected' : 'not connected',
            plural(Number(s.sweeps_today) || 0, 'sweep') + ' today',
            'last ' + (s.last_record ? String(s.last_record).slice(11, 19) + ' ET' : 'none yet'),
        ];
        el.textContent = 'Chain recording: ' + parts.join(' · ') + '.';
    }

    // Why Fetch is off, or '' when it can run. IB comes first: it is the reason that does not go away.
    function fetchReason() {
        if (dataError) return 'The history status could not be read, so fetching is off until the server answers.';
        if (!data) return 'Checking whether IB is connected...';
        if (!data.ib_connected) {
            return 'IB is not connected, so there is nothing to fetch from. Connect TWS or Gateway, then open this panel again.';
        }
        if (busyJob()) return 'Another job is running (see above); fetching waits for it.';
        if (foreign) return 'Another job is running (' + kindName(foreign.kind) + '); fetching waits for it.';
        if (!data.history.days && !$('labFetchSince').value) return 'The store is empty: choose the first day to fetch.';
        return '';
    }

    function renderControls() {
        const why = fetchReason();
        $('labFetch').disabled = !!why || sending;
        $('labFetchWhy').textContent = why;
        $('labImport').disabled = !staged.length || busyJob() || !!foreign || sending;
    }

    function render() {
        renderChip();
        $('labHistStatus').textContent = statusText();
        const series = seriesText();
        $('labSeriesStatus').textContent = series;
        $('labSeriesStatus').hidden = !series;
        renderCoverage();
        renderJob();
        renderBusy();
        renderOutcomes();
        renderStaged();
        renderControls();
        renderCosts();
        renderCheck();
        renderRecording();
    }

    function showOutcome(area, tone, text) { outcomes[area] = { tone: tone, text: text }; renderOutcome(area); }
    function clearOutcome(area) { outcomes[area] = null; renderOutcome(area); }

    // ---- data ----
    // Re-read the status, repaint, tell the listeners, and resolve with the payload (null when it cannot be read).
    async function loadData() {
        try {
            data = await LabJobs.api('/data');
            dataError = false;
        } catch (e) {
            dataError = true;
        }
        if (!dataError && data && !calPresent()) checkResult = null;
        render();
        const payload = dataError ? null : data;
        dataListeners.slice().forEach(cb => { try { cb(payload); } catch (e) { console.error(e); } });
        return payload;
    }

    function onData(cb) {
        if (typeof cb !== 'function') return;
        dataListeners.push(cb);
        if (dataError || data) { try { cb(dataError ? null : data); } catch (e) { console.error(e); } }
    }

    async function loadRecording() {
        try {
            const resp = await fetch('/api/recording/status', { cache: 'no-store' });
            const payload = await resp.json().catch(() => null);
            if (!resp.ok) throw new Error(LabJobs.detailText(payload && payload.detail) || ('HTTP ' + resp.status));
            recording = payload;
            recordingError = false;
        } catch (e) {
            recording = null;
            recordingError = true;
        }
        renderRecording();
    }

    // A job that was already running when the page loaded (a reload mid-job, say). A drawer-owned job
    // is followed again; any other kind is only noticed, so the drawer never opens for it, shows no
    // Cancel for it and says nothing when it ends.
    async function recover() {
        if (job) return;
        let active = null;
        try {
            active = await LabJobs.active();
        } catch (e) { return; }                       // the server is not answering yet; the next show asks again
        if (job) return;
        if (active && active.job_id && OWNED_KINDS.includes(active.kind)) {
            noticeForeign(null);
            attention = !isOpen;
            follow(active);
        } else {
            noticeForeign(active && active.job_id ? active : null);
        }
    }

    // Remember the running job that is not ours (or forget it), and watch it so the controls come back when it ends.
    function noticeForeign(active) {
        if (active && foreign && foreign.id === active.job_id) return;       // already watching this one
        if (watch) { watch.stop(); watch = null; }
        const changed = !!foreign !== !!active || (foreign && active && foreign.id !== active.job_id);
        foreign = active ? { id: active.job_id, kind: active.kind } : null;
        if (active) {
            const ended = () => { watch = null; foreign = null; render(); loadData(); };
            watch = LabJobs.follow(active, { readResult: false, onEnd: ended, onLost: ended });
        }
        if (changed) render();
    }

    function sync() {
        return Promise.all([loadData(), recover(), loadRecording()]).then(maybeAutoOpen);
    }

    // The drawer opens itself in two cases, and only while the Lab is on screen: a job was already running
    // when the page loaded (once per page load), and the first time this tab opens the Lab with no usable
    // history (once per tab session, so closing it is final: the Data chip stays amber and opens it again).
    function maybeAutoOpen() {
        if (isOpen || !labShown()) return;
        if (attention && busyJob()) { attention = false; show(); return; }
        if (data && !dataError && data.history.usable === 0 && !seenFirstRun()) show();
    }

    // ---- the drawer ----
    function setExpanded(open) {
        $('labChipData').setAttribute('aria-expanded', open ? 'true' : 'false');
        $('labChipCosts').setAttribute('aria-expanded', open ? 'true' : 'false');
    }

    function show() {
        if (isOpen) return;
        isOpen = true;
        attention = false;                             // it is open now: nothing left to draw attention to
        markSeen();
        lastFocus = document.activeElement;
        setExpanded(true);
        const drawer = $('labDataDrawer');
        $('labDataScrim').classList.remove('hidden');
        drawer.classList.remove('hidden');
        void drawer.offsetWidth;                       // commit the closed position so the slide-in animates
        drawer.classList.add('open');
        drawer.focus();
    }

    function open() {
        show();
        return Promise.all([loadData(), recover(), loadRecording()]);   // IB may have connected, files may have been added
    }

    function close() {
        if (!isOpen) return;
        isOpen = false;
        setExpanded(false);
        $('labDataDrawer').classList.remove('open');
        $('labDataDrawer').classList.add('hidden');
        $('labDataScrim').classList.add('hidden');
        if (lastFocus && document.contains(lastFocus) && typeof lastFocus.focus === 'function') lastFocus.focus();
        lastFocus = null;
    }

    function onKey(e) {
        if (!isOpen || !labShown()) return;
        if (e.key === 'Escape') { e.preventDefault(); close(); return; }
        if (e.key !== 'Tab') return;
        const drawer = $('labDataDrawer');
        const items = Array.from(drawer.querySelectorAll('button, input, select, summary, [tabindex="0"]'))
            .filter(el => !el.disabled && el.getClientRects().length > 0);
        if (!items.length) return;
        const first = items[0], last = items[items.length - 1];
        const inside = drawer.contains(document.activeElement) && document.activeElement !== drawer;
        if (e.shiftKey && (!inside || document.activeElement === first)) { e.preventDefault(); last.focus(); }
        else if (!e.shiftKey && (!inside || document.activeElement === last)) { e.preventDefault(); first.focus(); }
    }

    // ---- following a job ----
    function follow(info) {
        const area = jobArea(info.kind);
        if (area) clearOutcome(area);
        job = LabJobs.follow(info, { onUpdate: onJobUpdate, onEnd: onJobEnd, onLost: onJobLost });
        render();
    }

    function onJobUpdate(f) { if (job === f) renderJob(); }

    function onJobLost(f, text) {
        if (job !== f) return;
        const area = jobArea(f.kind) || 'history';
        job = null;
        attention = false;
        showOutcome(area, 'err', text);
        render();
        loadData();
    }

    function describeEnd(kind, status, result) {
        if (status.state === 'error') return { tone: 'err', text: status.message || 'The job failed.' };
        if (status.state === 'cancelled') {
            const keepsWhatWasDone = /^Cancelled after/.test(status.message || '');
            if (kind === 'fillcal') {
                return { tone: 'note', text: keepsWhatWasDone ? status.message
                    : 'Cancelled. The compute step in flight finished before the cancel took effect. The uploaded statements are deleted; a calibration already stored stays as it was, and nothing from this run was saved.' };
            }
            if (kind === 'validate') {
                return { tone: 'note', text: keepsWhatWasDone ? status.message
                    : 'Cancelled. The compute step in flight finished before the cancel took effect. The uploaded statements are deleted and no report was written for this run; a report from an earlier check stays as it was.' };
            }
            return { tone: 'note', text: keepsWhatWasDone ? status.message : 'Cancelled. What was already saved stays in the store.' };
        }
        if (kind === 'history_import' && result) {
            return { tone: 'ok', text: 'Import finished: ' + plural(result.added, 'bar') + ' added, ' +
                plural(result.dupes, 'duplicate') + ', ' + result.dropped + ' dropped.' };
        }
        if (kind === 'history_fetch' && result) {
            const added = SERIES.filter(s => s in result).map(s => s + ' ' + plural(result[s], 'day') + ' added');
            const missing = result.missing
                ? ' Sessions still missing: ' + Object.keys(result.missing).map(s => s + ' ' + result.missing[s].length).join(', ') + '.'
                : '';
            return { tone: 'ok', text: 'Fetch finished: ' + (added.join(', ') || 'nothing new') + '.' + missing };
        }
        if (kind === 'fillcal' && result) {
            return { tone: 'ok', text: 'Costs fitted. Your statement files were deleted; only the fitted numbers are kept.' };
        }
        if (kind === 'validate' && result) {
            return { tone: 'ok', text: 'Price check finished. The validation report is ready below.' };
        }
        return { tone: 'ok', text: jobTitle(kind) + ': finished.' };
    }

    // The job is over: read the store's new numbers first (LabJobs has already read the result), then show the outcome,
    // so the status line, the chips and the outcome change together (a cancelled or failed job may have saved something too).
    async function onJobEnd(f, status, result) {
        await loadData();
        if (job !== f) return;
        const area = jobArea(f.kind) || 'history';
        job = null;
        attention = false;
        if (f.kind === 'fillcal' && status.state === 'done') {
            costsStaged = [];
            checkResult = null;                          // a new calibration: an older check no longer applies
        }
        if (f.kind === 'validate') {
            checkResult = (status.state === 'done' && result && result.pills) ? result : null;
        }
        const end = describeEnd(f.kind, status, result);
        showOutcome(area, end.tone, end.text);
        render();
        if (!isOpen) LabJobs.toast(end.text, end.tone === 'err' ? 'err' : (end.tone === 'ok' ? 'ok' : 'info'));
    }

    function cancelJob() {
        if (!job) return;
        const area = jobArea(job.kind) || 'history';
        job.cancel().catch(e => showOutcome(area, 'err', e.message));
    }

    // ---- actions ----
    function stageInto(area, fileList) {
        const all = Array.from(fileList || []);
        const isCsv = (f) => /\.csv$/i.test(f.name);
        const files = all.filter(isCsv);
        const skipped = all.filter(f => !isCsv(f)).map(f => f.name);
        if (area === 'costs') costsStaged = files;
        else if (area === 'check') checkStaged = files;
        else staged = files;
        if (skipped.length) showOutcome(area, 'note', 'Only .csv files can be imported. Left out: ' + skipped.join(', ') + '.');
        else clearOutcome(area);
        render();
    }

    // Start a job and follow it. ``used`` runs once the server has accepted it (the page's side of whatever
    // the job consumed); a refusal (another job is running, say) leaves everything as it was and says why.
    async function startJob(kind, params, used) {
        const area = jobArea(kind) || 'history';
        sending = true;
        render();
        try {
            const started = await LabJobs.start(kind, params);
            if (used) used();
            sending = false;
            follow({ job_id: started.job_id, kind: kind, state: 'queued' });
        } catch (e) {
            sending = false;
            showOutcome(area, 'err', e.message);
            render();
        }
    }

    async function doImport() {
        if (!staged.length || busyJob() || sending) return;
        const files = staged.slice();
        const series = $('labSeries').value;
        const label = $('labLabel').value;
        sending = true;
        showOutcome('history', 'note', 'Uploading ' + plural(files.length, 'file') + '...');
        renderControls();
        let uploadId;
        try {
            uploadId = await uploadFiles(files, 'history');
        } catch (e) {
            sending = false;
            showOutcome('history', 'err', e.message);
            render();
            return;
        }
        await startJob('history_import', { upload_id: uploadId, series: series, label: label },
                       () => { staged = []; });             // the server has the files now
    }

    function doFetch() {
        if (fetchReason() || sending) return Promise.resolve();
        clearOutcome('history');
        const since = $('labFetchSince').value;
        return startJob('history_fetch', since ? { since: since } : {});
    }

    async function doFitCosts() {
        if (!costsStaged.length || busyJob() || foreign || sending) return;
        const files = costsStaged.slice();
        const holdout = $('labCostsAllMonths').checked ? 'none' : 'odd-months';
        sending = true;
        showOutcome('costs', 'note', 'Uploading ' + plural(files.length, 'file') + '...');
        render();
        let uploadId;
        try {
            uploadId = await uploadFiles(files, 'statements');
        } catch (e) {
            sending = false;
            showOutcome('costs', 'err', e.message);
            render();
            return;
        }
        await startJob('fillcal', { upload_id: uploadId, holdout: holdout },
                       () => { costsStaged = []; });
    }

    async function doRemoveCalibration() {
        if (sending || busyJob() || foreign || !calPresent()) return;
        sending = true;
        render();
        try {
            const res = await LabJobs.api('/calibration', 'DELETE');
            checkResult = null;
            await loadData();                            // repaint the chips, box 2 and box 3
            showOutcome('costs', 'note',
                (res && res.removed) ? 'Calibration removed. Replays and the check no longer use fitted costs.'
                                     : 'No calibration was stored.');
        } catch (e) {
            showOutcome('costs', 'err', e.message);
        }
        sending = false;
        render();
    }

    async function doCheck() {
        if (!checkPrereqsReady() || !checkStaged.length || busyJob() || foreign || sending) return;
        const files = checkStaged.slice();
        sending = true;
        checkResult = null;
        showOutcome('check', 'note', 'Uploading ' + plural(files.length, 'file') + '...');
        render();
        let uploadId;
        try {
            uploadId = await uploadFiles(files, 'statements');
        } catch (e) {
            sending = false;
            showOutcome('check', 'err', e.message);
            render();
            return;
        }
        await startJob('validate', { upload_id: uploadId }, () => { checkStaged = []; });
    }

    async function openRecordingSettings() {
        close();
        if (typeof openSettings !== 'function') return;
        const reveal = () => {
            const sec = $('settingsRecording');
            if (!sec) return;
            sec.scrollIntoView({ block: 'start' });
            if (typeof sec.focus === 'function') sec.focus({ preventScroll: true });
        };
        let maybe;
        try {
            maybe = openSettings();
        } catch (e) {
            reveal();
            return;
        }
        reveal();
        if (maybe && typeof maybe.then === 'function') maybe.then(reveal, reveal);
    }

    // ---- wiring ----
    function wirePicker(dropId, pickerId, area, isReady) {
        const drop = $(dropId);
        const picker = $(pickerId);
        if (!drop || !picker) return;
        const guard = () => !isReady || isReady();
        ['dragenter', 'dragover'].forEach(type => drop.addEventListener(type, (e) => {
            e.preventDefault();
            if (!guard()) return;
            drop.classList.add('over');
        }));
        ['dragleave', 'drop'].forEach(type => drop.addEventListener(type, (e) => {
            e.preventDefault();
            drop.classList.remove('over');
        }));
        drop.addEventListener('drop', (e) => {
            if (!guard()) return;
            stageInto(area, e.dataTransfer && e.dataTransfer.files);
        });
        drop.addEventListener('click', () => { if (guard()) picker.click(); });
        drop.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); if (guard()) picker.click(); }
        });
        picker.addEventListener('change', () => {
            if (guard()) stageInto(area, picker.files);
            picker.value = '';                             // choosing the same file again must still fire change
        });
    }

    function init() {
        if (!$('labDataDrawer')) return;
        $('labChipData').addEventListener('click', open);
        $('labChipCosts').addEventListener('click', open);
        $('labDataClose').addEventListener('click', close);
        $('labDataScrim').addEventListener('click', close);
        document.addEventListener('keydown', onKey);
        $('labFetch').addEventListener('click', doFetch);
        $('labFetchSince').addEventListener('input', renderControls);
        $('labImport').addEventListener('click', doImport);
        $('labJobCancel').addEventListener('click', cancelJob);
        $('labCostsFit').addEventListener('click', doFitCosts);
        $('labCostsRemove').addEventListener('click', doRemoveCalibration);
        $('labCostsJobCancel').addEventListener('click', cancelJob);
        $('labCheckRun').addEventListener('click', doCheck);
        $('labCheckJobCancel').addEventListener('click', cancelJob);
        $('labRecordingLink').addEventListener('click', openRecordingSettings);

        wirePicker('labDrop', 'labFile', 'history');
        wirePicker('labCostsDrop', 'labCostsFile', 'costs');
        wirePicker('labCheckDrop', 'labCheckFile', 'check', checkPrereqsReady);

        render();          // the Lab's onShow() (lab.js) reads the store when the Lab is shown
        recover();         // a job already running at page load (a reload mid-job) is followed from here on
        loadRecording();
    }

    document.addEventListener('DOMContentLoaded', init);

    return { open: open, close: close, refreshChips: loadData, onData: onData, onShow: sync };
})();
