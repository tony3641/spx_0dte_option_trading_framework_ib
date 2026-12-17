    // Strategy UI — list, editor, scanner results, WS handlers.
    // ======================================================================
    let _selStrategy = null;

    function esc(s) { return String(s).replace(/[&<>"]/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c])); }

    function selectedStrategy() { return _selStrategy; }

    // Per-wave status of wave strategies (strategy_status messages): {name: [wave status]}.
    function strategyWaves() { return state.strategyWaves || (state.strategyWaves = {}); }

    // One compact line per wave, the same text as the Discord status:
    // "W1 open 5800/5790 x2 · re-entries 0/1", "W2 waiting: waiting for wave 1 · re-entries 0/0".
    function waveLine(w) {
        let head = `W${w.wave} ${w.state}`;
        if (w.strikes) head += ` ${w.strikes}`;
        if (w.qty != null) head += ` x${w.qty}`;
        if (w.reason) head += `: ${w.reason}`;
        return `${head} · re-entries ${w.reentries}`;
    }

    function waveLinesHtml(name) {
        const waves = strategyWaves()[name];
        if (!waves || !waves.length) return '';
        return `<div class="strat-waves" style="color:var(--text-muted);font-size:11px;margin-top:3px;">`
            + waves.map(w => `<div class="strat-wave">${esc(waveLine(w))}</div>`).join('') + '</div>';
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
                ${s.waves && s.waves.length ? waveLinesHtml(s.name) : ''}
            </div>`; }).join('') || '<p>No strategies yet. Create one.</p>';
    }

    function selectStrategy(name) {
        _selStrategy = name;
        renderStrategyList();
        renderStrategyRules(name);
    }
    // Read-only rules summary + "Edit in Lab" for the selected strategy. Editing happens in the Lab.
    function renderStrategyRules(name) {
        _selStrategy = name;
        const s = state.strategies.find(x => x.name === name);
        const el = document.getElementById('strategyRules');
        if (!s || !el) return;
        const kids = state.strategies.filter(x => x.parent_name === s.name);
        el.innerHTML = `
            <h3>${esc(s.name)} <span class="help" tabindex="0" aria-label="Rules summary explanation">?<span class="tooltip" role="tooltip">A read-only summary of this strategy's rules. To change them, use Edit in Lab: it copies the strategy into a disarmed draft in the Strategy Lab, where you can edit, test and promote it. The live strategy is not changed.</span></span></h3>
            ${RuleEditor.summaryHtml(s, kids)}
            <button id="stratEditInLab" onclick="editStrategyInLab('${esc(s.name)}')">Edit in Lab</button>
            <span class="help" tabindex="0" aria-label="Edit in Lab explanation">?<span class="tooltip" role="tooltip">Copy this strategy (and its child strategies) into disarmed drafts and open them in the Strategy Lab. Nothing live changes until you promote a draft and arm it here.</span></span>`;
    }

    function editStrategyInLab(name) {
        if (typeof StrategyLab !== 'undefined') StrategyLab.editCopyOf(name).catch(e => showOrderToast('Edit in Lab failed: ' + (e && e.message || e), 'err'));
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
        if (_selStrategy) renderStrategyRules(_selStrategy);
        else { const el = document.getElementById('strategyRules'); if (el) el.innerHTML = ''; }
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
                if (_selStrategy) renderStrategyRules(_selStrategy);
                else if (state.strategies[0]) selectStrategy(state.strategies[0].name);
                renderScanner(_selStrategy);
                break;
            case 'strategy_status': {
                // Arrives every few seconds: rebuild the list (and its Arm/Del buttons) only
                // when this strategy's wave lines changed, so a click is not lost to a rebuild.
                const waves = msg.data.waves || [];
                const lines = (ws) => (ws || []).map(waveLine).join('\n');
                const changed = lines(strategyWaves()[msg.data.name]) !== lines(waves);
                strategyWaves()[msg.data.name] = waves;
                if (changed) renderStrategyList();
                break;
            }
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
