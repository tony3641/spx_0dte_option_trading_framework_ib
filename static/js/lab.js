// Strategy Lab shell: draft picker, rules column and promote. Classic script, one global: StrategyLab.
//
//   StrategyLab.registerPage({ id, label, mount(container, ctx), onDraftChanged?(draft) })
//   StrategyLab.getDraft()        -> { strategy, children, hash } for the selected draft (copies)
//   StrategyLab.onDraftChange(cb) -> cb(draft) after the selection or the draft's rules change
//   StrategyLab.openDraft(name)   -> select a draft and show the Lab
//   StrategyLab.markRun(pageId, hash) / isStale(pageId) -> remember the draft hash a page's run used
//   StrategyLab.editCopyOf(live)  -> Promise: copy a live strategy to a draft, then open it
//
// Drafts live on the server (/api/lab/drafts). Nothing here places an order; a promoted strategy
// comes back from the server disarmed. The rule editor mutates the object it is given, so it is
// always handed a deep copy that the Lab owns.
const StrategyLab = (function () {
    const DRAFT_KEY = 'spx0dte.labDraft';
    const $ = (id) => document.getElementById(id);
    const esc = (s) => RuleEditor.esc(s);
    const clone = (o) => JSON.parse(JSON.stringify(o));

    let rows = [];            // [{name, parent_name, source, created, promoted, hash, strategy}]
    let current = null;       // selected draft name
    let editor = null;        // RuleEditor instance while the edit panel is open
    let editing = null;       // the deep copy the editor owns
    let saveChain = Promise.resolve();
    const pages = [];
    let activePage = null;
    const mounted = {};
    const listeners = [];
    let tryOpen = new Set();       // Try... editors open in the rules column (Tune page)
    const tryErrors = {};          // knob -> inline error text of its Try... editor
    let promoteCheck = null;       // the last promote-check answer for promoteCheckKey
    let promoteCheckKey = '';
    let promoteCheckSeq = 0;

    async function api(path, method, body) {
        const resp = await fetch('/api/lab' + path, {
            method: method || 'GET',
            cache: 'no-store',
            headers: { 'Content-Type': 'application/json' },
            body: body === undefined ? undefined : JSON.stringify(body),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok) throw new Error(data.detail || ('Request failed (' + resp.status + ')'));
        return data;
    }

    const row = (name) => rows.find(r => r.name === name) || null;
    function descendants(name) {
        const names = [name];
        let grew = true;
        while (grew) {
            grew = false;
            for (const r of rows) {
                if (!names.includes(r.name) && names.includes(r.parent_name)) { names.push(r.name); grew = true; }
            }
        }
        return names.slice(1).map(row);
    }

    // ---- model -> DOM ----
    function pickerOrder() {
        const names = new Set(rows.map(r => r.name));
        const out = [];
        const walk = (r, depth) => {
            out.push({ r, depth });
            rows.filter(c => c.parent_name === r.name).forEach(c => walk(c, depth + 1));
        };
        rows.filter(r => !r.parent_name || !names.has(r.parent_name)).forEach(r => walk(r, 0));
        return out;
    }

    function renderPicker() {
        const sel = $('labPicker');
        sel.innerHTML = pickerOrder().map(({ r, depth }) =>
            `<option value="${esc(r.name)}"${r.name === current ? ' selected' : ''}>${depth ? '\u00A0\u00A0'.repeat(depth) + '\u21B3 ' : ''}${esc(r.name)}</option>`).join('');
        const r = row(current);
        $('labDraftTag').textContent = r ? 'draft' + (r.source ? ' of ' + r.source : '') : '';
        $('labDelete').disabled = !r;
        $('labPromote').disabled = !r;
        $('labEditRules').disabled = !r;
        updatePromoteLabel();
    }

    // ---- rules column (with Try... controls while the Tune page is open) ----
    function tuneActive() {
        return activePage === 'tune' && typeof LabTune !== 'undefined' && typeof LabTune.getKnobValues === 'function';
    }

    function tryControlHtml(knob) {
        const info = LabTune.knobInfo ? LabTune.knobInfo(knob) : null;
        if (!info) return null;
        const values = LabTune.getKnobValues(knob);
        const tried = values.length > 0;
        const open = tryOpen.has(knob);
        const label = info.label || knob;
        let input;
        if (info.kind === 'time') {
            input = `<input type="time" class="lab-try-input" data-try-input="${esc(knob)}" aria-label="Value for ${esc(label)}">`;
        } else if (info.kind === 'bool') {
            input = `<select class="lab-try-input" data-try-input="${esc(knob)}" aria-label="Value for ${esc(label)}">` +
                '<option value="true">true</option><option value="false">false</option></select>';
        } else if (info.kind === 'op') {
            input = `<select class="lab-try-input" data-try-input="${esc(knob)}" aria-label="Value for ${esc(label)}">` +
                (info.options || []).map(o => `<option value="${esc(o)}">${esc(o)}</option>`).join('') + '</select>';
        } else {
            input = `<input type="text" class="lab-try-input" data-try-input="${esc(knob)}" inputmode="decimal" ` +
                `placeholder="value or value, value" aria-label="Values for ${esc(label)}">`;
        }
        const hint = info.kind === 'time' ? 'a time (HH:MM)'
            : (info.kind === 'bool' ? 'true or false'
            : (info.kind === 'op' ? (info.options || []).join(', ')
            : 'one or more numbers, separated by commas'));
        const chips = values.map((v, i) =>
            `<span class="lab-try-chip" data-try-chip="${esc(knob)}" data-value="${esc(String(v))}">` +
            `${esc(String(v))}<button type="button" class="lab-try-chip-x" data-try-remove="${esc(knob)}" data-index="${i}" ` +
            `aria-label="Remove ${esc(String(v))}">\u00D7</button>` +
            `<span class="help" tabindex="0" aria-label="Remove value explanation">?<span class="tooltip" role="tooltip">` +
            `Remove this value from the values being tried for ${esc(label)}.</span></span></span>`).join('');
        const err = tryErrors[knob]
            ? `<span class="lab-try-err" data-try-err="${esc(knob)}">${esc(tryErrors[knob])}</span>` : '';
        const box = open
            ? `<span class="lab-try-box" data-try-box="${esc(knob)}">` +
              `<span class="lab-try-chips">${chips || '<span class="lab-try-none">No values yet.</span>'}</span>` +
              `<span class="lab-try-addrow">${input}` +
              `<span class="help" tabindex="0" aria-label="Add value explanation">?<span class="tooltip" role="tooltip">` +
              `Add ${esc(hint)} for ${esc(label)}. Press Enter or click Add; several values become several variants on the Tune page.` +
              `</span></span>` +
              `<button type="button" class="lab-try-add-btn" data-try-add="${esc(knob)}">Add</button>` +
              `<span class="help" tabindex="0" aria-label="Add button explanation">?<span class="tooltip" role="tooltip">` +
              `Add the value in the field to the list being tried for ${esc(label)}.</span></span>` +
              `</span>${err}</span>` : '';
        return {
            tried: tried,
            html: `<span class="lab-try${tried ? ' has-values' : ''}" data-knob="${esc(knob)}">` +
                `<button type="button" class="lab-try-btn" data-try-toggle="${esc(knob)}" aria-expanded="${open ? 'true' : 'false'}">Try...</button>` +
                `<span class="help" tabindex="0" aria-label="Try explanation">?<span class="tooltip" role="tooltip">` +
                `Try values for ${esc(label)}: click Try..., then add ${esc(hint)}. Each value runs as a variant on the Tune page, ` +
                `and tried rules are highlighted here.</span></span>` + box + '</span>',
        };
    }

    function summaryKnobs() {
        if (!tuneActive()) return null;
        const r = row(current);
        if (!r || !r.strategy || r.strategy.parent_name) return null;   // Try only on a parent's own rules
        const knobs = {};
        // the draft's own knobs: its waves' wave{N}.*, and no entry_window.* when it has waves
        (LabTune.knobsFor ? LabTune.knobsFor(r.strategy) : LabTune.KNOB_ORDER).forEach(k => {
            const control = tryControlHtml(k);
            if (control) knobs[k] = control;
        });
        return knobs;
    }

    function renderSummary() {
        const r = row(current);
        $('labRuleName').textContent = r ? r.name : 'No draft selected';
        if (!r) {
            $('labSummary').innerHTML = '<div class="lab-empty">Create a draft with New, or copy a live strategy, to see its rules here.</div>';
            return;
        }
        const knobs = summaryKnobs();
        $('labSummary').innerHTML = RuleEditor.summaryHtml(
            r.strategy, descendants(r.name).map(c => c.strategy), knobs ? { knobs: knobs } : undefined);
    }

    function focusTryInput(knob) {
        const box = $('labSummary').querySelector('[data-try-box="' + knob + '"]');
        const input = box && box.querySelector('[data-try-input="' + knob + '"]');
        if (input && typeof input.focus === 'function') input.focus();
    }

    function addTryValue(knob) {
        const box = $('labSummary').querySelector('[data-try-box="' + knob + '"]');
        if (!box) return;
        const input = box.querySelector('[data-try-input="' + knob + '"]');
        if (!input) return;
        const parsed = LabTune.parseValues(knob, input.value);
        if (parsed.error) {
            tryErrors[knob] = parsed.error;
            renderSummary();
            focusTryInput(knob);
            return;
        }
        delete tryErrors[knob];
        LabTune.setKnobValues(knob, LabTune.getKnobValues(knob).concat(parsed.values));
        renderSummary();
        focusTryInput(knob);
    }

    function onSummaryClick(e) {
        const toggle = e.target.closest('[data-try-toggle]');
        if (toggle) {
            const knob = toggle.dataset.tryToggle;
            if (tryOpen.has(knob)) tryOpen.delete(knob); else tryOpen.add(knob);
            renderSummary();
            if (tryOpen.has(knob)) focusTryInput(knob);
            return;
        }
        const remove = e.target.closest('[data-try-remove]');
        if (remove) {
            const knob = remove.dataset.tryRemove;
            delete tryErrors[knob];
            LabTune.removeKnobValue(knob, Number(remove.dataset.index));
            renderSummary();
            return;
        }
        const add = e.target.closest('[data-try-add]');
        if (add) addTryValue(add.dataset.tryAdd);
    }

    function onSummaryKey(e) {
        if (!e.target || !e.target.matches || !e.target.matches('[data-try-input]')) return;
        if (e.key === 'Enter') {
            e.preventDefault();
            addTryValue(e.target.dataset.tryInput);
        } else if (e.key === ',' && e.target.tagName === 'INPUT' && e.target.type === 'text'
                   && e.target.value.trim() !== '') {
            e.preventDefault();
            addTryValue(e.target.dataset.tryInput);
        }
    }

    function fillCopySelect() {
        const sel = $('labCopySelect');
        const keep = sel.value;
        const live = (typeof state !== 'undefined' && state.strategies) || [];
        sel.innerHTML = live.map(s => `<option value="${esc(s.name)}">${esc(s.name)}</option>`).join('');
        if (keep && live.some(s => s.name === keep)) sel.value = keep;
        $('labCopy').disabled = live.length === 0;
    }

    function renderAll() { renderPicker(); renderSummary(); }

    // ---- draft access ----
    function getDraft() {
        const r = row(current);
        if (!r) return { strategy: null, children: [], hash: null };
        return { strategy: clone(r.strategy), children: descendants(r.name).map(c => clone(c.strategy)), hash: r.hash };
    }

    function emit() {
        const d = getDraft();
        listeners.slice().forEach(cb => { try { cb(d); } catch (e) { console.error(e); } });
        pages.forEach(p => { if (p.onDraftChanged && mounted[p.id]) { try { p.onDraftChanged(d); } catch (e) { console.error(e); } } });
    }

    async function refresh(select) {
        const data = await api('/drafts');
        rows = data.drafts || [];
        if (select && row(select)) current = select;
        if (!row(current)) {
            let saved = null;
            try { saved = localStorage.getItem(DRAFT_KEY); } catch (e) { /* storage blocked */ }
            current = row(saved) ? saved : (rows[0] ? rows[0].name : null);
        }
        await refreshPromoteCheck();
        renderAll();
        syncEditor();
        emit();
    }

    function select(name) {
        current = name;
        try { localStorage.setItem(DRAFT_KEY, name || ''); } catch (e) { /* storage blocked */ }
        renderAll();
        syncEditor();
        emit();
        refreshPromoteCheck();
    }

    // The normal draft edit path (the rule editor and Apply to draft both use it): save the
    // strategy dict, re-read the drafts, repaint and tell every page the draft changed.
    async function saveDraft(strategy) {
        const r = row(current);
        if (!r) throw new Error('No draft selected.');
        await api('/drafts/' + encodeURIComponent(r.name), 'PUT', strategy);
        await refresh();
    }

    function toast(msg, kind) {
        if (typeof showOrderToast === 'function') showOrderToast(msg, kind || 'info');
    }

    // ---- rule editor panel ----
    function closeEditor() {
        if (editor) { editor.destroy(); editor = null; editing = null; }
        $('labRulePanel').style.display = 'none';
        $('labRuleErrors').innerHTML = '';
    }

    function syncEditor() {
        if (!editor) return;
        const r = row(current);
        if (!r) { closeEditor(); return; }
        editing = clone(r.strategy);
        $('labRulePanelTitle').textContent = 'Edit rules: ' + r.name;
        editor.setStrategy(editing);
    }

    function openEditor() {
        const r = row(current);
        if (!r) return;
        if (!editor) {
            editing = clone(r.strategy);
            $('labRulePanelTitle').textContent = 'Edit rules: ' + r.name;
            editor = RuleEditor.mount($('labRuleHost'), editing, {
                nameLocked: true,
                onChange: onEditorChange,
                allStrategies: () => rows.map(x => x.strategy),
            });
        }
        $('labRulePanel').style.display = '';
    }

    function onEditorChange() {
        if (!editor) return;
        const errs = editor.validate();
        $('labRuleErrors').innerHTML = errs.map(e => `<div>${esc(e)}</div>`).join('');
        if (errs.length) return;
        const strategy = clone(editor.getStrategy());
        const name = current;
        saveChain = saveChain.then(async () => {
            try {
                await api('/drafts/' + encodeURIComponent(name), 'PUT', strategy);
                const data = await api('/drafts');
                rows = data.drafts || [];
                renderAll();
                emit();
                refreshPromoteCheck();
            } catch (e) {
                $('labRuleErrors').innerHTML = `<div>${esc(e.message)}</div>`;
            }
        });
    }

    // ---- actions ----
    async function newDraft() {
        const r = await api('/drafts/new', 'POST', {});
        await refresh(r.name);
    }

    async function copyFromLive(liveName) {
        if (!liveName) return;
        const r = await api('/drafts/copy', 'POST', { live_name: liveName });
        await refresh(r.names[0]);
    }

    function showLab() {
        if (typeof switchTab === 'function' && (typeof state === 'undefined' || state.activeTab !== 'lab')) switchTab('lab');
    }

    async function editCopyOf(liveName) {
        await copyFromLive(liveName);
        showLab();
    }

    function openDraft(name) {
        showLab();
        if (row(name)) { select(name); return Promise.resolve(); }
        return refresh(name);
    }

    function askDelete() {
        const r = row(current);
        if (!r) return;
        const kids = descendants(r.name);
        $('labConfirmBody').textContent = `Delete draft "${r.name}"` +
            (kids.length ? ` and ${kids.length} draft${kids.length === 1 ? '' : 's'} that depend on it` : '') +
            '? Live strategies are not affected.';
        $('labConfirm').classList.remove('hidden');
    }

    async function doDelete() {
        $('labConfirm').classList.add('hidden');
        const name = current;
        if (!name) return;
        try {
            await api('/drafts/' + encodeURIComponent(name), 'DELETE');
            current = null;
            await refresh();
        } catch (e) { toast(e.message, 'err'); }
    }

    // ---- promote ----
    function liveStrategies() {
        const s = (typeof state !== 'undefined' && state.strategies) || [];
        return Array.isArray(s) ? s : [];
    }

    function liveNames() { return liveStrategies().map(s => s.name); }

    function promoteKey(r) { return r ? r.name + ':' + r.hash : ''; }

    function updatePromoteLabel() {
        const btn = $('labPromote');
        if (!btn) return;
        const r = row(current);
        const unchecked = r && promoteCheckKey === promoteKey(r) && promoteCheck && promoteCheck.status === 'unchecked';
        btn.textContent = unchecked ? 'Promote (unchecked)' : 'Promote to live';
    }

    async function refreshPromoteCheck() {
        const r = row(current);
        const seq = ++promoteCheckSeq;
        if (!r) { promoteCheck = null; promoteCheckKey = ''; updatePromoteLabel(); return; }
        const key = promoteKey(r);
        try {
            const chk = await api('/drafts/' + encodeURIComponent(r.name) + '/promote-check');
            if (seq !== promoteCheckSeq) return;
            if (promoteKey(row(current)) !== key) return;      // the draft or its rules changed meantime
            promoteCheck = chk;
            promoteCheckKey = key;
        } catch (e) {
            if (seq !== promoteCheckSeq) return;
            if (promoteKey(row(current)) !== key) return;
            promoteCheck = null;
            promoteCheckKey = key;
        }
        updatePromoteLabel();
    }

    async function openPromote() {
        const r = row(current);
        if (!r) return;
        const names = [r.name].concat(descendants(r.name).map(c => c.name));
        const liveByName = {};
        liveStrategies().forEach(s => { liveByName[s.name] = s; });
        const clashes = names.filter(n => Object.prototype.hasOwnProperty.call(liveByName, n));
        const armedClash = clashes.find(n => liveByName[n] && liveByName[n].armed);
        let html = `<div>Promote <strong>${esc(r.name)}</strong>` +
            (names.length > 1 ? ` with ${names.length - 1} child ${names.length === 2 ? 'strategy' : 'strategies'}` : '') +
            ' to the live Strategies list. It arrives disarmed with auto-execute off.</div>';
        if (clashes.length) {
            html += `<div class="lab-error">A live strategy named "${esc(clashes[0])}" already exists.</div>` +
                '<label class="lab-choice"><input type="radio" name="labClash" id="labPromoteOverwrite" value="overwrite"' +
                (armedClash ? ' disabled' : '') + '> Overwrite the live strategy (only allowed while it is disarmed)</label>' +
                '<span class="help" tabindex="0" aria-label="Overwrite explanation">?<span class="tooltip" role="tooltip">Replace the live strategy\'s rules with this draft\'s rules. It is only allowed while the live strategy is disarmed, and the promoted strategy always arrives disarmed with auto-execute off.</span></span>' +
                (armedClash ? `<div class="lab-error" id="labPromoteOverwriteWhy">Overwrite is off: live strategy "${esc(armedClash)}" is armed. Disarm it on the Strategies tab before overwriting.</div>` : '') +
                '<label class="lab-choice"><input type="radio" name="labClash" id="labPromoteRename" value="rename" checked> Rename the promoted draft</label>' +
                '<span class="help" tabindex="0" aria-label="Rename explanation">?<span class="tooltip" role="tooltip">Promote this draft under a new live name instead of overwriting the live strategy that already has its name.</span></span>' +
                `<label class="lab-choice">New name <input type="text" id="labPromoteName" value="${esc(r.name + '-live')}"></label>` +
                '<span class="help" tabindex="0" aria-label="New name explanation">?<span class="tooltip" role="tooltip">The name the promoted strategy gets in the live Strategies list. It must not match another live strategy.</span></span>';
        }
        let check;
        try {
            check = await api('/drafts/' + encodeURIComponent(r.name) + '/promote-check');
        } catch (e) {
            check = { status: 'error', message: 'The promote check could not be read: ' + e.message, held_out_net: null };
        }
        const key = promoteKey(r);
        if (promoteKey(row(current)) === key) {
            promoteCheck = check;
            promoteCheckKey = key;
            updatePromoteLabel();
        }
        if (check.status === 'warn') {
            html += `<div class="lab-promote-check lab-promote-warn" id="labPromoteWarn">` +
                `<strong>Held-out check warning</strong><div>${esc(check.message)}</div></div>` +
                '<label class="lab-choice lab-promote-ack"><input type="checkbox" id="labPromoteAck"> ' +
                'I understand the held-out warning and want to promote anyway</label>' +
                '<span class="help" tabindex="0" aria-label="Acknowledgement explanation">?<span class="tooltip" role="tooltip">' +
                'The newest eligible replay or replay-tune run on these rules did badly on its held-out span (see the message ' +
                'above). Promote stays off until you tick this box; it is a warning the server also enforces, not a hard stop.</span></span>';
        } else if (check.status === 'unchecked') {
            html += `<div class="lab-promote-check" id="labPromoteUnchecked">Promote (unchecked): ${esc(check.message)}</div>`;
        } else if (check.status === 'ok') {
            html += `<div class="lab-promote-check" id="labPromoteOk">${esc(check.message)}</div>`;
        } else if (check.status === 'error') {
            html += `<div class="lab-promote-check lab-error" id="labPromoteCheckError">${esc(check.message)}</div>`;
        }
        html += '<div class="lab-error" id="labPromoteError"></div>';
        const modalBody = $('labPromoteBody');
        modalBody.dataset.clash = clashes.length ? '1' : '';
        modalBody.dataset.check = check.status || 'unchecked';
        modalBody.dataset.promoteDraft = r.name;       // post to the draft this dialog was opened for
        modalBody.innerHTML = html;
        const confirm = $('labPromoteConfirm');
        confirm.textContent = check.status === 'unchecked' ? 'Promote (unchecked)' : 'Promote (disarmed)';
        confirm.disabled = check.status === 'warn';
        const ack = $('labPromoteAck');
        if (ack) ack.addEventListener('change', () => { confirm.disabled = !ack.checked; });
        $('labPromoteModal').classList.remove('hidden');
    }

    async function doPromote() {
        const modalBody = $('labPromoteBody');
        const name = modalBody.dataset.promoteDraft;
        if (!name) return;
        const status = modalBody.dataset.check || '';
        const ack = $('labPromoteAck');
        if (status === 'warn' && !(ack && ack.checked)) {
            $('labPromoteError').textContent = 'Tick the acknowledgement to promote despite the held-out warning.';
            return;
        }
        const body = { on_clash: 'refuse' };
        if (modalBody.dataset.clash) {
            const mode = document.querySelector('input[name="labClash"]:checked');
            body.on_clash = mode ? mode.value : 'refuse';
            if (body.on_clash === 'rename') body.new_name = $('labPromoteName').value.trim();
        }
        if (status === 'warn' && ack && ack.checked) body.acknowledged = true;
        try {
            const out = await api('/drafts/' + encodeURIComponent(name) + '/promote', 'POST', body);
            $('labPromoteModal').classList.add('hidden');
            toast('Promoted ' + out.promoted.join(', ') + ' (disarmed). Arm it on the Strategies tab.', 'ok');
            await refresh();
        } catch (e) {
            $('labPromoteError').textContent = e.message;
        }
    }

    // ---- recent runs menu ----
    // Lists only the reloadable kinds (replay, tune) from GET /api/lab/runs; choosing one reads
    // GET /api/lab/runs/{id}, opens its page and hands the record to that page's showRun. All
    // server text is rendered with textContent, never as HTML.
    const RUN_KINDS = { replay: 'Replay', tune: 'Tune' };
    let runsOpen = false;
    let runsSeq = 0;

    function localTime(iso) {
        if (!iso) return '';
        const d = new Date(iso);
        if (isNaN(d.getTime())) return String(iso);
        return d.toLocaleString([], { year: 'numeric', month: 'short', day: 'numeric',
                                      hour: '2-digit', minute: '2-digit' });
    }

    function runsNotice(className, text) {
        const div = document.createElement('div');
        div.className = className;
        div.textContent = text;
        return div;
    }

    function setRunsOpen(open) {
        runsOpen = open;
        const menu = $('labRunsMenu');
        const btn = $('labRunsBtn');
        if (!menu || !btn) return;
        menu.classList.toggle('hidden', !open);
        btn.setAttribute('aria-expanded', open ? 'true' : 'false');
        if (!open) runsSeq += 1;
    }

    function renderRuns(runs) {
        const menu = $('labRunsMenu');
        menu.textContent = '';
        const reloadable = (runs || []).filter(r => r &&
            Object.prototype.hasOwnProperty.call(RUN_KINDS, r.kind));
        if (!reloadable.length) {
            menu.appendChild(runsNotice('lab-runs-empty', 'No runs yet.'));
            return;
        }
        reloadable.forEach(r => {
            const item = document.createElement('button');
            item.type = 'button';
            item.className = 'lab-runs-item';
            item.setAttribute('role', 'menuitem');
            item.dataset.runId = r.run_id;
            item.dataset.kind = r.kind;
            const top = document.createElement('span');
            top.className = 'lab-runs-top';
            const kind = document.createElement('span');
            kind.className = 'lab-runs-kind';
            kind.textContent = RUN_KINDS[r.kind];
            top.appendChild(kind);
            if (r.strategy_name) {
                const name = document.createElement('span');
                name.className = 'lab-runs-name';
                name.textContent = r.strategy_name;
                top.appendChild(name);
            }
            const time = document.createElement('span');
            time.className = 'lab-runs-time';
            time.textContent = localTime(r.created);
            top.appendChild(time);
            item.appendChild(top);
            if (r.headline) {
                const headline = document.createElement('span');
                headline.className = 'lab-runs-headline';
                headline.textContent = r.headline;
                item.appendChild(headline);
            }
            menu.appendChild(item);
        });
    }

    async function loadRuns() {
        const menu = $('labRunsMenu');
        const seq = ++runsSeq;
        menu.textContent = '';
        menu.appendChild(runsNotice('lab-runs-empty', 'Loading runs...'));
        try {
            const data = await api('/runs');
            if (seq !== runsSeq || !runsOpen) return;
            renderRuns(data && data.runs);
        } catch (e) {
            if (seq !== runsSeq || !runsOpen) return;
            menu.textContent = '';
            menu.appendChild(runsNotice('lab-runs-error', 'Could not load recent runs: ' + e.message));
        }
    }

    function showRunRecord(record) {
        const pageId = record && record.kind === 'replay' ? 'replay'
            : (record && record.kind === 'tune' ? 'tune' : null);
        if (!pageId || !record.result) return;
        showLab();
        showPage(pageId);
        const page = pageId === 'replay' ? window.LabReplay : window.LabTune;
        if (page && typeof page.showRun === 'function') page.showRun(record);
    }

    async function chooseRun(runId) {
        const menu = $('labRunsMenu');
        menu.textContent = '';
        menu.appendChild(runsNotice('lab-runs-empty', 'Loading run...'));
        let record;
        try {
            record = await api('/runs/' + encodeURIComponent(runId));
        } catch (e) {
            if (runsOpen) {
                menu.textContent = '';
                menu.appendChild(runsNotice('lab-runs-error', 'Could not load this run: ' + e.message));
            } else {
                toast('Could not load this run: ' + e.message, 'err');
            }
            return;
        }
        setRunsOpen(false);
        showRunRecord(record);
    }

    // ---- pages (segmented control) ----
    // One-line purpose of each page, shown in the "?" chip beside its tab.
    const PAGE_HELP = {
        mc: 'Monte Carlo stress-tests the selected draft on simulated paths: percentiles, win rate, drawdown, ruin and sweeps.',
        replay: 'Replay runs the selected draft on the real days in your price history and splits them into a tuned and a held-out span.',
        tune: 'Tune tries a few values for the rules you picked with Try... on Replay days or Monte Carlo and compares the held-out columns.',
    };

    function renderSeg() {
        const seg = $('labSeg');
        seg.style.display = pages.length ? '' : 'none';
        seg.innerHTML = pages.map(p => {
            const tip = PAGE_HELP[p.id] || ('Open the ' + p.label + ' page for the selected draft.');
            return `<span class="lab-seg-item"><button role="tab" data-page="${esc(p.id)}" class="${p.id === activePage ? 'active' : ''}">${esc(p.label)}</button>` +
                `<span class="help" tabindex="0" aria-label="${esc(p.label)} page explanation">?<span class="tooltip" role="tooltip">${esc(tip)}</span></span></span>`;
        }).join('');
        $('labSimPage').style.display = pages.length ? 'none' : '';
        pages.forEach(p => { const c = $('labPages').querySelector(`[data-page-host="${p.id}"]`); if (c) c.style.display = p.id === activePage ? '' : 'none'; });
    }

    function showPage(id) {
        activePage = id;
        const p = pages.find(x => x.id === id);
        if (p && !mounted[id]) {
            const host = document.createElement('div');
            host.dataset.pageHost = id;
            $('labPages').appendChild(host);
            mounted[id] = host;
            p.mount(host, { getDraft, onDraftChange, openDraft, editCopyOf, markRun, isStale, saveDraft });
            if (p.onDraftChanged) p.onDraftChanged(getDraft());
        }
        renderSeg();
        renderSummary();
    }

    function registerPage(page) {
        if (!page || !page.id || pages.some(p => p.id === page.id)) return;
        pages.push(page);
        if (!activePage) activePage = page.id;
        if (activePage === page.id) showPage(page.id); else renderSeg();
    }

    // Stale tracking: a page records the draft hash its last run used; isStale is true while a run
    // exists for that page and the draft's current hash differs.
    const runs = {};
    function markRun(pageId, hash) {
        if (hash == null) delete runs[pageId]; else runs[pageId] = hash;
    }
    function isStale(pageId) {
        return Object.prototype.hasOwnProperty.call(runs, pageId) && runs[pageId] !== getDraft().hash;
    }

    function onDraftChange(cb) { if (typeof cb === 'function') listeners.push(cb); }

    // ---- wiring ----
    function onShow() {
        fillCopySelect();
        refresh().catch(e => toast(e.message, 'err'));
        if (typeof LabData !== 'undefined') LabData.onShow();      // the Data chip, a running job, the first-run drawer
    }

    function init() {
        if (!$('labTab')) return;
        $('labPicker').addEventListener('change', (e) => select(e.target.value));
        $('labNew').addEventListener('click', () => newDraft().catch(e => toast(e.message, 'err')));
        $('labCopy').addEventListener('click', () => copyFromLive($('labCopySelect').value).catch(e => toast(e.message, 'err')));
        $('labCopySelect').addEventListener('mousedown', fillCopySelect);
        $('labDelete').addEventListener('click', askDelete);
        $('labConfirmNo').addEventListener('click', () => $('labConfirm').classList.add('hidden'));
        $('labConfirmYes').addEventListener('click', doDelete);
        $('labPromote').addEventListener('click', openPromote);
        $('labPromoteCancel').addEventListener('click', () => $('labPromoteModal').classList.add('hidden'));
        $('labPromoteConfirm').addEventListener('click', doPromote);
        $('labEditRules').addEventListener('click', openEditor);
        $('labRuleDone').addEventListener('click', closeEditor);
        $('labRulesToggle').addEventListener('click', () => {
            const open = $('labRules').classList.toggle('open');
            $('labRulesToggle').setAttribute('aria-expanded', open ? 'true' : 'false');
        });
        $('labRulesClose').addEventListener('click', () => {
            $('labRules').classList.remove('open');
            $('labRulesToggle').setAttribute('aria-expanded', 'false');
        });
        $('labSeg').addEventListener('click', (e) => {
            const b = e.target.closest('button[data-page]');
            if (b) showPage(b.dataset.page);
        });
        $('labRunsBtn').addEventListener('click', () => {
            if (runsOpen) setRunsOpen(false); else { setRunsOpen(true); loadRuns(); }
        });
        $('labRunsMenu').addEventListener('click', (e) => {
            const item = e.target.closest('button[data-run-id]');
            if (!item) return;
            e.stopPropagation();          // choosing must not look like a click outside the menu
            chooseRun(item.dataset.runId);
        });
        document.addEventListener('click', (e) => {
            if (!runsOpen) return;
            const wrap = $('labRuns');
            if (wrap && !wrap.contains(e.target)) setRunsOpen(false);
        });
        document.addEventListener('keydown', (e) => {
            if (e.key !== 'Escape' || !runsOpen) return;
            setRunsOpen(false);
            const btn = $('labRunsBtn');
            if (btn) btn.focus();
        });
        $('labSummary').addEventListener('click', onSummaryClick);
        $('labSummary').addEventListener('keydown', onSummaryKey);
        if (typeof LabTune !== 'undefined' && typeof LabTune.onTriesChange === 'function') {
            LabTune.onTriesChange(() => { if (tuneActive()) renderSummary(); });
        }
        renderAll();
        fillCopySelect();
    }

    document.addEventListener('DOMContentLoaded', init);

    return { registerPage, getDraft, onDraftChange, openDraft, editCopyOf, markRun, isStale, onShow, saveDraft };
})();
