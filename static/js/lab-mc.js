// Strategy Lab "Monte Carlo" page: the simulator's run form and report (rendered by sim-tab.js),
// now running the selected draft. The markup lives in index.html (#labSimPage); mounting moves it
// into the Lab's page area. Classic script; needs lab.js and sim-tab.js loaded first.
(function () {
    'use strict';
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
