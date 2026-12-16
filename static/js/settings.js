    // Settings modal (Discord, IB, data recording, simulator, dealer model). Values persist to the
    // server-side .env; applies are hot-applied per section (Discord bot restart / IB reconnect /
    // recorder restart).
    // ======================================================================
    let settingsLoaded = false;
    let recStatusPollMs = 10000;             // the recorder status refresh while the modal is open
    let recStatusTimer = null;
    let recScheduleExists = false;

    async function openSettings() {
        document.getElementById('settingsModalBackdrop').classList.remove('hidden');
        // The recorder status and the Windows task change on their own: re-read them on every open,
        // and poll the status only while the modal is open.
        clearInterval(recStatusTimer);
        recStatusTimer = setInterval(refreshRecStatus, recStatusPollMs);
        refreshRecStatus();
        refreshRecSchedule();
        if (!settingsLoaded) await loadSettings();
    }

    function closeSettings() {
        document.getElementById('settingsModalBackdrop').classList.add('hidden');
        clearInterval(recStatusTimer);
        recStatusTimer = null;
    }

    const getJson = url => fetch(url).then(r => {
        if (!r.ok) throw new Error(r.statusText || ('HTTP ' + r.status));
        return r.json();
    });

    async function loadSettings() {
        // Each section loads on its own: one failing request (a 403 from a non-localhost origin, an older
        // server) must not blank the other sections. A section that failed keeps its Apply disabled, so an
        // Apply never writes the blank fields of a form that did not load.
        const [discordRes, ibRes, simRes, dealerRes, recRes] = await Promise.allSettled([
            getJson('/api/settings/discord'),
            getJson('/api/settings/ib'),
            getJson('/api/settings/sim'),
            getJson('/api/settings/dealer'),
            getJson('/api/settings/recording'),
        ]);
        const failed = res => 'Failed to load settings: ' + ((res.reason && res.reason.message) || res.reason);
        const applyBtn = id => document.getElementById(id);

        if (discordRes.status === 'fulfilled') {
            const discord = discordRes.value;
            const tok = document.getElementById('setDiscordToken');
            tok.value = '';
            tok.placeholder = discord.token_set
                ? ('•••• ' + (discord.token_hint || ''))
                : 'Not set';
            document.getElementById('setDiscordGuildId').value = discord.guild_id || '';
            document.getElementById('setDiscordChannelId').value = discord.channel_id || '';
            document.getElementById('setDiscordUserIds').value = (discord.allowed_user_ids || []).join(',');
            document.getElementById('setDiscordRole').value = discord.allowed_role || '';
            document.getElementById('setDiscordClearToken').checked = false;
            const status = document.getElementById('setDiscordStatus');
            status.textContent = discord.running ? '● Running'
                : (discord.token_set ? '○ Stopped' : '○ Disabled (no token)');
            status.className = 'settings-status ' + (discord.running ? 'ok' : 'off');
            document.getElementById('setDiscordResult').textContent = '';
            applyBtn('setDiscordApplyBtn').disabled = false;
        } else {
            setSettingsResult('setDiscordResult', failed(discordRes), false);
            applyBtn('setDiscordApplyBtn').disabled = true;
        }

        if (ibRes.status === 'fulfilled') {
            document.getElementById('setIbPort').value = ibRes.value.port;
            document.getElementById('setIbResult').textContent = '';
            applyBtn('setIbApplyBtn').disabled = false;
        } else {
            setSettingsResult('setIbResult', failed(ibRes), false);
            applyBtn('setIbApplyBtn').disabled = true;
        }

        if (simRes.status === 'fulfilled') {
            const sim = simRes.value;
            document.getElementById('setSimWorkers').value = sim.workers;
            document.getElementById('setSimWorkersHint').textContent =
                sim.workers > 0
                    ? `Fixed at ${sim.workers} process${sim.workers === 1 ? '' : 'es'}`
                    : `0 = auto (all ${sim.cpu_count} CPU cores; small runs stay serial)`;
            document.getElementById('setSimResult').textContent = '';
            applyBtn('setSimApplyBtn').disabled = false;
        } else {
            setSettingsResult('setSimResult', failed(simRes), false);
            applyBtn('setSimApplyBtn').disabled = true;
        }

        if (dealerRes.status === 'fulfilled') {
            const dealer = dealerRes.value;
            const modelSel = document.getElementById('setDealerModel');
            modelSel.textContent = '';
            for (const m of (dealer.models || [])) {
                const opt = document.createElement('option');
                opt.value = m;
                opt.textContent = m;
                modelSel.appendChild(opt);
            }
            modelSel.value = dealer.model;
            document.getElementById('setDealerHint').textContent = dealer.model === 'flow_blend'
                ? "Open interest less today's customer flow (needs a few days of flow data to be trusted)"
                : 'Open interest only (dealers long calls, short puts); the default';
            document.getElementById('setDealerResult').textContent = '';
            applyBtn('setDealerApplyBtn').disabled = false;
        } else {
            setSettingsResult('setDealerResult', failed(dealerRes), false);
            applyBtn('setDealerApplyBtn').disabled = true;
        }

        if (recRes.status === 'fulfilled') {
            const rec = recRes.value;
            document.getElementById('setRecEnabled').checked = !!rec.enabled;
            document.getElementById('setRecConnSeparate').checked = rec.connection === 'separate';
            document.getElementById('setRecConnDashboard').checked = rec.connection !== 'separate';
            document.getElementById('setRecHost').value = rec.host || '';
            document.getElementById('setRecPort').value = rec.port;
            document.getElementById('setRecClientId').value = rec.client_id;
            syncRecConnInputs();
            document.getElementById('setRecResult').textContent = '';
            applyBtn('setRecApplyBtn').disabled = false;
        } else {
            setSettingsResult('setRecResult', failed(recRes), false);
            applyBtn('setRecApplyBtn').disabled = true;
        }

        // Only a fully loaded modal is cached: a partial load is retried on the next open.
        settingsLoaded = [discordRes, ibRes, simRes, dealerRes, recRes].every(res => res.status === 'fulfilled');
    }

    function setSettingsResult(id, text, ok) {
        const el = document.getElementById(id);
        el.textContent = text;
        el.className = 'settings-result ' + (ok ? 'ok' : 'err');
    }

    async function applyDiscordSettings() {
        const body = {
            guild_id: document.getElementById('setDiscordGuildId').value.trim(),
            channel_id: document.getElementById('setDiscordChannelId').value.trim(),
            allowed_user_ids: document.getElementById('setDiscordUserIds').value.trim(),
            allowed_role: document.getElementById('setDiscordRole').value.trim(),
        };
        if (document.getElementById('setDiscordClearToken').checked) {
            body.token = '';                     // clear = disable
        } else {
            const tok = document.getElementById('setDiscordToken').value.trim();
            if (tok) body.token = tok;           // omitted = keep existing
        }
        const btn = document.getElementById('setDiscordApplyBtn');
        btn.disabled = true;
        btn.textContent = 'Applying...';
        try {
            const r = await fetch('/api/settings/discord', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify(body),
            });
            const data = await r.json().catch(() => ({}));
            if (!r.ok) throw new Error(data.detail || r.statusText || 'Apply failed');
            let msg = data.running ? 'Applied — bot running.' : 'Applied — Discord disabled.';
            if (data.persisted === false) msg += ' Warning: could not write .env — settings lost on restart.';
            setSettingsResult('setDiscordResult', msg, true);
            settingsLoaded = false;              // reload status on next open
        } catch (e) {
            setSettingsResult('setDiscordResult', 'Apply failed: ' + e.message, false);
        } finally {
            btn.disabled = false;
            btn.textContent = 'Apply Discord';
        }
    }

    async function applyIbSettings() {
        const port = parseInt(document.getElementById('setIbPort').value, 10);
        if (!Number.isInteger(port) || port <= 0 || port > 65535) {
            setSettingsResult('setIbResult', 'Port must be an integer between 1 and 65535.', false);
            return;
        }
        const btn = document.getElementById('setIbApplyBtn');
        btn.disabled = true;
        document.getElementById('overlayMsg').textContent = `Reconnecting IB on port ${port}...`;
        document.getElementById('loadingOverlay').classList.remove('hidden');
        try {
            const r = await fetch('/api/settings/ib', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ port }),
            });
            const data = await r.json().catch(() => ({}));
            if (!r.ok) throw new Error(data.detail || r.statusText || 'Reconnect failed');
            let msg = `Applied — IB reconnected on port ${data.port}.`;
            if (data.persisted === false) msg += ' Warning: could not write .env — port reverts on restart.';
            setSettingsResult('setIbResult', msg, true);
        } catch (e) {
            setSettingsResult('setIbResult',
                'Apply failed: ' + e.message + ' (previous port still saved — retry recovers)', false);
        } finally {
            document.getElementById('loadingOverlay').classList.add('hidden');
            btn.disabled = false;
        }
    }

    async function applyDealerSettings() {
        const model = document.getElementById('setDealerModel').value;
        const btn = document.getElementById('setDealerApplyBtn');
        btn.disabled = true;
        btn.textContent = 'Applying...';
        try {
            const r = await fetch('/api/settings/dealer', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ model }),
            });
            const data = await r.json().catch(() => ({}));
            if (!r.ok) throw new Error(data.detail || r.statusText || 'Apply failed');
            let msg = `Applied — dealer model ${data.model} on the next chain publish.`;
            if (data.persisted === false) msg += ' Warning: could not write .env — setting lost on restart.';
            setSettingsResult('setDealerResult', msg, true);
            settingsLoaded = false;              // reload the hint on next open
        } catch (e) {
            setSettingsResult('setDealerResult', 'Apply failed: ' + e.message, false);
        } finally {
            btn.disabled = false;
            btn.textContent = 'Apply Model';
        }
    }

    async function applySimSettings() {
        const workers = parseInt(document.getElementById('setSimWorkers').value, 10);
        if (!Number.isInteger(workers) || workers < 0) {
            setSettingsResult('setSimResult',
                'Worker processes must be an integer >= 0 (0 = auto).', false);
            return;
        }
        const btn = document.getElementById('setSimApplyBtn');
        btn.disabled = true;
        btn.textContent = 'Applying...';
        try {
            const r = await fetch('/api/settings/sim', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ workers }),
            });
            const data = await r.json().catch(() => ({}));
            if (!r.ok) throw new Error(data.detail || r.statusText || 'Apply failed');
            let msg = workers > 0
                ? `Applied — next sim run uses ${workers} process${workers === 1 ? '' : 'es'}.`
                : `Applied — next sim run uses up to ${data.cpu_count} processes.`;
            if (data.persisted === false) msg += ' Warning: could not write .env — setting lost on restart.';
            setSettingsResult('setSimResult', msg, true);
            settingsLoaded = false;              // reload the hint on next open
        } catch (e) {
            setSettingsResult('setSimResult', 'Apply failed: ' + e.message, false);
        } finally {
            btn.disabled = false;
            btn.textContent = 'Apply Workers';
        }
    }

    // ---- Data recording ---------------------------------------------------

    // Host, port and client ID belong to the separate login: editable only when Separate is selected.
    function syncRecConnInputs() {
        const separate = document.getElementById('setRecConnSeparate').checked;
        for (const id of ['setRecHost', 'setRecPort', 'setRecClientId']) {
            document.getElementById(id).disabled = !separate;
        }
    }

    function recStatusText(s) {
        if (!s.enabled) return '○ Recording off';
        const parts = [
            s.mode === 'separate' ? 'Separate login' : 'Dashboard login',
            s.connected ? 'connected' : 'not connected',
            `${s.sweeps_today} sweep${s.sweeps_today === 1 ? '' : 's'} today`,
            // last_record is ISO with the ET offset, so its clock part is already ET
            'last ' + (s.last_record ? s.last_record.slice(11, 19) + ' ET' : 'none yet'),
        ];
        return (s.dark ? '● Dark: nothing recorded for over 5 min · ' : '● Recording · ') + parts.join(' · ');
    }

    async function refreshRecStatus() {
        const el = document.getElementById('setRecStatus');
        try {
            const s = await getJson('/api/recording/status');
            el.textContent = recStatusText(s);
            el.className = 'settings-status ' + (!s.enabled ? 'off' : (s.dark ? 'off warn' : 'ok'));
        } catch (e) {
            el.textContent = 'Status unavailable: ' + e.message;
            el.className = 'settings-status off';
        }
    }

    async function refreshRecSchedule() {
        const btn = document.getElementById('setRecScheduleBtn');
        const hint = document.getElementById('setRecScheduleHint');
        try {
            const sch = await getJson('/api/recording/schedule');
            recScheduleExists = !!sch.exists;
            btn.textContent = recScheduleExists ? 'Remove schedule' : 'Create daily schedule';
            hint.textContent = recScheduleExists
                ? 'Task set · next run ' + (sch.next_run || 'unknown') + ' (local time)'
                : 'No daily task (weekdays 09:20 ET)';
            btn.disabled = false;
        } catch (e) {
            hint.textContent = 'Schedule unknown: ' + e.message;
            btn.disabled = true;
        }
    }

    async function toggleRecSchedule() {
        const action = recScheduleExists ? 'delete' : 'create';
        const btn = document.getElementById('setRecScheduleBtn');
        btn.disabled = true;
        try {
            const r = await fetch('/api/recording/schedule', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ action }),
            });
            const data = await r.json().catch(() => ({}));
            if (!r.ok) throw new Error(data.detail || r.statusText || 'Request failed');
            if (data.ok) {
                setSettingsResult('setRecResult',
                    action === 'create' ? 'Daily schedule created.' : 'Daily schedule removed.', true);
            } else {
                // schtasks refused (policy, rights): show the exact command so the user can run it by hand.
                setSettingsResult('setRecResult',
                    `Could not ${action} the schedule: ${(data.error || 'schtasks failed').trim().replace(/\.+$/, '')}. `
                    + 'Run this by hand in cmd.exe (PowerShell 5.1 mangles its quoting):', false);
                if (data.command) {
                    const code = document.createElement('code');
                    code.className = 'settings-command';
                    code.id = 'setRecCommand';
                    code.textContent = data.command;
                    document.getElementById('setRecResult').appendChild(code);
                }
            }
        } catch (e) {
            setSettingsResult('setRecResult', 'Schedule failed: ' + e.message, false);
        } finally {
            await refreshRecSchedule();      // re-enables the button with the task's real state
        }
    }

    async function applyRecordingSettings() {
        const enabled = document.getElementById('setRecEnabled').checked;
        const connection = document.getElementById('setRecConnSeparate').checked ? 'separate' : 'dashboard';
        const host = document.getElementById('setRecHost').value.trim();
        const port = parseInt(document.getElementById('setRecPort').value, 10);
        const client_id = parseInt(document.getElementById('setRecClientId').value, 10);
        // The server validates the separate login's fields in either mode, so check them here first.
        if (!host) {
            setSettingsResult('setRecResult', 'Host must not be empty.', false);
            return;
        }
        if (!Number.isInteger(port) || port <= 0 || port > 65535) {
            setSettingsResult('setRecResult', 'Port must be an integer between 1 and 65535.', false);
            return;
        }
        if (!Number.isInteger(client_id) || client_id < 0) {
            setSettingsResult('setRecResult', 'Client ID must be an integer >= 0.', false);
            return;
        }
        const btn = document.getElementById('setRecApplyBtn');
        btn.disabled = true;
        btn.textContent = 'Applying...';
        try {
            const r = await fetch('/api/settings/recording', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ enabled, connection, host, port, client_id }),
            });
            const data = await r.json().catch(() => ({}));
            if (!r.ok) throw new Error(data.detail || r.statusText || 'Apply failed');
            let msg;
            if (!data.enabled) msg = 'Applied — recording off.';
            else if (data.connection === 'separate') {
                msg = `Applied — recording over the separate login ${data.host}:${data.port} (client ${data.client_id}).`;
                if (!data.running) msg += ' The capture is not running: see the Log tab.';
            } else msg = "Applied — recording from the dashboard's login.";
            if (data.persisted === false) msg += ' Warning: could not write .env — settings lost on restart.';
            setSettingsResult('setRecResult', msg, true);
            settingsLoaded = false;              // reload the form on next open
            refreshRecStatus();
        } catch (e) {
            setSettingsResult('setRecResult', 'Apply failed: ' + e.message, false);
        } finally {
            btn.disabled = false;
            btn.textContent = 'Apply Recording';
        }
    }
