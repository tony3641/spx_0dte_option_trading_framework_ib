# SPX 0DTE Option Dashboard

A real-time Gamma Exposure (GEX) dashboard for SPX 0DTE options, powered by Interactive Brokers TWS and served as a browser app.

## Stack

| Layer | Technology |
|---|---|
| Broker API | native `ibapi` → IB TWS/Gateway (port 7497) |
| Backend | Python 3.12+ (3.14 tested), FastAPI, uvicorn |
| Real-time push | WebSocket, one send channel per browser (changed-field chain ticks, latest-wins snapshots) |
| Frontend | Vanilla JS, no build step: Plotly 2.32 (IV smile) and TradingView Lightweight Charts 5.2.1 (SPX price chart; the GEX profile is a canvas on its price axis), both libraries from a CDN |

## Features

- **GEX dashboard with 0DTE / Monthly toggle** — switch the GEX calculation between the current 0DTE SPXW expiry and the monthly SPX expiry.
- **SPX price chart** — today's session from the 09:30 ET open as 1-minute bars from IB with the current minute following the live SPX price; outside regular hours the last session plus a dotted ES-derived line.
- **Real-time option chain streaming** — live 0DTE chain with greeks, wall/flip markers, and a strike filter; only changed fields stream and the table is patched in place.
- **Account / Order Management tab** — account summary, portfolio positions (legs filled together as one combo order today are grouped into one expandable spread row, here and on the Dashboard; the spread row's Liquidate closes all of its spreads as one combo order, started at the legs' net mid and stepped one tick toward the market every 0.3 s for up to 10 steps), today's executions, and order placement with **Stop Limit** support (also accessible as an order-entry widget on the dashboard).
- **Strategies tab** — the live desk: the server watches the market for your armed strategies. The tab lists strategies with Arm, Disarm and Delete, shows a read-only rules summary, and has **Edit in Lab**, which copies a strategy into a disarmed draft in the Strategy Lab (rules are edited there, not here):
  - Conditions (entry window, short delta, short distance from spot, spread width, credit, trend, volatility), triggers, and a candidate scanner. Optional entry **waves** and a **daily stop cap** (see "Waves and distance rules" below).
  - **Budget-based position sizing** with total-credit preview per candidate.
  - Live candidates ranked best-first, each with a one-click **Place** button.
  - **Take-profit** (idempotent close loop, per-leg limit prices): `pct_credit` fires when the spread's mid mark from chain quotes is at or below the fraction of the fill credit (the simulator's rule; the value must be greater than 0 and less than 1, e.g. 0.5 = close at half the credit), `dollar` when the strategy's own spreads have made that many dollars from the mark (`(fill credit - mark) x 100 x its spreads`), `credit_price` when the mark is at or below that price. A stale leg quote gives no mark. It closes only the strategy's own spreads (its lots over the positions held when the entry was placed, capped at its entry size), never lots held by hand at the same strikes, and skips a trade that already closed. **Stop-loss** as a single credit multiplier.
  - One-shot eval loop with re-entry guards, margin checks, and a kill switch. An auto entry that hasn't filled after 120 s (or is still working when the entry window ends) is cancelled and the strategy rescans; a partial fill keeps working until then, counts for the filled spreads, and its stop is resized (or replaced by a standalone stop) to the filled spreads, then re-checked every cadence against the spreads the strategy itself still holds (lots held by hand at the same strikes don't count): an ended stop, or one whose IB-reported remaining quantity differs (a partly filled stop keeps working for the spreads left), is repaired at most 3 times before an alert, the size only goes down by the stop's own reported fills or after a manual partial close, and the stop is cancelled once the strategy is flat on two distinct position refreshes made after IB's account download completed; a rejected or inactive entry waits 120 s before the next try. A drop in the holding counts as a manual close only when it is the same on two distinct complete refreshes with no new stop fill (positions can show the stop's own fill before its order status), a manual close that the stop's later fill report explains is undone, and a stop that ends Filled while the strategy still holds spreads it should cover is replaced by a standalone stop with an alert. The partial-fill stop handling is not yet verified on the paper gateway.
  - **Subsequent strategies** — trigger children off a parent trade's state (parent close / time window), with acyclic tree validation.
- **Strategy Lab tab** — work on private strategy drafts (start blank, copy a live strategy, or **Edit in Lab** on the Strategies tab), edit their rules with the shared rule editor (the only place rules are edited), and promote a draft to the live list (always disarmed; a promote check warns on a bad held-out run and asks for acknowledgement). Three pages act on the selected draft: **Monte Carlo** (intraday stress test: GJR-GARCH + Student-t paths, z-model pricing from recorded chains, tick-rule fills, sweeps, stress dials, PnL/CVaR/max-DD/ruin), **Replay** (the draft over the real days in the 1-minute price history, 75/25 tuned/held-out split, equity curve, day table and CSV download) and **Tune** (Try values for the tunable rule knobs, per wave too, tuned and held-out columns, Apply to draft; at most 60 variants). The header's **Data** and **Costs** chips open the **Data & costs** drawer: price history (Fetch from IB, Import CSV), optional fill-cost calibration from IBKR statements (the statements are never kept) and a price check (pills plus the full validation report). **Recent runs** reloads saved Replay and Tune results.
- **Logging tab** — server-side framework log streamed to the browser.
- **Light and dark themes** — a terminal-style dense layout with an amber accent and tabular monospace numerals; see Themes below.

## Quick Start

1. **Install the Interactive Brokers TWS API.** The native broker client (`ibapi`) is
   not on PyPI — it ships with the TWS API distribution. Download the **Latest** Windows
   build (`tws-api-latest-windows-x64.exe`; the Stable build has no Python client) from
   the [IBKR TWS API page](https://download2.interactivebrokers.com/installers/tws-api/index.html)
   and run it. It installs to `C:\TWS` by default. Then install the client:

   ```
   pip install -e "C:\TWS API\source\pythonclient"
   ```

   The path above is machine-specific. Edit it to match your local TWS API installation.
   The desk is set up against API 1052.01 (`ibapi` 1052.1); IB desupports 10.45.1 on
   2026-12-15.

2. **Install the Python dependencies.**

   ```
   pip install -r requirements.txt
   ```

   Do this *after* step 1. `requirements.txt` contains an editable install pointing at
   the same local TWS API path, so it fails if the TWS API is not present.

3. **Install this project in editable mode.**

   ```
   pip install -e . --no-deps
   ```

   `--no-deps` is correct here: dependencies are already installed by step 2, and the
   project declares none of its own.

4. **Open IB TWS / Gateway** and enable API access on port 7497.

5. **Start the server.**

   ```
   python -m spx_trade_desk.server
   ```

   Use this form (or `start_server.bat` on Windows). It runs on a selector event loop on Windows and shuts
   down gracefully on Ctrl+C / SIGTERM. `uvicorn spx_trade_desk.server:app` also works but runs on
   uvicorn's own loop (Proactor on Windows) and without these signal handlers.

6. Open `http://localhost:8000` in a browser.

### Tests

```
python tests/run_tests.py --pretty     # structured JSON results
pytest tests/ -v --tb=long             # standard pytest flow
```

## Network Access

The server binds to all network interfaces (`0.0.0.0`), so it's accessible from both localhost and your local IP address:

- **Localhost only**: `http://localhost:8000`
- **Local network**: `http://<your-local-ip>:8000`

The exact URLs are printed to the console when the server starts. You can override the listening address with the `SERVER_HOST` environment variable if needed.

## Screenshot

![Dashboard Screenshot](docs/screenshot.png)
![Option Chain w/ Strategy Builder](docs/screenshot2.png)
![Account Management](docs/screenshot3.png)

## Dashboard Tabs

- **Dashboard** — the SPX intraday chart (1-minute bars with an RSI(14) pane and the hedge-flow pane below) takes the upper 72% of the screen, with the gamma exposure profile as a column on its right edge, on the same price axis (see Charts). The IV smile (left) and Positions & P&L (right) sit side by side under it, and together the two rows fill the window below the header, so the dashboard does not scroll. Level badges and the status bar stay above. At 1100 px and below the panels stack into one column.
- **Option Chain** — full streaming chain table with greeks and order entry. The Strategy Builder is a collapsible order dock at the bottom: collapsed (the default) it shows one line (legs, net price, max loss) and the order row; the arrow button expands the legs table and the combo numbers. The order row shows the order's Bid / Mid / Ask (spreads as a signed net, negative for a credit); the limit price defaults to the mid on the SPX tick (0.05, or 0.10 above $2.00) and follows it until you type a price, and clicking Bid, Mid or Ask puts that price in the limit.
- **Account** — account summary, positions, executions, order placement.
- **Strategies** — strategy list, read-only rules summary with Edit in Lab, live candidates, and arm/disarm/delete controls. Delete is refused while the strategy has a working entry, an open spread or a stop that is still working (delete it once it is flat), so the engine never stops following its orders; Arm is refused while its `pct_credit` take profit is not between 0 and 1.
- **Strategy Lab** — drafts, rule editor, promote check, Monte Carlo, Replay, Tune, Recent runs and the Data & costs drawer (see "Strategy Lab" below).
- **Log** — real-time framework log.

## Strategy Lab

The **Strategy Lab** tab (`#labTab`; `static/js/lab.js` with `lab-jobs.js`, `lab-mc.js`,
`lab-data.js`, `lab-replay.js` and `lab-tune.js`) is the offline workbench for strategy rules. It
works on **drafts** — private copies of strategy rules kept in `config/lab_drafts.json` (local
and gitignored) — and nothing in it places an order or touches IB. A draft is never in the live
Strategies list; the only way out of the Lab is **Promote to live**, which always writes a
disarmed strategy.

### Workbench, drafts and promote

- **Drafts** — the picker at the top chooses the draft every page works on (a draft triggered by
  another draft is nested under its parent). **New** starts a blank draft; **Copy from live**
  copies a live strategy and its children into drafts (always disarmed, never auto-execute; the
  live strategy is untouched); **Edit in Lab** on the Strategies tab does the same copy and opens
  it. **Delete** asks for confirmation and removes the draft and the drafts that depend on it.
  **Edit all rules...** opens the shared rule editor on the draft and saves every valid edit to
  `/api/lab/drafts` immediately; the rules column shows a read-only summary (below 1100 px it
  becomes a drawer behind **Rules**).
- **Promote to live** writes the selected draft (and its children) into the live Strategies list,
  always with `armed=False` and `auto_execute=False`, so nothing trades until you arm it on the
  Strategies tab. A live name clash offers **overwrite** (allowed only while the live strategy is
  disarmed) or **rename**. Before promoting,
  `GET /api/lab/drafts/{name}/promote-check` checks the newest eligible held-out replay or
  replay-tune run on the same rules: `ok`, `unchecked` (no eligible held-out run; the button
  reads **Promote (unchecked)**) or `warn` (the tuned best loses to the baseline on the held-out
  span, or the held-out net is ≤ 0). A warning shows the numbers and keeps the confirm button off
  until the acknowledgement box is ticked; the server enforces the same check on
  `POST /api/lab/drafts/{name}/promote` (409 without `acknowledged: true`).
- **Pages** — the segmented control switches between **Monte Carlo**, **Replay** and **Tune**,
  all acting on the selected draft. Editing the draft after a run shows the "Draft changed since
  this run" banner; the old numbers stay visible until the next run.
- **Recent runs** — the header button lists the saved Replay and Tune runs: kind, strategy name,
  local time and a headline (net and days traded for a replay; best tuned net and variant count
  for a tune). Choosing one opens its page with the saved numbers again, and shows the
  draft-changed banner when the selected draft's rules differ from the run's. It never starts a
  run or changes a draft, and uploaded files and statements are never listed.
- **Jobs** — every heavy Lab job runs one at a time on a shared runner (the same slot as the
  Monte Carlo runner): progress and Cancel work for every kind, and a second start is refused
  with a message naming the job already running. Completed runs are saved to
  `reports/output/lab/` (local and gitignored; newest 50 kept; cancelled and failed runs are
  not), so their inputs and result survive a reload and a server restart.

### Monte Carlo page

The **Monte Carlo** page runs an intraday stress test of the **selected draft** (or the draft
plus its child drafts, with the "With children" toggle) against synthetic GJR-GARCH + Student-t
paths with U-shape volatility. There is no strategy picker on the page: the draft picker at the
top of the Lab chooses what runs, and the data source, path count, seed, dials and experiments
(SL multipliers, dynamic strike distance, stress dials: ν, γ, ATM-IV anchor, pricing tier) sit
under "Run settings". Option marks come from a z-model fitted to recorded 0DTE chains, fills are
tick-rule based, and the report gives PnL/CVaR/max-DD/ruin analytics. Here's what it looks like:

![Simulated SPX percentile fan, run tiles, and sweep table](docs/simulation1.png)
![Day PnL distribution and spread mark-to-market through the day](docs/simulation2.png)
![Bootstrap max-drawdown histogram over 60-day sequences](docs/simulation3.png)

### Replay and Tune pages

The command-line runners below are the same code the pages call, as Lab job kinds
(`sim/lab_jobs.py`, `sim/tune_spec.py`); the pages add progress, Cancel, saved runs and the
hold-out guard.

- **Replay** (`replay` job kind; CLI: `python -m spx_trade_desk.sim.replay run` below) re-runs
  the selected draft minute by minute through the real days in the history store. From and To
  start as the store's first and last day; **With children** replays the family (shown when the
  draft has children; a child draft on its own is refused with the reason to select its parent).
  The result carries a warnings-and-caveats banner that cannot be dismissed, tiles (net, win
  rate, max drawdown, stops, worst day, CVaR 5%, days traded), the tuned and held-out spans side
  by side, an equity curve with the held-out span shaded, results by year and by VIX1D level,
  and a day table (one row per session, skipped days with their reason, and each day's price
  source) with **Download CSV** built in the browser.
- **Tune** (`tune` job kind; CLI: `python -m spx_trade_desk.sim.tune` below) tries a few values
  for the allowed rule knobs (`tune.KNOB_WHITELIST`: short delta, spread width, credit,
  entry window, VIX gate, stop-loss multiplier, take-profit fraction of credit (0-1), budget, the `short_distance`
  bounds `min_sd` / `max_sd` / `min_points` and `daily_stop_cap`; plus, on a draft with waves,
  `waveN.start`, `.end`, `.budget`, `.carry_surplus`, `.min_lots`, `.max_lots`, `.reentries` and
  `.wait_for_previous` for each of its own waves — a wave it doesn't have is refused by name, and
  so is `entry_window.*`, since a wave strategy has no entry window). With the Tune page
  open the rules column shows **Try...** on each tunable rule: add one or more values, then pick
  **One at a time** (each value against the baseline: the sum of the value counts — three values
  on one rule give three variants) or **Combine** (every combination: the product). A tune may
  run at most **60 variants** (`MAX_RUNS` in `sim/tune_spec.py`; above that Run is off with the
  exact server wording). A tried value belongs to a rule on the draft: removing that rule from
  the draft drops its tried values, so the run count follows the draft. **Evaluate on**
  Replay (From/To real days) or Monte Carlo (data source, CSV path, paths — default 10,000 — and
  a ranking seed, default 42). The results table pins the baseline first, sorts by the tuned
  span, shows the change versus baseline and **tuned and held-out columns side by side**, marks
  the **best** from the tuned span only (held-out columns never rank or sort), and offers **Apply
  to draft** on each non-baseline row (a normal draft edit, never a promote). A curve view
  appears when one rule has three or more values tried one at a time (tuned and held-out plotted
  separately).
- **Hold-out guard** (`sim/holdout.py`): replayed days are split chronologically — the first 75%
  are the **tuned span** used to rank and tune, the last **25%** (`HOLDOUT_FRACTION = 0.25`) the
  **held-out span** shown beside them and never ranked on. Fewer than **40** replayed days
  (`MIN_DAYS = 40`) are not split and a notice says so; a day the strategy's schedule skips or
  the data excludes stays in the day table but counts in neither span nor the minimum. **Use all
  days for ranking** (on Replay under Run settings, and on Tune) turns the guard off and labels
  the results not held out. On Monte Carlo the guard is a seed guard: the ranking seed plus two
  held-out seeds (seed+1, seed+2). The guard reduces over-fitting and does not remove it; replay
  stop results are optimistic in both spans.

### Waves and distance rules

Three optional rules (piece 2 of the sim-to-live plan), shared by the rule editor, the simulator
and the live engine. A strategy that uses none of them runs exactly as before. In plain words:

- **Waves** split the day into entry slots. Each wave has its own start and end time (ET),
  budget, min and max spreads and number of re-entries. Windows may overlap: the waves then
  scan side by side, the lower wave picks first and no two waves hold a spread on the same
  strike. From wave 2 on, **wait for previous** (`wait_for_previous`) keeps a wave closed until
  the previous wave's first fill or the end of the previous wave's window, whichever comes
  first (never before the wave's own start). A wave **re-enters only after a stop**, while it
  has re-entries left, its window is still open and the daily stop cap is not reached; a take
  profit, expiry or manual close ends the wave for the day. **Size** is the wave's budget (blank:
  the strategy's) divided by the spread's margin (width x 100), capped at max spreads (and,
  live, by ExcessLiquidity); below min spreads the wave doesn't enter and keeps scanning, and
  with no budget anywhere it takes max spreads (or 1). **+ previous wave's surplus**
  (`carry_surplus`, which turns waiting on) adds the budget the previous wave did not use at its
  first fill (its whole budget if it never filled). A strategy with waves has no
  `entry_window` condition (each wave has its own) and, to go live, needs a stop-loss
  multiplier, cannot hold to expiry and cannot be a parent or a child. Adding or removing
  waves is refused while the strategy has an open spread or a working entry order; save again
  once it is flat (editing the waves it keeps is allowed).
- **Short distance** (`short_distance`) keeps only short strikes far enough below spot (above,
  for a bear call): `min_sd` / `max_sd` in VIX1D-implied standard moves of the time left today
  (`ln(spot / strike) / (VIX1D / 100 x sqrt(minutes left / 525600))`, `strategy/distance.py`)
  and `min_points`, the plain distance in index points. Blank bounds are off. Live, a strategy
  with this condition makes no entry while there is no VIX1D print or the last one is older than
  120 s (blocker `vix1d_stale`).
- **Daily stop cap** (`daily_stop_cap`, blank = off): once this many stops have hit today,
  across all waves, no wave opens a new spread. A stop counts the moment its order fills, not
  when the position shows flat. The count starts again each day. Waves only: both engines
  ignore it on a strategy without waves (the editor still accepts the field there).
- **Unfilled entries** (every automated strategy, with or without waves): an entry order that
  hasn't filled after 120 s, or is still working when its window ends, is cancelled and the
  strategy rescans with the current best candidate; nothing is used up. A partial fill keeps
  working until then and becomes the trade for the spreads that filled, with its stop sized to
  them; the stop is re-checked every 3 s tick against the spreads the strategy itself still
  holds (lots held by hand at the same strikes don't count). What IB does with a combo
  bracket's stop after a partial fill is not verified yet: check the partial-fill stop handling
  on a paper gateway before relying on it.
- **Take profit** has three modes. `pct_credit` closes when the spread's mid mark from chain
  quotes (short mid - long mid) is at or below that fraction of the credit the entry actually
  filled at, the simulator's rule; the value must be greater than 0 and less than 1 (0.5 =
  close at half the credit): saving, arming, Lab promote, the editor and the tune knob refuse
  anything else, and a strategy saved earlier with such a value loads disarmed. `dollar`
  closes when the strategy's own spreads have made that many dollars, measured from the mark
  (`(fill credit - mark) x 100 x its spreads`, not the unrealized P&L of every lot at the
  strikes); `credit_price` closes when the mark is at or below that price. Every mode needs
  fresh quotes on both legs (a missing or stale quote gives no mark, so no close). The close
  order is for the strategy's own spreads only: the increase of both legs over the positions
  held when its entry was placed, capped at its entry size. Lots placed by hand at the same
  strikes are never closed, and a trade that already closed (stop, manual, expiry) is skipped
  even while lots remain at its strikes.
- **Positions first:** no automated entry is placed until IB's account download has completed
  after a start or a reconnect (blocker `positions_loading`), so spreads already held are seen
  before anything new is opened.

How the simulator and the live engine implement them:

- **Waves** (`sim/waves.py`): a strategy with waves runs each wave as a slot with its own
  window, size and re-entries, in one bar loop per path; a strategy without waves runs exactly
  as before. Families have no waves, and waves refuse `dynamic_k`.
- **Distance** (`short_distance`): short strikes that fail the distance rule are masked before
  ranking, as in the live engine. Under `dynamic_k` it is not applied (a run warning says so).
- **Per-wave results.** Replay, Monte Carlo and the Lab's replay job report a per-wave table
  for a strategy with waves: one row per wave with `entries`, `stops`, `reentries` (entries
  after the wave's first on the same day or path), `net` and `avg_credit` (the plain mean fill
  credit of its entries). Replay puts it in `summary["waves"]` (and each hold-out span's
  summary in the Lab), adds `waves_traded` to every day row (`"1,2"`, empty when none) and
  keeps the spreads in `by_wave` (`date, wave, entry_time, exit_time, exit_reason, short,
  long, qty, fill_credit, net`). The Monte Carlo result has the table per sweep cell and, at
  its root, the first cell's (`risk.wave_table`); counts and net are totals over the paths.
  Without waves every `waves` is null and nothing else changes. The Lab shows the table on
  the Replay page (all replayed days, plus a Waves column in the day table and `waves_traded`
  in its CSV) and on the Monte Carlo page (the selected sweep row's table); both are hidden for
  a strategy without waves, and an average credit with no entries shows as a dash.
- **Waves live** (`strategy/engine.py` `run_strategy_tick`): each wave is a slot
  (`RuntimeState.slots`, a `SlotState` per wave) with its own window, working entry, trade,
  stop and take profit, tracked in `strategy_open_positions` under `"<name>#w<wave>"`. Every
  3 s the global conditions and candidates are evaluated once; the slots are then visited in
  wave order (lower waves choose first). A slot enters when it is released (a waiting wave at
  the earlier of the previous wave's first fill and the end of its window), inside its window,
  idle, out of its retry back-off and under the daily stop cap. It takes the best candidate
  with no strike held by another slot (working entry or open spread) or by any open account
  position (spreads placed by hand), sized from its own budget plus a carried surplus and
  capped by ExcessLiquidity. Unfilled entries are cancelled after 120 s and rescanned, as for
  every strategy. A close is read once the slot's spreads are gone on two complete position
  refreshes: a stop counts toward the daily cap and frees the slot for a re-entry while
  re-entries are left inside the window; a take profit, expiry or manual close ends the slot
  for the day; a stop counts toward the daily cap as soon as IB shows it filling. Flat reads
  count only after the spread's legs were seen held (or its stop or take-profit close
  filled). No automated entry is placed until IB's account download has completed. The day
  roll clears every slot (a previous session's spread is closed out as expired) and zeroes
  the stop count; a wave removed by an edit keeps its open spread tracked until it closes,
  and adding or removing all waves is refused while the strategy holds a working entry or
  an open spread. Strategies without waves keep the strategy-level path unchanged.
- **Per-wave status.** The Strategies-tab card of a wave strategy shows one line per wave,
  for example `W1 open 5800/5790 x2 · re-entries 0/1` or
  `W2 waiting: waiting for wave 1 · re-entries 0/0`. A wave is waiting (before start,
  waiting for the previous wave, daily stop cap, not armed), scanning, pending (entry order
  working), open (strikes and spreads) or done (the close reason, or window ended). The
  WebSocket sends it as `strategy_status` every 5 s (`engine.wave_status`), and the Discord
  `/strategy` text shows the same lines.

### Data & costs drawer

The **Data** chip (green with the usable-day count, amber when there are no usable days) and the
**Costs** chip (green `calibrated`, amber `not calibrated`) in the Lab header open the **Data &
costs** drawer; it also opens by itself the first time a browser tab opens the Lab with no usable
history (once per tab session).

- **Box 1, Price history** — the 1-minute SPX and VIX1D store Replay needs: usable and excluded
  days with reasons, **Fetch from IB** (`history_fetch` job on the dashboard's own connection;
  refused when IB is down; optional first day) and **Import CSV** (`history_import` job: drop or
  pick 1-minute CSVs, choose SPX or VIX1D and bar-open or bar-close times; the result shows
  added, duplicates and dropped). See "Replay real days" below for the store's format and rules.
- **Box 2, Your costs (optional)** — drop IBKR Activity Statement CSVs and **Fit from
  statements** (`fillcal` job, the same `fillcal.build` as the CLI): fits commission per
  contract (open and close), stop slippage in ticks and the skew correction. By default it fits
  the even months and holds the odd months out for the price check; **Use all months** fits every
  month (`holdout: none`). The box shows the fitted summary; **Remove calibration** deletes the
  stored calibration. The statements are never kept: the server deletes the upload when the job
  ends and stores only `fill_calibration.json` (local, gitignored).
- **Box 3, Check prices** — needs usable history in box 1 and a calibration in box 2; it asks
  for the statements again (they were not kept) and runs the `validate` job (the same
  `replay_report.validate` as `python -m spx_trade_desk.sim.replay validate`). It shows four
  pills (tries priced, credit buckets passing, stop error held out, calibrated slippage) and
  **Open full validation report** in a new tab (`/api/lab/reports/replay_validation.html`).
  The statement uploads are deleted again when the job ends; only the HTML report is kept.
- The **recording status** line at the bottom opens the gear menu's *Data recording* section.

Uploads are `.csv` only, at most 25 MB per file, 20 files per request and 200 MB of pending
uploads, kept in a temp directory for 30 minutes or until a job uses them. Job progress and Cancel
show inside the box the job belongs to, and a reload picks up a running job through
`GET /api/lab/jobs/active`.

### Parallel execution

A run is split into `(sweep cell, chunk)` tasks and executed on a **process pool**
(`sim/parallel.py`), so a full-size run uses every CPU core. Processes rather than
threads: the exit scan is a per-path Python loop, which the GIL would serialize.

- **All cores on hybrid CPUs (P-cores and E-cores):** Windows 11 can put a process it
  treats as background — the dashboard server launched from a hidden shell, and the
  workers it spawns — into EcoQoS, which keeps its threads on the efficiency cores
  only while the performance cores sit idle. Every pool worker clears that throttle at
  startup (`parallel._clear_power_throttling`), so replay, tune and Monte Carlo runs
  spread across every core.

- **Workers**: set in the gear menu (Settings → Simulator → *Worker processes*), or
  `SIM_WORKERS` in `.env`. `0` = auto = CPU count; `1` = serial.
- **Auto stays serial for small runs** (< ~1000 paths): spawning workers costs more
  than the run itself. Explicit `n_workers`/`SIM_WORKERS` overrides that.
- **Results are identical either way** — the RNG stream is keyed by
  `(seed, cell, chunk)` and results are reassembled by index, never by completion
  order, so parallel and serial runs are bit-for-bit the same.
- **Cancel** stops submitting new chunks and kills the in-flight ones; cells whose
  chunks did not all finish are dropped, as before.
- First-run cost on Windows: each worker re-imports the app (~1–3 s per worker) when
  the pool is created. The pool is per run — no idle worker processes between runs.

### Known limitations

- **Family mode** uses placeholder per-path stats (`mtm=None`) and does **not** support
  SL/k sweeps — a family-mode config with `sl_multipliers` or `dynamic_k_values` is rejected.
- **IB live bars are not yet implemented** in the simulator — use `csv` or `yfinance`
  (`source="ib"` is rejected).
- **trend / pmove / RSI / atm_iv entry gates are not supported.** A strategy that enables one
  is rejected with a validation error rather than silently simulated without the gate
  (`vix_enabled` volatility conditions are supported).
- **`bear_call` is not simulated** — a non-`bull_put` strategy is rejected rather than
  mis-simulated with bull-put geometry.
- **Single-mode day-PnL stats count entered days only**; family-mode totals include zero-PnL
  days for never-entered children paths (a definition mismatch between the two modes).
- **Engine-mode exit scans are per-path Python loops** — the reason runs are CPU-bound.
  They are parallelized across processes (see "Parallel execution"), so wall-clock scales
  with cores, but a single huge sweep still takes minutes.
- **Sweep cells use independent RNG streams** (no common random numbers), so cross-cell
  differences include sampling noise — an experiment-quality tradeoff, not a paired A/B.
- **Implied vs realized vol are tied only through the ATM level.** Options are priced
  from the chain-library tables at an opening ATM level (the ATM IV % dial, else the
  VIX1D prior close x the library's ATM/VIX1D ratio, else the GARCH level), and the
  level follows the path's GJR state from there. The underlying still moves at the
  data's realized vol; see "Reading results: win-rate sanity" below.
- **Bars are cached per `(source, csv_path, bar size, lookback)`; the fitted model also
  per pricing tier, pricing-model file and session date** — not per CSV content. If you
  replace a CSV's contents on disk, restart the server.
- **The Monte Carlo page sets one realism field.** Its *Stop slippage (pts)* is `stop_extra`, the
  Monte Carlo's stop slippage in option points; the rest are the defaults: calibrated
  commissions, stops at the mark and mid entries. Other values go in the run config JSON
  (`POST /api/sim/run`).
- **The Monte Carlo does not use the calibrated stop slippage unless asked.** The fill
  calibration measures it against the replay model's mid, so it mostly carries that model's
  stop-pricing error; on the z-model pricer it would add that error to every stop. The
  default `stop_slippage: "auto"` is therefore `stop_extra` on the Monte Carlo and the
  calibrated median on a replay. A Monte Carlo run opts in with `"calibrated"` or a number
  of ticks (run config, or `stress.stop_slippage` in a tuning spec).
- **Replay P&L is optimistic on model-priced days.** The model's entry credits pass the
  validation bar, but its stops are under-detected and late, and its stop debits are
  underpriced after selloffs, so stop losses are understated. Every replay with a
  model-priced bar says so in `meta.caveats`. Real quotes are the fix: recorded chains
  for the days from now on, or vendor option history for past days.
- **The recorded price source keeps the snapshot's half-spread** after its sticky-strike
  reprice; it does not rescale it to the repriced mid.
- **The history store has no 1-minute VIX**, so a strategy's VIX gate is off in replay
  (counted in `meta.vix_gate_unavailable_days`, with a warning). VIX1D, the ATM anchor, is
  stored.

### How the pricer marks options (z-model)

- Every contract is a **0DTE put** expiring at the session close (13:00 ET on half
  days). Two clocks meet in one place (`sim/clock.py`): stored IVs (IB quotes, VIX1D,
  the chain library) are calendar-time; the simulated path runs on trading time
  (252 x 6.5 h). Total variance is the same on both, so BSM gets
  `sigma_sim = IV_cal x 0.43242` and the rate scaled the same way; the price equals the
  calendar-clock price exactly.
- **IV** = `ATM(t) x f(z, tau)`, with `z = ln(K/S) / (ATM x sqrt(T_cal))`.
  - `f` is a table over z (-6..+3, step 0.25) and seven time-to-close buckets
    (>300, 300-180, 180-120, 120-60, 60-30, 30-15, <15 min). It is fitted from the
    recorded chain (`data/chain_library/`, SP1).
  - Outside the quoted z range, `f` extrapolates linearly in total variance, with the wing
    capped at Lee's moment bound.
- **ATM(t)** = `ATM_open x g(tau) x L(t)`.
  - `g` is the library's intraday ATM curve, normalized at 09:45.
  - `L` links the level to the path's GJR state: `L = 1` at the unconditional variance,
    clipped to [0.5, 3]. `budget_beta` scales its sensitivity.
  - `skew_beta > 0` also steepens the wing as `L` rises, by at most 1.25x the table's skew
    (a larger tilt makes wing put prices fall with strike). The tilt is applied before
    the Lee cap.
  - `ATM_open` is the ATM IV % dial if set, else the VIX1D prior close x the library's
    ATM/VIX1D ratio, else the GARCH level.
- **Half-spread** comes from a table by bucket and put mid, floored at half a tick. The
  entry fill is the tick-floored mid by default (`entry_fill`; `"natural"` is the old
  conservative side). Expiry settles at intrinsic value. Stops trigger at mark >=
  multiplier x collected credit and fill at the mark that tripped them plus slippage (see
  the realism fields under "Replay real days").
- **Flat IV** prices every strike at the ATM level (no smile), as a sanity check.

### Pricing tables, tiers and the library

- **Tiers** (`pricing_tier`, default `auto`):
  - `library`: the run's VIX1D-prior-close regime (<12, 12-18, 18-25, >=25) has 5+ captured
    days and the library 10+.
  - `thin`: pooled tables from the days you have.
  - `cold`: the tracked default `config/sim_pricing_default.json`.
  - A time bucket with fewer than 20 chain sweeps falls back one tier.
  - The run's warnings (and `meta.pricing`) show the tier, the fallen-back buckets, the
    library age (stale after 10 trading days without a capture) and the last harness
    score, with its day count and an in-sample flag (e.g. "harness 4/4 buckets on 1 day
    (in-sample)").
  - With no VIX1D prior close (yfinance down or no history), the run warns "no VIX1D prior
    close; regime tiers unavailable" (plus "ATM anchor = GARCH level" if no ATM IV % dial
    is set). Such a calibration is not cached, so the next run retries the lookup.
- **Building:**
  - The standalone capture rebuilds `data/chain_library/pricing_model.json` after
    each session.
  - The Monte Carlo page's **Rebuild pricing library** button does it on demand
    (`POST /api/sim/pricing/rebuild`; `GET /api/sim/pricing` returns the tier summary).
  - Or from the command line: `python -m spx_trade_desk.sim.library build` (add
    `--vix1d-prev YYYYMMDD=VALUE` for a day yfinance has no VIX1D close for, and
    `--write-default` to regenerate the Cold default).
- **Validation harness:**

  ```bash
  python -m spx_trade_desk.sim.validate data/chain_library/YYYYMMDD.jsonl.gz --tier auto --store
  ```

  For each recorded snapshot it prices the chain the way a sim run would (opening
  anchor, never the real ATM). It then compares the 10-wide bull-put credit at
  5/10/15/20 delta, the short strike the sim's delta picks, and the half-spread.
  - Bar: median credit error within ±25% before 15:00 (±40% after); short strike
    within 5 points in 80% of pairs.
  - Tier tables are built leave-one-out (except the Cold default: a day it was built
    from scores in-sample, and the harness says so).
  - `--store` saves the score under each tier the scored days resolved to, with the day
    count and an in-sample flag; a run that scored nothing stores nothing.
  - A second column reprices with the snapshot's real ATM (shape error only).
  - Reports go to `reports/output/`.
- **Tuning results from before this pricer** (SVI smile, `vol_beta`) are not comparable:
  re-run them. Old configs and tuning specs that still carry `vol_beta`, `skew_t_gamma`
  or `atm_budget` load with a warning (unless the value already matches the new behaviour:
  `skew_t_gamma` 0, `atm_budget` true), and the key is ignored.

### Reading results: win-rate sanity

The engine is deterministic (same seed + same inputs = identical results) and covered by
tests, but absolute win rates can still mislead:

- **Stale calibration** (above) silently simulates old data after a file change — restart
  the server when in doubt.
- **A calm CSV + a market-level IV** makes far-OTM strikes unreachable: the short put sits
  where the recorded chain's delta puts it, but data moving only ~0.4%/day rarely gets
  there, producing near-100% win rates that reflect the vol-world mismatch, not strategy
  edge.
- Mitigations: **keep the chain library current** (the capture rebuilds it; check the tier and staleness in the run warnings), use
  data whose realized vol is realistic, and compare sweep rows *relatively* rather than
  trusting absolute levels.
- **Set the ATM IV % dial** to anchor the SPX fan to the market's current implied vol.
  A GARCH fit on calm data has low *conditional* vol but can be *near-integrated*
  (`α + γ/2 + β ≈ 0.99`), which lets a small subset of simulated paths ratchet up to
  5–10× the fitted vol — a 1-day fan that closes p0 at −25% or worse. The ATM IV anchor
  caps each per-bar move so the median session still resembles your data while the tails
  match what the options market prices. The dial takes the calendar-unit annual IV (the
  IB / VIX-style number); the cap is `vol_cap_mult x ATM IV x sqrt(390/525600)` per RTH
  day, spread over the day's bars.

### Stress dials & experiments reference

| Control | Meaning |
| --- | --- |
| ν override | Student-t dof for per-bar shocks (blank = fitted; lower = fatter tails; must be > 2) |
| γ × | GJR leverage multiplier — extra vol after *negative* returns (1.0 = as fitted) |
| Flat IV | Sanity mode: price every strike at the ATM level, ignoring the smile shape |
| ATM IV % | Anchor the SPX path vol to today's at-the-money IV, as a calendar-unit annual % (the IB / VIX-style number). Blank = the GARCH level fitted from your data, which can diverge from the live market — see below |
| Vol-cap × | Per-bar sigma cap as a multiple of the IV-implied per-bar vol (default 2; the IV-implied daily vol is ATM IV x sqrt(390/525600) per RTH day). Effective only when ATM IV is set |
| SL multipliers | Sweep stop-loss = mult × credit, one table row per value; `inf` holds past the stop |
| Strike mode | `engine` = strategy's delta/width/credit gates; `dynamic_k` = short strike at k·σ below spot |
| k values | Short-strike distance in daily σ (`dynamic_k` mode only) |

Every run-form control also carries an inline “?” tooltip in the UI with the same
guidance.

### Reading the report

- **Simulated SPX paths (percentile fan, top)** — the market simulation itself: twenty
  SPX price curves at every 5th percentile (p0…p95, gold median) through the session.
  Strategy-independent, so it is identical for every sweep row.
- **Tiles, sweep table, per-cell charts** — the selected row's outcome distribution:
  day-PnL histogram, spread MTM quantile fan, and bootstrap max-drawdown.
- **Clear** — wipes the report back to its initial blank state (form inputs are kept; a
  run in flight keeps running server-side). Every new Run also starts from a blank
  report automatically, so a re-run can never mix with the previous result.
- **Export report** — downloads `sim_report.json`, a self-contained, AI-agent-readable
  snapshot of everything the page shows: the exact run config, run meta (source, bar
  size, GARCH fit + warnings, pricing tier, dials), all per-cell stats and plotted series
  (histograms, MTM fan, bootstrap DDs, SPX fan), and a glossary reusing the UI's "?"
  explanations.

### Strategy tuning (agent workflow)

`spx_trade_desk.sim.tune` executes **named knob variants** of one live strategy from
`config/strategies.json` through the simulator — deterministically, without ever
writing the config file. It backs the agent-driven tuning methodology in
`.claude/skills/strategy-tuning/` (baseline → diagnose → one-knob-at-a-time
rounds → multi-seed robustness gate → propose-only JSON diff), where the agent
picks which knob to probe by judgment rather than sweeping grids. Variant specs
and results land in `docs/experiments/<slug>/` (`variants.json`, `results.csv`,
`results.json`, `report.md`). All variants in a spec share the same seed,
dataset, and `n_paths`, so the simulator replays identical spot paths per variant
(common random numbers) and metric deltas are attributable to the knobs alone.

```
python -m spx_trade_desk.sim.tune --strategy MyStrategy --spec docs/experiments/<slug>/variants.json --smoke  # wiring check
python -m spx_trade_desk.sim.tune --spec docs/experiments/<slug>/variants.json --seeds 42,43,44                 # robustness gate
```

With `"dataset": {"source": "replay", "from": "YYYY-MM-DD", "to": "YYYY-MM-DD"}` (both
optional: the store's first and last day) the runner replays the baseline and then every
variant through the same real days instead (next section). A replay has no seed and no
paths, so `--seed`, `--seeds` and `--n-paths` are refused, and so are the path and pricer
stress dials (only `stop_extra`, `stop_slippage`, `tick_size` and `ladder_range_pct` apply),
`--bar-size` and `--spot0`. A replay spec is refused when a day in the window has no
1-minute VIX and the strategy or any variant would end with an enabled VIX gate (replay
would skip that gate on those days); the message names the gated baseline strategy or the
gated variants. A `volatility.*` knob that leaves the gate off (for example
`volatility.vix_enabled=False` on a strategy without the gate) needs no VIX and is allowed. The
runner prints each distinct replay warning and caveat once. A replay tune runs the parent
strategy without its children (`replay run` replays the family). `results.csv`
then has one row per run: `variant, total, y<YYYY>..., win_rate, max_dd, worst_day, stops,
cvar5, days_traded, knobs`. The Lab's **Tune** page and `tune` job kind build the same specs from
the selected draft (`sim/tune_spec.py`, one-at-a-time or combine, capped at 60 variants) and call
the same `tune.run_experiment`.

### Replay real days

The Monte Carlo asks what could happen; replay asks what a strategy would have done on
the days that did happen. `python -m spx_trade_desk.sim.replay` runs a saved strategy minute
by minute through every day of a local 1-minute history store, on the Monte Carlo's engine
with one path per day (the day's real SPX closes, and its lows for the in-bar stop check).
It is read-only: nothing here touches IB orders.

- **History store** (`sim/history.py`; `data/history/`, gitignored; `HISTORY_DIR` moves it).
  One CSV per series and year (`SPX_1m_YYYY.csv`, `VIX1D_1m_YYYY.csv`, optionally
  `VIX_1m_YYYY.csv`) with `ts,open,high,low,close`: ET, regular hours only, stamped at the
  bar close (09:31 is the 09:30-09:31 bar). 1-minute VIX is stored like VIX1D (same fetch,
  same format); a day does not need it to be usable.
  - `python -m spx_trade_desk.sim.history import --series SPX PATH.csv [...]` merges
    1-minute CSVs. Stamps are bar-open by default, as IB sends them (`--label close` for
    bar-close stamps). Rows off a session, outside regular hours or with a bad price are
    dropped; a stamp already stored keeps the stored row.
  - `python -m spx_trade_desk.sim.history coverage` lists the days, the usable days, one
    line per series (its first and last stored day and day count over the SPX span) and
    each excluded day with its reason. A session between the store's first and last day
    with no SPX bars at all is listed too (`spx bars 0/390`); a replay over it excludes it
    with a warning.
  - `python -m spx_trade_desk.sim.history refresh [--since YYYY-MM-DD] [--until YYYY-MM-DD]`
    fetches missing sessions from TWS (read-only) over the recorder's connection with
    `RECORD_IB_CLIENT_ID` (see "Chain library" below). A month missing 3 or more sessions
    gets one `1 M` request; the rest, and the day after a 31-day month that `1 M` misses,
    get `1 D` requests. A series with no rows at all (VIX added to an existing store, say)
    is backfilled from the store's first SPX day, whatever `--since` is (an earlier `--since`
    still wins); every other series starts at `--since`. IB error 162 or 10197 stops it and
    keeps what was written. The
    recorder's after-close step runs it up to the day, from 20 sessions back (never before
    the store's first day), so a session a failed step left out fills on a later day. Every
    history request waits for a token of the request pacer (`IB_REQUEST_RATE`) first, so a
    long refresh never queues ahead of an order on a shared connection.
  - The Strategy Lab runs both as job kinds on its shared runner: `history_import` merges
    uploaded CSVs (`{upload_id, series: SPX|VIX1D, label: open|close}`) under one hold of the
    store lock (a busy store is refused before the first file and the upload stays for a
    retry) and `history_fetch` (`{since?, until?}`) runs the refresh on the dashboard's own IB
    connection, refused plainly when IB is not connected and cancellable. The refresh reads
    and rewrites the year files in worker threads, so a long fetch never holds up the event
    loop that also acks orders. Files arrive through `POST /api/lab/uploads`
    (multipart `files` plus `purpose` = `history` or `statements`): `.csv` only, 25 MB per
    file, at most 20 files per request and 200 MB across the uploads no job has used yet,
    names reduced to `[A-Za-z0-9._-]`, kept in a temp directory for 30 minutes (a timer
    removes an abandoned upload then) or until a job uses it (a job's files and its temp
    directory are removed however it ends, and nothing from an upload is logged).
    `GET /api/lab/data` reports the store's days, usable
    and missing sessions, first and last day, each excluded day with its reason and, under
    `series`, each series' first and last day and day count, plus whether IB is connected.
  - The Lab's **Data & costs** drawer (the **Data chip** in the Lab header; it opens by itself the
    first time a browser tab opens the Lab with no usable history, and not again after you close
    it) drives these from box 1, **Price history**: the status line (`N usable days from first to
    last, K excluded`), a line per series (`SPX: first to last (N days) · VIX1D: ... · VIX: none`)
    with an expandable list of the excluded days and why, **Fetch from IB**
    (off, with the reason shown, while IB is not connected or the store is empty and no first day
    is chosen) and **Import CSV** (drop files or pick them, choose SPX or VIX1D and whether the
    times are bar open or bar close; the box shows `added / duplicates / dropped` when it
    finishes). A running job shows its progress and a Cancel button, and a page reload picks it up
    again through `GET /api/lab/jobs/active`. Box 2 fits the fill calibration from the statements
    dropped in it (`fillcal` job, the same `fillcal.build`) and box 3 runs the price check from
    statements dropped again (`validate` job, the same `replay_report.validate`) into
    `replay_validation.html`, served at `/api/lab/reports/{name}`; both delete the uploaded
    statements when the job ends. The `tune` job kind (`sim/lab_jobs.py`, `sim/tune_spec.py`)
    builds named-knob variants on the same replay days or on the Monte Carlo; the Tune page
    drives it (see "Strategy Lab" above).
  - A day is excluded when it misses more than 5% of its SPX bars or has no VIX1D. Half
    days (13:00 close), FOMC and NFP days stay in the store: each strategy's own schedule
    (`run_days`, `short_day_enabled`, `run_on_fomc`, `run_on_nfp`) decides, as live.
- **Price sources** (`sim/historical_source.py`; `--price-source auto|model|recorded`,
  default `auto`):
  - `HistoricalModelSource`: the chain library's smile anchored to the day's real 1-minute
    VIX1D, with the fill calibration's per-leg skew correction and selloff stress term.
    Without a calibration it prices with neither, and the run warns.
  - `RecordedChainSource`: the day's recorded chain snapshots, each put repriced sticky
    strike to the bar's spot, with the model as the fallback per strike and per bar.
    `auto` uses it on a day whose bars are at least 80% covered by snapshots; `recorded`
    uses any snapshot there is.
  - Each day prices with the tables the `auto` tier would select, chosen as the fill
    calibration chooses them.
- **Fill calibration** (`sim/fillcal.py`):
  `python -m spx_trade_desk.sim.fillcal build --statement PATH.csv [--statement ...]` fits,
  from your own IBKR Activity Statement CSVs, the per-leg skew correction (a level curve by
  time to the close, a slope and a drawdown stress term), the stop slippage in ticks over
  the model mid, and the commission per contract per leg (open and close). It writes
  `data/history/fill_calibration.json` (version 3; gitignored, because it is fitted from
  private statements). By default it fits on the even calendar months only
  (`--holdout odd-months`), so the odd months stay out of sample for validation;
  `--holdout none` fits on everything. Tests never read it.
- **Running**: `python -m spx_trade_desk.sim.replay run --strategy MyStrategy
  [--strategies PATH] [--from YYYY-MM-DD] [--to YYYY-MM-DD] [--out DIR] [--workers N]
  [--price-source ...]`.
  - A parent runs with its children as a family, and each member passes its own schedule
    gate. A child named on its own is refused: replay its parent.
  - Output, in `reports/output/replay/<strategy>/` (gitignored): `days.csv` (one row per
    day: the trade, its exit, gross, commission, net, price source, VIX1D at entry and the
    waves that traded), `days_by_strategy.csv`, `summary.json` (total and by year, win rate,
    max drawdown, the 10 worst days, stops, CVaR 5%, results by VIX1D regime, and the
    per-wave table for a strategy with waves) and `meta.json`; a strategy with waves also
    writes `by_wave.csv` (one row per spread).
  - A skipped day carries its reason (`run_days`, `half_day`, `fomc`, `nfp`, `excluded`).
    `meta.excluded` lists only the days that passed the strategy's schedule and were then
    excluded for their data.
  - Days run in chunks on the simulator's process pool; a parallel run equals the serial
    one.
- **In the Strategy Lab** (job kind `replay`, `sim/lab_jobs.py`; the Lab's **Replay** page runs it,
  see "Strategy Lab" above): the same replay as a cancellable job, `{strategy, children, from?, to?, price_source,
  with_children, holdout}`. Besides the whole run it reports the same days split in time:
  the first 75% of the replayed days are the **tuned span** and the last 25% the
  **held-out span** (`sim/holdout.py`), so a rule that only fits the days it was tuned on
  shows up as a gap between the two. The guard reduces over-fitting and does not remove
  it, and replay stop results are optimistic in either span. A day the strategy's schedule
  skips or the data excludes stays in the day table with its reason but is in neither span
  and does not count toward the 40-day minimum (a Monday-only strategy holds out its last
  Mondays); below 40 replayed days nothing is held out and the result says so. `holdout:
  false` turns the split off, and `with_children: false` ignores the children. The
  engine's warnings and caveats always come with the result. A missing store, an
  unreplayable strategy or a child named on its own is a plain refusal that names the fix (a
  child's entries depend on its parent, so the job says to replay the parent, which runs the
  whole family; the command line and tune refuse it too).
  - **The Replay page** (`static/js/lab-replay.js`) runs the selected draft over a From/To range
    that starts as the first and last day in the store. **Run** and **Cancel** control the job; a
    reload in the middle of a run picks it up again. "With children" (shown when the draft has
    children) replays the family; with it off the run sends no children, so its saved hash covers
    exactly what was replayed. "Use all days for ranking" under Run settings turns the hold-out
    off. The result shows a banner above the numbers with the engine's warnings and caveats (and
    the hold-out guard's own caveat while a hold-out is active): it has no close control and
    cannot be hidden. Below it come the price-source mix (days and bars priced by the model or
    taken from recorded chains), a notice when there were too few days to hold any out, tiles
    (net, win rate, max drawdown, stops, worst day, CVaR 5%, days traded), the tuned and
    held-out spans side by side, the equity curve with the held-out span shaded, results by
    year and by VIX1D level, and the day table: one row for every session, skipped days with
    their reason, each with its price source. **Download CSV** saves that table (one row per day,
    plus the span) from the browser; nothing is stored on the server. Editing the draft after a
    run marks the numbers as from the earlier version, like the Monte Carlo page. A child draft is
    not replayed on its own (its entries depend on its parent): Run is off, with the reason, until
    its parent is selected.
- **Realism fields** (shared with the Monte Carlo, in the run config):
  - `commission_per_contract`: dollars per contract per leg, each way; `null` (default) =
    the calibrated open and close medians. Expiry pays none.
  - `stop_slippage`: ticks, `"calibrated"`, `null` = the legacy `stop_extra` dollars, or
    `"auto"` (default): `"calibrated"` on a replay, `stop_extra` on the Monte Carlo (see
    "Known limitations").
  - `stop_fill`: `"mark"` (default) fills a stop at the mark that tripped it, never better
    than the trigger, so a jump fills at the jumped mark; `"trigger"` fills at the trigger.
    A stop debit never exceeds the width.
  - `stop_check`: `"extreme"` (default) also checks the mark at the bar's SPX low (replay
    only: Monte Carlo paths have no lows); `"close"`.
  - `entry_fill`: `"mid"` (default), the tick-floored mid less `entry_concession` ticks;
    `"natural"`.
  - Every contract expires at the session close, 13:00 on half days.
  - Without a calibration, commissions fall back to 0 and a calibrated slippage to
    `stop_extra`, with a warning. The legacy values (`0`, `null`, `"trigger"`, `"close"`, `"natural"`)
    reproduce the earlier results bit for bit, with one exception: a stop debit is now
    capped at the spread width, so a legacy run whose stop trigger + `stop_extra` exceeds the
    width (a tight width with a wide stop multiplier) gives smaller stop losses than before.
    Results from before these defaults are not comparable with later runs.
- **Validation**: `python -m spx_trade_desk.sim.replay validate --statement PATH.csv [...]`
  prices every real put-spread entry and stop exit on its day with the replay source and
  writes `reports/output/replay_validation.html`. It scores the credit error by time to the
  close and VIX1D regime (bar: median absolute error within 25% before 15:00 and 40% after),
  the stop debit error (bar: 25%), stop incidence and timing against the real exits, and the
  entry delta. On the held-out months the entry credits pass the bar: the pooled median
  error is near zero before and after 15:00, and most buckets pass; the misses are high
  VIX1D days, priced too rich. Stops are the weak side (see "Known limitations").

### Chain library (input for the sim pricing tables)

While the dashboard runs, the merged 0DTE chain is appended every 60 s (09:31-10:00 and the last hour) or 120 s (otherwise) to `data/chain_library/YYYYMMDD.jsonl.gz`. Each line is one snapshot: spot, VIX, VIX1D, and per strike and side bid/ask/last/IV (IB's raw calendar-clock decimal)/delta/gamma/OI/volume, plus the quote's age and source. The folder is local market data, gitignored and blocked by the pre-commit hook.

When the dashboard is not running, `python -m spx_trade_desk.market.capture` writes the same files. It idles while the dashboard's heartbeat is fresh and takes over within about four minutes of the dashboard stopping (the dashboard refreshes its heartbeat on every successful publish tick, so it also stays quiet from the 09:20 start until the first 09:31 record). A failed or empty sweep is logged and retried only after the next record interval (60-120 s), so a short outage does not end the run; the capture exits after 5 consecutive failed sweeps (an idle spell while the dashboard is alive resets the count). While SPX has no price yet it waits instead of sweeping. After the close, the recorder refreshes the history store up to the day (refilling sessions a failed step missed, up to 20 sessions back) and rebuilds the pricing library; a marker file `.after-close-YYYYMMDD` in the chain library makes sure only one process runs that step per day, and a recorder whose IB connection is down after the close leaves the step to another. In `dashboard` mode (below) the dashboard does not run this step itself: it runs only if the scheduled standalone capture runs, which connects after the close for it. When the dashboard restarts while the capture is sweeping, both can briefly hold lines until the dashboard writes its first record, so with a 100-line account expect a short overlap at the line cap. Stopping the capture before restarting the dashboard avoids it.

**Recording settings** (gear menu → *Data recording*, or `.env`; see "Configuration"):

- `RECORD_CHAINS` turns recording off for both the dashboard and the capture.
- `RECORD_CONNECTION=dashboard` (default) records from the dashboard's own login.
  `separate` records over a second, data-only login (`RECORD_IB_HOST`, `RECORD_IB_PORT`,
  client id `RECORD_IB_CLIENT_ID`, default 98), because IB blocks a paper login's market
  data while the live account is logged in elsewhere (error 10197). The standalone capture
  keeps `CAPTURE_CLIENT_ID` (97) and connects to the same endpoint. Apply saves to `.env`
  and restarts the recorder.
- On the dashboard's own host and port (always in `dashboard` mode, where
  `sim.history refresh` uses `RECORD_IB_CLIENT_ID`), `IB_CLIENT_ID` and `CAPTURE_CLIENT_ID`
  are refused as `RECORD_IB_CLIENT_ID`: TWS gives an id to one connection, and the
  dashboard's boot does not retry. A `.env` edited by hand that collides is logged and the
  separate-login capture does not start. The host may not contain spaces or control
  characters, and the client id must fit a 32-bit integer.
- `separate` mode pointed at the dashboard's own host and port shares that login's
  market-data lines: the sweeps and the dashboard's chain compete for the same line cap.
  Prefer `dashboard` mode there; `separate` pays off only with a different login.
- The status line shows the records written today and the last one; it turns *Dark*
  when the session is open, recording is on and nothing has been recorded for more than
  5 minutes.
- *Schedule* creates (or deletes) a Windows scheduled task that runs the standalone
  capture on weekdays at 09:20 ET, converted to the machine's local time. If Windows
  refuses, the page shows the command to run by hand in `cmd.exe`.
- Endpoints (localhost): `GET`/`POST /api/settings/recording`, `GET /api/recording/status`,
  `GET`/`POST /api/recording/schedule` (`{"action": "create" | "delete"}`).

## Trade Log Analysis

A statement-facing analysis engine (`spx_trade_desk/tradelog/`, ported from the
`trade_pnl_dashboard` project) that measures what **actually happened** in the account,
from broker statements rather than from live state. It never places orders and never
touches the strategy runtime or the IB connection.

Supported statement formats:

| Format | Broker | Notes |
|---|---|---|
| `.qfx` | IBKR | Perf & Reports → 3rd Party Reports → Quicken Web Connect. The only format that preserves intraday trade timestamps. |
| `.csv` | IBKR | Perf & Reports → Transaction History, and E*Trade's trades download; the format is auto-detected from the header. |
| `.pdf` | E*Trade (Morgan Stanley) | Monthly client statement. |
| `.xlsx` | IBKR + E*Trade | A consolidated trade-log workbook: tabs `Index Options` / `Other Options` / `Stock & ETF` / `Other Transactions`, each with the header `Date, Source, Account, Underlying, Symbol, Description, Order Type, Quantity, Price, Commission, Net Amount`. Pass it by path, or as `data_base64` in `file_contents`. |

The `.xlsx` workbook is read as a standalone ledger, so load it on its own. Its IBKR
account id is masked (`U***12345`) and cannot be matched to a QFX statement's account, so
loading both would double count; the server adds a warning when it sees that combination.
E*Trade rows take the same account id as an E*Trade CSV (or the real id of a loaded E*Trade
PDF, so those still dedup). The workbook carries no balances, so capital falls back to
`initial_capital` or the $100,000 default, exactly as with an E*Trade CSV. Columns are
matched by header name, so dashboard cells beside the ledger are ignored, and each tab's
data ends at its first blank `Date`. The workbook has dates but no intraday timestamps, so
`analyze_strategy_compliance` takes QFX statements only; `generate_monthly_report` accepts the
workbook with the reduced content described below.

What it computes: realized P&L per contract and per day, risk metrics (Sharpe, Sortino,
drawdown, Net EV, commission drag, SPX/VIX benchmarks), TWR/MWR account returns,
the daily calendar matrix, and — for bull put spread books — spread reconstruction,
per-leg win rates, bootstrap significance, spread-capped tail stress, Monte Carlo,
Kelly sizing, and stop/re-entry behaviour. `generate_monthly_report` renders all of it
as a self-contained HTML report under `reports/output/`.

`generate_monthly_report` accepts a QFX statement or the `.xlsx` trade-log workbook (any other type is rejected
with a clear message). A QFX report is the full analysis. A workbook report is day-level: it covers the
SPX/SPXW option rows (stock, dividend and non-SPX rows are excluded) with the executive summary, daily and
weekly P&L, risk-adjusted metrics, VIX regimes, SPX benchmark, bootstrap significance and Monte Carlo, and it
shows a "Needs QFX timestamps" notice in place of strategy structure, stops/re-entry and Kelly, because a
contract that was both bought and sold on one day cannot be classified as a short or a long from dates alone.
`unavailable_sections` in the result lists them. Extra parameters for a workbook: `month="YYYY-MM"` slices one
month (earlier months in the same file feed the cross-month table and pooled significance automatically),
`account_filter` (default `"All"`, the combined book) and `initial_capital` (default 100,000, shown on the page
as assumed, since the workbook has no balances). The bundled SPX/VIX cache ends 2026-07-31; later months need
`offline=False`, which refreshes and rewrites that cache.

### ITM expiry settlement

An IBKR QFX records a worthless 0DTE expiry as a `$0` closing trade but omits the cash
settlement of an in-the-money one (only the transactions CSV carries it), so P&L built
straight from a QFX overstates any month with an ITM expiry. The QFX paths (the MCP tools,
`generate_monthly_report`, `strategy_analysis`) now infer the missing `Cash Settlement`
rows: for each SPXW contract whose whole history sits on its expiry day and whose net
quantity is non-zero, the cash flow is `net signed quantity × intrinsic × 100` at the official
SPX close from `reports/data/spx_closes.csv`. A real settlement row (from a transactions CSV)
always wins, an expiry with no close on file is listed in a warning instead of being guessed,
and the day's own close is never trusted until the day is over. Inferred rows are labelled
"Cash settlement (inferred ...)". The inference also keeps the balance-anchored starting
capital consistent (ending balance minus all cash flows, settlement included). An ITM expiry
is not counted as a stop in the stops/re-entry section: nothing was closed.

### Strategy compliance tagging

`analyze_strategy_compliance` scores each reconstructed spread against the entry
conditions of the strategies in `config/strategies.json`. Every condition resolves to
**passes**, **fails**, or **unverifiable** — a condition the statement cannot answer
(missing timestamp, ATM-IV gate, RSI trend gate) is reported as unverifiable and never
counted as a failure.

Only **QFX** statements are accepted: they are the one format carrying the intraday
entry timestamps the `entry_window` check needs. The VIX close for the statement's
date range is loaded alongside the trades — fresh from Yahoo Finance by default, or the
cached CSVs under `reports/data/` with `offline=True` — so the VIX gate is decidable.
The credit-implied delta needs the SPX **spot at the entry time**, not the daily close
(which can sit hundreds of points from where SPX traded at 10:00). Pass
`intraday_spot_path` (a CSV with `ts` and `close` columns, naive ET, e.g. 1-minute bars)
or, online, recent days come from yfinance 1-minute bars (about a week of history).
Without a bar within 5 minutes of the entry, the delta check is unverifiable rather than
scored against the close. Where no VIX close exists for an entry date, that gate comes
back unverifiable rather than failing.

Note that the default (`offline=False`) **rewrites** `reports/data/*.csv` as it merges
the freshly fetched rows in — that is how the offline cache stays current, and it means
a default run modifies tracked files. Pass `offline=True` to leave them alone.

The short delta is not recorded in any statement. It is inferred: the observed spread
credit is used to back out the BSM implied volatility, and that vol gives the delta —
so the `short_delta` band can be checked against real fills. The inference uses the SPX
spot at the entry time (see above) and, where a statement has no timestamp, the delta is
left unverifiable instead of assuming a 12:00 ET entry.

`exit_audit` measures each trade's realized loss ratio against the strategy's stop
multiple. For a paired spread it divides the **spread's** P&L by its net credit, which
is what the live engine stops on; the `basis` column says so explicitly, and falls back
to `short_leg` for an unpaired trade. Rows carry a `source` column, because spread ids
restart at 0 in every statement file.

Tagging never writes `config/strategies.json`.

### MCP server

Eleven tools over **stdio**:

| Tool | Description |
|------|-------------|
| `get_transaction_summary` | Load files; row counts, date range, accounts, balances |
| `compute_daily_pnl` | Realized-P&L pipeline — daily series, cumulative, top contracts |
| `compute_risk_metrics` | Sharpe, Sortino, drawdown, Net EV, SPX/VIX benchmarks, VIX regimes |
| `get_calendar_data` | Weekly calendar heatmap matrix |
| `get_market_data` | SPX or VIX daily OHLC/returns from Yahoo Finance |
| `parse_occ_symbol` / `build_occ_symbol` | Decompose / assemble an OCC option symbol |
| `get_contract_details` | All trades and P&L for one contract |
| `compute_account_return` | SPX/SPXW-only TWR/MWR with non-SPX activity as external flows |
| `generate_monthly_report` | Full monthly report (HTML + JSON) |
| `analyze_strategy_compliance` | Score realized spreads against `config/strategies.json` |

```powershell
python -m spx_trade_desk.mcp.server
```

Claude Code picks it up from a repo-root `.mcp.json` and asks for approval on first
use. That file holds an absolute interpreter path, so it is machine-specific and is not
tracked: copy `.mcp.json.example` to `.mcp.json` and edit `command` and `cwd`.

### Known limitations

- **A year-less E*Trade PDF statement is dated with the current year.** The parser reads
  the year from the statement's period line and falls back to `datetime.now().year`, so a
  prior-year statement whose header omits the year parses with wrong dates.
- **Compliance measures the current config against historical fills.** The config armed
  when a trade was placed is not recoverable from a statement, so every result carries
  the config's path, mtime, and SHA-256. Band/bucket and run-day semantics are taken from
  the live engine's own helpers, so "compliant" means exactly what the engine enforces.
- **`bear_call` strategies can never match.** Spread reconstruction pairs shorts with
  lower-strike longs, which only builds bull puts.
- **Entry delta is approximate.** It comes from the daily close and a credit-implied vol,
  not the intraday entry spot; unpaired shorts and credits outside the no-arbitrage band
  yield no delta at all (unverifiable).
- **The E*Trade PDF parser has no automated test** — it needs a real statement. Its
  year-extraction helper is tested; the body is exercised only by a real run.

New runtime dependencies: `pandas`, `pdfplumber`, `mcp`.

## Charts

### 1. SPX Intraday (top)
Candlestick chart of 1-minute SPX bars on TradingView Lightweight Charts. Times are Eastern (ET) whatever the PC's time zone.
- **Regular hours:** today's session from the 09:30 ET open. The completed bars come from IB, which keeps a 1-minute historical-bars request open (`keepUpToDate`). The current minute also follows the live SPX **last** price once a second (never bid or ask) until IB's own update for that minute replaces it. The server builds the series, so no minute is lost while the page sits on another tab or reconnects.
- **Outside regular hours:** the last regular session's bars plus a dotted ES-derived SPX line, one point per minute (see Data Modes). At 09:30 ET the chart resets to the new day and the dotted line is cleared.
- **Levels:** Call Wall (CW), Put Wall (PW), Zero Gamma (ZG) and Max Pain (MP) are translucent dotted step lines (tagged with those two-letter codes on the price axis, so the tags stay small) that show how each level moved during the session: a line starts at the first bar (or when the level first appeared), moves up or down at the minute GEX published a different value, and runs on to the latest bar. The server keeps the history (`market/level_history.py`) and sends it with the price snapshot, so a reload or reconnect keeps the lines; a server restart starts them again from the next GEX publish. The lines do not affect the price scale. **Zero Gamma (ZG)** is the spot where total dealer gamma changes sign, searched within 5% of spot; the line is absent when there is no sign change in that range, and `gamma_flip_cumulative` carries the old cumulative flip for comparison. **EM+ / EM-** (dashed, thin) are the expected move from the ATM straddle at the open, anchored at the first eligible publish (`dealer.em.anchor_time`, which after a mid-session start is not 09:31). **R / S** (solid, thin, 45% opaque) are the nearest pin (large dealer gamma node) above and below spot. On the GEX profile the expected move is drawn as brackets on the right edge and the pins as diamond nodes (section 2).
- **Charm heatmap (Charm button, off by default, remembered per browser):** a heatmap behind the candles with one column per minute and one cell per strike within 3% of spot. A cell is the dealers' charm exposure at that strike, `100 x (call OI x call charm - put OI x put charm) x 15 min x spot` in dollars of delta per 15 minutes, under the same dealer positioning as GEX (long calls, short puts; charm is the 15-minute finite difference in the smile hover). Blue is **supportive** (the decay leaves dealers over-hedged, so they buy the underlying back as time passes), amber is **suppressive** (they sell). Color strength is relative to the 95th percentile of the day's values. The server records one frame per minute (`market/charm_history.py`), sends the history with the price snapshot (about 0.5 MB for a full session) and the newest frame with every `gex` message. History starts when the server starts and a new expiration starts a new one.
- **Hedge-flow pane (Flow button, on by default, remembered as `spx-flow-pane`):** a third pane under RSI. The three panes are stretched 3:1:1, so the candles take 60% of the chart's height and RSI and the flow pane 20% each (with the flow pane off, RSI keeps its quarter). Each minute is the dealers' hedge dollars from customer trades: green when the dealers bought the underlying, red when they sold. The day's running total is a line on a left scale that is kept hidden (its value is in the Hedge flow 30m summary tooltip). Turning the pane off removes its series and the pane; the minutes keep recording while it is off. The minutes come from the price snapshot's `flow` and from each GEX publish's `dealer.flow.minute`, with the last record of a minute winning.
- **When IB fails:** an error on the bar request, or no update for 3 minutes in regular hours, cancels the request and asks again after 5 s, then 15 s, then every 60 s, with the reason on the Log tab; the chart keeps its last bars meanwhile. After 3 failed `keepUpToDate` starts in a row (the request raised or IB reported it dead before any bars came back) the server stops using `keepUpToDate` for the rest of the process, logs a warning on the Log tab and carries on as if `PRICE_BARS_KEEP_UP_TO_DATE=false`; restart the server to try `keepUpToDate` again. `PRICE_BARS_KEEP_UP_TO_DATE=false` is the fallback source: one backfill at start-up, at the open and on reconnect, with the forming bar built from the live SPX last price. The `keepUpToDate` request has not been run against a live TWS yet (see `docs/progress.md`); `python -m spx_trade_desk.ib.bars_probe` checks it on paper.
- **Signal markers (Signals button, off by default, remembered as `spx-signal-markers`):** markers on the candles for the events in the table below, each on the latest bar at or before its minute. Signals are recorded while the markers are off and sent with the chart snapshot (the last 500 of the expiration), so switching them on shows the session so far. The server evaluates each closed minute once, after the live merge (bar rules), and evaluates publish-time rules (vanna, charm) on each GEX publish; publish-time signals follow their `gex` message as `signal` messages. A new expiration clears the history. One signal per type per minute, and the same (type, text) waits 5 minutes (`SIGNAL_COOLDOWN_MIN`). The bars already loaded when the session starts never fire, so a restart or reconnect does not replay the session.
- **All signal thresholds are placeholders.** They are starting points until the replay calibrates them (Phase 5, Task 14), not validated values, and that is why the markers are off by default. The `vanna_shift` signal repeats every `SIGNAL_COOLDOWN_MIN` minutes while `|iv_change_15m|` stays above `VANNA_IV_PTS`, and it has no RTH guard. A null `charm.to_close_usd`, or one below `CHARM_MIN_USD`, does not use up the charm window: the signal fires on the first publish from 14:00 to 16:00 ET whose value is at least the minimum.

| Type | Fires when | Marker |
|---|---|---|
| `zg_cross` | the 1-minute close crosses zero gamma (up: `ZG up`, down: `ZG dn`) | circle, accent |
| `node_hold` | a bar comes within 2 points of a node, then within 3 bars a close sits at least 3 points away from it on the origin side (support: bull, resistance: bear) | arrow at the node's side, text is the node label (`S1`, `R2`) or its strike (`95`, `95.5`) when unlabelled. A hold that the one-per-minute rule or the cooldown blocks stays armed and is emitted on a later bar while the close still holds |
| `node_break` | three consecutive closes at least 3 points beyond a node | square, alt, `S1 brk` |
| `em_touch` | a bar reaches the anchored expected move high or low | circle, info, `EM+` / `EM-` |
| `flow_surge` | a minute's hedge pressure is at least 2.5 rolling standard deviations (30 minutes) and at least $10M | arrow in the flow's direction, info, `F+` / `F-` |
| `flow_div` | a new 30-minute high (low) while the 30-minute hedge pressure is negative (positive) | circle, alt, `DIV` |
| `vanna_shift` | the ATM IV moved at least 1.5 vol points in 15 minutes; `V+` when the vanna flow estimate is positive (dealers buy), `V-` when negative | arrow, info |
| `charm_window` | once per session, on the first publish from 14:00 to 16:00 ET where the charm to close is at least $100M in size | circle, info, `C+ $250M` style |
- If the Lightweight Charts script cannot be loaded (CDN down) the chart area shows a short error text and the rest of the page keeps working. The pinned Lightweight Charts and Plotly scripts carry Subresource Integrity hashes, so a CDN file that differs from the pinned version is refused the same way.

### 2. Gamma Exposure (GEX) profile (right of the SPX chart)
A column at the right edge of the SPX chart that draws the gamma exposure by strike as horizontal bars **on the chart's own price axis**: each bar sits at the height of its strike on the candles, so the exposure reads directly against the live quote. It is a canvas (`static/js/gex-profile.js`), as tall as the chart's price pane, aligned to it through the price scale (`priceToCoordinate`) and repainted from the chart's own paint hook.
- **Split / Net view** (remembered per browser): Split draws put GEX to the left and call GEX to the right of a center line (PUT | CALL); Net draws one bar per strike, red to the left for net negative, green to the right for net positive. Bar lengths are scaled to the strikes on screen, so zooming in enlarges them; the largest bars carry value labels (every bar when the rows are tall enough).
- **NOW line:** the live quote (accent color when it is ES-derived). **Level lines:** dashed lines for the call wall, put wall, zero gamma and max pain, tagged CW, PW, ZG and MP in the same colors as the step lines on the chart. A level outside the view is drawn as an arrow with its value at the top or bottom edge.
- **Vertical zoom and pan** of the shared price scale (the candles zoom with the profile): wheel over the profile zooms around the pointer; the `-` / `+` buttons zoom around the live quote; dragging the profile up or down pans; dragging the price axis stretches it as before; **Fit** (or a double-click on the profile) fits the candles again and **Levels** shows the quote, the four levels and the whole session. Zooming turns the price scale's autoscale off until you press Fit; the minimum span is 4 index points. The chart's horizontal zoom (time axis) is unchanged.
- **Hover:** a row highlights and a tooltip lists the strike, call / put / net GEX, open interest and volume, and on a node strike the node and the hedge flow the dealers would trade if spot moved there; a guide line shows the price under the pointer.
- **Summary** under the profile: Net GEX with the regime (CONVERGING for positive, DIVERGING for negative), call / put open interest, P/C OI ratio, the call share of gross GEX and the expiration; then gamma at spot (long or short gamma), the distance from spot to zero gamma (negative: spot is below it), the expected move used so far in the session, charm to close and vanna.
- **Gamma curve** (the **Curve** button in the chart title, on by default, remembered in `localStorage` as `spx-gex-curve`): the dealers' gamma `G(price)` from the `dealer.profile` curve as a 1 px line, scaled to the largest value on screen. Where it crosses zero is zero gamma.
- **Gamma nodes:** diamonds at the outer end of their strike's bar. A `pin` (dealers long gamma, they fade moves toward it) is filled and sits on the right at its call bar; an `accel` node (dealers short gamma, moves speed up through it) is hollow and sits on the left at its put bar. Labels are the server's `R1`..`S3`.
- **Voids:** shaded bands over the runs of strikes with little gamma between them (`dealer.voids`).
- **Expected-move brackets** on the right edge: the anchored open band (`dealer.em.high` / `low`, 3 px) and the live straddle band (spot plus or minus `dealer.em.live`, 2 px).
- **Flow view** (third button, value `flow`, remembered in `spx-gex-profile-view`): customer net delta dollars per strike instead of gamma. Calls are drawn to the right and puts to the left, scaled to the strikes on screen; a bar is filled when customers net bought that side and outlined when they net sold. The strikes the stream covers (`dealer.flow.coverage`) are the only ones with bars: a bracket on the center axis marks the range, and strikes outside it are faint with no bar. The header reads `PUT Δ$ | CALL Δ$`. Monthly mode has no flow and draws Split.
- **Hot strikes (Hot button, `spx-gex-hot`, on by default):** a dot in the profile's left gutter for each hot strike, sized by `vol_oi` (capped), with a ring when its `vol_15m` is under `GEX_HOT_STALE_FRAC` (5%) of its day volume: hot but stale.
- **Flow GEX ticks (Ticks button, `spx-gex-flow-ticks`, on by default):** in Split and Net, a 2 px tick on each streamed strike at the gamma that customer flow implies (`flow_gex`), on the net side, on the same scale as the GEX bars, so open-interest gamma and flow gamma can be compared at a glance.
- **Hover:** the tooltip also lists call and put buy / sell, call and put delta dollars, vol / OI (marked hot) and the flow GEX when the strike carries them.
- **0DTE / Monthly** picks the expiration for the profile and the IV smile. The profile draws every strike inside the visible price range (the Near / All toggle now belongs to the smile).
- Without a price chart (CDN down) there is no shared axis: the column hides itself and the rest of the page works.

### 3. IV Smile & Delta-Decay Efficiency (bottom left)
Two-row subplot showing:
- **Top (Calls):** Call IV curve (green) + Call efficiency (violet, dotted)
- **Bottom (Puts):** Put IV curve (red) + Put efficiency (violet, dotted)
- Both subplots share synchronized x-axes (strike ranges aligned)
- **Near / All toggle** — by default the smile draws the strikes within 40 steps of spot (`state.gexWindowStrikes`); "All" draws every strike.
- Hover displays: Strike, IV %, Delta, Charm (delta decay rate), Efficiency metric

### 4. Real-time Option Chain Streaming
- Live streaming 0DTE option chain with greeks
- Markers on Put Wall, Call Wall, and Zero Gamma (ZG) location
- Every 0.5 s (`CHAIN_STREAM_UPDATE_INTERVAL`) the server sends one `chain_tick` holding only the fields that changed for each strike and side, and nothing when nothing changed. The tick names its expiry (`expiration_raw`, the same value `chain_quotes` carries) and the page ignores a tick whose expiry is not the table's. The full chain (`chain_quotes`) goes out every `CHAIN_REFRESH_SECONDS` (10 s).
- The table is built once and patched in place: a changed cell is rewritten and flashed once per animation frame, rows are added or removed only when the visible strike range changes, and hover, selected legs and the scroll position survive updates. One delegated click handler serves the whole table.
- Dimming follows when each side last ticked in your browser; a full payload re-seeds it from the quote ages. A browser that connects between two full refreshes starts from the last full payload, but the next stream cycle (about 0.5 s later) sends it every field of every streamed strike, so the streamed strikes are current almost at once; the strikes on the poller's share are only as fresh as the last full refresh (up to 10 s).

The strikes nearest spot (or nearest your scroll position in the chain tab) stream live on the chain stream's line share. Every other strike in the +-8 sigma range is polled continuously in small batches on the poller's share, so the live stream never pauses. Both feed one quote book. Every `CHAIN_REFRESH_SECONDS` it is published as GEX, the chain table and the strategy engine's chain cache. Each side carries its quote age; sides older than `CHAIN_QUOTE_MAX_AGE_S` are dimmed and are never used as a candidate leg. A streamed row ages from its stream's last tick, so a silent data farm ages out the same way. Contract ids come from one bulk listing per expiry, requests to TWS are paced, and if IB refuses a market-data line (error 101) the app shrinks its line budget to the lines IB actually granted and logs the value to set in MARKET_DATA_LINES.

## Dealer gamma levels and options flow

The server computes a dealer gamma profile from the 0DTE chain on every publish (`market/dealer_model.py`, `market/levels.py`, `market/atm.py`, `market/dealer_flows.py`) and assembles it into the `dealer` object of the `gex` message (`market/dealer_payload.py`; also `state.latest_dealer`). It is the first phase of intraday support and resistance from the option market; the browser draws the levels on the price chart and the GEX profile (Charts, sections 1 and 2); the hedge-flow pane and the signal markers are described under Charts, section 1.

- **Sign convention.** Hedge flow in USD: positive means the dealers buy the underlying, negative means they sell. Customer flow is the other side of the dealers.
- **Dealer positions (`oi_assumed`, the default).** Dealers are long every call and short every put, sized by open interest at each strike. IB's open interest normally updates once a day, so it describes the start of the session, not the current book. The model also assumes dealers hold the whole side of every open contract, which is a simplification. When all open interest is zero, the existing rule weights GEX by volume instead. Intraday flow positions are a later phase (`flow_blend`).
- **Dealer gamma curve.** `G(S) = sum(position x gamma(S, K, iv) x S^2)` in dollars per 1% move, with BSM gamma and each strike's own implied vol (sticky strike). Strikes without an IV take a linear interpolation between the nearest known strikes of the same side (flat beyond the ends). The curve is searched on spot +/- 5% (`ZERO_GAMMA_BAND`, 1-point steps). `regime` is `long_gamma` when `G(spot) > 0`, otherwise `short_gamma`.
- **Zero gamma replaces the gamma flip.** `gamma_flip` (and the `ZG` level, the chart's step line and `chain_quotes.gamma_flip`) now carries zero gamma: the sign change of `G` nearest spot. `zero_gamma_all` lists every crossing in the search band. When the profile can be computed but has no crossing, `gamma_flip` is `null` and `gamma_flip_method` is `"zero_gamma"`. The old cumulative flip (a running sum of net GEX from the lowest strike) is used only when the profile cannot be computed (time to expiry at or below zero, or no implied vol): then `gamma_flip_method` is `"cumulative"`. The old value is always sent as `gamma_flip_cumulative` so the two can be compared. Call and put walls are unchanged. The monthly view also reports zero gamma (`gamma_flip_method`), but has no `dealer` block.
- **Profile curve.** Only spot +/- 2% is sent, every `PROFILE_SEND_STEP` (2.5 points): `profile.values` is `G` in whole dollars and `profile.hedge` is the hedge flow in USD if spot moved to each price, with the same sign convention. The last point can sit one step beyond spot x 1.02, so do not treat the curve as strictly inside the band.
- **Gamma nodes.** Peaks of per-strike net GEX (from the dealer positions, not the chart's GEX bars) inside the node band: spot +/- `NODE_RANGE_EM` x the live expected move (2.0), or +/- 2% when no straddle exists. A peak's prominence must reach `NODE_MIN_PROMINENCE` (15%) of the band's largest |GEX|. A positive node is a `pin` (dealers long gamma: they fade moves toward it), a negative node an `accel` (dealers short gamma: moves through it speed up). The three largest per side are kept, labelled `R1`..`R3` above spot and `S1`..`S3` below, nearest first. Each node carries `hedge_usd`, the hedge flow if spot moved to its strike.
- **Gamma voids.** Runs of at least 2 consecutive strikes inside the same band whose |GEX| is under 10% of the band's largest. Strikes with no position are not in the per-strike GEX, so two strikes either side of a gap with no open interest count as neighbours. A void or peak across such a gap can be misjudged; keep this in mind when a level sits next to a missing strike.
- **Expected move.** `em.live` is the ATM straddle mid (call mid plus put mid, interpolated across the strikes that bracket spot; a bracket wider than `EM_MAX_GAP` = 10 points gives nothing). The open band is `open_spot +/- open_straddle`, anchored at the first publish at or after 09:31 ET on the expiration's own session. A server that starts mid-session anchors at its first publish and says so in `em.anchor_time`; earlier data is never assumed. GTH publishes for the next day's expiration never anchor. `em.high` and `em.low` are the anchored open band (open spot plus and minus the open straddle), the same values `em_high` and `em_low` carry at the top level; both are null before the anchor exists. `em.used_pct` is the session range from the 1-minute bars over the open band's width (2 x open straddle), in percent.
- **Charm.** `charm.flow_15m_usd` is the hedge flow over the next 15 minutes at constant spot (equal to the charm heatmap's total for `oi_assumed`), `to_close_usd` the flow from now until one minute before the close, and `path` the cumulative flow at each :00 and :30 mark before the close (`HH:MM`). `pivot` is the midpoint of the adjacent strikes with opposite charm signs nearest spot (`null` when the sign never changes).
- **Vanna.** `vanna.usd_per_vol_down` is the hedge flow if every implied vol fell one vol point. `atm_iv` is the ATM implied vol in vol points (IV x 100). `iv_change_15m` and `iv_change_30m` are the ATM IV changes over those minutes, from a per-minute history reset on each expiration. `flow_est_usd` = `usd_per_vol_down` x (-`iv_change_15m`): falling IV with supportive vanna gives a positive flow. It is `null` until 15 minutes of IV history exist.
- **Payload rules.** Prices are rounded to 2 decimals and USD values to whole dollars (integers). Times in series are ET `YYYY-MM-DDTHH:MM`; display-only times are `HH:MM`. The block is sent to every browser with every `gex` message, so it stays compact (a few KB on a full chain). `dealer` is `null` when the profile cannot be computed; `level_fields` then gives `null` for the levels below.
- **Level history.** `em_high` / `em_low` are the anchored open band (not the session range), `node_r1` / `node_s1` the nearest `pin` node above and below spot. They go into the price chart's level history beside the walls, zero gamma and max pain (`market/level_history.py`).
- **Intraday flow.** `market/flow.py` classifies the volume each streamed option trades on every stream cycle (about 0.5 s). A trade at or above the ask is a customer **buy**; at or below the bid, a **sell**; inside the spread, above or below the mid is buy or sell; at the mid the tick rule against the previous print decides, and an unchanged price is unclassified. The day's existing volume is never counted: the first sighting of a contract only sets its baseline, and a fresh stream that reports volume 0 is ignored until its first volume tick. A 0 after a baseline (a resubscribe restarts the counter) drops that baseline: the next nonzero reading sets a new one without classifying the jump. Dealers take the other side. A customer buying a call or selling a put is positive hedge pressure (dealers buy the underlying); buying a put or selling a call is negative. `dealer.flow` holds the 15-minute, 30-minute and day sums of `hedge_pressure_usd`, the day's call and put deltas, `classified_pct`, `coverage_start` (`HH:MM`, when tracking began on this server) and the coverage (lowest and highest streamed strike), plus the newest minute. Each `gex_bars` row whose strike has tracker data carries `call_buy`, `call_sell`, `put_buy`, `put_sell` (contracts), `call_net_delta_usd` and `put_net_delta_usd`. `flow_gex` = -(net call volume x call gamma + net put volume x put gamma) x spot squared, with BSM gamma at spot from each side's own IV: negative where customers bought calls. The price snapshot carries the per-minute series as `flow`. `dealer.flow` is set only when the dealer block exists.
- **Hot strikes.** `vol_oi` = (call + put volume) / max(call + put open interest, 1). A strike is hot when `vol_oi` >= `HOT_VOL_OI` (1.0), its volume is at least `HOT_MIN_VOL` (500) and it is among the `HOT_TOP_N` (8) strikes with the most volume. `vol_15m` is the volume added in the last `HOT_FRESH_MIN` (15) minutes, null until a baseline minute exists. While the book's total open interest is 0 (not reported yet), no strike is hot and the rows are omitted.
- **Flow limits.** `reqMktData` is sampled, so several prints in one stream cycle merge into one increment with one side. The size is exact; the side is approximate per print. The totals per strike and per minute are good, single prints are not. Only the streamed strike pairs (how many is set by the stream line budget) are classified, and `coverage` says which strikes they were; the coverage follows spot, or the chain-tab viewport while that tab is open. Wing strikes from the poller add unsigned volume only (hot strikes, never flow). Flow GEX uses the same OI-based gamma as the profile and inherits the caveat that IB's open interest is a start-of-day figure. The chain library's `flow` block holds the cumulative per-key totals (exact for the day, as of the record time) and the per-minute records of COMPLETED minutes only: a minute is written once it has ended, never while it is still filling, so the minute series has no partial minutes, gaps or repeats. The newest minute in the series therefore lags the record time by under a minute.
- **Flow in the browser.** The Flow view, the Ticks and Hot switches, the hedge-flow pane and the Flow 30m badge and summary row read these keys; monthly mode shows none of them. Every switch is remembered in this browser and can be turned off. Reading the flow: a positive Flow 30m means the dealers bought the underlying to hedge customer trades (customers bought calls or sold puts in that window), and a negative one means they sold. A call bar filled green means customers net bought calls there. The limits above apply to what is on screen: the stream is sampled, the streamed strike pairs are set by the stream's share of `MARKET_DATA_LINES` (100 by default), the wing strikes add no flow, and a session that began before the server started has flow only from `coverage_start`.

### Levels replay (offline validation)

`python -m spx_trade_desk.market.levels_replay --date YYYYMMDD [YYYYMMDD ...] --bars PATH.csv` replays recorded chain-library days through the same computation the live publisher runs (`compute_gex`, `positions_from_oi`, `build_dealer`, with a fresh expected-move anchor and ATM IV history per day). The bars CSV has the columns `ts, open, high, low, close` (ET, 1-minute bars; the library holds no price series, so supply them yourself). `--library DIR` defaults to the chain library folder and `--out DIR` to `docs/experiments/levels-replay-FIRST-LAST`. Nothing is written to the tracked tree: the folder is gitignored and holds `summary.json` and `summary.md`.

- **What it measures.** For each level (zero gamma, the call and put walls, gamma nodes `node_pin` / `node_accel`, and the open expected-move band `em_high` / `em_low`), a level is touched when a bar comes within 2 points of it in the first 30 bars after the record, and then holds when a close comes 5 points back on the original side or breaks when a close goes 5 points through it, both within 30 bars of the touch. Each level is compared with a mirror image at the same distance on the other side of spot (the baseline). A `(type, level)` pair is evaluated at most once per 30 minutes.
- **Flow.** For each record with a dealer block, the charm 15-minute flow, the charm-to-close flow and the vanna flow estimate are paired with the SPX return over the next 15, 30 and 60 minutes, split into the open (09:30-11:00), mid (11:00-14:00) and late (14:00-16:00) buckets. Pearson correlations need at least 10 paired samples. Records overlap in time, so the samples are not independent; read the correlations as a screen, not a test.
- **Caveats.** Bar times are matched to record minutes exactly (`YYYY-MM-DDTHH:MM`, ET). Bars stamped at the bar END are lookahead-free; bar-START stamps give the replay up to ~59 s of lookahead. Only records whose expiry is their own date are replayed. The output is a snapshot of what the open interest and the recorded quotes said at each minute, with the same open-interest caveat as the live levels. Thresholds are the module constants listed in `config/tunables.md`.
- **Results.** Aggregate conclusions belong in `docs/progress.md`, not in the output folder, and never with recorded data or dates.

## Push and Rendering

**Server push** (`web/push.py`). Every browser has its own send channel and writer task, so a slow tab never delays the server's loops, order feedback or another browser. `broadcast` stamps the message with the server time, serializes it once and enqueues it for each browser; it never waits on a socket.

| Kind | Messages | Behaviour |
|---|---|---|
| critical | `init`, `order_status`, `ib_error`, `strategy_*`, replies to a browser's own messages | ordered, never dropped, sent first |
| log | `log` lines | ordered, at most 500 unsent; on overflow the oldest are dropped and one line says how many |
| merge | `chain_tick` | pending ticks are merged per strike and side, field by field; the message carries its `expiration_raw` and unsent ticks of another expiry are discarded |
| latest | `status`, `vix_update`, `gex`, `chain_quotes`, `account_update`, `price_snapshot`, `price_bar` (per minute), `price_overnight`, monthly GEX | a newer message replaces an unsent one with the same key |

A browser with more than `PUSH_ORDERED_BACKLOG_MAX` unsent critical messages, or whose send takes longer than `PUSH_SEND_TIMEOUT_S`, is dropped; the others are unaffected. The page reconnects (after 0.5 s, 1 s, 2 s, then every 3 s) and receives a fresh `init`.

**Orders.** A cancel runs off the browser's receive loop: the page keeps working while IB confirms (up to 2 s) and gets the reply when it settles. An order IB reports as `PendingCancel` shows as "Cancel pending" until the next order status or account update resolves it. Placing an order is unchanged.

**Rendering** (`static/js/render-loop.js`). Incoming messages update a model, and drawing happens once per animation frame:
- Light jobs (price bars, chain cells, badges, account) run first in the frame.
- Heavy jobs (the IV smile Plotly draw, tens of milliseconds) run one per frame, after the light jobs, so a price bar or chain tick that arrives together with a GEX publish is painted before the smile draw starts. A heavy job that has waited behind four busy frames runs anyway.
- The GEX profile is a light job: a canvas repaint of about 40 bars, run in the same frame as the price bar it came with. It is also repainted from the price chart's own paint hook whenever the price scale, the pane height or the column width changes, so it never lags behind a zoom.
- The spot line on the smile chart moves with a light relayout at most once every 2 s; the profile's NOW line moves with every spot change.
- A chart is drawn only while its tab is visible and its container has a size (`ResizeObserver`); what changed while a tab was hidden is painted once when the tab is shown.

## Themes

The page has a dark and a light theme. It follows the OS (`prefers-color-scheme`) until you choose: the sun/moon button in the header flips the theme and remembers it in the browser (`localStorage` key `spx-theme`); Shift+click on it goes back to following the OS. The IV smile, the GEX profile and the price chart re-theme in place when it changes, with no reload.

Every color lives in `static/css/tokens.css` (dark in `:root`, light in `:root[data-theme="light"]`), together with the radius, spacing, shadow and motion tokens; CSS reads them as `var(--name)`. JavaScript that has to hand a color to Plotly or Lightweight Charts (they cannot parse `var()` or `color-mix()`) calls `themeColors()` from `static/js/theme-colors.js`. `tests/test_ui_tokens.py` checks that both themes define the same tokens, that text and background pairs meet WCAG AA, that no `var(--x)` is undefined, and that no color literal appears outside those two files, so a new color goes into `tokens.css`.

Motion is short and quiet: tabs cross-fade, loading states are shimmer bars, and the chain's tick flash is an opacity fade on a cell overlay, capped at 40 cells per update (`state.chainFlashMax`). With `prefers-reduced-motion: reduce` the animations and the flash are off.

## Status Bar

Real-time status indicators:
- **IB Connection** — green dot when connected
- **Market Status** — RTH (green) / GTH (yellow) / closed (gray)
- **Expiration** — target SPXW expiration date
- **Last GEX Update** — timestamp of most recent chain fetch

## Level Badges

Key strike prices and conditions:
- **SPX** — current spot price
- **Call Wall / Put Wall** — the strike with the largest call GEX at or above spot (resistance) and the one with the largest put GEX at or below spot (support). An in-the-money strike on the other side of spot is never a wall, so a wall changes when spot crosses a strike; a side with no GEX on its side of spot shows `-`.
- **Net GEX / GEX bars** — dollars of SPX the dealers must trade per 1% move: gamma x open interest x 100 (option multiplier) x spot x spot x 1%, calls positive and puts negative (dealer view). Shown as `$` with K / M / B.
- **Zero Gamma (ZG)** — the spot where total dealer gamma changes sign, searched within 5% of spot (`-` when there is no sign change in that range). Its tooltip shows the old cumulative flip (`gamma_flip_cumulative`) for one release.
- **Max Pain** — strike minimizing option holder payoff
- **Net GEX** — total gamma exposure. The MM regime (CONVERGING / DIVERGING) comes from the dealer block's regime (the sign of dealer gamma at spot) when the server sends one, and from the sign of net GEX otherwise.
- **EM (±)** — the expected move from the ATM straddle at the open, shown as the open half-width; the tooltip gives the anchored band, when it was anchored (`anchor_time`) and the live ±. Hidden until the server sends it.
- **Charm→Close** — dollars of SPX the dealers buy (green, positive) or sell (red, negative) by the close as time passes, at constant spot and vol. Hidden when not sent.
- **Vanna** — dollars of SPX the dealers buy (green) or sell (red) if implied vol falls one point, at constant spot. Hidden when not sent.
- **Data Mode** — LIVE, HISTORICAL, or ES-DERIVED

## Files

All application modules live in the installable `spx_trade_desk` package, grouped by
domain. `config/`, `static/` and `tests/` stay at the repository root as data and tests.

| File | Purpose |
|---|---|
| `spx_trade_desk/server.py` | FastAPI app, IB connection, state management, WebSocket endpoint |
| `spx_trade_desk/web/ws.py` | WebSocket message routing (tabs, GEX mode, strategies, orders, viewport sync) |
| `spx_trade_desk/web/push.py` | Per-browser send channels: `broadcast` enqueues and returns, one writer task per socket coalesces and sends |
| `spx_trade_desk/web/lab_routes.py` | Strategy Lab API (`/api/lab`): drafts, uploads, data status, heavy jobs and persisted runs |
| `spx_trade_desk/web/uploads.py` | Safe Lab uploads: sanitized names, type, size and count limits, a 30-minute temp store with its own purge timer, use-once consumption by a job |
| `spx_trade_desk/ib/client.py` / `ib/connection.py` | Native `ibapi` wrapper: contract resolution, streaming quotes, connection lifecycle |
| `spx_trade_desk/market/chain_fetcher.py` | Batched SPXW option chain fetcher (streaming mode, ±8σ strike filter) |
| `spx_trade_desk/ib/line_budget.py` | Market-data line accounting: splits the account allowance into fixed/order/poll/stream shares and refuses over-cap requests locally |
| `spx_trade_desk/market/chain_manager.py` | Chain stream loop (live near-money subscriptions into the quote book), `chain_quotes` payload builder, monthly GEX fetch and 0DTE coordination |
| `spx_trade_desk/ib/contracts.py` | Contract registry: one bulk listing per (expiry, trading class), exact-match single qualification fallback, order-path lookups from cached contract ids |
| `spx_trade_desk/ib/pacing.py` | Token-bucket pacer for the data lane (orders and cancels bypass it) |
| `spx_trade_desk/ib/session.py` | One boot for the server start and the manual IB reconnect, plus the list of background loops |
| `spx_trade_desk/core/perf.py` | Timing recorder behind `/api/perf` and the periodic perf log line |
| `spx_trade_desk/ib/line_probe.py` | Calibration tool for the market-data line allowance (`python -m spx_trade_desk.ib.line_probe`) |
| `spx_trade_desk/ib/latency_probe.py` | Paper-only acceptance probe for order, cancel, qualification and boot latency (`python -m spx_trade_desk.ib.latency_probe`) |
| `spx_trade_desk/ib/bars_probe.py` | Read-only paper probe for SPX 1-minute `keepUpToDate` bar updates (`python -m spx_trade_desk.ib.bars_probe`) |
| `spx_trade_desk/market/qualification.py` | Key helpers for the chain loops (`Key`, `norm_key`, `unknown_retry_due`); the cache itself moved to `ib/contracts.py` |
| `spx_trade_desk/market/quote_book.py` | The merged 0DTE quote book fed by the stream and the poller; every row carries its source and quote age |
| `spx_trade_desk/market/chain_poller.py` | Wing poller: continuous batched snapshots of every in-range strike the stream does not hold |
| `spx_trade_desk/market/chain_publisher.py` | Publish loop: quote book to GEX, chain table and the strategy engine's chain cache every `CHAIN_REFRESH_SECONDS`; refreshes the dashboard heartbeat |
| `spx_trade_desk/market/chain_recorder.py` | Appends the merged chain to the daily gzipped chain library and maintains the heartbeat file |
| `spx_trade_desk/market/capture.py` | Standalone chain capture (`python -m spx_trade_desk.market.capture`): records when the dashboard is not running |
| `spx_trade_desk/market/gex.py` | GEX computation: Call/Put Wall, Gamma Flip, Max Pain, Net GEX, MM regime |
| `spx_trade_desk/market/flow.py` | Customer buy/sell classification of streamed option volume, the per-minute flow series, hot strikes and flow GEX (`FlowTracker`, `VolumeHistory`) |
| `spx_trade_desk/market/charm_history.py` | Dealer charm exposure per strike, one frame per ET minute, for the SPX chart's heatmap (restored through `price_snapshot`, newest frame on each `gex` message) |
| `spx_trade_desk/market/level_history.py` | The GEX levels' change history for the SPX chart's step lines: walls, zero gamma, max pain, open band and nearest pin nodes (one point per change, ET minute; restored through `price_snapshot`) |
| `spx_trade_desk/market/dealer_model.py` | Dealer positions (`oi_assumed`), sticky-strike IVs and the vectorised BSM gamma / delta curves and hedge flow |
| `spx_trade_desk/market/levels.py` | Dealer gamma profile: zero gamma, regime, sent curve, gamma nodes and voids |
| `spx_trade_desk/market/atm.py` | ATM straddle and ATM IV (bracketed across spot), the open-band anchor and the session range |
| `spx_trade_desk/market/dealer_flows.py` | Charm (15-minute, to close, path, pivot) and vanna flows |
| `spx_trade_desk/market/dealer_payload.py` | Builds the `dealer` block of the `gex` message and the level fields from one GEX result |
| `spx_trade_desk/market/signals.py` | Signal tracker (`SignalTracker`): zero-gamma crosses, node holds and breaks, expected-move touches, flow surges and divergence, vanna shift and charm window; a cooldown per (type, text) |
| `spx_trade_desk/market/levels_replay.py` | Offline levels replay CLI (`python -m spx_trade_desk.market.levels_replay`): scores the dealer levels and charm / vanna flow estimates on recorded chains against a bars CSV |
| `spx_trade_desk/market/hours.py` | Market-hours helpers, ET timezone, expiration, FOMC/NFP day utilities |
| `spx_trade_desk/market/price_bars.py` | The SPX 1-minute bar series for the price chart: IB `keepUpToDate` request, forming-bar merge from the live SPX last, ES-derived overnight line, 09:30 reset, re-request with backoff, `price_snapshot` / `price_bar` / `price_overnight` messages |
| `spx_trade_desk/market/bars.py` / `core/rates.py` | One-shot historical bars (the chain poller's spot fallback), annualized-vol helper and risk-free-rate (SGOV) helpers |
| `spx_trade_desk/ib/orders.py` | Order placement, take-profit close loop, stop-loss handling |
| `spx_trade_desk/ib/account.py` | Account values, portfolio positions, executions serialization |
| `spx_trade_desk/strategy/models.py` | Strategy/Condition/Trigger/TakeProfit/StopLoss/RuntimeState dataclasses |
| `spx_trade_desk/strategy/engine.py` | Candidate generation, condition eval, sizing, entry payloads, triggers, parent/child logic |
| `spx_trade_desk/strategy/store.py` | Strategy persistence to `config/strategies.json` |
| `spx_trade_desk/core/app_state.py` | Shared AppState runtime, day key, kill switch |
| `spx_trade_desk/core/log_buffer.py` | Ring-buffer framework log for the Log tab |
| `spx_trade_desk/core/config.py` | Centralized settings: env var → repo-root `.env` → `config/params.yaml` → defaults |
| `spx_trade_desk/resources.py` | Repository-relative path anchors (`config/`, `static/`, `.env`, `docs/experiments`) |
| `spx_trade_desk/sim/config.py` | Simulation run config: validation, JSON round-trip, sweep cells |
| `spx_trade_desk/sim/data.py` | Layered intraday bar loaders: CSV → yfinance → IB |
| `spx_trade_desk/sim/calibrate.py` | GJR-GARCH(1,1)-t MLE, U-shape profile, pricing tables by tier, VIX mapping |
| `spx_trade_desk/sim/paths.py` | Chunked vectorized path generation (stress dials: ν, γ×; ATM-IV anchored per-bar sigma cap) |
| `spx_trade_desk/sim/pricing.py` | Vectorized BSM, strike ladder, tick fill rules |
| `spx_trade_desk/sim/clock.py` | The one calendar-to-sim clock conversion (IV and rate), minutes to the close |
| `spx_trade_desk/sim/library.py` | Chain-library reader, per-day extraction cache, pricing-model builder CLI, run tier resolution |
| `spx_trade_desk/sim/pricing_tables.py` | z-model tables (f, g, spreads), builder, tier selection, Cold default loader |
| `spx_trade_desk/sim/pricing_model.py` | Per-run pricer: table lookups, extrapolation, GJR level link, opening anchor |
| `spx_trade_desk/sim/validate.py` | Pricing validation harness against recorded chains (`python -m spx_trade_desk.sim.validate`) |
| `spx_trade_desk/sim/engine.py` | Entry/exit scans, single + family simulation, experiment modes |
| `spx_trade_desk/sim/risk.py` | CVaR/exit breakdown/max-DD/bootstrap ruin metrics, SPX path fan |
| `spx_trade_desk/sim/jobs.py` | Background job registry, progress, cancel, memoized calibration |
| `spx_trade_desk/sim/lab_jobs.py` | Strategy Lab job runner (one shared slot, progress, cancel, persisted runs) and the `history_import` / `history_fetch` / `replay` / `tune` / `fillcal` / `validate` kinds |
| `spx_trade_desk/sim/tune_spec.py` | Named-knob tries to a `sim.tune` spec (`one_at_a_time` / `combine`), variant naming and the 60-variant cap |
| `spx_trade_desk/sim/holdout.py` | Hold-out guard: the chronological 75/25 split of the replayed days and `replay.summarize` over one span |
| `spx_trade_desk/sim/tune.py` | Offline knob-tuning runner (`python -m spx_trade_desk.sim.tune`), on Monte Carlo paths or replay days |
| `spx_trade_desk/sim/history.py` / `sim/history_fetch.py` | Local 1-minute SPX / VIX1D / VIX history store: import, coverage, day flags (`python -m spx_trade_desk.sim.history`), and its read-only refresh from TWS |
| `spx_trade_desk/sim/historical_source.py` | Replay price sources: the VIX1D-anchored model with the fill-calibrated skew, and recorded chain snapshots with the model as fallback |
| `spx_trade_desk/sim/fillcal.py` | Fill calibration from IBKR Activity Statements: per-leg skew, stress term, stop slippage, commissions (`python -m spx_trade_desk.sim.fillcal`) |
| `spx_trade_desk/sim/replay.py` / `sim/replay_report.py` | Replay of a strategy through the store's real days, and its validation against real fills (`python -m spx_trade_desk.sim.replay run` / `validate`) |
| `spx_trade_desk/market/record_settings.py` | Chain-recorder settings, status line and the daily Windows schedule |
| `spx_trade_desk/tradelog/io/` | Statement parsers (IBKR QFX/CSV, E*Trade CSV/PDF, consolidated `.xlsx` trade-log workbook) and the SPX/VIX market-data loaders; `load_activity_statement.py` reads IBKR Activity Statement CSVs into per-try spread fills for the fill calibration and replay validation |
| `spx_trade_desk/tradelog/domain/` | Realized-P&L engine, merge/dedup, SPX/SPXW filter, OCC symbol parse, risk metrics, TWR/MWR, calendar matrix |
| `spx_trade_desk/tradelog/analysis/` | Spread reconstruction, edge/tail/Monte-Carlo/Kelly analysis, strategy-compliance tagging |
| `spx_trade_desk/tradelog/report/` | Self-contained HTML monthly report builder |
| `spx_trade_desk/mcp/` | FastMCP stdio server (11 tools) and its DataFrame→JSON adapter |
| `reports/data/`, `reports/output/` | Seed SPX/VIX market data (committed) and generated reports (gitignored) |
| `static/` | Browser app: `index.html`, `css/`, `js/` (charts, price chart, render loop, chain table, order entry, strategy UI, tabs, WS) |
| `static/css/tokens.css` | Design tokens: every color (dark and light), radius, spacing, shadow and motion value; the only CSS file with color literals |
| `static/css/components.css` | Shared pieces: `.num` tabular numerals, chips, KPI blocks, the Positions & P&L panel |
| `static/js/theme.js` | Blocking script in `<head>`: sets `data-theme` from `spx-theme` or the OS before first paint, `getTheme` / `setTheme` / `toggleTheme`, fires `themechange` |
| `static/js/theme-colors.js` | `themeColors()` (token values for Plotly and Lightweight Charts, cached until `themechange`), `withAlpha()` |
| `static/js/dash-positions.js` | The Dashboard's Positions & P&L panel, drawn from `account_update` |
| `static/js/price-chart.js` | SPX price chart on Lightweight Charts: snapshot, per-bar updates, overnight line, level step lines, charm heatmap wiring and toggle, ET time axis |
| `static/js/charm-heatmap.js` | The charm heatmap: a Lightweight Charts series primitive painted behind the candles, color scale and cell style |
| `static/js/gex-profile.js` | The vertical GEX profile beside the SPX chart: canvas bars on the chart's price axis, Split / Net views, level and NOW lines, hover tooltip, summary, the gamma curve, nodes, voids and expected-move brackets, and the vertical zoom / pan of the shared price scale (wheel, drag, buttons) |
| `static/js/render-loop.js` | Frame batching: light and heavy job lanes, hidden-tab parking |
| `static/js/perf.js` | Browser-side timings (server stamp to receipt, receipt to paint, long tasks), sent to the server as `perf_report` every 10 s |
| `static/js/lab.js` / `lab-jobs.js` / `lab-mc.js` | Strategy Lab shell: draft picker, rules column (with Try... controls), promote check, Recent runs menu; shared job follower; Monte Carlo page (report renderer stays in `sim-tab.js`) |
| `static/js/lab-data.js` / `lab-replay.js` / `lab-tune.js` | Data & costs drawer (price history, costs, price check, recording line); Replay page; Tune page (Try values, held-out columns, curve view, Apply to draft) |
| `tests/` | Pytest suite + `run_tests.py` structured runner |
| `tests/e2e/` | Playwright tier against the real server with IB pointed at a closed port (`hermetic_server.py`): price chart, chain table and dashboard render tests, and the render benchmark (`render_bench.py` / `render_bench.js`, `test_render_perf_playwright.py`) |

## Configuration

Settings are resolved in order: **environment variable → repo-root `.env` → `config/params.yaml` → hardcoded default**.

| Variable | Default | Description |
|---|---|---|
| `IB_HOST` | `127.0.0.1` | TWS host |
| `IB_PORT` | `7497` | TWS API port |
| `IB_CLIENT_ID` | `1` | IB client ID |
| `CHAIN_REFRESH_SECONDS` | `10` | How often the merged quote book is published (GEX, chain tab, strategy engine) |
| `DASHBOARD_CHAIN_REFRESH_SECONDS` | `300` | Dashboard GEX chain refresh cadence |
| `CHAIN_TAB_FULL_REFRESH_SECONDS` | `300` | Chain tab full refresh cadence |
| `MARKET_DATA_LINES` | `100` | Your IB account's market-data line allowance (all API clients). Split at startup into underlyings 4, order entry 4, wing poller 12, chain stream (rest, up to `CHAIN_STREAM_MAX_LINES_CAP`), 2 spare |
| `CHAIN_STREAM_MAX_LINES_CAP` | `160` | Most lines the live chain stream may use; lines beyond it go to the poller |
| `IB_REQUEST_RATE` | `30` | Messages per second the data lane (qualification, snapshots, stream subscribes, history fetch requests) may send to TWS. TWS handles one request queue per connection, so an unpaced burst delays an order behind it; orders and cancels are never paced. `0` disables |
| `IB_REQUEST_BURST` | `5` | Messages that may go out back to back before the rate applies |
| `ORDER_USE_CONTRACT_CACHE` | `true` | Order placement reuses the contract ids the chain service already listed (every cache miss still does a live lookup). `false` looks every order up live |
| `ORDER_MID_MAX_AGE_S` | `2.0` | A dynamic-fill order takes its starting mid from the chain's quote book when the quote is at most this old and two-sided; otherwise it subscribes to the contract |
| `PERF_LOG_SECONDS` | `60` | Seconds between perf summary log lines (`0` disables). Same data: `GET /api/perf` on localhost |
| `CHAIN_QUOTE_MAX_AGE_S` | `180` | Quotes older than this are dimmed in the chain tab and ignored by the strategy engine |
| `PRICE_BARS_KEEP_UP_TO_DATE` | `true` | Price chart bars come from an IB `keepUpToDate` request. `false` falls back to one backfill at start-up, at the 09:30 open and on reconnect, with the forming bar built from the live SPX last price. After 3 failed `keepUpToDate` starts in a row the server switches to this fallback by itself until the next restart. A blank value (`PRICE_BARS_KEEP_UP_TO_DATE=`) means the default, as for the other numeric and boolean settings. The live `keepUpToDate` check on a paper TWS is still open (see `docs/progress.md`) |
| `PUSH_ORDERED_BACKLOG_MAX` | `1000` | Unsent ordered messages (order status, IB errors, replies) one browser may hold before the server drops it; the page reconnects and gets a fresh `init`. Values below 10 are raised to 10 |
| `PUSH_SEND_TIMEOUT_S` | `5.0` | One WebSocket send longer than this drops that browser only (the others keep streaming). Values below 0.5 are raised to 0.5 |
| `CAPTURE_CLIENT_ID` | `97` | IB client id of the standalone chain capture |
| `RECORD_CHAINS` | `true` | Record the 0DTE chain library (dashboard recorder and standalone capture). Gear menu → Data recording |
| `RECORD_CONNECTION` | `dashboard` | `dashboard`: record from the dashboard's own login. `separate`: record over a second, data-only login (needed when error 10197 blocks the dashboard login's data) |
| `RECORD_IB_HOST` / `RECORD_IB_PORT` | `127.0.0.1` / `IB_PORT` | The data-only login of `separate` mode; in that mode the standalone capture and `sim.history refresh` connect there too |
| `RECORD_IB_CLIENT_ID` | `98` | Client id of the in-process recorder in `separate` mode and of `sim.history refresh`; 0 to 2^31-1, and not `IB_CLIENT_ID` or `CAPTURE_CLIENT_ID` on the dashboard's host and port |
| `HISTORY_DIR` | `data/history` | The replay history store and the fill calibration (env var only; gitignored) |
| `CHAIN_LIBRARY_DIR` | `data/chain_library` | Where daily 0DTE chain files are written (env var only; gitignored) |
| `SERVER_HOST` | `0.0.0.0` | Server listen address (all interfaces) |
| `SERVER_PORT` | `8000` | Server listen port |
| `DEFAULT_ANNUAL_VOL` | `0.20` | Assumed annualized volatility for unlisted IV |
| `MONTHLY_CACHE_TTL` | `600` | Monthly chain cache TTL (seconds) |
| `SGOV_TICKER` | `SGOV` | Ticker used for risk-free rate |
| `DEFAULT_RISK_FREE_RATE` | `0.043` | Fallback risk-free rate |
| `SIM_WORKERS` | `0` | Sim worker processes: `0` = auto (CPU count), `1` = serial |
| `DEALER_POSITION_MODEL` | `oi_assumed` | Dealer position model behind the gamma profile. `oi_assumed`: dealers are long calls and short puts at the open interest. `flow_blend`: the open interest less today's net customer volume at each strike. Set in the gear menu or `.env` (not `params.yaml`); an unknown value falls back to `oi_assumed` |
| `RTH_OPEN` / `RTH_CLOSE` | `09:30` / `16:15` | Regular trading hours window (ET) |
| `FOMC_DATES` | `[]` | FOMC meeting dates (via `params.yaml`) |

Additional tunables (chain streaming, batch sizes, viewport sync, SPXW cease/gap windows) live in `config.py` and `config/params.yaml`.

`numpy` and `scipy` are new runtime requirements; `requirements-dev.txt` adds `pytest-playwright` for the UI E2E tier.

### Measuring the IB layer

- `GET /api/perf` (localhost only) shows n / p50 / p95 / max / last for connect, contract lookups, bulk listing, order place-to-ack, cancel-to-terminal, pacer wait, chain stream cycle and startup, plus the error-101 and registry counters (hit, miss, rejected non-SMART rows). The log line every `PERF_LOG_SECONDS` carries n / p50 / p95 and the counters; `max` is on `/api/perf` only.
- The browser push shows up on `/api/perf` too: `push.broadcast` (enqueueing one message for every browser), `push.queue_wait` (time a message waited in a browser's queue) and `push.send` (one socket send). Render timings a page sends back in a `perf_report:` WebSocket message are recorded as `client.*` spans, up to 50 names and 200 samples per name per report, and at most 200 distinct `client.*` names per server process (a new name beyond that is dropped): `client.<type>.recv` (server stamp to the browser's receipt, for example `client.chain_tick.recv`), `client.<type>.paint` (receipt to the end of the frame job that drew it, for example `client.price_bar.paint`) and `client.longtask` (main-thread tasks over 50 ms). Malformed names (anything but lowercase dotted words) and samples outside 0 to 60000 ms are dropped.
- The price bar feed adds `price_bars.update` (count of IB bar updates), `price_bars.update_gap` (ms between IB updates) and `price_bars.restart` (count of requests made).
- `python -m spx_trade_desk.ib.line_probe` finds how many market-data lines your account really has (stop the dashboard and close TWS watchlists first; it only reads market data) and prints a `MARKET_DATA_LINES` value with 10% head-room. Setting it above 100 lets the chain stream cover more strikes, up to `CHAIN_STREAM_MAX_LINES_CAP` lines (lines beyond the cap go to the poller, whose snapshot batches stay at 50 lines or fewer); keep it opt-in until you have watched the Log tab for error 101.
- `python -m spx_trade_desk.ib.latency_probe` is the acceptance run on a **paper** account (it refuses any other): it places and cancels non-fillable orders and prints each latency target as PASS / NEAR / MISS. It refuses live ports and exits non-zero on a MISS or an unmeasured target.
- `python -m spx_trade_desk.ib.bars_probe` checks how IB keeps SPX 1-minute bars up to date (`keepUpToDate`): it prints the initial bars and how often updates arrive over `--seconds` (default 180); it is read-only, refuses live ports (run it on paper TWS) and needs regular hours, since IB sends no updates outside them.
- `python -m tests.e2e.render_bench --protocol v2 --seconds 60 [--out result.json]` is the render benchmark (needs Playwright and Chromium). It starts the real server with IB pointed at a closed port and feeds the page invented messages: 120 strikes, a `chain_tick` for about 30 changed contracts every 0.5 s, a price-bar update every second, a full `chain_quotes` and `gex` every 10 s, for `--seconds` on the Dashboard tab and then on the Chain tab. It prints, per tab, p50 / p95 / max of inject-to-painted-frame for the stream cycle, the price bar and the full publish, plus the long tasks over 50 ms. `--protocol v1` replays the old message mix and is valid only on commit `577db68`. Timings vary by 2 to 3 times between runs on a laptop, so compare runs made on the same machine in the same power state. `--no-flash` turns the chain's tick flash off (`state.chainFlashMax = 0`) so its cost can be read on its own; in a headless software-rendered Chromium it was about 15 to 20 ms per chain update. `python -m pytest tests/e2e/test_render_perf_playwright.py` checks the run for errors and against generous ceilings (`RENDER_BENCH_SECONDS=12` for a smoke run); `RENDER_BENCH_STRICT=1` also asserts the design targets (stream cycle p95 at most 50 ms, price bar p95 at most 20 ms, no long tasks). Results are in `docs/progress.md`.

## Discord Bot

Optional in-process bot that lets an allowlisted user query the dashboard and
control strategies from Discord. **Orders are never placed from Discord** —
the `/place` command shows the candidate and directs you to confirm in the web UI.

### Settings UI

Configure Discord — and the IB Gateway port — from the dashboard: click the
gear icon in the header. Apply hot-applies the change (the Discord bot restarts
in place; the IB port reconnects immediately) and persists it to the repo-root
`.env`, which overrides `config/params.yaml` but loses to real environment
variables. Settings endpoints only accept localhost connections. The header
connection badge is display-only now.

**Dealer position model** (Settings → Dealer model, or `DEALER_POSITION_MODEL`)
chooses how the dealers' option positions are estimated for the gamma profile,
the levels, the nodes and the flow hedge pressure. `oi_assumed` (the default)
puts the dealers long every call and short every put at the open interest,
the convention GEX has always used. `flow_blend` takes today's net customer
volume off that: each strike's dealer position is its open interest less the
contracts customers bought there on net, so a strike that customers have been
buying becomes less dealer-long. The flow comes only from the streamed strikes
and starts when the server starts, so after a mid-session start `flow_blend`
reflects just the flow seen since then. Stay on `oi_assumed` until the flow
tracker has a few days of data behind it; the default stays `oi_assumed` until
then. The switch applies on the next chain publish, with no restart.

### Manual setup (headless alternative)

1. Create a bot in the Discord Developer Portal, copy its token, and add the
   `applications.commands` scope. Invite it to your server.
2. Provide the token and options via env var or `config/params.yaml` (never
   commit a real token):

| Variable | Example | Notes |
|---|---|---|
| `DISCORD_TOKEN` | `abc...` | Bot token. Presence enables the bot. |
| `DISCORD_GUILD_ID` | `123456789` | Reserved for alerts; slash commands are registered globally (available in any server the bot is in). New global commands can take up to ~1 hour to appear after first sync. |
| `DISCORD_CHANNEL_ID` | `987654321` | Optional; alert-stream channel. |
| `DISCORD_ALLOWED_USER_IDS` | `111,222` | Allowed Discord user IDs. |
| `DISCORD_ALLOWED_ROLE` | `trader` | Optional role name or ID that is also allowed. |

3. Restart the server.

### Commands

`/status` `/account` `/positions` `/orders` `/strategy` `/candidates <name>`
`/arm <name>` `/disarm <name>` `/killswitch on|off` `/place <name> <index>`

- Read commands query live dashboard state.
- `/arm` warns when the strategy `auto_execute`s, and honors the global kill switch.
- `/place` intentionally refuses — place orders in the browser.
- A curated stream (fills, strategy exits, take-profit closes, IB errors,
  connection and kill-switch changes) is posted to `DISCORD_CHANNEL_ID`.

## Data Modes

- **LIVE** — SPX streaming quote from IB during RTH (09:30–16:15 ET). The price chart shows today's session from 09:30 with live 1-minute bars.
- **ES-DERIVED** — Off-hours SPX price inferred from ES front-month futures movement relative to the last SPX close. The price chart shows the last regular session's bars and adds a dotted line with one derived SPX point per minute; at 09:30 ET the line is cleared and the chart switches to today's session.
- **HISTORICAL** — Last available historical bars when markets are closed and ES is unavailable. The price chart shows the last regular session and no dotted line.

**Trend conditions and the bar series.** A strategy's trend condition (RSI, percent change) reads the same 1-minute series as the price chart, including the still-forming current minute, whose close follows the live SPX last price once a second. The RSI or percent change therefore moves inside the minute, and an entry can pass or fail on the forming bar (before this change the forming bar was never in the series, so the value changed only when a minute completed). The Monte Carlo simulator does not support trend conditions, so there is no sim parity break. In regular hours that series holds only today's bars from 09:30; a server that was running across the open no longer keeps the previous session's bars in front of them. Until enough bars exist (about 15 for RSI(14), the number of minutes plus 1 for percent change) the condition cannot be evaluated: it counts as not met and blocks the entry rather than passing on missing data. The wait after the open equals the indicator's lookback: about a quarter hour for RSI(14), the configured number of minutes for percent change.
