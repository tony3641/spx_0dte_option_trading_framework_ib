// Strategy Lab job helper: the Lab's JSON calls, toasts and ONE follower for a running job. Classic script, one
// global: LabJobs. lab-data.js (the history jobs) and lab-replay.js (the replay job) both follow jobs through it,
// so the polling, the lost-contact rules and the cancel call exist once. lab.js keeps its own draft calls.
//
//   LabJobs.api(path, method?, body?)   -> Promise of the JSON payload of /api/lab<path>; a refusal throws an Error
//                                          whose message is the server's plain text and whose .status is the HTTP code
//   LabJobs.start(kind, params)         -> Promise of {job_id}; a 409 reads "A <kind> job is already running..."
//   LabJobs.active()                    -> Promise of {job_id, kind, state, progress, message}, or null when idle
//   LabJobs.follow(info, handlers)      -> the follower: {id, kind, state, progress, message, cancelling, cancel(), stop()}.
//                                          info is {job_id, kind?, state?, progress?, message?}. It polls the job every
//                                          600 ms until it ends. handlers (all optional):
//                                            onUpdate(f)            a running job's state, progress or message changed
//                                                                   (also when cancel() is asked and when it fails)
//                                            onEnd(f, status, res)  the job ended (done, error or cancelled); res is the
//                                                                   /result payload of a done job, else null. May be async
//                                            onLost(f, text)        the server lost the job or stopped answering
//                                            readResult: false      do not read /result for a done job
//                                          stop() abandons the follower (no more polls, no more handler calls); the job
//                                          itself is not touched. cancel() asks the server to cancel it (Promise).
//   LabJobs.toast(message, kind?)       -> the dashboard's order toast (info, ok or err)
//   LabJobs.detailText(detail)          -> a FastAPI error "detail" (text or a list of problems) as one string
//
// Nothing here places an order; it only starts, follows and cancels Lab jobs.
const LabJobs = (function () {
    'use strict';
    const POLL_MS = 600;
    const POLL_FAILURES = 3;                      // consecutive failed status reads before the follower gives up
    const TERMINAL = ['done', 'error', 'cancelled'];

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

    function toast(msg, kind) {
        if (typeof showOrderToast === 'function') showOrderToast(msg, kind || 'info');
    }

    // The server refuses a second heavy job with "a <kind> job is already running" (kinds as the runner names
    // them: history_import, replay, simulation). Say it the way a user would.
    function busyText(detail) {
        const m = /^an? (.+) job is already running$/.exec(detail || '');
        const what = m ? 'A ' + m[1].replace(/_/g, ' ') + ' job' : 'Another job';
        return what + ' is already running. The Lab runs one heavy job at a time: wait for it to finish, ' +
            'or cancel it, then try again.';
    }

    async function start(kind, params) {
        try {
            return await api('/jobs', 'POST', { kind: kind, params: params });
        } catch (e) {
            if (e.status === 409) e.message = busyText(e.message);
            throw e;
        }
    }

    function active() { return api('/jobs/active'); }

    function follow(info, handlers) {
        const h = handlers || {};
        const f = {
            id: info.job_id, kind: info.kind || '', state: info.state || 'queued',
            progress: info.progress || 0, message: info.message || '', cancelling: false,
            cancel: cancel, stop: stop,
        };
        let timer = null;
        let failures = 0;
        let stopped = false;

        // A handler that throws must not leave the follower half alive, and a stopped follower says nothing more.
        async function tell(fn, ...args) {
            if (stopped || !fn) return;
            try { await fn(f, ...args); } catch (e) { console.error(e); }
        }
        function schedule() {
            clearTimeout(timer);
            if (!stopped) timer = setTimeout(poll, POLL_MS);
        }
        function stop() { stopped = true; clearTimeout(timer); }
        async function lose(text) {
            await tell(h.onLost, text);
            stopped = true;
        }

        async function poll() {
            if (stopped) return;
            let status;
            try {
                status = await api('/jobs/' + encodeURIComponent(f.id));
            } catch (e) {
                if (stopped) return;
                if (e.status === 404) { await lose('The server no longer knows this job (it may have restarted).'); return; }
                failures += 1;
                if (failures >= POLL_FAILURES) {
                    await lose('Lost contact with the server while the job was running. Reload the page to check on it.');
                    return;
                }
                schedule();
                return;
            }
            if (stopped) return;
            failures = 0;
            f.state = status.state;
            f.progress = status.progress;
            f.message = status.message;
            if (TERMINAL.includes(status.state)) { await finish(status); return; }
            await tell(h.onUpdate);
            schedule();
        }

        // The job is over. A done job's result is read here, so a caller sees it together with the end.
        async function finish(status) {
            let result = null;
            if (status.state === 'done' && h.readResult !== false) {
                try { result = await api('/jobs/' + encodeURIComponent(f.id) + '/result'); } catch (e) { /* the job itself succeeded */ }
            }
            await tell(h.onEnd, status, result);
            stopped = true;
        }

        async function cancel() {
            if (f.cancelling || stopped) return;
            f.cancelling = true;
            await tell(h.onUpdate);
            try {
                await api('/jobs/' + encodeURIComponent(f.id) + '/cancel', 'POST');
            } catch (e) {
                f.cancelling = false;
                await tell(h.onUpdate);
                throw e;
            }
        }

        schedule();
        return f;
    }

    return { api: api, start: start, active: active, follow: follow, toast: toast, detailText: detailText,
             TERMINAL: TERMINAL };
})();
