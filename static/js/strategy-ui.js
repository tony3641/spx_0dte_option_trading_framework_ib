    // Strategy UI — list, editor, scanner results, WS handlers.
    // ======================================================================
    let _selStrategy = null;

    function esc(s) { return String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }

    function selectedStrategy() { return _selStrategy; }

    function newStrategy() {
        const s = {
            name: 'New ' + (state.strategies.length + 1),
            direction: 'bull_put',
            conditions: [],
            exit_rules: { take_profit: null, stop_loss: null, hold_to_expire: false },
            auto_execute: false, armed: false,
            run_days: [0, 1, 2, 3, 4],
            short_day_enabled: false,
            run_on_fomc: true,
            run_on_nfp: true,
            gth: false,
        };
        state.strategies.push(s);
        _selStrategy = s.name;
        renderStrategyList();
        renderStrategyEditor(s.name);
    }

    function renderStrategyList() {
        const nav = document.getElementById('strategyNav');
        if (!nav) return;
        nav.innerHTML = state.strategies.map(s => {
            const isChild = s.parent_name ? 'strat-child' : '';
            const sub = s.parent_name
                ? `<span class="strat-sub"> of ${esc(s.parent_name)}</span>` : '';
            return `<div class="strat-item ${isChild} ${s.name === _selStrategy ? 'active' : ''}" onclick="selectStrategy('${s.name}')">
                <span class="strat-name">${s.name}${sub}</span>
                <span class="strat-status">${s.armed ? (s.auto_execute ? 'auto' : 'scan') : 'off'}</span>
                <button onclick="event.stopPropagation(); armStrategy('${s.name}')">${s.armed ? 'Disarm' : 'Arm'}</button>
                <button onclick="event.stopPropagation(); deleteStrategy('${s.name}')">Del</button>
            </div>`; }).join('') || '<p>No strategies yet. Create one.</p>';
    }

    function selectStrategy(name) {
        _selStrategy = name;
        renderStrategyList();
        renderStrategyEditor(name);
    }
    let _ruleEditor = null;   // the mounted RuleEditor instance for the selected strategy

    const DAY_LABELS = RuleEditor.DAY_LABELS;

    function renderStrategyEditor(name) {
        _selStrategy = name;
        const s = state.strategies.find(x => x.name === name);
        const el = document.getElementById('strategyEditor');
        if (!s || !el) return;
        if (_ruleEditor) { _ruleEditor.destroy(); _ruleEditor = null; }
        el.innerHTML = `
            <h3>Strategy</h3>
            <div id="ruleEditorMount"></div>
            <button onclick="validateStrategyFromForm()">Validate</button>
            <button onclick="saveStrategyFromForm()">Save</button>`;
        _ruleEditor = RuleEditor.mount(document.getElementById('ruleEditorMount'), s, {});
    }

    function readFormStrategy() {
        if (!_ruleEditor) return { strategy: null, errors: ['No selected strategy'] };
        return { strategy: _ruleEditor.getStrategy(), errors: _ruleEditor.validate() };
    }

    function saveStrategyFromForm() {
        const s = state.strategies.find(x => x.name === selectedStrategy());
        if (!s) return;
        const { strategy, errors } = readFormStrategy();
        if (!strategy) return;
        if (errors.length) { showOrderToast(errors.join('; '), 'err'); return; }
        const idx = state.strategies.findIndex(x => x.name === s.name);
        if (idx >= 0) state.strategies[idx] = strategy;
        _selStrategy = strategy.name;
        sendWsMessage('strategy_save:', strategy);
        renderStrategyList();
        renderStrategyEditor(strategy.name);
    }

    function validateStrategyFromForm() {
        const { strategy, errors } = readFormStrategy();
        if (!strategy) return;
        openStrategyValidateModal(strategy, errors);
    }

    function openStrategyValidateModal(strategy, errors) {
        const body = document.getElementById('stratValidateBody');
        const backdrop = document.getElementById('stratValidateBackdrop');
        if (!body || !backdrop) return;
        let html = errors.length
            ? `<div class="strat-validate-errors"><strong>Validation errors:</strong><ul>${errors.map(e => `<li>${esc(e)}</li>`).join('')}</ul></div>`
            : '<div class="strat-validate-ok">&#10003; Format valid</div>';

        html += '<div class="modal-row"><span>Name</span><span>' + esc(strategy.name) + '</span></div>';
        html += '<div class="modal-row"><span>Direction</span><span>' + esc(strategy.direction) + '</span></div>';
        html += '<div class="modal-row"><span>Auto-execute</span><span>' + (strategy.auto_execute ? 'Yes' : 'No') + '</span></div>';
        html += '<div class="modal-row"><span>Budget</span><span>' + (strategy.budget != null ? '$' + Number(strategy.budget).toLocaleString() : 'n/a') + '</span></div>';
        html += '<div class="modal-row"><span>Run days</span><span>' + esc((strategy.run_days || []).map(d => DAY_LABELS[d]).join(', ')) + '</span></div>';
        html += '<div class="modal-row"><span>Short/half day</span><span>' + (strategy.short_day_enabled ? 'Allowed' : 'Skipped') + '</span></div>';
        html += '<div class="modal-row"><span>FOMC</span><span>' + (strategy.run_on_fomc ? 'Allowed' : 'Skipped') + '</span></div>';
        html += '<div class="modal-row"><span>NFP</span><span>' + (strategy.run_on_nfp ? 'Allowed' : 'Skipped') + '</span></div>';

        html += '<h4 class="strat-validate-h">Conditions (priority order)</h4><ol class="strat-validate-list">';
        html += (strategy.conditions || []).map((c) => {
            const params = Object.entries(c.params || {}).map(([k, v]) => `${k}=${v}`).join(', ');
            return `<li>${c.enabled ? '' : '(disabled) '}${esc(c.kind)}${params ? ' — ' + esc(params) : ''}</li>`;
        }).join('');
        html += '</ol>';

        const tp = strategy.exit_rules && strategy.exit_rules.take_profit;
        const sl = strategy.exit_rules && strategy.exit_rules.stop_loss;
        html += '<h4 class="strat-validate-h">Exit rules</h4><ul class="strat-validate-list">';
        if (tp) html += '<li>Take profit: ' + esc(tp.value) + (tp.mode === 'pct_credit' ? 'x credit' : '') + '</li>';
        if (sl) html += '<li>Stop loss: ' + esc(sl.multiplier) + 'x credit</li>';
        if (!tp && !sl) html += '<li>None</li>';
        html += '</ul>';

        body.innerHTML = html;
        backdrop.classList.remove('hidden');
    }

    function closeStrategyValidate() {
        const b = document.getElementById('stratValidateBackdrop');
        if (b) b.classList.add('hidden');
    }

    function armStrategy(name) {
        const s = state.strategies.find(x => x.name === name);
        if (!s) return;
        s.armed = !s.armed;   // toggle — the button flips Arm<->Disarm based on armed
        sendWsMessage(s.armed ? 'strategy_arm:' : 'strategy_disarm:', name);
        renderStrategyList();
    }

    function deleteStrategy(name) {
        sendWsMessage('strategy_delete:', name);
        state.strategies = state.strategies.filter(x => x.name !== name);
        if (_selStrategy === name) _selStrategy = state.strategies[0] ? state.strategies[0].name : null;
        renderStrategyList();
        if (_selStrategy) renderStrategyEditor(_selStrategy);
        else { const el = document.getElementById('strategyEditor'); if (el) el.innerHTML = ''; }
    }

    function sendWsMessage(prefix, body) {
        if (ws && ws.readyState === WebSocket.OPEN) {
            // Object bodies go through JSON (strategy_save:). Plain-string names
            // (strategy_delete:/strategy_arm:) must NOT be quoted — the server
            // splits on ':' and uses the raw remainder as the strategy name.
            ws.send(prefix + (typeof body === 'string' ? body : JSON.stringify(body)));
        }
    }

    function renderScanner(name) {
        const el = document.getElementById('strategyScanner');
        if (!el) return;
        const cands = state.strategyCandidates[name] || [];
        const s = state.strategies.find(x => x.name === name);
        const rows = cands.map((c, i) => {
            const size = (c.size != null) ? c.size : 1;
            const sizing = size > 0
                ? `· credit $${(c.credit_mid || 0).toFixed(2)} · d=${(c.short_delta || 0).toFixed(2)} · w=${c.width_points} · ×${size} · total credit $${(c.total_credit || 0).toFixed(2)} · margin $${(c.total_margin || 0).toLocaleString()}`
                : `· doesn't fit budget`;
            let action = '';
            if (s && s.auto_execute) {
                action = '<span>(auto)</span>';
            } else if (size > 0) {
                action = `<button onclick="event.stopPropagation(); placeStrategyCandidate('${name}', ${i})">Place</button>`;
            }
            return `<div class="cand-row">SELL ${c.short_strike} ${c.direction === 'bull_put' ? 'P' : 'C'} / BUY ${c.long_strike} ${sizing} ${action}</div>`;
        }).join('');
        el.innerHTML = `<h3>Live candidates</h3>` + (cands.length ? rows : '<p>No matches</p>');
    }

    function placeStrategyCandidate(name, index) {
        const s = state.strategies.find(x => x.name === name);
        const cands = state.strategyCandidates[name] || [];
        if (!cands.length) { showOrderToast('No candidate to place', 'info'); return; }
        if (s && s.auto_execute) { showOrderToast('Auto-execute on; strategy places automatically', 'info'); return; }
        const c = (cands[index] || cands[0]);
        const size = (c.size > 0) ? c.size : 1;
        const right = (s && s.direction === 'bull_put') ? 'P' : 'C';
        const expiry = state.chainMeta ? (state.chainMeta.expiration_raw || '') : '';
        const tradingClass = (state.chainMeta && (state.chainMeta.trading_class || 'SPXW')) || 'SPXW';
        const sq = state.chainData[c.short_strike], lq = state.chainData[c.long_strike];
        const shortLmt = sq ? ((right === 'C' ? sq.call_bid : sq.put_bid) || c.credit_mid) : c.credit_mid;
        const longLmt = lq ? ((right === 'C' ? lq.call_ask : lq.put_ask) || c.credit_mid) : c.credit_mid;
        const legs = [
            { symbol: 'SPX', expiry, strike: c.short_strike, right, action: 'SELL', qty: 1, lmtPrice: shortLmt, secType: 'OPT', trading_class: tradingClass },
            { symbol: 'SPX', expiry, strike: c.long_strike, right, action: 'BUY', qty: 1, lmtPrice: longLmt, secType: 'OPT', trading_class: tradingClass },
        ];
        let stopLoss = null;
        if (s && s.exit_rules && s.exit_rules.stop_loss) {
            const mag = (c.credit_mid || 0) * s.exit_rules.stop_loss.multiplier;
            stopLoss = { stopPrice: -mag, limitPrice: -mag };
        }
        const gth = !!(s && s.gth);
        const payload = {
            legs, orderType: 'LMT', tif: gth ? 'GTC' : 'DAY', comboAction: 'BUY',
            comboLmtPrice: -Math.round((c.credit_mid || 0) * 100) / 100,
            comboQuantity: size, outsideRth: gth, stopLoss,
        };
        if (typeof sendPlaceOrder === 'function') {
            sendPlaceOrder(payload, (resp) => {
                if (resp && resp.status && resp.status !== 'Error') showOrderToast('Order submitted: ' + (resp.message || ''), 'ok');
                else showOrderToast('Order failed: ' + (resp && resp.message || 'Unknown error'), 'err');
            });
        }
    }

    function handleStrategyMessage(msg) {
        switch (msg.type) {
            case 'strategy_list':
                state.strategies = (msg.data.strategies || []);
                state.killSwitch = msg.data.kill_switch;
                renderStrategyList();
                if (_selStrategy) renderStrategyEditor(_selStrategy);
                else if (state.strategies[0]) selectStrategy(state.strategies[0].name);
                renderScanner(_selStrategy);
                break;
            case 'strategy_candidate':
                state.strategyCandidates[msg.data.name] = msg.data.candidates;
                if (msg.data.name === _selStrategy) renderScanner(msg.data.name);
                break;
            case 'strategy_exit':
                showOrderToast('strategy ' + msg.data.name + ': ' + msg.data.event, 'info');
                break;
            case 'strategy_trigger':
                showOrderToast('strategy ' + msg.data.name + ': ' + msg.data.event, 'info');
                break;
            case 'strategy_error':
                showOrderToast(msg.data && msg.data.message || 'Strategy rejected', 'err');
                break;
            case 'vix_update':
                state.vix = msg.data.vix;
                if (document.getElementById('vixBadge')) document.getElementById('vixBadge').textContent = (state.vix != null) ? state.vix.toFixed(2) : '-';
                break;
            default:
                console.warn('Unknown strategy message:', msg.type);
        }
    }

    // ======================================================================
