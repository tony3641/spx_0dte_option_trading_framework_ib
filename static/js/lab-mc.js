// Strategy Lab "Monte Carlo" page: the simulator's run form and report (rendered by sim-tab.js),
// now running the selected draft. The markup lives in index.html (#labSimPage); mounting moves it
// into the Lab's page area. Classic script; needs lab.js and sim-tab.js loaded first.
//
//   LabWaveTable.fill(table, waves) -> fill a <table> (thead + tbody) with the per-wave result table
//                                      (Wave, Entries, Stops, Re-entries, Net, Avg credit) and return
//                                      whether there was one. ``waves`` is the result's list of
//                                      {wave, entries, stops, reentries, net, avg_credit}, or null for a
//                                      strategy without waves; a null avg_credit (no entries) shows a dash.
//                                      Used by sim-tab.js (the selected sweep cell) and lab-replay.js.
(function () {
    'use strict';
    const HEAD = ['Wave', 'Entries', 'Stops', 'Re-entries', 'Net', 'Avg credit'];

    function money(v) {
        if (v == null || Number.isNaN(Number(v))) return '-';
        const r = Math.round(Number(v));
        return (r < 0 ? '-' : '') + '$' + Math.abs(r).toLocaleString('en-US');
    }
    function count(v) { return v == null ? '-' : String(v); }
    function credit(v) { return v == null || Number.isNaN(Number(v)) ? '-' : Number(v).toFixed(2); }

    function fill(table, waves) {
        if (!table) return false;
        table.textContent = '';
        const list = Array.isArray(waves) ? waves : [];
        if (!list.length) return false;
        const thead = table.createTHead();
        const hr = thead.insertRow();
        HEAD.forEach(h => { const th = document.createElement('th'); th.textContent = h; hr.appendChild(th); });
        const body = table.createTBody();
        list.forEach(w => {
            const tr = body.insertRow();
            tr.dataset.wave = String(w.wave);
            const net = Number(w.net);
            [count(w.wave), count(w.entries), count(w.stops), count(w.reentries),
             { text: money(w.net), cls: net > 0 ? 'pos' : (net < 0 ? 'neg' : '') }, credit(w.avg_credit)]
                .forEach(c => {
                    const td = tr.insertCell();
                    const cell = typeof c === 'object' ? c : { text: c };
                    td.textContent = cell.text;
                    if (cell.cls) td.className = cell.cls;
                });
        });
        return true;
    }
    window.LabWaveTable = { fill: fill };

    StrategyLab.registerPage({
        id: 'mc',
        label: 'Monte Carlo',
        mount(container) {
            const src = document.getElementById('labSimPage');
            while (src.firstChild) container.appendChild(src.firstChild);
        },
        onDraftChanged(draft) {
            if (window.SimTab) window.SimTab.draftChanged(draft);
        },
    });
})();
