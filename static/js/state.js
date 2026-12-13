    // State
    // ======================================================================
    const state = {
        gex: null,         // latest gex data
        wsConnected: false,
        ibConnected: false,
        priceChartReady: false,
        gexProfileReady: false,     // the vertical GEX profile beside the price chart (gex-profile.js)
        smileChartReady: false,
        dataMode: 'initializing',   // 'live' | 'historical' | 'initializing'
        historicalDate: '',
        currentSpot: 0,    // most up-to-date spot (live SPX or ES-derived)
        esDerived: false,  // true when currentSpot is ES-derived
        // Option chain tab state
        activeTab: 'dashboard',
        chainData: {},        // keyed by strike: {strike, call_bid, call_ask, ...}
        chainMeta: null,      // {spot_price, call_wall, put_wall, gamma_flip}
        strategyLegs: [],     // [{id, action, strike, right, qty, ...}]
        nextLegId: 1,
        chainSideSeenMs: {},  // "strike|C" / "strike|P" -> ms of the last tick (or age-seeded full payload) for stale marks
        chainLastUpdateMs: null,
        chainAgeTimer: null,
        chainViewportCenterStrike: null,
        chainViewportPendingStrike: null,
        chainViewportLastSentMs: 0,
        chainViewportSendTimer: null,
        // GEX mode toggle (dashboard)
        gexMode: '0dte',        // '0dte' | 'monthly'
        spotLineMinIntervalMs: 2000,   // at most one spot-line relayout of the smile chart in this window
        chainFlashMax: 40,             // most tick flashes started per chain flush; 0 turns the flash off
        gexWindowStrikes: 40,          // the smile chart draws this many strike steps each side of spot
        gexShowAll: false,             // true: the smile draws every strike (the "All" toggle)
        smileMinIntervalMs: 5000,      // a changed smile redraws at most this often (trailing draw)
        monthlyGex: null,       // cached monthly GEX data
        monthlyExpiration: '',  // display string for monthly expiration
        // Account tab state
        accountSummary: {},
        positions: [],
        positionRows: null,     // server rows: spreads with their legs, then singles (null: list positions as is)
        expandedSpreads: new Set(),   // spread ids whose legs are shown (kept across updates)
        openOrders: [],
        executions: [],
        // Pending order confirmation callback
        pendingOrderPayload: null,
        // Cancels IB has not confirmed yet: orderId -> request time (ms). Replies for these are cancel
        // feedback, never the reply to a place_order in flight (order-entry.js).
        pendingCancels: new Map(),
        // Tracks positions currently being liquidated (prevents duplicate orders)
        liquidatingPositions: new Set(),
        // Strategies tab state
        strategies: [],          // [{name, direction, conditions, exit_rules, auto_execute, armed}]
        strategyCandidates: {},  // {name: [candidate]}
        vix: null,
        killSwitch: false,
    };

    const TAB_KEY = 'spx0dte.activeTab';
    const VALID_TABS = new Set(['dashboard', 'chain', 'account', 'strategies', 'lab', 'log']);

    // The Simulation tab became the Strategy Lab; a stored or bookmarked 'sim' still lands there.
    function getValidTab(tab) {
        if (tab === 'sim') tab = 'lab';
        return VALID_TABS.has(tab) ? tab : 'dashboard';
    }

    function loadActiveTab() {
        const hashTab = window.location.hash.replace(/^#/, '');
        if (VALID_TABS.has(hashTab) || hashTab === 'sim') {
            return getValidTab(hashTab);
        }
        let savedTab = null;
        try { savedTab = localStorage.getItem(TAB_KEY); } catch (e) { /* storage blocked: start on the default tab */ }
        return getValidTab(savedTab);
    }

    function saveActiveTab(tab) {
        const validTab = getValidTab(tab);
        try { localStorage.setItem(TAB_KEY, validTab); } catch (e) { /* storage blocked: the tab just is not remembered */ }
        if (history.replaceState) {
            history.replaceState(null, '', `#${validTab}`);
        } else {
            window.location.hash = validTab;
        }
    }

    const CHAIN_VIEWPORT_SEND_THROTTLE_MS = 200;
    const CHAIN_VIEWPORT_CENTER_THRESHOLD = 30; // points below previous center within which we keep existing stream center

    // ======================================================================
