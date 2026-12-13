// Strategy Lab "Data & costs" drawer, box 1 (price history), and the Data chip in the Lab header.
// Classic script, one global: LabData.
//
//   LabData.open()          -> slide the drawer in from the right and re-read what it shows. Box 1 is the only
//                              box built so far; boxes 2 and 3 are empty, hidden containers in index.html
//   LabData.close()
//   LabData.refreshChips()  -> Promise: re-read GET /api/lab/data and repaint the Data chip and box 1
//   LabData.onShow()        -> called by lab.js whenever the Lab tab is shown: refresh, pick up a job that is
//                              already running, and open the drawer by itself when it is needed (maybeAutoOpen)
//
// Box 1 shows the history store's status and its excluded days, Fetch from IB (the history_fetch job) and
// Import CSV (an upload, then the history_import job). Both run as Lab jobs on the shared heavy-job slot: the
// page follows one job at a time by polling GET /api/lab/jobs/{id}, and finds a job that was already running
// when the page loaded through GET /api/lab/jobs/active. Nothing here places an order; Fetch only reads
// market data, on the server's paced data lane.
const LabData = (function () {
    'use strict';
    const SEEN_KEY = 'spx0dte.labDataSeen';       // sessionStorage: this tab has had the drawer open
    const POLL_MS = 600;
    const POLL_FAILURES = 3;                      // consecutive failed status reads before the page gives up
    const TERMINAL = ['done', 'error', 'cancelled'];
    const SERIES = ['SPX', 'VIX1D', 'VIX'];
    const JOB_TITLES = { history_fetch: 'Fetching history from IB', history_import: 'Importing price files' };

    const $ = (id) => document.getElementById(id);

    let data = null;            // the last GET /api/lab/data answer; null until the first one arrives
    let dataError = false;      // the last read failed
    let job = null;             // the job this page follows: {id, kind, state, progress, message, cancelling}
    let pollTimer = null;
    let pollFailures = 0;
    let staged = [];            // File objects chosen for the next import
    let sending = false;        // an upload or a job request is in flight
    let outcome = null;         // {tone: ok|err|note, text}: how the last action ended
    let attention = false;      // a job was already running when the page loaded: open the drawer once
    let isOpen = false;
    let lastFocus = null;
    let seenInMemory = false;   // stands in for sessionStorage when the browser blocks it

    function plural(n, one, many) { return n + ' ' + (n === 1 ? one : (many || one + 's')); }

    function detailText(detail) {
        if (Array.isArray(detail)) return detail.map(d => (d && d.msg) ? d.msg : String(d)).join('; ');
        return detail ? String(detail) : '';
    }

    async function api(path, method, body) {
        const resp = await fetch('/api/lab' + path, {
            method: method || 'GET',
            cache: 'no-store',
            headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
            body: body === undefined ? undefined : JSON.stringify(body),
        });
        const payload = await resp.json().catch(() => null);
        if (!resp.ok) {
            const err = new Error(detailText(payload && payload.detail) || ('Request failed (' + resp.status + ')'));
            err.status = resp.status;
            throw err;
        }
        return payload;
    }

    async function uploadFiles(files) {
        const form = new FormData();
        files.forEach(f => form.append('files', f, f.name));
        form.append('purpose', 'history');
        const resp = await fetch('/api/lab/uploads', { method: 'POST', body: form });
        const payload = await resp.json().catch(() => null);
        if (!resp.ok) throw new Error(detailText(payload && payload.detail) || ('Upload failed (' + resp.status + ')'));
        return payload.upload_id;
    }

    function toast(msg, kind) {
        if (typeof showOrderToast === 'function') showOrderToast(msg, kind || 'info');
    }

    function seenFirstRun() {
        try { return sessionStorage.getItem(SEEN_KEY) === '1'; } catch (e) { return seenInMemory; }
    }

    function markSeen() {
        seenInMemory = true;
        try { sessionStorage.setItem(SEEN_KEY, '1'); } catch (e) { /* blocked: the in-memory flag lasts until a reload */ }
    }

    const busyJob = () => !!job && !TERMINAL.includes(job.state);
    const labShown = () => typeof state !== 'undefined' && state.activeTab === 'lab';
    const jobTitle = (kind) => JOB_TITLES[kind] || ('Job running: ' + String(kind || 'unknown').replace(/_/g, ' '));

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

    // ---- painting ----
    function setChip(el, tone, text) {
        el.className = 'lab-chip chip' + (tone ? ' ' + tone : '');
        el.textContent = text;
    }

    function renderChip() {
        const chip = $('labChipData');
        const pill = $('labHistPill');
        if (dataError) { setChip(chip, 'down', 'Data: unavailable'); setChip(pill, 'down', 'unavailable'); return; }
        if (!data) { setChip(chip, '', 'Data: ...'); setChip(pill, '', '...'); return; }
        const h = data.history;
        if (h.usable > 0) {
            setChip(chip, 'up', 'Data: ' + plural(h.usable, 'day'));
            setChip(pill, 'up', plural(h.usable, 'day'));
        } else {
            setChip(chip, 'accent', h.days > 0 ? 'Data: no usable days' : 'Data: none');
            setChip(pill, 'accent', h.days > 0 ? 'no usable days' : 'none');
        }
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
        $('labJob').hidden = !j;
        if (!j) return;
        const pct = Math.max(0, Math.min(100, Math.round((j.progress || 0) * 100)));
        $('labJobTitle').textContent = jobTitle(j.kind) + (j.cancelling ? ' (cancelling...)' : '');
        $('labJobPct').textContent = pct + '%';
        $('labJobFill').style.width = pct + '%';
        $('labJobBar').setAttribute('aria-valuenow', String(pct));
        $('labJobMsg').textContent = j.message || '';
        $('labJobCancel').disabled = !!j.cancelling;
        $('labJobHint').textContent = 'The Lab runs one heavy job at a time, so replays and tunes wait until this one ends.';
    }

    function renderOutcome() {
        const el = $('labOutcome');
        el.hidden = !outcome;
        el.dataset.tone = outcome ? outcome.tone : '';
        el.textContent = outcome ? outcome.text : '';
    }

    function bytesText(n) {
        if (n >= 1024 * 1024) return (n / (1024 * 1024)).toFixed(1) + ' MB';
        return Math.max(1, Math.round(n / 1024)) + ' KB';
    }

    function renderStaged() {
        const el = $('labStaged');
        if (!staged.length) { el.textContent = 'No files chosen yet.'; return; }
        const total = staged.reduce((sum, f) => sum + f.size, 0);
        el.textContent = plural(staged.length, 'file') + ' chosen (' + bytesText(total) + '): ' +
            staged.map(f => f.name).join(', ');
    }

    // Why Fetch is off, or '' when it can run. IB comes first: it is the reason that does not go away.
    function fetchReason() {
        if (dataError) return 'The history status could not be read, so fetching is off until the server answers.';
        if (!data) return 'Checking whether IB is connected...';
        if (!data.ib_connected) {
            return 'IB is not connected, so there is nothing to fetch from. Connect TWS or Gateway, then open this panel again.';
        }
        if (busyJob()) return 'Another job is running (see above); fetching waits for it.';
        if (!data.history.days && !$('labFetchSince').value) return 'The store is empty: choose the first day to fetch.';
        return '';
    }

    function renderControls() {
        const why = fetchReason();
        $('labFetch').disabled = !!why || sending;
        $('labFetchWhy').textContent = why;
        $('labImport').disabled = !staged.length || busyJob() || sending;
    }

    function render() {
        renderChip();
        $('labHistStatus').textContent = statusText();
        renderCoverage();
        renderJob();
        renderOutcome();
        renderStaged();
        renderControls();
    }

    function showOutcome(tone, text) { outcome = { tone: tone, text: text }; renderOutcome(); }
    function clearOutcome() { outcome = null; renderOutcome(); }

    // ---- data ----
    async function loadData() {
        try {
            data = await api('/data');
            dataError = false;
        } catch (e) {
            dataError = true;
        }
        render();
    }

    // A job that was already running when the page loaded (a reload mid-fetch, say): follow it again.
    async function recover() {
        if (job) return;
        try {
            const active = await api('/jobs/active');
            if (active && active.job_id && !job) { attention = !isOpen; follow(active); }
        } catch (e) { /* the server is not answering yet; the next time the Lab is shown asks again */ }
    }

    function sync() {
        return Promise.all([loadData(), recover()]).then(maybeAutoOpen);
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
    function show() {
        if (isOpen) return;
        isOpen = true;
        attention = false;                             // it is open now: nothing left to draw attention to
        markSeen();
        lastFocus = document.activeElement;
        $('labChipData').setAttribute('aria-expanded', 'true');
        const drawer = $('labDataDrawer');
        $('labDataScrim').classList.remove('hidden');
        drawer.classList.remove('hidden');
        void drawer.offsetWidth;                       // commit the closed position so the slide-in animates
        drawer.classList.add('open');
        drawer.focus();
    }

    function open() {
        show();
        return Promise.all([loadData(), recover()]);   // IB may have connected, files may have been added
    }

    function close() {
        if (!isOpen) return;
        isOpen = false;
        $('labChipData').setAttribute('aria-expanded', 'false');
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
        job = {
            id: info.job_id, kind: info.kind || '', state: info.state || 'queued',
            progress: info.progress || 0, message: info.message || '', cancelling: false,
        };
        pollFailures = 0;
        clearOutcome();
        render();
        schedulePoll();
    }

    function schedulePoll() {
        clearTimeout(pollTimer);
        pollTimer = setTimeout(poll, POLL_MS);
    }

    async function poll() {
        const mine = job;
        if (!mine) return;
        let status;
        try {
            status = await api('/jobs/' + encodeURIComponent(mine.id));
        } catch (e) {
            if (job !== mine) return;
            if (e.status === 404) { lost(mine, 'The server no longer knows this job (it may have restarted).'); return; }
            pollFailures += 1;
            if (pollFailures >= POLL_FAILURES) {
                lost(mine, 'Lost contact with the server while the job was running. Reload the page to check on it.');
                return;
            }
            schedulePoll();
            return;
        }
        if (job !== mine) return;
        pollFailures = 0;
        mine.state = status.state;
        mine.progress = status.progress;
        mine.message = status.message;
        if (TERMINAL.includes(status.state)) { await finish(mine, status); return; }
        renderJob();
        schedulePoll();
    }

    function lost(mine, text) {
        job = null;
        attention = false;
        showOutcome('err', text);
        render();
        loadData();
    }

    function describeEnd(kind, status, result) {
        if (status.state === 'error') return { tone: 'err', text: status.message || 'The job failed.' };
        if (status.state === 'cancelled') {
            const keepsWhatWasDone = /^Cancelled after/.test(status.message || '');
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
        return { tone: 'ok', text: jobTitle(kind) + ': finished.' };
    }

    // The job is over: read its result and the store's new numbers first, then show the outcome, so the status
    // line, the chip and the outcome change together (a cancelled or failed job may have saved something too).
    async function finish(mine, status) {
        let result = null;
        if (status.state === 'done') {
            try { result = await api('/jobs/' + encodeURIComponent(mine.id) + '/result'); } catch (e) { /* the job itself succeeded */ }
        }
        await loadData();
        if (job !== mine) return;
        job = null;
        attention = false;
        const end = describeEnd(mine.kind, status, result);
        showOutcome(end.tone, end.text);
        render();
        if (!isOpen) toast(end.text, end.tone === 'err' ? 'err' : (end.tone === 'ok' ? 'ok' : 'info'));
    }

    async function cancelJob() {
        const mine = job;
        if (!mine || mine.cancelling) return;
        mine.cancelling = true;
        renderJob();
        try {
            await api('/jobs/' + encodeURIComponent(mine.id) + '/cancel', 'POST');
        } catch (e) {
            mine.cancelling = false;
            renderJob();
            showOutcome('err', e.message);
        }
    }

    // ---- actions ----
    function stage(fileList) {
        const all = Array.from(fileList || []);
        const isCsv = (f) => /\.csv$/i.test(f.name);
        staged = all.filter(isCsv);
        const skipped = all.filter(f => !isCsv(f)).map(f => f.name);
        if (skipped.length) showOutcome('note', 'Only .csv files can be imported. Left out: ' + skipped.join(', ') + '.');
        else clearOutcome();
        renderStaged();
        renderControls();
    }

    // Start a job and follow it. ``used`` runs once the server has accepted it (the page's side of whatever
    // the job consumed); a refusal (another job is running, say) leaves everything as it was and says why.
    async function startJob(kind, params, used) {
        sending = true;
        renderControls();
        try {
            const started = await api('/jobs', 'POST', { kind: kind, params: params });
            if (used) used();
            sending = false;
            follow({ job_id: started.job_id, kind: kind, state: 'queued' });
        } catch (e) {
            sending = false;
            showOutcome('err', e.message);
            render();
        }
    }

    async function doImport() {
        if (!staged.length || busyJob() || sending) return;
        const files = staged.slice();
        const series = $('labSeries').value;
        const label = $('labLabel').value;
        sending = true;
        showOutcome('note', 'Uploading ' + plural(files.length, 'file') + '...');
        renderControls();
        let uploadId;
        try {
            uploadId = await uploadFiles(files);
        } catch (e) {
            sending = false;
            showOutcome('err', e.message);
            render();
            return;
        }
        await startJob('history_import', { upload_id: uploadId, series: series, label: label },
                       () => { staged = []; });             // the server has the files now
    }

    function doFetch() {
        if (fetchReason() || sending) return Promise.resolve();
        clearOutcome();
        const since = $('labFetchSince').value;
        return startJob('history_fetch', since ? { since: since } : {});
    }

    // ---- wiring ----
    function init() {
        if (!$('labDataDrawer')) return;
        $('labChipData').addEventListener('click', open);
        $('labDataClose').addEventListener('click', close);
        $('labDataScrim').addEventListener('click', close);
        document.addEventListener('keydown', onKey);
        $('labFetch').addEventListener('click', doFetch);
        $('labFetchSince').addEventListener('input', renderControls);
        $('labImport').addEventListener('click', doImport);
        $('labJobCancel').addEventListener('click', cancelJob);

        const drop = $('labDrop');
        const picker = $('labFile');
        ['dragenter', 'dragover'].forEach(type => drop.addEventListener(type, (e) => {
            e.preventDefault();
            drop.classList.add('over');
        }));
        ['dragleave', 'drop'].forEach(type => drop.addEventListener(type, (e) => {
            e.preventDefault();
            drop.classList.remove('over');
        }));
        drop.addEventListener('drop', (e) => stage(e.dataTransfer && e.dataTransfer.files));
        drop.addEventListener('click', () => picker.click());
        drop.addEventListener('keydown', (e) => {
            if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); picker.click(); }
        });
        picker.addEventListener('change', () => {
            stage(picker.files);
            picker.value = '';                             // choosing the same file again must still fire change
        });

        render();          // the Lab's onShow() (lab.js) reads the store when the Lab is shown
        recover();         // a job already running at page load (a reload mid-fetch) is followed from here on
    }

    document.addEventListener('DOMContentLoaded', init);

    return { open: open, close: close, refreshChips: loadData, onShow: sync };
})();
