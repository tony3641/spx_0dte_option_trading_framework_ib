    // Tab switching
    // ======================================================================
    function switchTab(tab) {
        tab = getValidTab(tab);
        state.activeTab = getValidTab(tab);
        saveActiveTab(state.activeTab);
        document.querySelectorAll('.tab-btn').forEach(btn => {
            btn.classList.toggle('active', btn.dataset.tab === state.activeTab);
        });
        if (ws && ws.readyState === WebSocket.OPEN) {
            ws.send(`set_tab:${state.activeTab}`);
        }
        const dashboard = document.getElementById('dashboardTab');
        const chain = document.getElementById('chainTab');
        const account = document.getElementById('accountTab');
        const strategies = document.getElementById('strategiesTab');
        const log = document.getElementById('logTab');
        const sim = document.getElementById('labTab');
        // Hide all first
        dashboard.style.display = 'none';
        dashboard.classList.remove('active');
        chain.classList.remove('active');
        account.classList.remove('active');
        strategies.style.display = 'none';
        strategies.classList.remove('active');
        if (log) { log.style.display = 'none'; log.classList.remove('active'); }
        if (sim) { sim.style.display = 'none'; sim.classList.remove('active'); }

        if (tab === 'dashboard') {
            dashboard.style.display = '';
            dashboard.classList.add('active');
            onDashboardShown();            // parked chart draws land next frame; the charts' ResizeObserver sizes them
        } else if (tab === 'chain') {
            chain.classList.add('active');
            flushHiddenDirty('chain');
            refreshStaleMarks();           // the 1 s timer skipped the hidden period
            scrollToATM();
            // Parked structure work lands next frame and may move ATM: centre on it again once it has.
            if (isRenderPending('chain.structure')) scheduleRender('chain.recenter', scrollToATM);
            setTimeout(() => { reportChainViewportCenter(true); }, 80);
        } else if (tab === 'account') {
            account.classList.add('active');
            flushHiddenDirty('account');
            scheduleRender('account.tab', renderAccountTab);        // one draw: also covers whatever was parked
        } else if (tab === 'strategies') {
            strategies.classList.add('active');
            if (ws && ws.readyState === WebSocket.OPEN) ws.send('set_tab:strategies');
        } else if (tab === 'log') {
            // set_tab:log is already sent above on every switch; the server
            // replies with log_history (the current backlog).
            if (log) log.classList.add('active');
        } else if (tab === 'lab') {
            if (sim) sim.classList.add('active');
            if (typeof StrategyLab !== 'undefined') StrategyLab.onShow();
            if (window.SimTab) window.SimTab.onShow();
        }
    }

    // ======================================================================
