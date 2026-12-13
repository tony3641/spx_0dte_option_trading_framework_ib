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

    async function api(path, method, body) {
        const resp = await fetch('/api/lab' + path, {
            method: method || 'GET',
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
    }

    function renderSummary() {
        const r = row(current);
        $('labRuleName').textContent = r ? r.name : 'No draft selected';
        $('labSummary').innerHTML = r
            ? RuleEditor.summaryHtml(r.strategy, descendants(r.name).map(c => c.strategy))
            : '<div class="lab-empty">Create a draft with New, or copy a live strategy, to see its rules here.</div>';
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
    function liveNames() { return ((typeof state !== 'undefined' && state.strategies) || []).map(s => s.name); }

    function openPromote() {
        const r = row(current);
        if (!r) return;
        const names = [r.name].concat(descendants(r.name).map(c => c.name));
        const live = liveNames();
        const clashes = names.filter(n => live.includes(n));
        let html = `<div>Promote <strong>${esc(r.name)}</strong>` +
            (names.length > 1 ? ` with ${names.length - 1} child ${names.length === 2 ? 'strategy' : 'strategies'}` : '') +
            ' to the live Strategies list. It arrives disarmed with auto-execute off.</div>';
        if (clashes.length) {
            html += `<div class="lab-error">A live strategy named "${esc(clashes[0])}" already exists.</div>` +
                '<label class="lab-choice"><input type="radio" name="labClash" id="labPromoteOverwrite" value="overwrite"> Overwrite the live strategy (only allowed while it is disarmed)</label>' +
                `<label class="lab-choice"><input type="radio" name="labClash" id="labPromoteRename" value="rename" checked> Rename the promoted draft <input type="text" id="labPromoteName" value="${esc(r.name + '-live')}"></label>`;
        }
        html += '<div class="lab-error" id="labPromoteError"></div>';
        $('labPromoteBody').dataset.clash = clashes.length ? '1' : '';
        $('labPromoteBody').innerHTML = html;
        $('labPromoteModal').classList.remove('hidden');
    }

    async function doPromote() {
        const r = row(current);
        if (!r) return;
        const body = { on_clash: 'refuse' };
        if ($('labPromoteBody').dataset.clash) {
            const mode = document.querySelector('input[name="labClash"]:checked');
            body.on_clash = mode ? mode.value : 'refuse';
            if (body.on_clash === 'rename') body.new_name = $('labPromoteName').value.trim();
        }
        try {
            const out = await api('/drafts/' + encodeURIComponent(r.name) + '/promote', 'POST', body);
            $('labPromoteModal').classList.add('hidden');
            toast('Promoted ' + out.promoted.join(', ') + ' (disarmed). Arm it on the Strategies tab.', 'ok');
            await refresh();
        } catch (e) {
            $('labPromoteError').textContent = e.message;
        }
    }

    // ---- pages (segmented control) ----
    function renderSeg() {
        const seg = $('labSeg');
        seg.style.display = pages.length ? '' : 'none';
        seg.innerHTML = pages.map(p =>
            `<button role="tab" data-page="${esc(p.id)}" class="${p.id === activePage ? 'active' : ''}">${esc(p.label)}</button>`).join('');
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
            p.mount(host, { getDraft, onDraftChange, openDraft, editCopyOf, markRun, isStale });
            if (p.onDraftChanged) p.onDraftChanged(getDraft());
        }
        renderSeg();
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
        renderAll();
        fillCopySelect();
    }

    document.addEventListener('DOMContentLoaded', init);

    return { registerPage, getDraft, onDraftChange, openDraft, editCopyOf, markRun, isStale, onShow };
})();
