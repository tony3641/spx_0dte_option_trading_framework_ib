# Progress & Change Log

All significant feature additions and bug fixes made to the SPX 0DTE GEX Dashboard.

## Session: December 16, 2026 - Strategy rule vocabulary: final review fixes (take profit sizing, stop fill race, take profit range, delete refusal)

- **Take profit closes only the strategy's own spreads** (`strategy/engine.py` `take_profit_tick`, `maybe_flatten_at_take_profit`, `tp_should_close`): the pass skips a trade that already closed (close reason set, or the holder done) and sizes the close to `_strategy_held` (the trade's lots over the positions held when its entry was placed, capped at its size) instead of min(lots at the strikes, entry size). Before, a stopped-out strategy whose strikes the owner also traded by hand could close the owner's lots when the mark fell below the target, and a trade whose stop had partly filled could close a hand lot with its own. A legacy strategy's `strategy_open_positions` key is dropped when its close is classified. `dollar` mode now measures `(fill credit - mark) x 100 x the strategy's spreads` instead of the unrealized P&L of every lot IB lists at the strikes; without a mark no mode closes. A trade whose size is unknown closes nothing.
- **Stop watcher and the stop's own fill seen in positions first** (`_maintain_trade_stop`): when positions showed a stop's partial fill before its orderStatus, the watcher read the drop as a manual close, resized the stop to filled + held (which could complete it, since IB had already filled that lot) and then subtracted the fill again when it was reported, leaving the last spread without a stop and without an alert. The target is now `qty - stop_fills_total - manual_closed`: the stop's own fills are counted once, from IB's report on the order; a lower holding counts as a manual close only on a settled read (the same holding and stop fills on two distinct complete refreshes, and no stop execution the order status has not reported), so a working stop is left alone until then; a manual close that a later stop fill report explains is undone; and a stop that ends Filled while the strategy still holds spreads it should cover (settled read) is replaced by a standalone copy for them (`ib/orders.py` `replace_filled_stop`, within the 3-repair cap) and alerted with a strategy_error. A manual partial close now resizes the stop on the second refresh instead of the first.
- **Take profit range** (`strategy/rules.py` `take_profit_problems`, `strategy/store.py`, `web/ws.py`, `discord/bot.py`, `sim/tune.py`, `static/js/rule-editor.js`, `static/js/lab-tune.js`): a `pct_credit` value must be greater than 0 and less than 1 ("take profit: the fraction of credit must be greater than 0 and less than 1 (0.5 = close at half the credit)"). Since the live rule became `mark <= value x credit`, a value of 1 or more (what the old "% of credit" label invited, e.g. 50) closed every entry right after it filled. The rule is part of `live_rule_problems` (strategy save and Lab promote), arming refuses it (dashboard and Discord), the editor field is relabelled "Take profit at fraction of credit (0-1)" and its `validate()` uses the same message, and the tune knob refuses values outside (0, 1). A strategy file written before the rule still loads: the strategy is kept but loaded disarmed, and only saving that strategy is blocked until its value is fixed. **Check your saved take-profit values:** a `pct_credit` value written as a percentage (e.g. 50) must become a fraction (0.5).
- **Delete refused while busy** (`web/ws.py` `strategy_delete`, `strategy/engine.py` `strategy_busy`, `delete_error`): deleting a strategy with a working entry, an open spread, an open-position key or a stop that is still working (legacy trade or any wave slot) is refused with "strategy NAME: can't be deleted while it has a working entry, an open spread or a working stop; delete it once it is flat", and the strategy list is sent back so the client shows it again. Deleting it used to stop the engine following its entry (no 120 s cancel), stop, take profit and stop retirement. The wave mode-switch check uses the same busy test, which now also counts a closed slot whose stop is not yet retired.
- **Desk and wording:** the strategy list is rebuilt on a `strategy_status` message only when that strategy's wave lines changed, so an Arm or Del click is no longer lost to a rebuild every few seconds. The `min_points` distance bound reads "out of the money" (below spot for a bull put, above for a bear call) in the editor, the tune knob and the Tune help.
- Tests: `tests/test_strategy_engine.py` (hand lots at the strikes after the strategy is flat, own remaining spreads only, closed trades skipped, dollar mode ignoring hand-lot P&L; both orderings of a stop's partial fill, a fill reported long after positions, a Filled stop while spreads are held, a fully filled stop with lagging positions), `tests/test_strategy_waves_live.py` (a stop then hand lots at the strikes, waves and legacy), `tests/test_strategy_store.py`, `tests/test_strategy_ws.py`, `tests/test_lab_routes_drafts.py`, `tests/test_sim_tune.py`, `tests/e2e/test_rule_editor_playwright.py`. Scoped run only; the full suite was not run.

## Session: December 15, 2026 - Strategy waves, short distance and daily stop cap (rules, editor, distance in both engines, waves in the sim)

- **What changed:** the strategy rule vocabulary gains entry waves, a distance-from-spot condition and a daily stop cap (piece 2 of the sim-to-live plan). The data model, the editor and the `short_distance` condition in the live engine and the simulator are in, and the simulator runs waves and the daily stop cap; replay and Monte Carlo results carry per-wave tables, the live engine runs waves and shows a status line per wave on the desk and in Discord, and the Lab shows the per-wave tables on its Replay and Monte Carlo pages.
  - **Model and validation** (`strategy/models.py`, `strategy/rules.py`): `Strategy.waves` (a list of `WaveSpec`: start/end `HH:MM` ET, budget, carry the previous wave's surplus, min/max spreads, re-entries 0-10, wait for the previous wave) and `Strategy.daily_stop_cap` (null = off), both optional so existing JSON loads unchanged. Wave 1 never waits or carries, and carrying the surplus forces waiting. New condition kind `short_distance` (`min_sd`, `max_sd` in VIX1D-implied standard moves of the time left today, `min_points`, the plain distance in index points out of the money: below spot for a bull put, above for a bear call). `wave_problems` holds the structural rules (times within 09:30-16:00, start not after end, min spreads not above max, no `entry_window` condition alongside waves, distance bounds in order, stop cap a whole number of at least 1) and applies to Lab drafts too; `live_rule_problems` adds the live-only ones (a wave strategy needs a stop-loss multiplier, can't hold to expiry and can't be a parent or child). The live save path, the strategy file load (drops an offending wave strategy with a log line) and Lab promote enforce them. Lab run hashes leave the new fields out at their defaults, so cached runs of existing drafts stay valid.
  - **Rule editor** (`static/js/rule-editor.js`, used by the Lab's Edit all rules panel): a Waves table (add, remove, move up/down; per row start, end, budget, "+ previous wave's surplus", min/max spreads, re-entries, "wait for previous") with a computed sizing hint per row (budget / (width max x 100), capped by max spreads; with no budget anywhere, max spreads or 1) and an informational note when windows overlap. Adding the first wave replaces the `entry_window` condition (wave 1 takes its times) and hides that condition type; removing the last wave restores it. A `short_distance` condition type and a "Daily stop cap" field next to the budget. `validate()` returns the server's messages for the structural rules (the live-only rules stay server-side), and the read-only rules summary lists the waves (`3 waves: 13:00-13:45 (1 re-entry), ...`) and the stop cap. Condition and trigger edits keep the typed wave values and stop cap.
  - **Distance in the simulator** (`sim/engine.py`, `sim/price_source.py`, `sim/historical_source.py`): `run_entry` masks short strikes that fail `short_distance` before ranking, like the live `generate_candidates`, so the richest passing spread wins. d uses the shared `strategy/distance.py` math with tau = `clock.bar_tau_minutes`[t] and the source's new `vix1d(t, sigma)`: replay (`HistoricalModelSource`, `RecordedChainSource` via its fallback) returns the day's **raw** `DayBars.vix1d[t]`, never the `vix1d_ema_min` EMA the pricing may use (the ATM anchor series is now `vix1d_atm`, the raw one `vix1d_raw`); `ZModelSource` returns each path's ATM IV in percent divided by the library `atm_vix1d_ratio` (passed in by `jobs.run_job` and the engine's lazy build). Without a finite ratio (a pricing table with no ATM/VIX1D ratio; the tracked Cold default has one) it uses 1 and a Monte Carlo run with `short_distance` gets the warning "distance measured against ATM IV; no ATM/VIX1D ratio available". A NaN VIX1D bar takes no entry. Under `strike_mode="dynamic_k"` the short is placed by k alone, so `short_distance` is not applied there and the run gets the warning "short_distance is not applied under dynamic_k: the short is placed by k alone". Replay has no print ages, so the live 120 s stale guard does not apply there. Strategies without `short_distance` never call `vix1d()` and the regression baselines are unchanged.
  - **Waves in the simulator** (`sim/waves.py`, `strategy/sizing.py`, `sim/engine.py`): `run_cell` hands a strategy with waves to `run_waves`, one bar loop over the session that visits the wave slots in order for every path. Release follows spec 5.3 (wave 1 and non-waiting waves at their start; a waiting wave at the earlier of the bar after the previous wave's first fill and the bar after its window end, never before its own start). Each entry uses the same candidate picker as `run_entry` (now the shared `bar_quote`/`pick_best`, so distance, delta, width, credit and VIX masks are one implementation) minus spreads with a leg on a strike another open spread of the strategy holds (lower wave chooses first; a spread holds its strikes from its entry bar through its exit bar), and gets its exit at once from the per-trade exit logic factored out of `run_exits` (`trade_exit`). Size comes from the shared `strategy/sizing.py` (`available_budget`, `wave_qty`, `surplus`; margin = width x 100, so a wave can carry the previous wave's unused budget). After a stop the slot re-enters from the next bar while `reentries` allow and the bar is in its window; any other exit ends it. `daily_stop_cap` blocks every slot once the stops with an exit bar at or before the current bar reach it (a stop binds entries on its own bar, as live counts it the moment it fills; fixed by the parity harness below). Wave windows are clamped to the session (half days included) and a wave that would start at or after the close never runs. Each path gets one aggregate `TrialResult` (summed qty, P&L and commission, "stop" if any spread stopped) with the spreads in `trades` (`WaveTrade`). Its mark-to-market carries each closed spread's realized P&L plus the marks of the open ones, NaN before the first entry and after the last exit, so the intraday drawdown sees losses across waves. `dynamic_k` with waves is refused ("dynamic k is not supported with waves"). Strategies without waves take the old path unchanged. Measured on 120 invented one-path days, three waves with one re-entry take 2.4x the time of the same strategy with one window. Tests: `tests/test_strategy_sizing.py`, `tests/test_sim_waves.py`; scoped run with `tests/test_sim_engine.py tests/test_sim_pricing.py tests/test_sim_regression.py`. The full suite was not run.
  - **Waves in the sim: per-wave results** (`sim/replay.py`, `sim/risk.py`, `sim/jobs.py`, `sim/holdout.py`, `sim/lab_jobs.py`): replay day rows gain `waves_traded` (`"1,2"`, empty when none), `ReplayResult.by_wave` keeps one row per spread (`date, wave, entry_time, exit_time, exit_reason, short, long, qty, fill_credit, net`; written as `by_wave.csv`), and `summarize(...)["waves"]` is the per-wave table (`wave, entries, stops, reentries, net, avg_credit`; a re-entry is an entry after the wave's first on the same day). `risk.wave_table` gives the same table over Monte Carlo paths; `execute_pipeline` puts it in each cell and the first cell's at the result root as `waves`. The Lab replay job reports it at the root and in each span summary (all, tuned, held out), and a held-out replay tune (`sim/tune.py`) in each variant's tuned and held-out summaries. Without waves every `waves` is null and the other keys are unchanged; families have no waves. The Lab shows it (see the Lab tables below).
  - **Waves live** (`strategy/engine.py`, `strategy/models.py`): the 3 s loop is now `run_strategy_tick(ib, state, broadcast_fn, now, now_mono)` (the day reset stays in `strategy_evaluation_loop`); a strategy with waves runs its slots, one without runs the strategy-level `evaluate_strategy_tick` unchanged. `RuntimeState` gains `slots` (wave -> `SlotState`: release time, entries, re-entries used, done and reason, trade, working entry, retry back-off, first fill size and margin, available budget) and `stops_today`; `slot_key(name, wave)` = `"name#w<wave>"` keys `strategy_open_positions`, so the take-profit pass (`take_profit_tick`) and the stop watcher handle each slot's spread on its own. Per tick: every slot's working entry (`check_pending_entry`, cancelled at the wave's window end, which ends the slot), stop and close are followed, armed or not; then the global conditions and candidates are evaluated once and the slots visited in wave order (release, window, idle, back-off, `daily_stop_cap`, re-entries left). An eligible slot takes the richest candidate with no strike held by another slot's working entry or open spread and none held by an open account position (hand-placed spreads), sized by `sizing.wave_qty` from the wave's budget (or the strategy's) plus the previous wave's surplus when carried (fixed at its first fill, its whole budget if it never filled), capped at `floor(ExcessLiquidity / margin)`; below `min_lots` it keeps scanning. An entry counts once it fills. A slot's spread is closed once its lots are gone on two distinct complete position refreshes, then classified (`classify_parent_close`): a stop adds to `stops_today` and frees the slot for a re-entry (re-entries left, inside the window, cap not reached; a still-working stop is cancelled first), otherwise it ends the slot (`stop_loss`, `daily_cap`); a take profit, expiry or manual close ends the slot. `_daily_reset` clears slots without a working entry or open spread and zeroes `stops_today`; re-arming clears the idle slots but keeps the stop count. A wave removed by an edit keeps its open spread followed (and its strikes avoided) until it closes, then the slot is dropped. Non-auto strategies publish the candidates once with `eligible_waves`. `place_strategy_entry` takes the map key; `classify_parent_close` and the schedule gate take the tick's `now`. Tests: `tests/test_strategy_waves_live.py` (overlapping waves on distinct strikes, release by fill and by window end, re-entry after a stop only once flat and counted at the fill, take profit ending the slot, the stop cap across waves, carried surplus with the sim test's numbers and a never-filled wave, ExcessLiquidity cap, account strikes skipped, a wave edited away mid-day, the day reset, a legacy strategy through `run_strategy_tick`); scoped run with `tests/test_strategy_engine.py tests/test_strategy_ws.py tests/test_strategy_models.py tests/test_order_placement.py`. The full suite was not run.
    - **Review fixes:** a slot's stop counts toward `daily_stop_cap` (and fixes its re-entry rule) as soon as IB shows the stop filling, not after the flat reads, and is never counted twice. A flat position read counts toward a close (slot and legacy close classification, and the stop watcher's flat cancel) only once the trade's legs were seen held on a complete refresh, or when its stop or take-profit close order shows filled, so an entry promoted from its order handle before positions show the legs keeps its stop, take profit and tracking. No automated entry (wave or legacy) is placed until `state.positions_complete` (after boot or a reconnect the portfolio is empty until IB's account download ends, which would blind the account-strike check and the leg baseline). Saving an edit that adds or removes waves while the strategy holds a working entry or an open spread is refused (`strategy_save` and Lab promote: "strategy NAME: waves can't be added or removed while it has a working entry or an open spread; save again once it is flat"); editing the waves of a strategy that keeps them stays allowed. The day roll clears every slot: a spread from the previous session is closed out as expired (unlike the legacy path, which keeps a trade while IB still lists its legs), so no counters, release or first fill carry into the new day. A legacy trade marks its legs seen only from its own lots over the placement baseline (lots already held at the strikes never count), and a legacy trade that is done but whose stop is still working also blocks the mode switch. An entry held back for an incomplete portfolio logs once per strategy (blocker `positions_loading`, also in `state.strategy_entry_blockers`). Tests in `tests/test_strategy_waves_live.py`, `tests/test_strategy_ws.py` and `tests/test_lab_routes_drafts.py` (Lab promote refusal); the legacy loop tests now set `positions_complete`.
  - **Per-wave status on the desk and in Discord** (`strategy/engine.py`, `web/ws.py`, `static/js/strategy-ui.js`, `discord/bot.py`): `wave_status(strategy, rt, now)` gives one dict per wave (`wave`, `state`, `reason`, `strikes`, `qty`, `reentries` as `used/allowed`). States: `waiting` (reason `before start`, `waiting for wave N`, `daily stop cap`, or `not armed` for a disarmed strategy), `scanning`, `pending` (an entry order working), `open` (strikes `short/long` and spreads) and `done` (the close reason, or `window ended`; the engine's `daily_cap` reads `daily stop cap`). It only reads the runtime. The WebSocket sends a `strategy_status` message (`{name, waves}`) per wave strategy on connect, on opening the Strategies tab and every 5 s from the status loop; a strategy without waves gets none and its `strategy_list` entry is unchanged (the `waves` key there stays the rule list the editor reads, so the status travels in its own message). The Strategies-tab card shows one compact line per wave (`W1 open 5800/5790 x2 · re-entries 0/1`), and the Discord `/strategy` text adds the same lines (`wave_status` in `strategies_view`; the bot stays read/arm only). Discord exit and entry alerts name the wave, and their dedup key now includes it, so two waves' alerts within the 60 s window no longer collapse into one. Tests: `tests/test_strategy_ws.py` (every state, the connect push, the status loop), `tests/test_discord_commands.py`, `tests/test_alert_bridge.py`; scoped run with `tests/test_discord_render.py tests/test_ui_tokens.py`. The full suite was not run.
  - **Live take-profit fix** (`strategy/engine.py`): Live take profit now fires at the configured fraction of the credit (it fired almost immediately before) and closes the spreads the strategy opened. The trigger is `tp_should_close(tp, fill_credit, mark, net_pnl_dollars)`: `pct_credit` closes when the spread's mid mark from chain quotes (short mid - long mid; a zero bid counts; a missing ask or a leg quote older than the entry freshness limit gives no mark) is at or below `value x fill_credit`, the sim's rule; `dollar` compares the position's unrealized P&L in dollars; `credit_price` compares the mark with the price. Without a mark the mark-based modes don't close. The fill credit is the trade's credit refreshed from fills when positive, else the entry mid. The close order's `comboQuantity` is the spreads held at the strikes (`_spreads_held`), capped at the size the strategy opened when known (IB aggregates lots at the same strikes, so hand-placed ones are left alone), instead of 1. A close order that is accepted but never fills still ends take-profit management of the position (unchanged). Live take profits fire later than before. Tests: `tests/test_strategy_engine.py` (pct waits for the mark, dollar in dollars, credit price, all spreads held, the loop passing the fill credit and size, a stale leg not closing, the cap at the opened size, a negative refreshed credit); scoped run with `tests/test_strategy_ws.py`. The full suite was not run.
  - **Unfilled entry orders** (`strategy/engine.py`, `strategy/models.py`, `ib/orders.py`): unfilled entries are cancelled after 120 s and rescanned; a slow fill no longer ends the strategy for the day. An accepted auto entry is held as `RuntimeState.pending` (order id, candidate, size, placement time, stop order id, whether the cancel was sent, the leg positions held at placement) until `check_pending_entry` sees how it ends. Fills come from the order handle's filled quantity, or without a handle from the increase of both legs over the positions held at placement, so lots already held at those strikes (by hand or another strategy) never count. A full fill becomes the trade. A partial fill keeps working like any working entry; after `ENTRY_FILL_TIMEOUT_S` (120 s), or once the strategy's entry window has ended, the order is cancelled once. When IB reports the order ended (Filled, Cancelled, ApiCancelled or Inactive), a partial fill becomes the trade sized to the filled spreads (the take profit's cap) and its stop is sized to them: the bracket stop is modified to the filled quantity if it is still working, or replaced by a standalone STP LMT on the same close combo at the same trigger and limit if it is gone, after a cancel for the old id so an Inactive stop that revives can't sit beside the new one (`ib/orders.resize_entry_stop`). After that, every cadence (armed or not) re-checks the trade's stop against the spreads the strategy itself still holds: the increase over the leg positions recorded when the entry was placed, capped at the trade's size, so lots held by hand at the same strikes never count. When the strategy is flat on two distinct position refreshes read after IB's account download completed (a manual close, a take profit, a stop fill), a stop still working is cancelled (logged at WARNING) and never replaced. `refresh_account_state` stamps every position read (`state.positions_seq`) and marks it complete only once `accountDownloadEnd` has arrived for the current subscription (`state.positions_complete`, cleared by each re-subscribe), so the empty list right after a reconnect never counts, the same snapshot read on several 3 s cadences counts once, and a stop whose order handle is not known yet is never retired; the engine waits for the handle. While it holds spreads, the stop's target is the spreads it should still work for: lowered at once by what the stop itself fills (before positions show it), lowered to what the strategy holds after a partial manual close, and raised only by a late fill report of the entry; a stop IB ended (Cancelled, ApiCancelled, Inactive, e.g. a cascaded cancel that lands after the resize) is replaced, and one whose remaining quantity as IB reports it (orderStatus) differs from the target is modified to filled + target, so a partly filled stop keeps working for the spreads left (setting its total to the target would end it). Its size is judged from orderStatus because a modify IB rejects sends no new orderStatus: the old size keeps showing and the modify is retried on the next cadence; a modify IB has not confirmed yet is retried the same way (an order with no orderStatus yet still falls back to its local totalQuantity). A filled stop, or one whose handle is unknown, is left alone. If the owner cancels the stop by hand while the strategy still holds spreads, the engine replaces it. At most 3 repairs per trade, then an error log and a strategy error on the dashboard; the same alert fires when no stop can be sized at all. Nothing filled clears the pending entry, no entry is used up and the next cadence rescans with the current best candidate. An order whose handle is missing (right after a reconnect `state.active_trades` is empty until IB resends its open orders) is never taken as cancelled: the engine requests an open-orders sync (at most once per 30 s) and keeps waiting, so no second order is placed. A working entry is never read as a close, the take-profit loop skips it, and it is followed even if the strategy is disarmed. An entry rejected at placement (`Error`) or ended by IB on its own (Inactive, or cancelled without the engine's cancel) waits 120 s before the next try. What IB does with a combo bracket's stop when the parent is cancelled after a partial fill (cancel it, keep it at full size, or resize it) is not verified yet; the engine handles all three, but the partial-fill stop handling should be checked on the paper gateway. Tests: `tests/test_strategy_engine.py` (not a manual close, cancel at 120 s and rescan, fill from positions, a partial fill working until the timeout, rejection back-off, window end, a manual position at the same strikes, a fill on top of one, a fill winning the cancel race, a missing handle after a reconnect, Inactive before and after the cancel, the stop resized, replaced, raised on a late fill and left alone on a full fill, the alert when no stop can be sized, the per-cadence stop re-check (a late cascaded cancel, a rejected size modify retried then alerted, a confirmed modify not resent, filled or healthy stops untouched, the repair cap and its alert, no repair once flat, a manual close cancelling a working stop, a stop cancelled and closed by hand not replaced, a partial manual close resizing down and never back up, hand-placed lots at the same strikes not counted, a partly filled stop left alone, cancelled when flat and resized to filled + held, empty positions after a reconnect not cancelling, the same snapshot counted once, no retirement without the stop's handle); `tests/test_ib_client.py` (the download flag and position refresh stamp), the old stop cancelled before its replacement, the throttled open-orders sync, take profit skipping a working entry); scoped run with `tests/test_strategy_ws.py tests/test_order_placement.py`. The full suite was not run.
  - **Tune knobs for the new rules** (`sim/tune.py`, `sim/tune_spec.py`, `static/js/lab-tune.js`, `static/js/lab.js`, `static/js/rule-editor.js`): `KNOB_WHITELIST` gains `short_distance.min_sd`, `.max_sd`, `.min_points` (number ≥ 0 or null) and `daily_stop_cap` (null = off), and `tune.is_known_knob` also accepts per-wave `wave{N}.start`, `.end`, `.budget`, `.carry_surplus`, `.min_lots`, `.max_lots`, `.reentries`, `.wait_for_previous`; `tune_spec` uses it. `apply_knobs` refuses a wave the strategy doesn't have ("wave3 does not exist (the strategy has 2 waves)"), `entry_window.*` on a wave strategy ("entry_window knobs don't apply to a strategy with waves; use waveN.start / waveN.end") and `carry_surplus` / `wait_for_previous` set on wave 1, and after applying re-runs `rules.wave_problems`, failing with its first message, so an invalid variant names its problem. Results meta `knob_whitelist` lists the base knobs plus the new knobs a spec uses, so a spec without them writes the same output as before. The Tune page offers Try... on the distance bounds, the stop cap (shown as "off" when unset) and each wave's fields for the draft's own waves (no carry/wait on wave 1), and no entry window on a wave draft; the Tune page "?" lists the tunable rules. Tests: `tests/test_sim_tune.py`, `tests/test_tune_spec.py`, `tests/e2e/test_lab_tune_playwright.py::test_tune_page_offers_wave_knobs`; scoped run with `tests/test_lab_tune_job.py tests/test_ui_tokens.py`. The full suite was not run.
  - **Sim/live parity harness** (`tests/strategy_parity_fixture.py`, `tests/test_strategy_parity.py`): one invented scripted day (2030-03-12, 1-minute bars, put quotes that move only when spot jumps, VIX1D without gaps) drives the simulator (`run_cell` -> `run_waves`, through a scripted `PriceSource`) and the live engine (`run_strategy_tick` and `take_profit_tick` with `MockIBClient` and an emulated IB: entries fill on placement, the bracket stop fills when the spread mid reaches the engine's own trigger, take-profit closes fill at once, 16:00 settles), and both must report the same spreads (wave, entry minute, strikes, qty, exit minute, exit reason). Cases: overlapping waves and the strike collision, wait-for-previous released by a fill and by a window end, sizing (budget, carried surplus, min/max spreads, no budget), stop, re-entry and a second stop ending the slot, the daily stop cap across two waves, `short_distance` floors, a multi-lot take profit closing every lot, strategies without waves (stop, take profit, expiry) and single-minute waves. One divergence found and fixed in the **simulator**: `run_waves` let another wave enter on the bar of the stop that reached `daily_stop_cap` (it counted only stops with an earlier exit bar), while live counts a stop the moment its order fills and blocks entries that minute (spec 5.3: at the cap no slot opens a spread). Known differences the fixture holds constant rather than tests: live marks a zero-bid leg at ask/2 (the fixture keeps every bid above zero), live rounds its stop trigger to the tick while the sim tick-floors its fill credit (the fixture's marks jump across both levels), and the sim's instant fill vs live's working entry order (entries fill on placement here).
  - **Lab per-wave tables, help and docs** (`static/js/lab-mc.js`, `static/js/sim-tab.js`, `static/js/lab-replay.js`, `static/index.html`, `static/css/sim.css`, `static/css/lab.css`): `LabWaveTable.fill` (in `lab-mc.js`) renders the per-wave table (Wave, Entries, Stops, Re-entries, Net, Avg credit; a null or NaN average credit shows as a dash). The Replay page shows it for all replayed days above the day table, adds a Waves column (`waves_traded`) to the day table and `waves_traded` to its CSV; the Monte Carlo page shows the selected sweep row's table under the sweep table (each cell has its own) and Clear hides it. Everything is hidden when the result's `waves` is null, so a strategy without waves looks as before. The Lab's Rules column gains a "Rule help" line with a "?" each for waves, distance, the daily stop cap and re-entry, and the README's "Waves and distance rules" now opens with the rules in plain words (overlapping windows, wait for previous, re-entry after a stop only, budget and carried surplus, min/max spreads, the distance math and the 120 s `vix1d_stale` guard, the stop cap counted at the stop's fill, the 120 s unfilled-entry cancel and rescan with partial fills, take profit on the mark against the fill credit, entries waiting for the account positions, and the refused wave add/remove while not flat). Tests: `tests/e2e/test_lab_replay_playwright.py` (`test_replay_shows_wave_table`, `test_replay_hides_wave_table_without_waves`, `test_mc_shows_wave_table`, `test_mc_hides_wave_table_without_waves`, on stubbed results); scoped run with `tests/e2e/test_sim_ui_playwright.py tests/test_ui_tokens.py`. The full suite was not run.
- **Tests (per-wave results):** `tests/test_sim_replay.py` (a 2-day invented store with a re-entry after a stop: `waves_traded`, the `by_wave` rows, summary counts, a span's table, `by_wave.csv`; no waves: no wave keys), `tests/test_sim_waves.py` (`wave_table` over hand-built trials; the Monte Carlo pipeline per cell and at the root), `tests/test_lab_replay_job.py` (the job's `waves` per span; none without waves). Scoped run: `tests/test_sim_replay.py tests/test_sim_waves.py tests/test_lab_replay_job.py tests/test_lab_jobs.py tests/test_sim_tune.py tests/test_holdout.py tests/test_sim_jobs.py -q`.
- **Tests (distance in the sim):** `tests/test_sim_engine.py` (mask matches the live math, NaN VIX1D bars, the ZModel inversion and its warning, baselines with `vix1d()` forbidden), `tests/test_sim_replay.py` (raw VIX1D over a 30-minute EMA source), `tests/test_sim_jobs.py` (the no-ratio and dynamic_k warnings, once each and only with distance on). Scoped run (also `tests/test_sim_jobs.py tests/e2e/test_rule_editor_playwright.py tests/test_ui_tokens.py -q` — 46 passed): `tests/test_sim_engine.py tests/test_sim_replay.py tests/test_sim_pricing.py tests/test_sim_tune.py` plus `tests/test_sim_replay_validate.py tests/test_sim_price_source.py tests/test_sim_regression.py tests/test_sim_recorded_source.py tests/test_sim_historical_source.py -q` — 136 passed. The full suite was not run.
- **Tests:** `tests/test_strategy_models.py`, `tests/test_strategy_store.py`, `tests/test_lab_store.py`, `tests/test_strategy_ws.py` (model, validation messages, save/load/promote), and `tests/e2e/test_rule_editor_playwright.py` (waves table, entry-window swap, validation messages, distance fields, stop cap, values kept across condition edits and saved to the draft, summary). Scoped run for the editor: `tests/e2e/test_rule_editor_playwright.py tests/e2e/test_lab_shell_playwright.py tests/test_ui_tokens.py -q` — 37 passed. The full suite was not run.

## Session: December 15, 2026 - 1-minute VIX history

- **What changed:** the history refresh backfills a series that has no rows. `_default_since` takes the day after the earliest last stored day of the non-empty series, so VIX (never fetched into an existing SPX/VIX1D store) was never requested: the default start was past its whole span. `history_fetch.refresh` now starts each series with no rows at the store's first SPX day (or at `since` when that is earlier, or when the store has no SPX rows); every other series keeps `since`, and a series whose start is past `until` is skipped with 0 days added. This also applies to the recorder's after-close step and the Lab's `history_fetch` job, so the first of them after this change backfills VIX over the whole store.
  - **Coverage per series:** `history.coverage()` gains `series` (`{"SPX"|"VIX1D"|"VIX": {first, last, days}}`, stored days over the SPX span); the `coverage` CLI prints a line per series, `GET /api/lab/data` returns it under `history.series` (ISO dates), and the Lab's Price history box shows it as a line under the status (`SPX: first to last (N days) · ... · VIX: none`). The box's "?" help mentions VIX.
- **Tests:** `tests/test_sim_history_fetch.py` (an empty VIX is backfilled from the first SPX day with fake fetches over an invented 2030 store), `tests/test_sim_history.py` (coverage per series, an empty store, the CLI line), `tests/test_lab_data_jobs.py` (the `/data` shape). Scoped run: `tests/test_sim_history_fetch.py tests/test_sim_history.py tests/test_lab_data_jobs.py tests/test_ui_tokens.py -q` plus `tests/e2e/test_lab_data_playwright.py`, `tests/test_capture_standalone.py tests/test_history_lock.py tests/test_record_settings.py`. The full suite was not run.

## Session: December 15, 2026 - FOMC days are decision days only

- **What changed:** `FOMC_DATES` in `config/params.yaml` now lists only day 2 of each two-day FOMC meeting (the policy statement and press conference); day 1 was dropped (48 dates to 24, 2024-2026) and is now an ordinary trading day. This changes every `run_on_fomc` consumer: the live strategy schedule gate (`strategy/engine.py`), the history store's day flag and replay skip reason (`sim/history.py`, `sim/replay.py`, so a strategy with *Run on FOMC* off now trades day 1 in replay and tune), and trade-log `run_on_fomc` compliance (`tradelog/analysis/tagging.py`). Comments in `core/config.py` and `market/hours.py` say so.
- **Tests:** `tests/test_market_hours.py` (day 2 is FOMC, day 1 is not, and no listed date is followed by another the next day). Scoped run: `tests/test_market_hours.py tests/test_sim_history.py tests/test_strategy_engine.py tests/test_tradelog_tagging.py tests/test_sim_replay.py -q` — 199 passed. The full suite was not run.

## Session: December 15, 2026 - Sim workers use the performance cores on hybrid CPUs

- **What changed:** replay and tune (and Monte Carlo) worker processes were confined to the efficiency cores on a 4-efficiency + 6-performance core Windows 11 laptop: a 10-worker pool ran on 4 cores at 100% while the 6 performance cores stayed idle. Root cause: Windows 11 treats the dashboard server (started from a hidden/background shell) and its spawned workers as background work and puts them into EcoQoS (execution-speed power throttling), which pins their threads to the efficiency cores. The sim pool now clears that throttle.
  - **Worker initializer** (`sim/parallel.py`): `spawn_pool` passes `initializer=_clear_power_throttling`; on Windows each worker calls `SetProcessInformation(ProcessPowerThrottling, ...)` with the execution-speed throttle off (`_clear_windows_power_throttling`, best-effort, a no-op off Windows) before taking chunks. `resolve_workers` was already using `os.cpu_count()` (10 here); the worker count was right, the scheduler was the limit. Measured on the laptop: a 10-worker burn used 4 cores (the efficiency ones) before the change and all 10 cores after it.
  - **Docs:** README "Parallel execution" notes the hybrid-CPU behavior and the initializer (and the module path `sim/parallel.py`).
- **Tests:** `tests/test_sim_parallel.py` (the pool is created with the throttle-clearing initializer; the helper is a no-op off Windows and the Windows call succeeds). Scoped run: `tests/test_sim_parallel.py -q` — 19 passed in 296.82s. The full suite was not run.

## Session: December 15, 2026 - Tune VIX refusal and stale Try values

- **What changed:** two Tune-page fixes found while trying the Tune page on a history store without 1-minute VIX.
  - **Replay tune refuses only variants that really gate on VIX** (`sim/tune.py` `_check_replay_vix`): it used to refuse any variant with a `volatility.*` knob when a day lacked 1-minute VIX, even a variant that sets `volatility.vix_enabled=False` (or an op/value while the gate stays off) on an ungated strategy. It now applies the knobs to each variant and checks `replay.has_vix_gate` on the baseline and every variant: the refusal fires only when the baseline or a variant ends with an enabled VIX gate, and the message names the gated baseline (`strategy 'MyStrategy' has an enabled VIX gate`) or the gated variants (`variant(s) X enable the VIX gate`). A `volatility.*` knob that leaves the gate off needs no VIX and tunes normally.
  - **Removing a rule from the draft drops its tried values** (`static/js/lab-tune.js`): Try values for a rule no longer on the selected draft (for example the volatility condition deleted in the rule editor) were kept in the page state, so the Run count did not change and the job kept sending the orphaned knob. `onDraftChanged` now prunes Try values whose condition kind (or exit/budget rule) is not on the draft and updates the rules column, the Trying summary and the Run count; Budget, Take profit, Stop loss and the knobs of conditions the draft still has stay. A child draft's rules are unchanged (no Try controls).
  - **Docs:** README's Tune and replay-tune paragraphs describe the rule-bound Try values and the narrower VIX refusal.
- **Tests:** `tests/test_sim_tune.py` (a gate-off knob and an op-only knob on an ungated strategy run without 1-minute VIX; a gated baseline with a disabling variant names the baseline's gate; the existing variant refusal names the gating variant) and `tests/e2e/test_lab_tune_playwright.py` (removing the volatility rule through the rule editor drops its Try value, updates `Run 2 variants` to `Run 1 variant` and keeps the stop-loss try). Scoped run: `tests/test_sim_tune.py tests/test_lab_tune_job.py tests/test_tune_spec.py tests/test_ui_tokens.py tests/e2e/test_lab_tune_playwright.py -q` — 75 passed, 1 known environment failure (`test_sim_tune.py::test_runner_injects_overridden_strategy_without_touching_config_file`, needs a local `config/strategies.json`). The full suite was not run.

## Session: December 14, 2026 - Tune, costs, recent runs and the Strategy Lab guide

- **What changed:** the Strategy Lab is complete: the Tune page and its job, the Costs and Check prices boxes of the Data & costs drawer, the Recent runs menu, and the help and documentation pass.
  - **Tune job, variant builder and promote check** (`sim/tune_spec.py`, `sim/lab_jobs.py`, `strategy/lab_store.py`, `web/lab_routes.py`): `build_spec` turns the selected draft's tries — one knob from `tune.KNOB_WHITELIST` and its values — into a `sim.tune` spec, `one_at_a_time` (sum of value counts) or `combine` (product), with variant names `<knob>=<value>` joined with ` & `; more than **60 variants** (`MAX_RUNS = 60`) is refused with `this would run N variants; the limit is 60`. The `tune` job kind runs it on Replay days (`holdout = HOLDOUT_FRACTION` only while the guard is on) or on the Monte Carlo (guard on: seeds `seed, seed+1, seed+2`, the first ranks and two are held out; guard off: one seed), reports progress and Cancel between variants, saves nothing on cancel, returns the scrubbed `run_experiment` result with `parent_only` and a top-level `holdout` block (`{active, fraction, tuned_dates, held_out_dates, notice}` for replay; `{active, seeds, ranking_seed, held_out_seeds}` for Monte Carlo) and never writes the live strategy store. `lab_store.promote_check` inspects the newest eligible held-out replay or replay-tune run on the same draft-tree hash: `ok`, `unchecked` (none, or missing totals) or `warn` (replay held-out net ≤ 0, or the tuned best variant's held-out net ≤ 0 or strictly below the baseline's). `GET /api/lab/drafts/{name}/promote-check` serves it and `POST .../promote` refuses a `warn` draft with 409 unless `acknowledged: true`; promoting still always writes `armed=False`, `auto_execute=False`.
  - **Tune page** (`static/js/lab-tune.js`, `static/js/lab.js`, `static/js/rule-editor.js`, `#labTunePage`): while Tune is open the rules column shows **Try...** on the 14 tunable rules (inline chips with remove buttons, `HH:MM` times, bool/op selects, inline errors; no Try on a child draft's own rules). Evaluate on Replay (From/To) or Monte Carlo (source, CSV path, paths 10000, seed 42); mode One at a time / Combine; **Use all days for ranking** turns the hold-out off; Run reads `Run N variants` and is off above 60 with the server's wording; progress, Cancel and status. Results: a non-dismissible warnings/caveats banner plus the over-fitting caveat; the baseline is pinned first, tuned columns sort, held-out columns sit beside them and never sort or rank, and **best** is marked from the tuned span only (all days when not held out); deltas versus baseline are colored by direction (fewer stops and smaller drawdowns are better); the Monte Carlo table is grouped by variant with one held-out column pair per held-out seed; a curve view appears when one rule has three or more values tried one at a time; **Apply to draft** saves the row's knobs through the normal draft edit (never promotes) and marks the result stale; a family draft notes that tuning runs the parent alone.
  - **Calibration and validation jobs** (`sim/lab_jobs.py`, `web/lab_routes.py`, `resources.py`): `fillcal` (`{upload_id, holdout?: odd-months|none}`, default `odd-months`) runs `fillcal.build` and returns `{commission_open, commission_close, slippage_ticks, months_fit, months_held_out}`; `validate` (`{upload_id}`) pre-checks a stored calibration (same refusal text as the CLI) and runs `replay_report.validate` then `write_report` into `REPORT_OUTPUT_DIR` (new env override in `resources.py`). Both consume a `statements` upload into the job's temp directory, delete it in a `finally` however they end, and keep no upload id, file name or statement text in logs or persisted runs. `GET /api/lab/data` now returns the `calibration` block, `DELETE /api/lab/calibration` removes it, and `GET /api/lab/reports/{name}` serves only `^[A-Za-z0-9_.-]+\.html$` files directly inside `REPORT_OUTPUT_DIR`. Both are synchronous calls, so Cancel is observed when the call returns; `fillcal` builds into the job's temp dir and installs the calibration only when not cancelled, and `validate` checks Cancel before writing the report, so a cancelled run leaves any previous calibration and report unchanged. An upload with no parsed SPXW option spread trades (for example a price-history CSV) is refused before fitting or validating, as a plain refusal that writes neither calibration nor report.
  - **Data & costs drawer boxes 2 and 3** (`static/js/lab-data.js`, `static/index.html`, `static/css/lab.css`): box 2, **Your costs (optional)**, drops IBKR Activity Statement CSVs (`statements` purpose), has **Use all months** (off: even months fit, odd months held out; on: `holdout: none`), **Fit from statements**, **Remove calibration**, a pill (`calibrated` / `not calibrated`) and the stored summary (commission open/close, stop slippage in ticks, months fit and held out); the Costs chip is now a button reading `Costs: calibrated` / `Costs: not calibrated`. Box 3, **Check prices**, stays off with a plain reason until box 1 has a usable day and box 2 has a calibration, asks for the statements again, runs `validate` with progress and Cancel, and shows four pills (Tries priced, Credit buckets passing (held out), Stop error (held out) with n and pass/fail/no sample, Calibrated slippage with stress beta/gamma) and **Open full validation report** in a new tab, linked to `/api/lab/reports/{name}`. The drawer now owns the `fillcal` and `validate` jobs as well as the history jobs (progress, Cancel and outcome in the owning box); other Lab jobs stay noticed-only with `#labBusyWhy`. A status line under the boxes reads `/api/recording/status` and its button opens the gear menu's *Data recording* section. The deferred Task 16 CSS fix is folded in: `.lab-tn-table .help` is the tooltip anchor, not `.lab-tn .help`.
  - **Recent runs menu** (`static/js/lab.js`, `static/css/lab.css`, `sim/lab_jobs.py`): the header **Recent runs** button (`#labRunsBtn`) opens a menu of saved Replay and Tune runs from `GET /api/lab/runs`; each item shows its kind, strategy name, local time and a server-made `headline` (`net ±X · N days` for a replay; `best tuned ±X · N variants` from the tuned span or ranking seed for a tune). Choosing one reads `GET /api/lab/runs/{id}`, opens its page and calls `LabReplay.showRun` / `LabTune.showRun`, repainting the saved result and the draft-changed banner when the selected draft's rules differ. The menu lists only `replay` and `tune`, never starts a run or changes a draft, never lists uploads or statements, closes on outside click or Escape, and renders server text with `textContent`.
  - **Final-review fix wave:** a child draft is refused as a stand-alone Monte Carlo root too: the Monte Carlo page disables Run with the same kind of reason and parent hint as Replay and Tune (and says so on Run's "?" tooltip), the `tune` job refuses a child root for replay and Monte Carlo in the tune CLI's words, and `/api/sim/run` refuses an inline child root (400) while the legacy by-name path is unchanged. A statement upload with no parsed SPXW option spread trades is refused with a plain message before a fit or check. Cancel on `fillcal`/`validate` leaves an already stored calibration and any earlier report unchanged (the compute step in flight finishes first; the drawer messages and cancel tooltips say so). Also: the promote dialog disables overwrite with the reason when the clashing live strategy is armed, posts to the draft the dialog was opened for, `POST /api/lab/drafts/new` refuses an existing name (409), and non-string `name`/`live_name`/`new_name`/`on_clash` and malformed inline strategy/children return 400 instead of 500. Tests cover both tune evaluations, the inline API guard, wrong-type statement refusal, cancel during fit and validation, the draft route input types, the promote dialog and the Monte Carlo child-draft Run-off state.
  - **User guide (local):** `reports/output/piece1_user_guide.html` was rebuilt with the Strategy Lab sections (workbench and drafts, Monte Carlo, Replay, Tune and the hold-out guard, Data & costs drawer, Recent runs, promote dialog) and the new Lab screenshots, replacing the old Simulation-tab section; the guide is gitignored and outside the commit.
  - **Help and docs:** every Lab control has a "?" tooltip: added the missing ones for the Monte Carlo Data source select, the copy-from-live select, the page tabs, the rules drawer Close, the rule panel Done, the promote and delete dialog buttons and the promote clash choices/new-name input (the shared RuleEditor form keeps its own inline help); the plan's plain buttons Run, Cancel, Clear and Export (`simRun`, `simCancel`, `simClear`, `simExport`) stay allowlisted. `tests/e2e/test_lab_shell_playwright.py::test_every_lab_control_has_help` scans the rendered DOM of `#labTab` and the drawer — hidden pages, a reloaded tune result's Apply buttons, the Try controls and the promote clash dialog. README's Simulation section is now **Strategy Lab** (workbench, promote, Replay, Tune, hold-out guard, Data & costs drawer, Recent runs; the Monte Carlo page and its screenshots stay), stale Lab statements and the module table are corrected, and the command-line sections note that the UI calls the same `replay`, `tune`, `fillcal` and `validate` code. Global Constraints numbers checked in code and unchanged: hold-out 25% of replayed days (`sim/holdout.py` `HOLDOUT_FRACTION = 0.25`), 40-day minimum (`MIN_DAYS = 40`) and 60-run maximum per tune (`sim/tune_spec.py` `MAX_RUNS = 60`, mirrored in `static/js/lab-tune.js`); no deviation.
- **Tests:** `tests/test_tune_spec.py`, `tests/test_lab_tune_job.py`, `tests/test_lab_store.py` and `tests/test_lab_routes_drafts.py` (variant builder and 60 cap, tune job on replay and Monte Carlo with hold-out and cancel, promote check branches and the 409 without acknowledgement), `tests/e2e/test_lab_tune_playwright.py` (Try values, run count and cap, held-out columns and best mark, curve view, Apply to draft, family notice, promote warning with acknowledgement, unchecked label, refused tune, Monte Carlo table), `tests/test_lab_costs_jobs.py` and `tests/e2e/test_lab_costs_playwright.py` (fillcal and validate jobs, transient statements, calibration removal, report route, drawer boxes 2 and 3, recording line), `tests/e2e/test_lab_data_playwright.py` and `tests/test_lab_jobs.py` (drawer jobs, recent runs headline), and `tests/e2e/test_lab_shell_playwright.py` (Recent runs menu and reload, `test_every_lab_control_has_help`). Scoped run: `tests/e2e/test_lab_*_playwright.py tests/test_ui_tokens.py tests/test_lab_store.py tests/test_lab_routes_drafts.py tests/test_lab_jobs.py -q` — 134 passed, 25 warnings in 352.94s. The full suite was not run.

## Session: December 13, 2026 - Replay page

- **What changed:** the Strategy Lab has its **Replay** page (`static/js/lab-replay.js`, page id `replay`, next to Monte Carlo). It replays the **selected draft** through the real days in the price store with the `replay` job kind and shows the run for the whole range, the tuned span and the held-out span. It is the first page that consumes the replay job; the one backend change is the child refusal described below.
  - **A child draft is not replayed on its own** (found in review). A child's entries depend on its parent, so `sim/replay.py` and `sim/tune.py` refuse a child named on its own; the Lab's picker lists child drafts, and the page and the job used to run one as a stand-alone root and show confident numbers for it (60 of 60 days traded in the probe, with no warning that mentioned a parent). The job now refuses it like its other pre-checks and in the command line's own words (`strategy 'MyChild' is a child of 'MyStrategy'; replay its parent, which runs the whole family`): it ends `error` with that message, one WARNING line and no traceback, before any compute, with With children on or off, and a refused job saves no run. The page turns Run off with the same reason and a hint to select or create the parent (top left), and the "?" on Run says so. The parent is replayed with its children as before.
  - **The form:** From and To start as the store's first and last day (read through `LabData.onData`, so the page never reads `/api/lab/data` itself, and a date the user typed is kept when the status is read again); **Run** and **Cancel**; **With children** (shown only when the draft has children); and, under Run settings, **Use all days for ranking**, which turns the hold-out off. Run stays off, with the reason written under it, while there is no draft, the draft is a child (see above), there is no usable history, the status cannot be read, or From is after To. A run sends `{strategy, children, with_children, price_source: "auto", holdout, from?, to?}`, and **`children` is an empty list when With children is off**, so the saved run's `strategy_hash` covers exactly what was replayed (this closes the note in the "Hold-out split and the replay job" entry; `with_children` is sent too, for the promote check).
  - **The result:** a banner above every number lists the engine's caveat and warnings, and, while a hold-out is active, the guard's own caveat (the hold-out reduces over-tuning and does not remove it; the text belongs to the page, not the payload). **The banner cannot be dismissed:** it holds no control, no listener, and the page script assigns its `hidden` property in exactly one place (a test reads the source and counts). Under it: the price-source mix (days and bars from the model against recorded chains), the hold-out notice (`holdout.notice`, or a line saying nothing is held out when the box is ticked), seven tiles (net, win rate, max drawdown, stops, worst day, CVaR 5%, days traded), the tuned, held-out and all-days spans side by side (only when a hold-out is active), the equity curve, results by year and by VIX1D level, and the day table. The page keys off `holdout.active` and `holdout.notice`, never `holdout.fraction` (which still reads 0.25 when there were too few days to hold any out). Skipped days stay in the table with their reason in words and their price source; held-out rows are tinted.
  - **The equity curve** (Plotly, the running total of the day table's net) shades the held-out span from the end of the tuned span and labels it "Held out", with a legend line under the chart. Every color comes from `themeColors()`; the chart is drawn again on a theme change and when its box is resized or first shown (a result that arrives while another page is open is drawn when its page is shown).
  - **Download CSV** builds the file in the browser (a blob, nothing goes to the server): one row per day in the engine's own column order plus a `span` column (`tuned`, `held_out`, `all` when the hold-out is off, empty for a skipped day); a cell that starts with `=`, `+`, `@`, tab or carriage return gets a leading apostrophe so a spreadsheet never reads it as a formula.
  - **Runs in flight and old runs:** a replay already running when the page opens (a reload in the middle of it, or a run started from another window) is found through `GET /api/lab/jobs/active` and followed with its progress bar and Cancel. A cancelled or failed run shows its status and leaves the earlier numbers on screen. `StrategyLab.markRun` records the draft hash a run used, taken at the moment Run was clicked, so editing the draft afterwards shows the shared "Draft changed since this run" banner; a recovered run is compared with the draft by its saved rules. `LabReplay.showRun(record)` shows a saved run (`GET /api/lab/runs/{id}`) as if it had just finished, for the Recent runs menu.
  - **One job follower for the Lab** (`static/js/lab-jobs.js`, global `LabJobs`: `api`, `start`, `active`, `follow`, `toast`, `detailText`). The polling every 600 ms, the lost-contact rule (three failed reads or a 404) and Cancel exist once there, and both `lab-data.js` and `lab-replay.js` use them (`lab.js` still has its own draft calls and toast). A refused start reads in plain words ("A replay job is already running. The Lab runs one heavy job at a time: wait for it to finish, or cancel it, then try again.").
  - **The Data drawer follows history jobs only.** It used to open for, show a Cancel for and end with a toast any running job; now it does that for `history_fetch` and `history_import` alone. A running replay never opens the drawer and cannot be cancelled from it. While another Lab job holds the slot, Fetch and Import are off and a line in the drawer says so (`#labBusyWhy`), and they come back by themselves when it ends. `LabData.refreshChips()` resolves with the status payload (null when it cannot be read) and `LabData.onData(cb)` calls back now and after every later read.
- **Tests:** `tests/e2e/test_lab_replay_playwright.py` (28 browser tests on an invented 60-day store from 2031 in a temp store, run serially with the model-priced days: the page and its prefilled range, a run that shows the tiles, banner and day table against the job's own result, the banner that cannot be dismissed (clicks, the Escape key, a recorded hide) and its source check, the held-out span shaded and labeled, the guard off, the too-few-days notice, the CSV with one row per day, skipped days with their reasons, children off sending an empty list, the toggle hidden without children, Run off with reasons, a child draft not replayed on its own (Run off with the reason and nothing sent, the parent runs again), From after To, a typed date kept across a status refresh, a store status that cannot be read, Cancel, a run found again after a reload, a run found running that then finishes (its saved rules the same as the draft's, different, or unreadable: only the first counts as current), a second job refused in plain words, the server's refusal shown, stale after an edit, server text shown as text, a "?" on every control, chart colors from the tokens in both themes). `tests/e2e/test_lab_data_playwright.py` (22 tests, four more): a job that is not a history job leaves the drawer alone (two kinds), a running replay is not cancelled from the drawer, `refreshChips()` resolves with the payload. `tests/e2e/hermetic_server.py` takes `extra_env`, and `tests/e2e/lab_test_server.py` registers held `history_import` and `replay` runners (params `e2e_hold`) next to `e2e_hold`. Scoped runs: the replay, data and shell e2e files and `tests/test_ui_tokens.py`, then the rule editor and sim UI e2e files and eight theme e2e tests. The full suite was not run.

## Session: December 13, 2026 - Data & costs drawer, box 1

- **What changed:** the Strategy Lab has its **Data & costs** drawer with box 1 (price history) built, and the Data chip in the Lab header is wired to it. It is the first Lab page that uses the upload, data-status and history-job backend; no backend code changed.
  - **The Data chip** (`labChipData`, now a button) reads `GET /api/lab/data`: green `Data: N days` when there are usable days, amber `Data: no usable days` or `Data: none` when there are none, red `Data: unavailable` when the status cannot be read. It uses the shared `.chip` tone classes (`up`, `accent`, `down`), so there is no new color. Clicking it opens the drawer, which reads the status again. The Costs chip is still the placeholder (box 2 is next).
  - **The drawer** (`static/js/lab-data.js`, global `LabData` with `open()`, `close()`, `refreshChips()` and `onShow()`; markup in `index.html`, styles in `lab.css`) slides in from the right over a dimmed Lab (z-index map: rule panel 450, tooltips 460, scrim 470, drawer 480, modal backdrop 500, toast 600). It is a modal dialog: Escape, Close or a click on the dimmed page close it, Tab stays inside it and focus goes back to the chip. Three boxes are stacked; only box 1 exists, and boxes 2 and 3 are hidden empty containers with no text (`data-box="2"` and `"3"` in the markup) for the costs and price-check boxes.
  - **Box 1, Price history:** the status line (`N usable days from first to last, K excluded`) with an expandable list of the excluded days and the reason in words (`only 100 of 390 SPX bars`, `no VIX1D prices`, `no SPX prices at all`); **Fetch from IB** with an optional first day (off, with the reason written under it, while IB is not connected, another job is running, or the store is empty and no first day is chosen); **Import CSV** with a drop zone and file picker (`.csv` only), a series select (SPX or VIX1D) and a times select (bar open, the default, or bar close). An import ends with `N bars added, N duplicates, N dropped` or the refusal text (for example the missing-column message, which names the file). Every control has a "?" tooltip, anchored to its row so the scrolling drawer never clips it.
  - **Jobs:** the box follows one job at a time by polling `GET /api/lab/jobs/{id}` every 600 ms (progress bar, message, Cancel). When it ends it reads the result and the store's new numbers first, then shows the outcome, so the status line, the chip and the outcome change together; a job that ends while the drawer is closed ends with a toast. The page has no handler for the `lab_progress` WebSocket message, so polling is the only path.
  - **Opening by itself:** the first time a browser tab opens the Lab with no usable history, once per tab session (`sessionStorage` key `spx0dte.labDataSeen`, an in-memory flag when storage is blocked), so closing the drawer is final until the chip is clicked; and once on a job that was already running when the Lab was shown (a reload in the middle of a fetch, or a job started from another window), found through `GET /api/lab/jobs/active`.
- **Tests:** `tests/e2e/test_lab_data_playwright.py` (18 browser tests on invented 2099 data in a temp store: the first-run open and that it does not come back, the chip's open, Escape and click-away, Tab kept inside the drawer, green with the day count, the coverage list and reasons, a two-step CSV import ending in a green chip, a bad file's message, a refused upload that keeps the chosen files, drag and drop, Fetch off with its reason (and, with IB reported as connected, the first-day prompt and the job's own refusal), a running job recovered after a reload or when the Lab is opened later, cancelled, and ended with a toast, boxes 2 and 3 empty, a "?" on every control, both themes). `tests/e2e/hermetic_server.py` now always gives the child a temp `HISTORY_DIR` and `LAB_RUNS_DIR` (optionally one the test fills) and can start another entry module; `tests/e2e/lab_test_server.py` is that module and registers the test-only job kind `e2e_hold` (reports 40% and waits for Cancel), because with IB down no real history job stays running long enough to test a reload. The Lab shell, rule editor and sim UI e2e files set the `spx0dte.labDataSeen` flag so the empty store does not open the drawer over their pages.

## Session: December 13, 2026 - Hold-out split and the replay job

- **What changed:** the Strategy Lab backend can replay a strategy through the real days in the history store and report the run twice over: for the first 75% of the days (the **tuned span**) and for the last 25% (the **held-out span**), next to the whole run. A rule that only fits the days it was tuned on shows up as a gap between the two. No Lab page consumes it yet.
  - **The split** (`sim/holdout.py`, pure functions over a replay day frame): `split_days(dates, fraction=0.25, min_days=40)` sorts the days and holds out the last `ceil(n * fraction)` of them (the product is rounded to 9 places first, so 100 days at 0.07 hold out 7, not 8). Below `min_days` it returns every day as tuned, none held out and the notice "Too few days to hold any out (n < 40): all days are used and results are not held out." A split always keeps at least one tuned day, so its effective minimum is 2 days whatever `min_days` says, and `fraction` must be strictly between 0 and 1. `summarize_span(days, dates, by_strategy)` is `replay.summarize` over the rows of those dates (a family's detail frame is cut the same way, so stops still count every member; no rows give the empty summary), and `replayed_dates(days)` lists the days to split.
  - **Which days count.** The split runs over the days the replay actually ran: the rows with no `skip_reason`. A day the strategy's own schedule skips (`run_days`, `half_day`, `fomc`, `nfp`) or the data excludes stays in the day table with its reason but is in neither span and does not count toward the 40-day minimum, so a Monday-only strategy holds out its last Mondays, not its last calendar days (and over 60 sessions it has 12 days to split, which is too few). A replayed day with no entry counts: the rules were tested on it.
  - **The `replay` job kind** (`sim/lab_jobs.py`): params `{strategy, children, from?, to?, price_source, with_children, holdout}`. `from` and `to` default to the store's first and last day, `price_source` to `auto`, `with_children` and `holdout` to true, and a null option means its default. `with_children: false` ignores the `children` list entirely, even a malformed one. `price_source` reaches `replay.run_replay` as it is, so the replay CLI's rules apply unchanged: `auto` uses recorded chains on a day at least 80% covered by snapshots and `recorded` on any day with a snapshot; the model prices every other day and fills a recorded day's missing strikes and bars. The result is `{summary_all, summary_tuned, summary_held_out, holdout: {active, fraction, tuned_dates, held_out_dates, notice}, days, warnings, caveats, price_sources}`: `days` is one row per session in the range in `replay.DAY_COLUMNS` order (a skipped day with its reason), `warnings` and `caveats` are the engine's own and are in every result whatever `holdout` says, `price_sources` is `{days: {model, recorded}, bars: {model, recorded}}`, and `summary_all.total` is the tuned total plus the held-out total. With `holdout: false` nothing is held out: `holdout.active` is false with fraction 0, `summary_tuned` equals `summary_all` and `summary_held_out` is the empty summary. Fewer than 40 replayed days gives the same with the notice set and fraction 0.25 (the guard was asked for).
  - **Refusals, not errors:** a bad parameter (a strategy that is not an object or lacks a field, a bad date, `from` after `to`, an unknown `price_source`, a flag that is not true or false, a child of another parent, a child named on its own: replay its parent) and a strategy the simulator cannot replay (`bear_call`, a trend or ATM IV gate) end the job `error` with a plain message, one WARNING line and no traceback, before any compute. A store with no day in the range is refused with "No price history for that range. Open Data & costs (top right) and fetch or import SPX and VIX1D history first."; a store that has days elsewhere names the span it has.
  - **Progress and Cancel:** after "Loading days from the history store" the engine's chunk messages arrive as "Replaying days: chunk i/n". `run_replay` has no cancel hook, so the progress callback raises a private exception once Cancel was requested. It unwinds the replay (a process pool is terminated and joined in `run_replay`'s `finally`) and the job ends `cancelled` with the shared slot free, nothing saved and no traceback. A cancel takes effect between day chunks (`replay.CHUNK_DAYS`, 20 days; the chunk in flight finishes on the serial path), and loading the day bars before the first chunk cannot be interrupted. The replay runs on the job's worker thread, never on the event loop.
  - **For the next steps:** a run's `strategy_hash` covers `params.children` even when `with_children` was false, so the Replay page should send an empty `children` list with the toggle off (or the promote check should read `params.with_children`), or a run that left the children out will pass for one that replayed them. Replay with the default worker count starts a process pool per job, as the CLI does.
- **Tests:** `tests/test_holdout.py` (the 75/25 split of 100 days, 39 days giving the notice, exactly 40 days, zero and one day, the ceiling and the float-noise guard, unsorted and repeated input, bad fractions, `summarize_span` against `replay.summarize` on a slice, a family frame and empty spans, `replayed_dates` leaving out every skip reason) and `tests/test_lab_replay_job.py` (an invented 60-day store of made-up bars: the spans partition the days and their totals add up, the saved run and its `holdout_active`, no days and an uncovered range, a Monday-only strategy, excluded days, below the minimum, the guard off, null options, children on and off, `price_source` reaching the replay, the tunables read at call time, every bad-parameter refusal, a child named on its own refused in the command line's words with nothing saved, progress from 0 to 1, Cancel before and during a run on the serial path and on a process pool, and the job routes over HTTP). The scoped set (`test_holdout`, `test_lab_replay_job`, `test_sim_replay`, `test_sim_replay_validate`, `test_lab_jobs`, `test_lab_data_jobs`, `test_lab_routes_jobs`) passes. The full suite was not run.

## Session: December 13, 2026 - Lab uploads, data status and history jobs

- **What changed:** the Strategy Lab backend can take files, report what data it has and run the two history jobs. No Lab page consumes these yet.
  - **Uploads** (`web/uploads.py`, `POST /api/lab/uploads`): multipart `files` plus `purpose` (`history` or `statements`); returns `{upload_id, files: [{name, bytes}]}`. Each file keeps only its basename with every character outside `[A-Za-z0-9._-]` replaced, behind a random prefix. It must be a non-empty text `.csv` of at most 25 MB (copied in chunks and aborted at the limit; 413 for size, 400 for the other refusals; a refused request leaves nothing behind). A request carries at most 20 files (400) and the uploads no job has used yet hold at most 200 MB together (413, checked as each file streams in; a request that does not fit is refused whole), so a stray client cannot fill the disk. Files wait in a `tempfile` directory named by an opaque id for 30 minutes (purged lazily on each new upload and on the Lab data and job calls, and by one daemon timer set for the oldest pending upload, so an abandoned upload does not stay on disk until the process exits) or until a job takes them: they move into the job's own temp directory, which the runner removes however the job ends, so a statement is never kept. Nothing from an upload (name, content, id) is logged beyond counts. `python-multipart` joined `requirements.txt`: FastAPI refuses to declare a form-upload route without it, so an existing install must run `pip install -r requirements.txt` once or the server will not start.
  - **Data status** (`GET /api/lab/data`): `{history: {days, usable, missing, first, last, excluded: [{date, reason}]}, calibration: {present: false}, ib_connected}` from `history.coverage()` read at call time. `calibration.present` stays false until the Costs box exists.
  - **Job kinds** on the Task 9 runner. `history_import` (`{upload_id, series: SPX|VIX1D, label: open|close}`) checks its parameters before it touches the upload and the header of every file before writing anything, holds the store lock once for the whole upload (a busy store is refused before the first file, and the upload stays for a retry), runs `history.import_frame` per file and returns the summed `{added, dupes, dropped}`; a bad file names itself and says how many earlier files were already imported, and a Cancel reports how many went in. `history_fetch` (`{since?, until?}`) is refused with "IB is not connected, so history cannot be fetched" when IB is down, otherwise runs `history_fetch.refresh` on the app's event loop, polls Cancel, reports its elapsed time about once a second (a bar that creeps toward 0.9: it says the fetch is alive, not how much is done), and waits for the fetch to release the store lock before it reports `cancelled` (so an import started right after is not refused; a fetch the busy loop never got to start has nothing to wait for). IB error 162 or 10197 ends the job `error` with what was added before it stopped. A store held by another writer is the job error "the history store is being updated, try again in a minute".
  - **History requests are paced.** The one-shot `req_historical_bars` never took the request pacer, so a long fetch could queue ahead of an order on the shared connection. `IBClient.req_historical_bars_paced` (the `subscribe_tick_paced` pattern) takes a pacer token first, and `history_fetch` uses it, which also covers the recorder's after-close refresh. The dashboard's own bars for the fixed underlyings keep the unpaced call, and a test pins which client methods may touch the pacer (orders, cancels and account traffic are not among them).
  - **The fetch does not hold up the event loop.** A merge reads and rewrites a whole year file (about a tenth of a second on a store of a few hundred sessions, and the next read parses the file again), and the first version ran it on the loop that also acks orders: a mock-IB fetch stalled the loop for up to half a second. `history_fetch.refresh` now runs every merge and coverage read in a worker thread (`asyncio.to_thread`). It still holds the store lock for the whole run, so the merges use the new `history.import_frame_locked` (the same checks and merge, no lock: a worker thread has its own lock key and would be refused), and a cancel waits for the merge in flight before it ends the refresh, so the lock is never released under a running writer. This replaces the December 12 note that `refresh` calls `import_frame` in its own task; the public `import_frame` and `import_csvs` still take the lock, and the recorder's after-close refresh gets the same behavior.
  - **How a job ends** (`sim/lab_jobs.py`): a runner that raises while Cancel was requested ends `cancelled`, not `error` (cancelling a future makes `.result()` raise); a runner that returns anything but an object ends `error` ("runner returned no result"); a BaseException leaving the worker no longer leaves the job `running`; the terminal state is set last, after the temp directory is removed and the shared slot is released, so seeing `done` means the next job can start at once, and a done run is already on disk. `GET /jobs/{id}/result` answers 409 `job failed: <message>`, `job cancelled` or `job not finished`. A refusal the user can act on (IB down, a bad date, a busy store, a bad file) logs one WARNING line without a traceback. For a job that read an uploaded file, an unexpected error reaches the client as fixed text plus the exception type (`history import failed (OSError)`), never its message, which can hold the server's temp path. A worker thread that cannot start ends the job `error` after the same cleanup, with the message set before the state.
- **Tests:** `tests/test_lab_uploads.py` (name sanitizing, type, empty, binary and size refusals, streaming abort at the limit, the 30-minute store, use-once and purpose checks, the upload route, nothing from an upload in the log, the upload gone after a job succeeds or fails) and `tests/test_lab_data_jobs.py` (import counts and label handling, header pre-check, per-file errors, cancel between files, the fetch refused when IB is down, run on the app loop, paced, cancelled with the store lock released, IB refusal as the job error, the data endpoint with its excluded days). Added to `tests/test_lab_jobs.py` and `tests/test_lab_routes_jobs.py` (job-ending rules and result messages), `tests/test_ib_client.py` and `tests/test_mock_ib_client.py` (paced history request, the pacer-user pin) and `tests/test_sim_history_fetch.py` (each fetch request waits on the pacer). The full suite was not run.
- **Review fixes (same day):** `tests/test_sim_history_fetch.py` and `tests/test_lab_data_jobs.py` hold a ticker on the same loop while a deliberately slow merge runs (no stall over 0.1 s), check that the store stays locked to a second writer during the merge and is released after, that a cancel waits for the merge in flight, and that the coverage reads leave the loop too; `tests/test_history_lock.py` covers `import_frame_locked`. `tests/test_lab_uploads.py` covers the purge timer (a short TTL removes an abandoned upload with no further call; one timer at a time, re-armed for the next expiry), the 20-file and 200 MB caps, the exclusive create, Windows device names and a leading dot in names, and the fixed client message. `tests/test_lab_data_jobs.py` also covers a cancel before the fetch coroutine starts, the one lock over all import files, the upload kept after a bad parameter or a busy store, the imported-file counts on cancel and on a lost store, the elapsed-time progress and the quiet logging of refusals; `tests/test_lab_jobs.py` covers the failed thread start.

## Session: December 12, 2026 - Lab job runner and persisted runs

- **What changed:** the Strategy Lab has a general heavy-job runner (`sim/lab_jobs.py`) sharing the Monte Carlo's single slot. A kind registers a `runner(params, ctx)`; jobs run on a daemon thread with `JobContext(progress, cancelled, state, ib, loop, tmpdir)`, report progress to the browser as `lab_progress` (the same loop bridge as `sim_progress`), support Cancel, and always remove their temp directory and release the slot in a `finally`. `jobs.claim_slot` gained an optional `label` (default text unchanged), so the busy refusal names the running kind: "a replay job is already running", "a simulation job is already running".
- **Persisted runs:** only `done` jobs are written, to `resources.LAB_RUNS_DIR` (`reports/output/lab/`, gitignored; `LAB_RUNS_DIR` env override) as `{run_id, kind, created, params, strategy_hash, holdout_active, result}`. Params are scrubbed of `upload_id` and of any path inside the job's temp directory, and numpy/pandas scalars (and NaN) become plain JSON. `strategy_hash` is `lab_store.rules_hash` over the run's strategy and children; `holdout_active` comes from `result["holdout"]["active"]`. The directory keeps the newest 50 runs by their `created` field.
- **Routes** on the existing `/api/lab` router: `POST /jobs` (400 unknown kind or non-object params, 409 busy), `GET /jobs/active` (page-reload recovery; `null` when idle), `GET /jobs/{id}`, `GET /jobs/{id}/result` (409 until finished), `POST /jobs/{id}/cancel`, `GET /runs` (a `{runs: [...]}` summary list, newest first; no uploads or statement data), `GET /runs/{id}`. Run ids are restricted to `^[A-Za-z0-9_-]{1,64}$`, so no path traversal. No Lab page consumes these yet; later steps register the history, replay, tune and costs kinds.
- **Tests:** `tests/test_lab_jobs.py` (busy in both directions and the message, cancel/error states release the slot and are not persisted, 50-run pruning by `created`, upload and temp-path scrubbing, run-id safety, the `lab_progress` payload) and `tests/test_lab_routes_jobs.py` (400/409 over HTTP, active-job recovery, runs list/reload). `tests/test_sim_jobs.py` and `tests/test_sim_api.py` stay green. The full suite was not run.

## Session: December 12, 2026 - History store lock

- **What changed:** writes to the gitignored history store now serialize across processes through an advisory lock (`sim/history_lock.py`). `<store>/.history.lock` is created with `O_EXCL` and holds `{pid, owner, ts}` (plus the host and an ownership token); it is re-entrant for the same owner (thread, resolved root and running asyncio task, so `history_fetch.refresh` can call `history.import_frame`, while a second task on the same event loop or a nested call for a different root is refused), is taken over when older than `stale_after_s` (2 h) with a remove/recreate that retries one lost race and never deletes a fresh lock (a corrupt file counts as fresh until its mtime is old), retries a transient unlink on exit, and is removed on exit including on exceptions. `history.import_frame`, `history.import_csvs` and `history_fetch.refresh` take it; the CLI `import` and `refresh` report contention instead of a traceback. The capture's after-close step takes the lock before claiming the day and releases it after the refresh, before the read-only pricing-library rebuild: if another process is writing the store it logs that and leaves `.after-close-YYYYMMDD` unclaimed so a later start retries, while a refresh that fails or that IB refuses still claims and still rebuilds.
- **Tests:** `tests/test_history_lock.py` (fresh lock refused, stale takeover, corrupt-lock mtime rule, no deletion of a lock that became fresh, one retry on a lost race, re-entrancy in one thread and across sync code inside a coroutine, a second task on one event loop refused, a nested different root refused, release on exceptions and after a transient unlink failure, the default root follows `history.HISTORY_DIR`, `import_frame`/`import_csvs`/`refresh` refuse a locked store, the real `refresh` path re-entering a held lock, and the after-close marker left unclaimed).

## Session: December 12, 2026 - Strategies tab is the live desk

- **What changed:** the Strategies tab no longer edits rules. It keeps the list, Arm, Disarm, Del, kill switch, scanner and Place, and shows a read-only rules summary (`RuleEditor.summaryHtml`, same renderer as the Lab rules column) with an **Edit in Lab** button (with "?" tooltip) that calls `StrategyLab.editCopyOf` (a disarmed draft copy; the live strategy is untouched). Removed: the embedded editor mount, the "+ New Strategy" button, Save, Validate, the validation modal and its CSS, and the `_ruleEditor` instance (no RuleEditor lives outside the Lab now). Server `strategy_save` / `strategy_delete` / arm / disarm handlers are unchanged. Delete on the live desk still has no confirmation (it never had one).
- **Tests:** `tests/e2e/test_lab_shell_playwright.py` (`test_strategies_tab_has_no_editor`, `test_edit_in_lab_opens_a_disarmed_copy`, `test_delete_and_arm_still_work`); `tests/e2e/test_rule_editor_playwright.py` now drives the Lab's "Edit all rules" panel.

## Session: December 12, 2026 - Monte Carlo page runs the draft

- **What changed:** the simulator moved into the Lab as the `mc` page (`static/js/lab-mc.js`, registered through `StrategyLab.registerPage`; the report renderer stays in `static/js/sim-tab.js`, one copy). The strategy and mode selectors are gone: Run posts `/api/sim/run` with the selected draft's `strategy` and `children` (`mode: "family"` only when the new "With children" toggle is on and the draft has children). The old form fields sit in a collapsible "Run settings" block, unchanged. `StrategyLab.markRun(pageId, hash)` and `isStale(pageId)` record the draft hash a run used; when the draft changes afterward a banner says the numbers are from the earlier version and the old numbers stay visible until the next run.
- **Tests:** `tests/e2e/test_sim_ui_playwright.py` (opens the Lab and Run settings; `test_run_uses_draft_not_live` asserts the POST body carries the draft's stop, `test_edit_marks_results_stale`).

## Session: December 12, 2026 - Strategy Lab shell

- **What changed:** the Simulation tab is now the **Strategy Lab** tab (`data-tab="lab"`, panel `labTab`; a stored or bookmarked `sim` opens it, and `set_tab:sim` stays a server alias of `set_tab:lab`). The shell (`static/js/lab.js`, `static/css/lab.css`) has a draft picker (children nested under their parent), New, Copy from live, Delete (in-page confirmation), Promote to live (modal with overwrite or rename on a name clash; promoted strategies always arrive disarmed), neutral placeholder Data and Costs chips, and a rules column with a compact read-only summary (`RuleEditor.summaryHtml`) plus "Edit all rules..." which mounts the shared `RuleEditor` on the draft and saves every edit to `/api/lab/drafts`. Below about 1100px the column becomes a drawer. The global `StrategyLab` exposes `registerPage`, `getDraft`, `onDraftChange`, `openDraft` and `editCopyOf` for the pages added in later steps; the existing Monte Carlo controls stay inside the tab until then.
- **Tests:** `tests/e2e/test_lab_shell_playwright.py`. The hermetic e2e servers now redirect `STRATEGIES_PATH` and `LAB_DRAFTS_PATH` (env overrides in `strategy/store.py` and `resources.py`) to a temp dir, so e2e runs no longer touch `config/strategies.json` or `config/lab_drafts.json`.

## Session: December 12, 2026 - Shared rule editor

- **What changed:** the strategy edit form moved out of `static/js/strategy-ui.js` into `static/js/rule-editor.js` as the global `RuleEditor` (`mount(container, strategy, {onChange, nameLocked}) -> {getStrategy, setStrategy, validate, destroy}`), so the Strategy Lab can edit draft rules with the same form. Pure refactor: the Strategies tab behaves as before and keeps its element ids. `rule-editor.js` loads before `strategy-ui.js`; tests in `tests/e2e/test_rule_editor_playwright.py`.

## Session: December 12, 2026 - Replay real days (piece 1)

- **What changed:** strategies can now be replayed minute by minute through real days, on the Monte Carlo's engine with one path per day (README "Replay real days").
  - **History store** (`sim/history.py`): one 1-minute CSV per series (SPX, VIX1D, optional VIX) and year in the gitignored `data/history/`, with `import`, `coverage` and `refresh` subcommands. `sim/history_fetch.py` refreshes it read-only from TWS over the recorder's connection (one `1 M` request per month with 3 or more missing sessions, `1 D` requests otherwise; IB error 162 or 10197 stops it). A day is excluded only for its data (more than 5% of SPX bars missing, or no VIX1D); half days, FOMC and NFP days are gated by each strategy's own schedule.
  - **Price sources** (`sim/historical_source.py`): `HistoricalModelSource`, the library smile anchored to the real 1-minute VIX1D with a fitted per-leg skew correction and selloff stress term; `RecordedChainSource`, sticky-strike repricing of recorded chain snapshots with the model as the fallback per strike and per bar.
  - **Fill calibration** (`sim/fillcal.py`, input from the new `tradelog/io/load_activity_statement.py`): fits the skew correction, stop slippage in ticks and commissions per leg from the user's own IBKR Activity Statement CSVs into the gitignored `data/history/fill_calibration.json` (version 3). It fits on even months by default, so odd months are out of sample. `fillcal.model_source` is the one construction path for the fit, the validation and replay.
  - **Replay** (`sim/replay.py`): `run` writes per-day rows, a summary (by year and VIX1D regime, worst days, stops, drawdown, CVaR) and meta with skip reasons and caveats to `reports/output/replay/`. Families run with each member gated on its own schedule; a child on its own is refused. `validate` (`sim/replay_report.py`) scores the replay pricing against the real fills in `reports/output/replay_validation.html`.
  - **Realism fields** (shared by the Monte Carlo and replay, `sim/config.py`): commissions per leg, stops filled at the mark that tripped them (a jump fills at the jumped mark) plus slippage (the calibrated median on replay, `stop_extra` on the Monte Carlo unless a run opts in) and capped at the width, the stop also checked at the bar's SPX low (replay), mid entry fills, expiry at the half-day close. The legacy values reproduce the old results bit for bit, except that a stop debit is now capped at the width (a legacy run whose trigger + `stop_extra` exceeds the width changes); results from before these defaults are not comparable with later runs.
  - **Recorder settings** (`market/record_settings.py`, gear menu → Data recording): record from the dashboard's login or a separate data-only login (`RECORD_CONNECTION`, `RECORD_IB_HOST`, `RECORD_IB_PORT`, `RECORD_IB_CLIENT_ID`), a status line that turns dark after 5 minutes without a record, and a daily Windows task for the standalone capture (weekdays 09:20 ET). After the close the recorder refreshes the history store for the day and rebuilds the pricing library, once per day across processes.
  - **Tuning on replay** (`sim/tune.py`): `"dataset": {"source": "replay", "from": ..., "to": ...}` runs the baseline and then every variant on the same days. `--seed`, `--seeds`, `--n-paths` and the path/pricer stress dials are refused. `results.csv` has `variant, total, y<YYYY>..., win_rate, max_dd, worst_day, stops, cvar5, days_traded, knobs`. The tuning skill has a "Replay vs Monte Carlo" section, and its stale stop-fill text is corrected.
- **Validation outcome (held-out months):** entry credits pass the bar: the pooled median credit error is near zero before and after 15:00, and most time-to-close x VIX1D buckets pass; the misses are high-VIX1D days, which the model prices too rich. Stops are the weak side: on model-priced days they are under-detected and late, and stop debits are underpriced after selloffs, so replay P&L is optimistic. Every run with a model-priced bar carries this caveat. The fix is real quotes (recorded chains for the days from now on, or vendor option history for past days); which one is an open decision.
- **Final review fixes:**
  - **Monte Carlo stop slippage:** `stop_slippage` defaults to `"auto"`: the calibrated median on replay, `stop_extra` on the Monte Carlo. The median is measured against the replay model's mid, so it mostly carries that model's stop-pricing error and no longer lands on every Monte Carlo stop. A run opts in with `"calibrated"` or ticks (`stress.stop_slippage` in a tuning spec). The Sim tab's *Stop slippage (pts)* is `stop_extra`, so it now does what its label says; its help states the real fill rule (the higher of trigger and mark, plus this, capped at the width).
  - **Replay tuning:** each distinct replay warning and caveat is printed once; a replay spec is refused (exit code 2, before any compute) when a variant sets a `volatility.*` knob or the strategy has an enabled VIX gate and a day in the window lacks 1-minute VIX, and when `--bar-size` or `--spot0` is given. A replay tune runs the parent without its children (`replay run` includes them).
  - **History holes:** the after-close step refreshes from 20 sessions back (`history_fetch.CATCH_UP_SESSIONS`, never before the store's first day), so a session a failed step missed heals. `coverage` and replay now list a session with no SPX bars at all as excluded (`spx bars 0/N`), and replay warns about it.
  - **Recorder:** `RECORD_IB_CLIENT_ID` equal to `IB_CLIENT_ID` or `CAPTURE_CLIENT_ID` on the dashboard's host and port is refused (400), and a colliding `.env` keeps the separate-login capture from starting (logged); the host may not contain spaces or control characters (a newline could write a second `.env` key); the client id fits 32 bits. A recorder whose IB client is not connected after the close does not claim the day's after-close step.
  - **Docs:** in `dashboard` mode the after-close step runs only if the scheduled standalone capture runs; `separate` mode on the dashboard's own endpoint shares its market-data lines (prefer `dashboard` there).
- **Regression baselines:** Task 0 of this piece re-pinned `tests/fixtures/sim_baseline_z.npz` and `sim_baseline_z_skew.npz` on this machine (ARM64, Python 3.14), so other platforms may see drift at about the 1e-7 relative level.
- **Known limitations** (README): the optimistic stops above; the Sim tab sets only `stop_extra` among the realism fields; the recorded source keeps the snapshot's half-spread after its sticky-strike reprice; the store has no 1-minute VIX, so VIX gates are off in replay (counted and warned).
- **FOMC dates:** `config/params.yaml` now lists the 2024-25 FOMC meetings, and both days of every 2026 meeting. This fixes the known `test_market_hours::TestIsFomcDay::test_known_fomc_date` failure listed in older entries below. It also changes the trade-log `run_on_fomc` compliance result of any 2024-25 trade made on those days, which the tool did not treat as FOMC days before.
- **Cleanups:** helpers used across modules are public: `history.years_present` (was `_years_present`) and `replay.vix1d_regime` (was `_regime`).
- **Data handling:** the history store, the fill calibration, the statements and every report built from them are local and gitignored. Tests use invented bars, chains, statements and strategies written to `tmp_path`; an autouse fixture keeps every test away from the developer's store and calibration.
- **Tests:** `tests/test_sim_tune.py` (3 new replay tests: baseline first on identical days, `--seeds` refused, dataset keys validated), plus `test_sim_replay.py`, `test_sim_replay_validate.py`, `test_sim_history.py`, `test_sim_history_fetch.py` and `test_sim_fillcal.py` for the renamed helpers. Known failure, unchanged: `test_runner_injects_overridden_strategy_without_touching_config_file` needs the local `config/strategies.json`. The full suite was not run.
- **Tests (final review fixes):** `test_sim_realism.py` (Monte Carlo default ignores a calibrated slippage, replay default uses it, explicit opt-in, the Sim tab's `stop_extra`), `test_sim_tune.py` (warnings echoed once, VIX refusals and exit code 2, `--bar-size` / `--spot0` refused, `stop_slippage` stress key), `test_sim_history.py` / `test_sim_replay.py` (a fully missing session is listed and excluded), `test_sim_history_fetch.py` (bounded catch-up; the after-close step refills a missed session), `test_record_settings.py` / `test_settings_api.py` (host characters, 32-bit client id, client-id collisions, the capture not starting), `test_capture_standalone.py` (no claim without a connection), and the Sim tab and settings e2e tests. `test_sim_jobs.py` and `test_sim_replay.py::test_skip_reasons_reported` changed with the new behaviour. Legacy Monte Carlo parity holds (`test_sim_regression.py`, `test_sim_price_source.py`). The full suite was not run.

## Session: November 18, 2026 - Intraday options flow (phase 5): levels replay tooling

- **What changed:** `market/levels_replay.py` is an offline CLI that replays recorded chain-library days through the same computation the live publisher runs (`compute_gex`, `positions_from_oi`, `build_dealer`, a fresh expected-move anchor and ATM IV history per day). It scores each level (zero gamma, call and put walls, gamma nodes, the open expected-move band) for touch, hold and break against a mirrored baseline at the same distance, and pairs the charm and vanna flow estimates with the SPX return over 15, 30 and 60 minutes by time-of-day bucket. Output is `summary.json` and `summary.md` in the gitignored `docs/experiments/`.
- **Tooling only:** no replay has been run for this entry, and no results are recorded here. The thresholds (touch 2 points, hold 5 points, 30-bar windows, 30-minute dedupe, 10 correlation samples) are the untested defaults in `config/tunables.md`. The signal thresholds that Phase 3 shipped as placeholders are still uncalibrated until a replay has been read.
- **Data handling:** the replay reads the local chain library and a bars CSV that the user supplies. Neither is tracked, and the tests use invented chains, bars and 2099 dates written to `tmp_path`.
- **Tests:** `tests/test_levels_replay.py` (outcome scoring, a replayed day with a dedupe check, the correlation sample floor, the CLI writing its files). `tests/test_sim_library.py` also passes, since the replay reuses its record reader. The full suite was not run. Not run: the `test_render_perf` e2e (`tests/e2e/test_render_perf_playwright.py`) and the full suite. Known pre-existing failures are listed in this file.

## Session: November 18, 2026 - Intraday options flow (phase 3): signals and chart markers

- **What changed:** `market/signals.py` (`SignalTracker`) is wired into the live loop. `PriceBarFeed` evaluates each closed minute once (zero gamma, nodes, expected move, flow surge and divergence, with the previous bars and the flow minutes), and `publish_chain` evaluates the publish-time rules (vanna shift, charm window). Records are kept per expiration (500 at most, cleared on an expiration change), sent in the price snapshot as `signals`, and streamed as `signal` messages (publish-time ones right after their `gex` message).
- **Session load never fires:** the bars loaded when the session starts (or after a reconnect) are history. The feed sets its last evaluated bar to the newest loaded closed minute, so only a minute that closes after the load can produce a signal.
- **Markers are off by default:** the Signals button (`spx-signal-markers`) puts the records on the candles, each on the latest bar at or before its minute. Records are kept while the markers are off. **All thresholds are placeholders** until the replay (Task 14) calibrates them; they are not validated values.
- **Null charm:** a null `charm.to_close_usd` does not use up the 14:00 window, so the charm signal can fire later (before 16:00) once the value appears.
- **Carry-over fixes:**
  - **A.** A failing hedge-flow pane no longer takes the price chart down: the pane is removed as far as it was built, the Flow button shows it off, and a later click tries again (e2e test).
  - **B.** The price-chart help now says the flow day total is on its own hidden scale, with its value in the Hedge flow 30m tooltip.
  - **C.** The RSI stretch comment is corrected: the panes are 3:1:1 (candles 60%); RSI shrinks from a quarter to a fifth when the flow pane is on (README).
  - **D.** The flow GEX tick loop skips a zero `flow_gex` (the GEX profile e2e fixture now carries one zero strike).
  - **E.** README and `config/tunables.md` document the thresholds as placeholders, the markers as off by default and the null-charm rule.
  - **F.** A node without a label is named by its strike as text (`95`, `95.5`), not a float (`95.0`).
  - **G.** The price-chart help had grown to about 5,700 characters and its tooltip was taller than a 1440x900 window (the theme e2e test caught it). It is now about 2,600 characters, and the tooltip scrolls on a short window.
- **Tests:** `tests/test_signals.py`, `tests/test_chain_publisher.py` and `tests/test_price_bars.py` (the loaded-session guard, the new-minute evaluation, the snapshot and the publish broadcast, with publisher failure isolation). The e2e tests cover the marker snapping, the Signals button and remembered state, a live signal marker, the flow-pane failure (A) and the zero flow-GEX tick (D).
- **Verification:** unit tests (`tests/test_price_bars.py`, `tests/test_chain_publisher.py`, `tests/test_signals.py`, `tests/test_ui_tokens.py`, `tests/test_bars_fallback.py`, `tests/test_charm_history.py`) pass. E2e was run with the local Edge shim (Playwright's Chromium is not installed here): `tests/e2e/test_price_chart_playwright.py` 36 passed, `tests/e2e/test_gex_profile_playwright.py` 26 passed, `tests/e2e/test_theme_playwright.py` 37 passed (full file). The full suite was not run.

## Session: November 18, 2026 - Intraday options flow (phase 2): flow tracker, hot strikes, flow GEX and the hedge-flow pane

- **What changed:** every streamed option trade is classified as a customer buy or sell (`market/flow.py`, `FlowTracker`): at or above the ask is a buy, at or below the bid a sell, inside the spread the side of the mid, and at the mid the tick rule against the previous print. The first sighting of a contract only sets its volume baseline, and a fresh stream that reports volume 0 is ignored until its first volume tick, so a day's volume is never counted as one trade. Outputs: `dealer.flow` (15 / 30 minute and day hedge pressure, the day's call and put delta, `classified_pct`, `coverage_start`, the coverage and the newest minute), per strike `call_buy`, `call_sell`, `put_buy`, `put_sell`, `call_net_delta_usd`, `put_net_delta_usd` and `flow_gex`, hot strikes (`vol_oi`, `hot`, `vol_15m`), and the per-minute series as `flow` in the price snapshot. The chain library records completed flow minutes only.
- **Dealer position model switch:** `DEALER_POSITION_MODEL` is `oi_assumed` (the default) or `flow_blend` (open interest less the day's net customer volume per strike). It is set in the gear menu or `.env`, not `params.yaml`; an unknown value falls back to `oi_assumed`. A failing flow blend keeps the open-interest positions and still publishes.
- **Failure isolation:** flow outputs are computed inside a guard. A failure is logged and the GEX publish goes out without flow, so the chain stream loop never sees the exception.
- **UI:** the GEX profile has a **Flow** view (customer net delta dollars per strike: calls right, puts left, filled when customers net bought, outlined when they net sold, coverage bracket, faint strikes outside coverage), **Ticks** (flow GEX at each streamed strike, Split and Net) and **Hot** (a gutter dot per hot strike, outlined when stale) switches. The price chart has a hedge-flow pane under RSI (**Flow** button) and the levels strip a **Flow 30m** badge, with a "Hedge flow 30m" row in the profile summary. Monthly mode has no flow: its Flow view draws Split and no flow element is drawn.
- **Known limits:** `reqMktData` is sampled, so several prints inside one stream cycle merge into one increment with one side; the sizes are exact, the side of a single print is approximate. Only the streamed strike pairs are classified, and their number follows the stream's share of `MARKET_DATA_LINES` (100 by default). Wing strikes from the poller add unsigned volume only, so they can be hot but never carry flow. Open interest is a start-of-day figure, and `coverage_start` says when tracking began on this server.
- **Not run:** the e2e files were run through the locally installed Microsoft Edge, not Playwright's own Chromium (not installed on the development machine; a scratch pytest plugin outside the repo sets `channel="msedge"`): `tests/e2e/test_gex_profile_playwright.py`, `test_price_chart_playwright.py`, `test_theme_playwright.py`, `test_dashboard_render_playwright.py`, `test_chain_table_playwright.py`, `test_order_quotes_playwright.py`, `test_positions_spreads_playwright.py` and `test_sim_ui_playwright.py` all pass. The one theme tooltip failure found in that run was fixed in Phase 3. That is a local run, not a CI run.
- **Known deviation:** the flow pane's day total is drawn on a hidden left price scale. A visible left scale made Lightweight Charts 5.2.1 throw "Value is null" while painting, so the day total is shown in the Hedge flow 30m summary tooltip rather than on an axis.
- **Fixed on the way:** `test_zoom_range_never_moves_the_wrong_way_when_already_past_a_limit` asserted the `offscreen` case of its sibling test, and failed with a KeyError. The assertion now sits in the sibling test, where the value is defined.
- **Tests:** `tests/e2e/test_gex_profile_playwright.py` (the Flow view and its tooltip counts, ticks and their switch, hot dots and their switch, monthly hiding, the monthly restore to 0DTE), `tests/e2e/test_price_chart_playwright.py` (the pane's series and appended minute, the Flow button, the Flow 30m badge; the RSI test now expects three panes) and `tests/test_ui_tokens.py`.

---

## Session: November 17, 2026 - Dealer gamma levels: zero gamma, nodes, voids and expected move (phase 1)

- **What changed:** the chain publisher builds a dealer gamma profile from the 0DTE quote book every cycle (`market/dealer_model.py`, `market/levels.py`, `market/atm.py`, `market/dealer_flows.py`, `market/dealer_payload.py`). The `gex` message gains a `dealer` block (zero gamma and regime, a +/-2% curve with hedge dollars, the top gamma nodes per side with their hedge flow, voids, the anchored expected-move band (also at the top level as em_high / em_low) and the session range used for em.used_pct, charm flow and vanna) and `state.latest_dealer` holds it.
- **Gamma flip is zero gamma:** `gamma_flip` (also the GF level and `chain_quotes.gamma_flip`) is now the sign change of the dealer gamma curve nearest spot, searched on spot +/- 5%. `gamma_flip` is `null` when the curve has no crossing in range. The old cumulative flip is used only when the profile cannot be computed (no time or no IV) and is sent as `gamma_flip_cumulative` for comparison. `gamma_flip_method` says which one applies. The monthly view reports zero gamma too (no `dealer` block).
- **Level history:** `em_high` / `em_low` (the anchored open band) and `node_r1` / `node_s1` (the nearest pin above and below) join the walls, zero gamma and max pain in `LEVEL_KEYS`.
- **UI (the browser side of this phase, Tasks 6 and 7):** the price chart's Zero Gamma line (`ZG`, from `gamma_flip`), `EM+` / `EM-` (the anchored band) and the nearest pin lines `R` / `S` are `PRICE_LEVELS` entries (the pins are tagged `R` / `S`, not `R1` / `S1`, because the profile's labels can belong to accel nodes), and stay off the profile's own layer. The badges show zero gamma, the regime, the expected move (`±` the open half-width; its tooltip gives the anchored band and `anchor_time`), charm to close and vanna (`static/js/badges.js`).
- **GEX profile (`static/js/gex-profile.js`):** the dealers' gamma curve as a 1 px line, scaled to the largest value on screen, behind a **Curve** button in the chart title (remembered as `spx-gex-curve`, on by default); gamma nodes as diamonds (a pin filled on the right at its call bar, an accel node hollow on the left at its put bar, labelled `R1`..`S3`); the voids as shaded bands; the expected move as brackets on the right edge (anchored band 3 px, live straddle band 2 px); five summary rows (gamma at spot, zero gamma distance, EM used, charm to close, vanna). Hovering a node strike adds a `Node` row and a `Hedge $ to here` row (`profile.hedge` interpolated at the strike). Monthly mode has no `dealer` block and draws none of the overlays. The overlays are repainted through the existing render jobs, so they repaint only while the Dashboard is shown.
- **Not run:** none of the Playwright tests were run under Playwright's own Chromium, which is not installed on the development machine. The e2e files `tests/e2e/test_gex_profile_playwright.py` (including the dealer-overlay tests and the `gexLevelsRange` pin), `test_price_chart_playwright.py`, `test_theme_playwright.py`, `test_dashboard_render_playwright.py`, `test_chain_table_playwright.py`, `test_order_quotes_playwright.py`, `test_positions_spreads_playwright.py` and `test_sim_ui_playwright.py` were run through the locally installed Microsoft Edge (a scratch pytest plugin outside the repo sets `channel="msedge"`), and they pass. The one theme tooltip failure found in that run was fixed in Phase 3. That is a local run, not a CI run.
- **Live check:** none in this change. The overlays were not compared with live data.
- **Not changed:** call and put wall semantics (pinned by `tests/test_gex_walls.py`). The UI now labels the zero gamma line ZG (see the UI bullet above).
- **Known limits, recorded for the calibration phase:** the dealer model is open interest based (`oi_assumed`) and IB's open interest normally updates once a day; a strike with no position is absent from the per-strike GEX, so a node or void next to a missing strike can be misjudged; the node and void thresholds are placeholders until the replay calibrates them.
- **Tests:** `tests/test_dealer_payload.py` (new) and the updated `tests/test_chain_publisher.py`, `tests/test_level_history.py`, `tests/test_chain_manager.py`; `tests/e2e/test_gex_profile_playwright.py` (overlay tests and the `gexLevelsRange` pin, not run, see Not run). The full suite was not run.

---

## Session: November 18, 2026 - GEX in dollars

- **What changed:** GEX was gamma x OI x 100 x spot x 1%, which is index units (shares-equivalent) the dealers trade per 1% move, so the dashboard's "M" and "B" were not dollars. It is now gamma x OI x 100 x spot x spot x 1% in `market/gex.py`: every call, put, net and total value is the old one times spot (about 6,800x, not 100x: the 100 multiplier was already in the formula, the 0.01 is the "per 1% move"). Displays carry a `$` (`+$1.23B`), and the Net GEX badge has a tooltip with the definition.
- **Unchanged:** call / put wall, gamma flip and the regime sign depend only on ordering and sign, so they do not move. The charm heatmap has its own units and was not touched. This matches the dollar GEX the November 17 CBOE cross-check already compared ("our value times spot").

## Session: November 18, 2026 - New device: IB API 1052.01 and port to Python 3.14

- **IB API:** installed the latest TWS API (1052.01, Authenticode-signed by Interactive Brokers) from IB's download page to `C:\TWS API`; its Python client (`ibapi` 1052.1, protobuf 7.36.2) is installed editable into a project `.venv` on Python 3.14 (Windows ARM64 on this machine). `requirements.txt` already pointed at that path.
- **`nest-asyncio` removed:** nothing in the package nests event loops (the only `run_until_complete` was the server's own entry point), and on 3.14 the patch broke `anyio` file responses (every static file returned 500). `requirements.txt` no longer lists it.
- **Event-loop policy API removed:** `asyncio.set_event_loop_policy` and `WindowsSelectorEventLoopPolicy` are deprecated in 3.14 and gone in 3.16. `core/loop.py` gives entry points a selector-loop factory on Windows (`asyncio.run(..., loop_factory=...)`; the server uses `asyncio.Runner`), and importing `server`, `latency_probe` or the other probes no longer changes global state. `asyncio.get_event_loop()` in `ib/orders.py` (raises with no current loop in 3.14) became `get_running_loop()`. `requires-python` is now `>=3.12` (`loop_factory` needs it).
- **Caveat:** `uvicorn spx_trade_desk.server:app` (not the documented `python -m spx_trade_desk.server`) now runs on uvicorn's own loop (Proactor on Windows) because the import-time policy is gone. The Playwright e2e tests still swap the policy around their own loop; that is deprecated but harmless and was not touched.
- **Tests (Python 3.14.10, numpy 2.5, scipy 1.18, pandas 3.1; all but e2e):** 1516 passed, 5 failed. Known: `test_known_fomc_date` (fixed since the December 12, 2026 session) (and `test_compute_gex_uses_bsm_gamma_when_ib_gamma_missing`, fixed in the GEX-in-dollars session: the test now passes the rate it computes its expectation with). New on this device: `test_runner_injects_overridden_strategy_without_touching_config_file` (needs the local `config/strategies.json`, absent here) and the two `test_baseline_unchanged` cases, where P&L differs from the baseline at about the 1e-7 relative level (probably the newer numpy/scipy or ARM64 floating point; baselines were not regenerated in this session; they were re-pinned on this machine in the December 12, 2026 session). Playwright e2e not run.
- **Windows Smart App Control** blocks some unsigned compiled files from fresh wheels (an `Application Control policy has blocked this file` ImportError, for example `numpy.random` or scipy's `_rbfinterp_pythran`), and which file is blocked changed between runs. It was not disabled; rerunning has gotten past it.

## Session: November 17, 2026 - Vertical GEX profile on the SPX chart's price axis

- **What changed:** the horizontal "GEX by Strike" Plotly chart is gone. The gamma exposure by strike is now a vertical profile in a column at the right edge of the SPX chart (`static/js/gex-profile.js`, a canvas): each bar sits at the height of its strike on the candles, put GEX to the left and call GEX to the right of a center line (or one net bar per strike), with a NOW line at the live quote and dashed CW / PW / GF / MP lines (a level off screen is an arrow at the edge). The canvas is as tall as the chart's price pane and maps strikes through the chart's price scale, so it follows every zoom exactly: Lightweight Charts has no price-scale event, so a tiny series primitive's paint hook compares the visible range, pane height and column width and repaints the canvas when any changed (no lag, no polling).
- **Vertical zoom (the old chart only zoomed horizontally):** the profile zooms and pans the *shared* price scale, so the candles zoom with it. Wheel over the profile zooms around the pointer, `-` / `+` zoom around the live quote, dragging pans, a double-click or **Fit** restores autoscale, **Levels** shows the quote, the four levels and the whole session. Dragging the price axis still works. Bar lengths are scaled to the strikes on screen.
- **Layout:** the profile lives inside the price panel (about 216 px wide, 150 px under 700 px), so the lower 28% of the screen is now the IV smile (left) and Positions & P&L (right) side by side; the dashboard no longer scrolls. The Near / All toggle moved to the smile (it is what it always also controlled); 0DTE / Monthly sits under the profile with a Split / Net switch, the zoom buttons and a summary (net GEX with the regime, call / put OI, P/C, call GEX share, expiration). Zoom sync between the old GEX chart and the smile is gone with it.
- **Level labels:** the price-axis tags of the four step lines are now `CW`, `PW`, `GF`, `MP` (they were "Call Wall" and so on and covered the candles), and the lines and tags are 70% opaque (`LEVEL_ALPHA`).
- **Walls are now spot-relative (`market/gex.py`):** the put wall was the strike with the largest |put GEX| over *all* strikes, so it could sit above spot on an in-the-money put (in a live check it was 13 points above spot, while the largest put strike below spot was 37 points under it, and that lower strike is the one the third-party dashboard showed). Now the call wall is the largest call GEX at or above spot (resistance) and the put wall the largest put GEX at or below spot (support); a strike at spot counts for both, and a side with no GEX on its side of spot has no wall (`null`, shown as `-`). A wall therefore changes when spot crosses a strike. Walls feed only the displays (strip, chain table, charts, level history), not the strategy engine. On the live data of that check the new rule gave the same call wall and moved the put wall to the lower strike. Takes effect when the server restarts (the level and charm history in memory restart with it). Tests: `tests/test_gex_walls.py` (above / below spot, strike at spot, no wall on a side, a wall moving as spot crosses a strike).
- **Tests:** the Playwright tests that read the old Plotly GEX chart were rewritten for the profile (`test_dashboard_render_playwright.py`, `test_theme_playwright.py`, `test_price_chart_playwright.py`) and `tests/e2e/test_gex_profile_playwright.py` is new (pure zoom / pan / levels / band helpers, rows at the candles' own price coordinates, canvas height equals the price pane, zoom buttons keep the live quote in place, wheel and drag, min span, Fit and Levels, hover tooltip, Split / Net remembered, summary, rows outside the range skipped). The browser tests now run on the dev machine against the installed Chrome (`pytest-playwright` from `requirements-dev.txt` plus a one-line plugin that launches `channel="chrome"`, so no browser download): the dashboard render, price chart, theme / layout and profile files pass, including the level and charm tests from the earlier entries that had never been run. Checked on the live dashboard (IB gateway on a non-default port) at 1500x900 and 1366x680.
- **Not covered:** touch pinch zoom; keyboard control of the zoom; the profile is hidden when the Lightweight Charts script fails to load (there is no shared axis then). The full test suite was not run.

---

## Session: November 17, 2026 - ibapi upgraded to 1052.01

- **What changed:** Installed TWS API **1052.01** (`ibapi` 1052.1, which pins `protobuf==7.36.2`), ahead of IB's 2026-12-15 desupport of 10.45.1. Only the **Latest** Windows build (`tws-api-latest-windows-x64.exe`) carries the Python client; Stable (1050.02) does not. The installer's signature was checked (valid, Interactive Brokers Group, Inc.).
- **Install path moved:** the 1052 installer puts everything in `C:\TWS`, not `C:\TWS API`. `requirements.txt`, the README Quick Start, `CLAUDE.md` and `tests/spikes/smoke_bridge.py` now point at `C:\TWS\source\pythonclient`.
- **Windows ARM64 / Python 3.14 note:** a plain `pip install -r requirements-dev.txt` picked a `cryptography` release with no `win_arm64` wheel and tried to compile it from source (needs Rust and MSVC) and failed. `pip install --only-binary=:all: -r requirements-dev.txt` resolves to wheels for every package (it picked `cryptography` 46.0.3), and `pip check` is clean. The venv is `.venv` (gitignored).
- **Verified:** the IB-facing tests pass against `ibapi` 1052.1 on Python 3.14: `test_ib_client`, `test_ib_connection`, `test_ib_live_bars`, `test_account_manager`, `test_log_buffer` (97 tests, `MockIBClient`, no live connection).
- **Not done:** no live check against TWS (none was running on this machine). The server-wiring check on paper TWS, `bars_probe`, `/api/perf`, a manual reconnect and a chain fill still need running with the new client. The full test suite was not run.

---

## Session: November 17, 2026 - Live validation and GEX cross-check

- **Live run (IB paper/live gateway on a non-default port, 127.0.0.1 only, no strategies loaded, nothing armed):** the dashboard connected, loaded the day's 1-minute bars, found the 0DTE chain and published GEX. After about 10 minutes the server held 10 charm frames (88 strikes each, one per minute) and the chart painted the heatmap at the right edge; the level history recorded max pain stepping up as open-interest ticks arrived. The 61 scoped Python tests (level history, charm history, price bars, chain publisher, UI tokens) pass on Python 3.10.
- **Dashboard layout:** the SPX chart now spans the whole upper part of the screen (72% of the room below the header; the split is the two numbers in `grid-template-rows` in `static/css/charts.css`), with GEX by strike on the left and the IV smile on the right in the lower 28%; Positions & P&L moved to a third row below the fold (the dashboard container scrolls, the page does not). `static/css/charts.css` sets the two chart rows from `--dash-h`, the viewport minus the measured shell height and the container's padding and gap. The old "quad that fits the screen" browser test became `test_dashboard_has_the_price_chart_on_top_with_gex_and_smile_side_by_side_below` (not run on this machine: no Playwright installed). Checked by eye and by measured panel boxes on the live dashboard at 1600x900.
- **Python 3.14:** the "does not work" finding is resolved by the November 18, 2026 session above (`nest-asyncio` removed, event loops chosen by factory).
- **GEX cross-check against CBOE's public delayed SPX options data (same expiry, same minute) and a third-party dashboard:** per-strike open interest matches CBOE exactly. Dollar GEX per strike (our value times spot) is within 5-20% of CBOE-gamma x CBOE-OI, and total net GEX matches (about -13.0B ours vs -13.5B from CBOE). Max pain from CBOE's full open interest equals ours (7500 at that time). The third-party dashboard showed a total about 40% smaller and near-zero call GEX at many strikes where CBOE shows plenty of open interest, so its per-strike data looks incomplete; its smaller total is reproduced by plugging the same implied vols into BSM with the trading-year time convention (390 x 252) instead of the calendar-year one IB and CBOE use (about -8.0B vs -12.3B).
- **Real differences found in our GEX:** (1) our GEX is shares of delta per 1% move (`gamma x OI x 100 x spot x 0.01`), a factor of spot below the usual dollar GEX (`... x spot^2 x 0.01`), so the badges read in millions where other tools read in billions; (2) the gamma flip is the point where cumulative net GEX across strikes changes sign, not the spot at which total dealer gamma is zero, so it is `null` whenever the cumulative sum never crosses (it was `null` all session while a spot sweep puts the flip about 90-150 points above spot); (3) the first minutes after a start publish walls, max pain and flip from a partly loaded quote book (max pain read 7405, then 7445, then 7500 as open interest arrived). Not changed yet.

---

## Session: November 17, 2026 - Charm heatmap on the SPX chart

- **What changed:** a Charm button in the SPX chart title shows a heatmap behind the candles (a Lightweight Charts series primitive, `static/js/charm-heatmap.js`): one column per minute, one cell per strike within 3% of spot, colored by the dealers' charm exposure there. Blue is supportive (dealers buy the underlying back as the options' delta decays), amber is suppressive (they sell); strength is relative to the 95th percentile of the day's values. Off by default; the choice is kept in `localStorage` (`spx-charm-heatmap`).
- **Exposure definition (an assumption, not a measurement):** `100 x (call OI x call charm - put OI x put charm) x 15 min x spot`, dollars of delta per 15 minutes, with the repo's GEX positioning (dealers long calls, short puts) and the existing 15-minute finite-difference charm. Signs checked on invented strikes: OTM calls and OTM puts are positive, ITM calls and ITM puts negative. Real positioning is unknown, so read it as a map of where time decay pushes hedging, not as a forecast.
- **Server:** `market/charm_history.py` keeps one frame per ET minute (strikes within 3% of spot, values in thousands of dollars as ints; a later publish in the same minute replaces it; a new expiration resets). `publish_chain` records it; `snapshot_payload` sends the history as `charm` (about 0.5 MB for a full session), and each `gex` message carries the newest frame as `charm_frame`.
- **Chart:** cells share exact pixel edges (a first version overlapped by a pixel and the alpha showed as a mesh), columns are centered on their bars, and the last column extends one bar past the latest candle. A frame is never stretched over more than 5 minutes of missing data.
- **Not covered:** like the level lines, history starts when the server starts. No hover readout of a cell's value yet. Heat colors reuse the `info` and `accent` tokens, so they sit close to the Max Pain and Gamma Flip line colors; the lines stay readable because the heat is translucent.
- **Tests:** `tests/test_charm_history.py` (signs, band and units, same-minute replace, expiration reset and bound, guards, snapshot field) and two Playwright tests in `tests/e2e/test_price_chart_playwright.py` (off by default and paints when switched on, append / replace / reset from `gex`). Not run on the dev machine this session (no `ibapi`, no Python 3.10): the Python tests other than the snapshot one ran with a small runner, the chart logic ran in node, and the primitive was rendered in a scratch page (cell edges, right-edge extrapolation checked by pixel sampling).

---

## Session: November 17, 2026 - Level history on the SPX chart

- **What changed:** Call Wall, Put Wall, Gamma Flip and Max Pain were horizontal price lines at their latest value, so the chart could not show how the market's levels moved during the day. They are now four dotted step lines (`lineType: WithSteps`): each starts at the first bar of the session (or when the level first appeared), moves up or down at the minute GEX published a different value, and runs on to the latest bar. Axis labels keep the name and current value. The lines are left out of the price autoscale, so a far wall does not squash the candles.
- **Server:** `market/level_history.py` records one point per change (all four levels, ET minute, cents). `publish_chain` records on every publish; a second change in the same minute replaces the first; a new expiration starts a new history. `snapshot_payload` carries it as `levels`, so `init`, reconnects and the 09:30 reset restore the lines. The browser appends later points from the `gex` messages it already receives (`updatePriceLevels`), with the same change rule.
- **Not covered:** the history lives in server memory only, so a server restart mid-session starts the lines again from the first GEX publish (the chain recorder's saved snapshots are not read back). The lines follow the 0DTE GEX only, not the Monthly toggle.
- **Tests:** `tests/test_level_history.py` (change rule, same-minute replace, disappearing level, expiration roll, bound, snapshot field) and three Playwright tests in `tests/e2e/test_price_chart_playwright.py` (snapshot to step lines, move and extend on a new bar, update while hidden). Not run on the dev machine this session: it had no `ibapi` or Python 3.10, so the Python logic and the chart's point-building were checked with standalone scripts, and the series options were checked in a scratch page.

---

## Session: October 8, 2026 - Late-start bars, executions, spread rows, order quotes, RSI

Branch `fix/session-bars-executions-spreads` from `master`. Found while running the dashboard against a paper TWS mid-session.

- **Price chart after a late start** (`market/price_bars.py`): a dashboard started at 14:05 drew bars only from 14:05. The first keepUpToDate starts failed, the one-shot fallback came back empty, and an empty RTH answer was taken as "the session just opened" at any time of day, with no retry in the fallback. An empty RTH answer is now final only within `OPEN_GRACE` (2 minutes) of 09:30; later the feed adopts the empty session (the live merge from `last` keeps drawing) and re-requests with the usual 5 / 15 / 60 s backoff until IB returns the bars from the open. The original IB error was not captured (see the next item); a restart loaded the full session at once.
- **ibapi log noise** (`server.py`): ibapi 10.45 logs every protobuf callback at INFO (`ANSWER tickPriceProtoBuf ...`), thousands of records a second, which filled the Log tab ring buffer and pushed our warnings out of it. The `ibapi` logger is set to WARNING.
- **Today's Executions** (`ib/account.py`): current TWS builds stamp fills as `YYYYMMDD HH:MM:SS US/Central` (the zone TWS runs in). The parser rejected the zone suffix and dropped every fill; it now reads the zone with `zoneinfo` and converts to ET. ibapi's `execution.shares` is a `Decimal`: once fills were listed it broke `json.dumps` and the push layer dropped the whole `init` / `account_update` (shares and price are now floats). Combo fills show `BAG` in the right column.
- **Spreads in the positions tables**: a combo order fills as a `BAG` execution plus its legs under one order id. `position_rows()` reads today's fills for each combo's legs and ratios and groups the open legs that still hold whole spreads into one row (credit spreads show a negative quantity and a positive per-spread mark and cost); leftover contracts on a leg stay single. The Dashboard panel and the Account tab show the spread row with a toggle for its legs (state kept across updates). Expanded legs keep their per-leg Liquidate, which closes only that leg's part (closing one leg of a credit spread leaves a naked short). Limit: legs opened on an earlier day, or one at a time, are not grouped (no combo fill to read).
- **Liquidate a whole spread** (`ib/orders.py`, `static/js/account.js`): the spread row has a Liquidate button that closes every spread in it with one BAG order: each leg reversed at its per-spread ratio, `comboAction` BUY, `comboQuantity` = the spread count (a row of -2 spreads closes both). Combo orders now take `dynamicFill` like single legs: the start is the signed net of the legs' mids (fresh quote-book quote, else a short-lived order line), and the limit steps one tick toward the market (BUY up, SELL down) every `repriceIntervalSec` (0.3 s from the Account tab), modifying the same order id, at most 10 times, then rests. A step that rounds back onto its own price at the $2.00 tick switch takes the 0.10 step (2.00 -> 2.10, never stuck). The single-leg path shares the mid lookup and the reprice loop (`_quote_mid`, `_reprice_until_filled`). No paper order has been sent through it yet.
- **Order row quotes** (Option Chain): the always-visible order row shows the order's Bid / Mid / Ask (a single leg's own quotes; a spread's signed net, negative for a credit). The limit defaults to the mid on the SPX tick and follows it; clicking Bid or Ask puts that price in the limit and holds it, Mid follows the mid again; adding or removing a leg returns to the mid. Tick rounding now rounds halves away from zero without float error (a 0.775 credit mid is 0.80). The tick rule itself is unchanged (0.05 up to $2.00, 0.10 above, in `core/config.spx_tick_for_price` and its JS mirror): Cboe's SPX/SPXW rule switches at $3.00, so prices between $2 and $3 get the coarser (still valid) 0.10 step.
- **RSI(14)** under the SPX 1-minute chart: Wilder's RSI of the closes in a second Lightweight Charts pane (a quarter of the height, 0-100, dashed 70 / 30 guides), computed in the browser from the bars the chart holds; it starts on the 15th bar of the session. The pane separator Lightweight Charts adds between the panes (`z-index: 50`) covered the price chart's help tooltip; the chart containers now form their own stacking context (`charts.css`), which `test_help_tooltips_are_not_clipped_by_their_panel` caught.
- **Tests** (scoped; the full suite was not run): `test_price_bars.py` (late empty start retries and backfills, fallback retries with backoff), `test_log_buffer.py`, `test_account_manager.py` (zone-name times, Decimal sizes), new `test_position_spreads.py`, combo dynamic-fill tests in `test_order_placement.py` (net mid, same-order reprice, no quote refused, the $2.00 step), new e2e `test_positions_spreads_playwright.py` and `test_order_quotes_playwright.py`, RSI tests in `test_price_chart_playwright.py`; the existing theme, chain-table, dashboard-render and token suites stay green.
- **Not verified live**: a spread grouping on real open positions (today's paper spreads were already closed when this ran; the grouping is covered with invented fills) and a paper order priced from the new quote buttons.

---

## Session: October 7, 2026 - UI redesign (sub-project 3)

Sub-project 3 of 3 (IB layer, push pipeline and render, then the visual redesign). Branch `feature/ui-redesign`, built on `feature/ib-layer-latency` (so it carries sub-projects 1 and 2). Desktop first.

- **Look**: a terminal-pro style with soft cards: amber accent, dense layout, tabular monospace numerals (`.num`). Both a dark and a light theme. The default follows the OS (`prefers-color-scheme`); the sun/moon button in the header flips it and remembers the choice (`localStorage` key `spx-theme`); Shift+click goes back to following the OS. The charts re-theme live on the `themechange` event (Plotly `relayout`, Lightweight Charts `applyOptions`), no reload.
- **One place for colors**: `static/css/tokens.css` holds every color, radius, spacing, shadow and motion token (dark in `:root`, light in `:root[data-theme="light"]`). `static/js/theme.js` (a blocking script in `<head>`, so the first paint is already themed) sets `data-theme`; `static/js/theme-colors.js` hands the tokens to JS (`themeColors()`, `withAlpha()`) because Plotly and Lightweight Charts cannot parse CSS `color-mix()` or `var()`. A new color goes into `tokens.css` and nowhere else.
- **Guard rails** (`tests/test_ui_tokens.py`): the two token blocks define the same names; text/background pairs meet WCAG AA in both themes; no `var(--x)` is used without a definition; and the hard-coded color budget is 0, so a hex or `rgb()` literal in any other CSS or JS file fails the test.
- **Dashboard** is a quad overview: SPX price, IV smile, GEX and a new **Positions & P&L** panel (net liquidation, unrealized and realized P&L, one row per position, fed by the account updates; `static/js/dash-positions.js`). The quad is a CSS grid that fills the viewport below the header and collapses to one column at 1100 px and below. The shell height (header, level strip and tab bar) is measured and written to `--shell-h`, and re-measured when the window resizes.
- **Option Chain**: the Strategy Builder is a collapsible order dock. Collapsed (the default) it shows one line (legs, net price, max loss) and the order row; expanded it adds the legs table and the combo numbers. The order row is never hidden, so an armed stop-loss and Place Order stay one click away. DOM ids and `onclick` names are unchanged.
- **Motion**: tab switches cross-fade (120 ms), loading states are shimmer bars instead of spinners, control hover and focus use short transitions (never on streaming chain cells), and a `prefers-reduced-motion` block turns all of it off. The chain tick flash is now a Web Animation of `opacity` on a cell's `::after` overlay (a transient `fl-up` / `fl-dn` class picks the tint), capped at `state.chainFlashMax` (40) flashes per flush; `0` turns the flash off, and reduced motion skips it.
- **Draw cost (carry-over from sub-project 2)**: the GEX and smile charts draw only the strikes within `state.gexWindowStrikes` (40) steps of spot, with a Near / All toggle (`setGexRange`); a draw signature skips a redraw when the painted data did not change (a spot-only change goes through the light relayout); a changed smile redraws at most every `state.smileMinIntervalMs` (5000 ms), with a trailing draw so the last change always lands. The price chart keeps the user's zoom across a reconnect snapshot of the same session (it fits only the first snapshot and a new session); a viewer at the live edge stays at it when the snapshot carries newer bars. The help tooltips are no longer clipped by the chart cards.
- **Render benchmark**: `python -m tests.e2e.render_bench --protocol v2 --seconds 60` gained `--no-flash` (sets `state.chainFlashMax = 0` after the page loads) so the tick flash can be measured on its own. Same invented data as sub-project 2. Headless Chromium with software rendering, laptop on mains power (Windows `BatteryStatus` 2). p50 / p95 in ms:

  | Tab / metric | sub-project 2 run A | sub-project 2 run B | redesign run A | redesign run B | redesign, no flash |
  |---|---|---|---|---|---|
  | Dashboard stream cycle | 8.8 / 18.8 | 9.3 / 17.5 | 10.8 / 18.7 | 8.2 / 18.0 | 9.8 / 17.7 |
  | Dashboard price bar | 12.9 / 22.2 | 13.3 / 24.3 | 15.9 / 21.3 | 9.1 / 20.7 | 12.2 / 21.5 |
  | Dashboard full publish | 9.8 / 17.3 | 11.9 / 15.5 | 9.1 / 19.3 | 7.3 / 10.2 | 10.6 / 74.3 |
  | Dashboard long tasks over 50 ms (max ms) | 12 (140) | 12 (133) | 6 (72) | 6 (76) | 4 (77) |
  | Chain stream cycle | 34.2 / 50.8 | 35.1 / 47.7 | 32.2 / 45.2 | 39.7 / 50.8 | 16.9 / 21.6 |
  | Chain price bar | 34.1 / 54.8 | 35.7 / 49.6 | 32.2 / 44.8 | 39.8 / 52.0 | 16.8 / 25.3 |
  | Chain full publish | 43.8 / 52.5 | 46.6 / 51.9 | 39.3 / 55.9 | 49.5 / 58.6 | 24.0 / 26.7 |
  | Chain long tasks over 50 ms (max ms) | 6 (303) | 0 (0) | 0 (0) | 0 (0) | 0 (0) |

  Read it with these caveats: the machine shows 2 to 3 times run-to-run variance, so only differences of that size mean anything; this is a software-rendered headless browser, not a GPU one; the Dashboard "full publish" p95 of 74.3 in the no-flash run is one of six samples that landed behind a draw. What the table shows:
  - **Dashboard long tasks fell from 12 per run to 4 to 6** (the windowed GEX and smile draws plus the draw signatures), and the longest dropped from 133 to 140 ms down to 72 to 77 ms. They are not zero.
  - **The tick flash costs about 15 to 20 ms on the Chain tab** in this browser: with the flash off the Chain stream cycle and price bar p50 are 17 ms against 32 to 40 ms with it on. The Dashboard is unaffected (its table is not visible). An experiment that replaced the per-cell Web Animation with CSS animation classes and one delegated `animationend` handler cost the same (36.6 / 46 stream cycle), so the cost is the tinted overlay, not the animation object; the simpler Web Animation version stays. A GPU browser may well show less; this is one of the user gates below.
- **Spec targets, as measured in these three runs** (the three runs above, 60 s each):

  | Target | Dashboard | Chain |
  |---|---|---|
  | `chain_tick` inject to painted, p95 at most 50 ms | met in all three (17.7 to 18.7) | met in one of two with the flash on (45.2 met, 50.8 missed by 0.8), met with it off (21.6) |
  | price bar inject to painted, p95 at most 20 ms | missed narrowly in all three (20.7 to 21.5) | missed with the flash on (44.8, 52.0), missed narrowly with it off (25.3) |
  | no long tasks over 50 ms in 60 s | missed (4 to 6 per run, down from 12) | met in all three |

- **Tests** (scoped, the full suite was not run): `tests/test_ui_tokens.py`, `tests/e2e/test_theme_playwright.py` (themes, persistence, blocked storage, live re-theming of both chart libraries, the quad layout, the Positions panel, the dock, the GEX window and signature, the reconnect zoom), `tests/e2e/test_chain_table_playwright.py` (flash is an opacity animation, capped, switchable, reduced-motion safe), `tests/e2e/test_dashboard_render_playwright.py`, `tests/e2e/test_price_chart_playwright.py`, `tests/e2e/test_sim_ui_playwright.py`, plus the push, bars and chain-manager unit tests. `window.__benchSeed()` in `tests/e2e/render_bench.js` gives the e2e tests an `init` plus an account with invented positions.
- **Not done / next** (user gates):
  - Run the benchmark twice on mains power, plus once with `--no-flash`, on a GPU browser if possible, to settle the flash cost and the 20 ms price-bar target.
  - Look at all six tabs in both themes with live paper data.
  - Place a paper order through the dock, collapsed and expanded, including a stop-loss bracket.
  - Flip the theme while the chain and the price chart stream.
  - The open items from sub-projects 1 and 2: the `keepUpToDate` live gate (`python -m spx_trade_desk.ib.bars_probe --seconds 180` on paper TWS in regular hours), the live correctness checks, and the `ibapi` upgrade before 2026-12-15.
  - Mobile (600 px and below) was kept working but not redesigned; `mobile.css` is untouched.

---

## Session: October 6, 2026 - Push pipeline and frontend render (sub-project 2)

Sub-project 2 of 3 (IB layer, then push pipeline + render, then visual redesign). Branch `feature/push-render`, built on the IB layer work above.

- **Why**: the price chart was wrong or empty in common situations (a server started before 09:30 showed yesterday's session with today's bars appended; live bars were built from one-second samples of the bid; no bars were built while the Chain tab was active; a reconnect left a hole). The chain stream rebuilt the whole table from `innerHTML` every 0.5 s, discarding hover, scroll and clicks. One slow socket stalled every push loop, the inline cancel blocked the browser's receive loop for up to 2 s, and charts were drawn while hidden or at zero size.
- **Price chart pipeline** (`market/price_bars.py`, `static/js/price-chart.js`): the series is owned by `PriceBarFeed`. Completed bars come from an IB `keepUpToDate` request (1 min, TRADES, regular hours); the forming bar is merged each second from the live SPX **last** (never bid/ask) until IB's update for that minute replaces it. In regular hours the chart shows today from 09:30; outside them it shows the last session plus a dotted ES-derived line (one point per minute); the first pass in regular hours on a new day clears the line, re-requests the bars and sends a snapshot. At the close `spx_last_close` is set from the final bar. A request error, or no update for 3 minutes in regular hours, cancels and re-requests with backoff (5 s, 15 s, then 60 s) and logs it; after 3 failed `keepUpToDate` starts in a row (the request raised or IB reported it dead before any bars came back, so no bars show) the feed stops using `keepUpToDate` for the rest of the process, logs a warning on the Log tab and continues in the `PRICE_BARS_KEEP_UP_TO_DATE=false` path (one-shot backfill plus `last` aggregation); the streak is cleared by a start that returns bars or by an IB update. `PRICE_BARS_KEEP_UP_TO_DATE=false` swaps the source for one backfill at boot, 09:30 and reconnect plus aggregation from `last`. The bars no longer depend on the active tab. Messages: `price_snapshot` (also inside `init` as `price`), `price_bar`, `price_overnight`; `bar` / `bar_update` and `price_push_loop` are gone, `fetch_historical_bars` stays only as the chain poller's spot fallback (it now also sets `price_session_date` from the bars' ET date, so snapshots carry a session date and IB updates for that day are not dropped). The chart is TradingView Lightweight Charts 5.2.1 from a CDN: ET times, levels (call wall, put wall, gamma flip, max pain) as price lines, a short error text if the library cannot load. The in-UI "?" help for the chart says the bars come from IB with the current minute following the live SPX price, which holds in both source modes.
- **Strategy trend conditions (operator-visible)**: RSI and percent-change conditions read `state.price_history`, which in regular hours now holds only today's bars from 09:30 (it used to carry the previous session's bars in front of today's when the server ran across the open). Until enough bars exist (about 15 for RSI(14), minutes + 1 for percent change) the condition is unverifiable and blocks the entry (fail closed), so trend-gated strategies wait for the indicator's lookback after the open (about a quarter hour for RSI(14)). These inputs now include the still-forming current minute, whose close follows the live SPX last price once a second, so RSI and percent change move inside the minute and an entry can pass or fail on the forming bar; before this branch the forming bar was never appended to `price_history`. `sim/engine.py` refuses trend conditions, so there is no sim parity break.
- **Chain stream**: each 0.5 s cycle sends one `chain_tick` with only the fields that changed per (strike, right); the duplicate stream-scope `chain_quotes` is gone, the full `chain_quotes` still goes out every `CHAIN_REFRESH_SECONDS` (10 s). The table (`chain-table.js`) is built once and patched in place from a row cache, one flush per frame, a delegated click handler, scroll anchored on the viewport-centre strike, flashes through the Web Animations API, order-ticket leg prices recomputed only when a selected leg's quote changed. Dimming now follows when each side last ticked in the browser (a full payload re-seeds it). A `chain_tick` names its expiry (`expiration_raw`) and the table ignores a tick for another expiry. A browser that connects between two full refreshes starts from the cached full payload (up to 10 s old); the connect sets a flag and the stream's next cycle (about 0.5 s) sends that browser every field of every streamed strike, so only the strikes on the poller's share keep a value up to 10 s old until the next full refresh. The chain freshness "?" help says the full chain refreshes every 10 s.
- **Push channel** (`web/push.py`): a send channel and writer task per browser; `broadcast` stamps `ts`, serializes once and enqueues, never awaiting a socket. Kinds: critical (never dropped, first), log (ordered, 500 max, overflow note), merge (`chain_tick`, per strike and side), latest-wins (status, gex, chain_quotes, account_update, price messages ...). More than `PUSH_ORDERED_BACKLOG_MAX` (1000) unsent critical messages or a send over `PUSH_SEND_TIMEOUT_S` (5 s) drops that browser only; `ws.js` reconnects after 0.5 s, 1 s, 2 s, then every 3 s and gets a fresh `init`. `PUSH_ORDERED_BACKLOG_MAX` is floored at 10 and `PUSH_SEND_TIMEOUT_S` at 0.5, and a blank value of a numeric or boolean setting now means its default (an empty `PRICE_BARS_KEEP_UP_TO_DATE=` used to read as false). An unexpected error in a writer task is logged and closes that channel only; the browser's perf reports can create at most 200 distinct `client.*` spans per process; at shutdown the lifespan awaits the detached cancel and socket-close tasks for up to 2 s. The two pinned CDN scripts (Lightweight Charts 5.2.1, Plotly 2.32.0) carry Subresource Integrity hashes.
- **Orders**: the inline cancel runs off the WebSocket read loop and replies through the channel when it settles (tagged `action: "cancel"` with its order id); `PendingCancel` shows as "Cancel pending" until the next order status or account update resolves it (a cancel not confirmed after 60 s is reported). This closes two IB-layer follow-ups: the cancel no longer blocks the browser's receive loop, and a cancel IB has not yet confirmed is shown as pending instead of as done.
- **Render** (`render-loop.js`, `charts.js`, `main.js`): frame batching; a heavy-job lane (a GEX or smile Plotly draw runs one per frame after the light jobs; a heavy job that waited behind four busy flushes runs anyway); the GEX and smile spot line moves with a relayout throttled to once per 2 s per chart; charts draw only while visible and sized (`ResizeObserver` replaces the window handler and the `setTimeout` resize); what changed while a tab was hidden paints once on show. Plotly's `responsive` option is off for GEX and smile.
- **Measuring**: `/api/perf` gains `push.broadcast`, `push.queue_wait`, `push.send`, `price_bars.update`, `price_bars.update_gap`, `price_bars.restart` and the browser's `client.<type>.recv` / `.paint` / `client.longtask` (`perf.js` sends a `perf_report` every 10 s). New tooling: `python -m tests.e2e.render_bench --protocol v2 --seconds 60` (v1 is valid only on `577db68`) and the read-only paper probe `python -m spx_trade_desk.ib.bars_probe`.
- **Render benchmark** (invented data, 120 strikes, a `chain_tick` for about 30 changed contracts every 0.5 s, a price-bar update every second, a full `chain_quotes` + `gex` every 10 s, 60 s per tab, headless Chromium, the real server with IB unreachable). p50 / p95 in ms from injecting a message to the second animation frame after it; "stream cycle" is the `chain_tick` (v1: the `chain_tick` plus the stream `chain_quotes`):

  | Tab / metric | v1 (`577db68`) | v2 run A | v2 run B |
  |---|---|---|---|
  | Dashboard stream cycle | 51.7 / 94.6 | 8.8 / 18.8 | 9.3 / 17.5 |
  | Dashboard price bar | 16.1 / 83.1 | 12.9 / 22.2 | 13.3 / 24.3 |
  | Dashboard full publish (`gex` + `chain_quotes`) | 74.2 / 130.2 | 9.8 / 17.3 | 11.9 / 15.5 |
  | Dashboard long tasks over 50 ms (max ms) | 12 (123) | 12 (140) | 12 (133) |
  | Chain stream cycle | 125.4 / 201.8 | 34.2 / 50.8 | 35.1 / 47.7 |
  | Chain price bar | 17.5 / 108.1 | 34.1 / 54.8 | 35.7 / 49.6 |
  | Chain full publish | 92.8 / 102.5 | 43.8 / 52.5 | 46.6 / 51.9 |
  | Chain long tasks over 50 ms (max ms) | 126 (181) | 6 (303) | 0 (0) |

  Three more 60 s runs (the pytest runs below) gave Dashboard long tasks 11, 12 and 8, Chain 2, 1 and 8, Dashboard price bar p95 21.5 to 23.6, Chain stream cycle p95 46.4, 49.8 and 70.6. Read the table with these caveats:
  - The machine shows 2 to 3 times run-to-run variance, and these runs were made on a laptop on battery power (Windows Balanced plan). Four development runs earlier in the work, power state unknown, gave Dashboard long tasks 1 to 3, Dashboard price bar p95 17.5 to 20.8 ms and Chain price bar p95 36 to 43 ms, so absolute numbers are only comparable within one machine state.
  - v2's full publish does not include the GEX and smile Plotly draws any more: they run in the heavy lane on later frames, so their cost shows up as the Dashboard long tasks (8 to 12 per run with six full publishes, so one or two per publish, of 60 to 160 ms on this machine; an earlier profile put the GEX `Plotly.react` at about 62 to 67 ms inside 78 to 82 ms tasks), not in the full-publish row. The Dashboard long-task count is therefore no better than v1's here: the draws cost what they cost before, they only no longer delay the price bar and the chain ticks.
  - The v1 Chain-tab price-bar row replays a `bar_update` that the old server did not send while the Chain tab was active. v2's Chain price-bar p50 (about 35 ms) is higher than v1's (17.5 ms) while its tail is much lower; an earlier profile measured a Chain-tab frame cadence of about 27 ms p50, and the cause was not investigated.
- **Spec section 7 targets, as measured in five 60 s runs** (two in the table, one default pytest run, two strict pytest runs):

  | Target | Dashboard | Chain |
  |---|---|---|
  | `chain_tick` inject to painted, p95 at most 50 ms | met in all five (17.5 to 18.8) | met in three of five (46.4 to 49.8); missed in two (50.8 and 70.6) |
  | price bar inject to painted, p95 at most 20 ms | missed in all five (21.5 to 24.3) | missed in all five (49.1 to 56.3) |
  | no long tasks over 50 ms in 60 s | missed in all five (8 to 12 per run) | met in one of five (0 to 8 per run) |

  Server targets (`broadcast()` returns without awaiting any socket; a stalled client is closed after `PUSH_SEND_TIMEOUT_S` while the others keep their queue wait) are covered by unit tests with fake sockets (`tests/test_push_channel.py`, `tests/test_ws_handler.py`); the live `/api/perf` values were not read from a running server.
- **Benchmark test** (`tests/e2e/test_render_perf_playwright.py`): the default run asserts what the machine noise cannot change: every metric has samples, no page or console error, and ceilings from the v1 baseline (stream cycle p95 and price bar p95 below v1's p95 of the same tab, long-task count below v1's on the Chain tab and no more than v1's on the Dashboard tab, where the unchanged GEX and smile draws reach it on a slow machine; with fewer than 20 samples the p95 ceilings are skipped). `RENDER_BENCH_STRICT=1` also asserts the spec section 7 thresholds; the Dashboard long-task check is an expected failure (`xfail`, strict off): the GEX `Plotly.react` alone in its frame takes about 60 to 100 ms and Plotly 2.32 has no cheaper update path; getting to zero needs a product decision (fewer strikes, no hover data on far strikes, bars on a canvas trace, fewer annotations) and belongs to sub-project 3. The strict runs failed the Chain stream cycle (in one of two), both price-bar checks and the Chain long-task check, as the target table says. `RENDER_BENCH_SECONDS=12` is the smoke run.
- **Tests** (scoped, the full suite was not run): `tests/test_push_channel.py`, `test_ws_handler.py`, `test_price_bars.py`, `test_ib_live_bars.py`, `test_chain_manager.py` and the Playwright files under `tests/e2e/` (price chart, chain table, dashboard render, render benchmark).
- **Not done / next**:
  - The `keepUpToDate` gate: `python -m spx_trade_desk.ib.bars_probe` has not been run against a paper TWS in regular hours, so it is unconfirmed that the SPX index supports `keepUpToDate` with `TRADES` and how often updates arrive. If it does not work, set `PRICE_BARS_KEEP_UP_TO_DATE=false` (the fallback keeps every interface).
  - The manual live correctness checks of the spec (paper TWS, regular hours): the chart starts at today's 09:30 bar and its completed bars match TWS's 1-minute SPX chart; no missing minute after 5 minutes on the Chain tab or after a manual reconnect; the outside-hours view and the 09:30 reset; all charts at the right size after a page load on each starting tab; hover and a selected leg surviving 60 s of streaming; `/api/perf` push and `client.*` spans read from a live server.
  - The Dashboard long tasks (GEX/smile draw), the Chain price-bar frame cadence and the 20 ms price-bar target on the Dashboard: sub-project 3.
  - A strategy run across the 09:30 open with a trend condition, to watch the fail-closed wait on a live server.
  - Parked from the whole-branch review: weekday market holidays (`is_within_rth` is weekday-only, so the chart is empty on a holiday); `_spx_last` freshness in the fallback mode (a stale `last` is merged without an age check); the Chain-tab price-bar p50 doubled against v1 (about 17.5 to 35 ms; suspect: about 30 concurrent Web Animations flash animations per 0.5 s cycle; re-run the benchmark with the flash disabled and on mains power); test infrastructure (the browser tests need the CDN scripts, so they fail offline; the default benchmark is 2 x 60 s; a few tests rely on wall-clock windows).
  - The `keepUpToDate` live gate stays open (see the first item); the auto-degrade above is the safety net: if the SPX index refuses the request three times in a row, the chart falls back to the one-shot backfill on its own and the Log tab says so, but that path has not been exercised against a live TWS either.

---

## Session: October 6, 2026 - IB layer latency

Sub-project 1 of 3 (IB layer, then push pipeline + render, then visual redesign).

- **Why**: measured on a paper TWS, an order placed during a chain requalification waited about 6 s because the 300-request qualification burst queued ahead of it in the single TWS request queue; an idle order spent 45% (single leg) to 66% (put spread) of its time re-qualifying contracts the chain had already listed; qualifying a whole 0DTE chain took about 6.5 s with a double-digit share of failed lookups.
- **Request pacer** (`ib/pacing.py`): data-lane requests go through a token bucket (`IB_REQUEST_RATE` 30/s, `IB_REQUEST_BURST` 5); orders and cancels bypass it.
- **Contract registry** (`ib/contracts.py`): one bulk `reqContractDetails` per (expiry, trading class) replaces the two qualification caches and the per-batch requalification; misses are authoritative only off the order path; the order path resolves from cached ids, the registry itself re-checks every cached hit with the exact-match guard (a hit that fails it is discarded and looked up live) and accepts only bulk rows on exchange SMART (`registry.reject_exchange` counts the rest), and `ORDER_USE_CONTRACT_CACHE=false` turns it off. `QUAL_CACHE_REQUALIFY_MOVE` is gone.
- **Order hygiene**: the 50 ms stop-child sleeps are gone; a cancel waits for IB's confirmation (`PendingCancel` after 2 s, the real status if a fill won the race); dynamic fill takes a fresh two-sided mid from the quote book (`ORDER_MID_MAX_AGE_S`). The manual cancel in the browser's WebSocket handler awaits that confirmation inline for up to 2 s, so an order id IB stays silent about costs the receive loop 2 s per cancel.
- **Line budget safety net**: error 101 releases the refused line and shrinks the budget to what IB granted (stream first, then poller; never fixed or order lines); `ib/line_probe.py` measures the account's allowance. Full-stream mode (raise `MARKET_DATA_LINES`) stays opt-in until the push pipeline work lands.
- **One boot** (`ib/session.py`): the server start and the manual reconnect share a dependency-parallel boot; the SGOV lookup no longer blocks the event loop.
- **Measuring**: `core/perf.py`, `GET /api/perf` (localhost), a log line every `PERF_LOG_SECONDS`, and the paper-only `ib/latency_probe.py`.
- **Acceptance (paper TWS)**: not passed yet. Two probe runs on the code before the review fixes, made at 15:51 and 15:57 ET (the 0DTE contracts stopped trading during the second), missed most targets and are not representative: single-leg ack p50 1733 / 191 ms (target 100), put-spread combo 745 / 797 ms (target 100), cancel p50 150 / 147 ms (target 105), boot 1.76 / 1.97 s (target 1.5 s). The bulk listing of the 0DTE chain took 0.5 to 0.75 s with 0 failed lookups (pass). On a fresh second connection with no streams acks were about 97 ms, so the streaming connection itself may add latency; not yet explained. Re-run in regular hours on the final code, then replace this bullet with the table, the NEAR rows and the rate 30 vs 40 comparison.
- **Not done / next**: the server-wiring check on a paper TWS (start, `/api/perf`, manual reconnect, chain fill), the optional `line_probe` run and the regular-hours checks (dynamic-fill mid from the quote book, `chain.stream_cycle` p95, full-stream mode); ibapi 10.45.1 is desupported by IB on 2026-12-15 (minimum 10.50.1): upgrade and re-test separately; sub-projects 2 and 3 get their own specs.

---

## Session: October 5, 2026 - Sim option pricing z-model (SP2)

The simulator's SVI smile is replaced by a z-model fitted from the recorded 0DTE chain
library (SP1).

- **One clock** (`sim/clock.py`): stored IVs are calendar-time, the sim path is
  trading-time. `sigma_sim = IV_cal x 0.43242` and the rate is scaled the same way, so
  sim-clock BSM reproduces the calendar price. This also fixes the ATM IV % fan cap,
  which read a calendar IV as trading-time (the dial now takes the IB/VIX-style number).
  The cap is `atm_iv x sqrt(390/525600)` per RTH day instead of `atm_iv/sqrt(252)`, so
  saved configs or tuning specs that set `atm_iv` in the old trading-time units now get a
  fan about 0.43x as wide; re-enter the IB/VIX-style IV.
- **Pricing tables** (`pricing_tables.py`, `pricing_model.py`): `IV = ATM(t) x f(z, tau)`.
  - Seven time-to-close buckets, total-variance extrapolation with a Lee cap.
  - Intraday ATM curve `g`; the GJR level link `L` is always on (the old `atm_budget`).
  - Tiers: library / thin / cold with per-bucket fallback.
  - `vol_beta`, `skew_t_gamma` and `atm_budget` are removed; old configs load with a warning.
- **Library builder** (`library.py`): rebuilt by the capture after each session, by the
  Sim tab button, or by `python -m spx_trade_desk.sim.library build`. The tracked Cold
  default `config/sim_pricing_default.json` holds aggregate tables only.
- **Validation harness** (`validate.py`) on the first captured day (in-sample, Cold tier):
  - legacy SVI pricer: 0/4 scored time buckets within the bar;
  - z-model: 4/4.
  - Out-of-sample check: pending (needs a second captured day).
- Regression baselines re-pinned (`sim_baseline_z*.npz`); the legacy/A/AB/ABC chain is
  retired. Tuning results from before this change must be re-run.
- Known failure resolved: sim_regression baseline drift (re-pinned).
- After updating, hard-reload the dashboard (Ctrl+F5) so the browser picks up the new Sim
  tab script and CSS.
- Final-review fixes:
  - No VIX1D prior close now warns in the run's warnings (and the GARCH anchor warns
    separately); that degraded calibration is not cached, so a later run retries.
  - The stored harness score carries its day count and an in-sample flag (any day that
    resolved to the Cold tier is in-sample); it is stored under each resolved tier, never
    under "auto", and an empty score is not stored.
  - `skew_beta > 0` could price wing puts that fall with strike once `L` passed about 1.5:
    the tilt now applies before the Lee cap and is clamped to 1.25x (`skew_beta = 0` is
    unchanged; the z baseline still passes). The z_skew regression baseline was re-pinned
    because the tilt moved its marks.
  - Malformed pricing models (valid JSON, wrong types) fall back to the Cold default with
    a "pricing:" warning instead of raising.

---

## Session: October 5, 2026 - Chain service: line budget, no stream pause, chain library

- **Why:** the sim's option prices were tested against a live SPXW 0DTE chain (one afternoon, local analysis). They were not usable as wired: calendar- vs trading-clock IV units, SVI guards that cannot fit a 0DTE smile, and one frozen smile per day. The planned fix (SP2) needs a daily chain library, so this session builds the capture first (SP1).
- **Market-data line budget** (`ib/line_budget.py`): `MARKET_DATA_LINES` (default 100) is split at startup into underlyings 4 (SPX, ES, VIX, VIX1D), order entry 4, poller 12 and stream 78, with 2 spare. Every subscribe goes through it, so the process cannot trigger IB error 101. Order-entry mid lookups can no longer be starved by the chain.
- **No more stream pause:** the 5-minute full sweep (`chain_fetch_loop`) is gone. A wing poller cycles the strikes the stream does not hold. Stream and poller both write a `QuoteBook`, which is published every `CHAIN_REFRESH_SECONDS`. The strategy engine previously read a cache that could be about 5 minutes old; it now reads one at most a cycle old, and skips legs older than `CHAIN_QUOTE_MAX_AGE_S`.
- **Bug fixed in passing:** concurrent `IBClient.fetch_snapshot` calls shared one pending set; each call now has its own batch.
- **Chain library:** `market/chain_recorder.py` appends the book to `data/chain_library/YYYYMMDD.jsonl.gz`; `python -m spx_trade_desk.market.capture` is the fallback when the dashboard is down.
- **Pre-commit hook:** now also blocks anything under `data/` (local market data). The hook's second case block gained a `data/*)` case that blocks anything under the repo-root `data/` directory. `reports/data/` stays tracked and is not blocked. The full rule list is in the "Follow-up" bullet of the October 1, 2026 public-repo cleanup entry below.
- Removed settings: `CHAIN_STREAM_MAX_LINES` (now derived from the budget), `SNAPSHOT_REFRESH_SECONDS`.
- **Final-review fixes:** the dashboard refreshes its heartbeat on every successful publish tick (not only when a record is written), so the standalone capture no longer overlaps it at the 09:31 first record; a heartbeat touch failure is logged and cannot repeat a record. A streamed row now ages from its stream's last tick (`TickStream.last_tick_mono`), so a silent data farm ages out of `CHAIN_QUOTE_MAX_AGE_S`; a stream's missing bid/ask clears the book's value (poll rows still never overwrite with a missing field). The published chain cache carries `built_mono` and the engine adds the cache's age to each side's age; the cache is cleared on IB reconnect. `subscribe_tick` releases its line when the request raises, a qualification overtaken by an expiry roll writes nothing, the recorder skips records while SPX has no price, and a failed capture sweep waits a record interval before retrying (the failure count resets after an idle spell). Known deviations kept: the monthly GEX fetch and the capture sweep still use `chain_fetcher`'s own qualification cache, and quote ages are per row (`ts`/`source`), not per field group.
- Live check: pending (paper TWS, 30 min of RTH: error-101 count, stream subscriptions never 0, poller cycle time <= 120 s, GEX walls vs a full sweep within one strike, recorder cadence, standalone take-over within 4 min, one paper order's mid lookup).

---

## Session: October 1, 2026 - Trade-log review fixes

Fixes found while reviewing a live month of manual SPX put-spread trades.

- **QFX ITM settlement** (`tradelog/domain/settlement.py`): an IBKR QFX omits the cash
  settlement of an in-the-money expired SPXW leg, so P&L, daily series and the balance-anchored
  capital were wrong for any month with an ITM expiry. QFX loads now infer the missing
  `Cash Settlement` rows from the official SPX close (`reports/data/spx_closes.csv`), only for
  contracts whose whole history is on their expiry day; a real settlement row wins, unpriced
  expiries are warned about, and an ITM expiry is not counted as a stop. `reconstruct_spreads`
  now takes the long leg's cost from what was paid (it used `abs(total_pnl)`, wrong once the long
  is sold back or settled).
- **Compliance delta** (`tagging`, `analyze_strategy_compliance`): the credit-implied delta used
  the daily close as the spot; it now needs the spot at the entry time (`intraday_spot_path` CSV
  or yfinance 1-minute bars) and is unverifiable otherwise.
- **Engine** (`strategy/engine.py`): bracket stop-limit gets a cushion beyond the trigger so a
  gap still fills; `classify_parent_close` reports `stop_loss` only when the stop order executed
  (manual closes are `manual`, post-session closes `expire`); `parent_unrealized_pnl` water marks
  are dollars over `credit x 100 x spreads` (they were dollars over the per-share credit).
- **Simulator**: `parent_unrealized_pnl` now matches live (latches while the parent is open,
  supports `gain_multiple`, scales by quantity, child starts after the parent exits); removed the
  dead `_spread_rows`. A `time_of_day` child still starts without waiting for the parent.

---

## Session: September 10, 2026 - Parallel sim execution (process pool)


- Added `sim_parallel.py`: the sim's `(sweep cell, chunk)` work now runs on a
  spawn-context process pool instead of one core. Processes, not threads — the
  exit scan is a per-path Python loop, which the GIL serializes. `compute_chunk`
  is shared by both the serial and parallel paths, so the parallel result is
  bit-identical to the serial one (RNG keyed by `(seed, cell, chunk)`, results
  reassembled by index, never by completion order).
- `sim_jobs.execute_pipeline`: per-cell aggregation as a cell's chunks land
  (raw trials freed immediately, so peak memory does not grow with the sweep
  size); cancel terminates the pool and drops cells whose chunks did not all
  finish, matching the previous semantics. `meta.workers` records the pool size.
- Worker policy (`sim_parallel.resolve_workers`): `cfg.n_workers` → `SIM_WORKERS`
  env/.env → auto. Auto = CPU count, capped by the task count and by run size
  (one worker per 250 paths), so smoke runs (< ~1000 paths) stay in-process where
  pool startup would dominate. Explicit settings always win.
- Measured (8-core box, 2000 paths, 5m bars, fixture): 31.2s serial → 10.7s with
  4 workers → 9.1s with 8 workers; day-PnL mean identical across all three.
- Settings UI: new "Simulator" section in the gear modal (top-right) with a
  worker-process field and apply, plus `GET/POST /api/settings/sim` (localhost
  only, like the Discord/IB sections). The POST writes `os.environ` first so the
  next run picks it up without a restart, then persists `SIM_WORKERS` to `.env`.
- `config.py`: `SIM_WORKERS` (default 0 = auto). `SimRunConfig.n_workers` (0 =
  auto, 1 = serial), validated `>= 0`.
- Tests: `tests/test_sim_parallel.py` (13) — serial/parallel bit-equality incl.
  sweep grids, worker resolution + size floor, pool cancel, chunk determinism;
  `tests/test_settings_api.py` +4 for the new endpoints; e2e
  `test_settings_modal_exposes_sim_workers` (Playwright, POST intercepted so the
  repo `.env` is never written by a test).
- E2E harness fix: the child server now boots with an empty `DOTENV_PATH` — the
  repo `.env` carries `DISCORD_TOKEN`, which the fixture's env-var strip did not
  cover, so boot spent ~15s on a Discord login and blew the 30s deadline (the
  pre-existing "e2e server-start error"). Deadline raised to 60s.
- Docs: README "Parallel execution" subsection, `SIM_WORKERS` in the config
  table, known-limitations entry updated.
- Full suite: 565 passed; the 8 failures are all pre-existing on pristine HEAD
  (6 sim_regression baseline drift, chain_fetcher GEX tolerance, FOMC date; the FOMC date
  failure is fixed since the December 12, 2026 session) —
  verified by stashing this change and re-running.

---

## Session: September 7, 2026 - Strategy-tuning skill + sim_tune.py runner

- Added `sim_tune.py` (repo root): deterministic variant runner for agent-driven
  strategy tuning. Takes a `variants.json` spec (global dataset/run/stress blocks +
  named knob variants), injects overridden `Strategy` objects in memory via the
  `state` stub (never writes `config/strategies.json`), runs one `execute_pipeline`
  call per variant, and writes `results.csv` / `results.json` into an experiment
  folder. Always runs the live config as the `baseline` control first; validates the
  knob whitelist up front and refuses sim-unsupported gates (trend, atm_iv,
  non-bull_put) before any compute; warns if `spx_fan` differs across variants
  (common-random-numbers check).
- Added project skill `.claude/skills/strategy-tuning/` (SKILL.md + references):
  a five-phase methodology — scope/freeze, baseline + noise floor, diagnose from
  the exit-reason breakdown, one-knob-at-a-time rounds with keep/revert decision
  log, multi-seed robustness gate, then a propose-only JSON diff report. Judgment
  over brute force: the agent picks the binding knob per round; the runner just
  executes deterministically. Includes the knob taxonomy (sim-consumed subset,
  effect directions, quantization traps) and the future family-mode extension
  design.
- Reproducibility property relied on by the methodology: for identical
  (seed, dataset, n_paths, single sweep cell) the sim replays bit-identical spot
  paths across strategy-knob variants (`SeedSequence(entropy=cfg.seed,
  spawn_key=(ci, ch))`; no RNG in the strategy engine), so per-round deltas are
  attributable to knobs alone.
- Tests: `tests/test_sim_tune.py` (10 tests) — knob whitelist/unset semantics,
  fail-fast on unsupported strategies, CRN `spx_fan` equality, byte-identical
  results across invocations, config-file-untouched guarantee, CSV/JSON schemas,
  multi-seed rows, CLI smoke end-to-end. Full suite: 551 passed; the 2 pre-existing
  failures (chain_fetcher GEX tolerance, FOMC date, fixed since the December 12, 2026
  session) and the e2e server-start error
  are unrelated to this change.
- README: new "Strategy tuning (agent workflow)" subsection under Simulation.

---

## Session: April 10, 2026 - Current update

- Added a broad backend refactor and new core service modules: `account_manager.py`, `app_state.py`, `chain_manager.py`, `config.py`, `ib_connection.py`, `order_manager.py`, `price_bars.py`, `risk_free.py`, `ws_handler.py`.
- Introduced a full frontend asset refresh in `static/css/` and `static/js/`, including updated option chain behavior, charts, order entry, strategy builder, session handling, and websocket integration.
- Added test coverage under `tests/` for account manager, chain fetcher, config, market hours, order placement, and risk-free functionality.
- Updated tracked code in `.gitignore`, `chain_fetcher.py`, `gex_calculator.py`, `requirements.txt`, `server.py`, and `static/index.html`.
- `.gitignore` now ignores `_old.*` and `*todo*` artifacts.
- Refreshed `requirements.txt` for the revised backend and new test dependencies.

---

## Bug Fixes

### Session: April 7, 2026 - RTH/GTH Mode, Refresh Cache, Graceful Shutdown, Viewport-Centered Chain Stream

#### GTH incorrectly showing LIVE mode and updating SPX intraday bars
**Problem:** During Global Trading Hours (GTH), the dashboard still showed LIVE mode and continued intraday bar updates as if SPX were in-session.

**Root cause:** SPX ticker updates unconditionally flipped `data_mode` to `"live"`, and the bar push loop did not strictly gate updates to RTH-only behavior.

**Fix (`server.py`):**
- SPX tick processing now sets live mode only during RTH (`is_within_rth()`).
- Outside RTH, mode is forced/kept as historical.
- Intraday bar generation now runs only when `data_mode == "live"` and during RTH.
- Status loop includes a safety guard to keep non-RTH mode historical.

Result: in GTH, dashboard mode remains historical and intraday chart stays on the last completed regular session.

#### Off-hours GEX spot did not consistently reflect ES-derived SPX regime
**Problem:** In off-hours contexts, behavior could drift back toward SPX-live assumptions.

**Fix (`server.py`):**
- Preserved ES-derived spot path for non-live mode and prevented SPX off-hours ticks from forcing live mode.

Result: GEX off-hours spot behavior stays aligned with ES-derived SPX logic.

#### Manual option-tab refresh did not guarantee full qualification reset
**Problem:** Manual refresh from the Option Chain tab did not explicitly clear qualification cache state before re-fetching.

**Fix (`chain_fetcher.py`, `server.py`):**
- Added `clear_qualification_cache(reason=...)` helper.
- On `refresh_chain` WebSocket command, server now clears qualification cache before triggering refresh.

Result: manual refresh now forces clean re-qualification from scratch.

#### Ctrl+C / terminate shutdown handling
**Problem:** Server shutdown relied mainly on default behavior and could be less explicit under different termination paths.

**Fix (`server.py`):**
- Added signal handlers for `SIGINT`, `SIGTERM`, and `SIGBREAK` (Windows where available).
- First signal requests graceful exit (`server.should_exit = True`), second signal forces exit.
- Added final loop teardown path: cancel pending tasks, await cancellation, shutdown async generators, close event loop.

Result: cleaner and more deterministic service shutdown on Ctrl+C / terminate.

---

## Features

### Session: April 7, 2026 - Viewport-Centered Option Chain Livestream

**Goal:** Stream live option quotes around the strikes the user is currently viewing, not only around current SPX.

**Backend (`server.py`):**
- Added viewport center state: `viewport_center_strike`, `viewport_center_last_ts`.
- Added WebSocket message handling for `viewport_center:<strike>`.
- Added server-side throttling (`VIEWPORT_CENTER_MIN_INTERVAL`, default 0.2s).
- `chain_stream_loop()` selection center now uses viewport center when available on chain tab, otherwise falls back to spot.

**Frontend (`static/index.html`):**
- Added center-strike detection from `#chainTableWrap` visible midpoint.
- Added throttled center reporting to server (200ms client throttle).
- Sends center updates on:
  - option-chain scroll,
  - chain tab activation,
  - chain table rerender,
  - ATM auto-scroll,
  - WebSocket reconnect,
  - window resize (while on chain tab).

Result: as users scroll the option chain, live subscriptions migrate to strikes near the visible center of the screen.

### OI Always Zero
**Problem:** Server logged "OI is all zeros" despite real open-interest data being visible in TWS.

**Root cause:** `ib.reqMktData(..., snapshot=True)` silently ignores `genericTickList`, so tick type 101 (open interest) was never requested. Additionally the code was reading `ticker.openInterest`, a field that does not exist on ib_insync `Ticker`.

**Fix (`chain_fetcher.py`):**
- Switched `_snapshot_batch` to `snapshot=False` with `genericTickList='101'` and manual `cancelMktData` after a 12-second timeout.
- `_ticker_to_option_data` now reads `ticker.callOpenInterest` (calls) / `ticker.putOpenInterest` (puts) — both are `float`, `nan` when not yet received.
- Added OI summary log line: `"Fetched data for N options — OI: X/N contracts with non-zero OI, total OI=..."`.

---

### Hotfix: Intraday bars gap during RTH
**Problem:** When the server started during Regular Trading Hours (RTH) the price chart only showed a few recent live bars (gap between historical data and now), leaving most of the session empty.

**Root cause:** Historical fetch used a fixed future `endDateTime` (e.g. 16:30), which causes IB to return only fully processed bars (30–60 minute lag) and not the most-recent intraday minutes. Also, startup historically-only logic skipped seeding today's bars when starting during RTH.

**Fixes (server.py / static/index.html):**
- Always fetch intraday bars at startup so the chart is seeded with today's session (or the last session when outside RTH).
- During RTH, call IB historical with `endDateTime = ""` so IB returns bars up to the current minute.
- Preserve `data_mode = "live"` if live ticks have already been detected (avoid regressing to historical mode).
- Prevent duplicate minute bars at the historical/live seam: live push now dedupes before appending and inherits partial last-bar OHLC when appropriate.
- Frontend: fully filled candle bodies (no alpha transparency) and a clear vertical session-start marker with a date label when prior-day bars are present.
- UI accessibility: added IV Smile title help indicator with hover/focus tooltip for delta-decay efficiency definition and fixed literal `\n` to actual line breaks.
- Added GEX chart title help tooltip for GEX meaning, and hover titles for Call Wall/Put Wall/Gamma Flip/Max Pain/Net GEX badges; MM regime badge hover text also present.

Result: the price chart now fills the full session from 09:30 through the current minute immediately after startup, with no 12:30→13:30 hole.

---

### Dashboard Snapshot First, Chain Stream Second
**Problem:** Chain streaming could begin before the initial dashboard snapshot was fully loaded, causing the dashboard to remain empty until the next refresh.

**Fix:** Startup now forces one full chain snapshot before starting option-chain live streaming. The dashboard snapshot refreshes on a fixed 5-minute cadence independent of the option-chain stream.

**Implementation:**
- `server.py` startup now triggers an immediate snapshot and waits for `latest_gex` + `chain_data` before starting `chain_stream_loop()`.
- The snapshot loop uses `SNAPSHOT_REFRESH_SECONDS` (default 300) and is no longer tied to active tab state.
- `gex` messages are broadcast for dashboard updates regardless of whether the chain tab is active.

---

### Error 321 on Snapshot Request
**Problem:** IB returned Error 321 when `genericTickList` was set with `snapshot=True`.

**Fix:** `snapshot=False` is required for any non-empty `genericTickList`. The batch function now streams data and cancels subscriptions manually.

---

### ES Contract Ambiguity on Qualify
**Problem:** Calling `ib.qualifyContracts()` on a generic `Future('ES', 'CME', 'USD')` returned multiple contracts, causing an exception.

**Fix (`server.py` — `setup_es_subscription`):** Use `reqContractDetails` on the generic Future, filter results to unexpired contracts, sort ascending by expiry, and use `details[0].contract` directly — no re-qualification needed.

---

### Historical Bars Duration Format
**Problem:** IB rejected `'10 mins'` as a duration string, causing Error 321 on historical data requests.

**Fix (`server.py`):** Use IB's required format: `'600 S'` (integer + space + unit).

---

## Features

### ±8σ Strike Range Filter
Chain fetch now filters strikes to within **±8 daily standard deviations** of spot (previously ±10σ), using the runtime-computed annualised vol. This reduces the number of contracts fetched while still covering all practically relevant strikes.

**File:** `chain_fetcher.py` — `_strike_range_for_std_devs`, `fetch_option_chain(std_dev_range=8.0)`

---

### Net GEX Value + MM Hedging Regime
The GEX chart and levels strip now display:

- **Net GEX** badge: total net gamma exposure formatted as `+1.23B` / `-450M` / `+12.3K`.
- **MM Regime** badge: `CONVERGING ▼` (green, Net GEX > 0 — market makers are short gamma, hedging acts as a stabiliser) or `DIVERGING ▲` (red, Net GEX < 0 — hedging amplifies moves).
- **Annotation box** (top-right of GEX chart): shows Net GEX value + regime label with a colour-coded border (green/red).

**Files:** `gex_calculator.py` (`GEXResult.net_gex`), `static/index.html` (badges + Plotly annotation).

---

### ES-Derived Off-Hours SPX Price
When markets are outside RTH (09:30–16:15 ET), the dashboard derives a synthetic SPX price from the ES front-month futures move:

```
spx_derived = spx_last_close × (1 + (es_now − es_baseline) / es_baseline)
```

- `es_baseline` = ES price at the last SPX close (~16:15 ET), fetched from 600 seconds of 1-minute TRADES bars.
- ES front-month contract is selected via `reqContractDetails`, filtered to unexpired, sorted by expiry (nearest first).
- The GEX chart spot line label changes to **"ES derived SPX: XXXX"** (yellow) during off-hours and **"SPX: XXXX"** (white) during live.

**Files:** `server.py` (`AppState.es_*`, `setup_es_subscription`, `fetch_es_baseline`, `on_pending_tickers`), `static/index.html` (spot line label colour).

---

### Strategy Builder Delta + Strike Sigma UX
- Added combined strategy delta in the Strategy Builder summary and per-leg delta display in the strategy table.
- Backend now includes expiry-based sigma metadata in `chain_quotes` (`expiration_raw`, `tte_years`, `sigma_move`) plus per-strike `sigma_distance_abs` and `sigma_distance_signed`.
- Frontend renders strike-cell sigma buckets and hover tooltips, and updated wall marker borders so Call Wall has a green left border, Put Wall has a red right border, and the ATM strike is marked with white borders on both sides.

**Files:** `server.py`, `static/index.html`.

---

### Chain Fetch Progress — Startup Spinner Overlay
During the initial chain fetch (before any GEX data is available), the GEX chart panel shows a centred rotating loading circle with a darkened background overlay.

**Behaviour:**
- Spinner appears on startup/reconnect only — recurring background refreshes run silently.
- Phase text updates: *Qualifying contracts…* → *Streaming market data…* → *Computing GEX…*
- Sub-text shows batch progress: *Batch N of M* during the streaming phase.
- Server broadcasts `chain_progress` WebSocket events with `phase` / `batch` / `total_batches` / `pct`.

**Files:**
- `server.py`: broadcasts `chain_progress` events at start, each batch, and completion.
- `chain_fetcher.py`: `fetch_option_chain(progress_callback=...)` — async callback called after each batch.
- `static/index.html`: `.gex-loading` CSS overlay, `#gexLoading` HTML element, `handleChainProgress(data)` JS function.

**Suppression logic (`index.html`):**
```js
// only show overlay if no GEX data received yet
if (state.gex) return;
overlay.classList.remove('hidden');
```

---

## Session: April 1, 2026 — IV Smile & Synchronized Charts

### Added 3rd Chart with IV Smile & Delta-Decay Efficiency
**New dashboard chart:** IV Smile & Delta-Decay Efficiency — displays implied volatility curves and delta-decay efficiency metrics across strikes.

**UI Layout:**
- **Top subplot (Calls):** Call IV curve (green) + Call efficiency = |charm| / |delta| (yellow, dotted)
- **Bottom subplot (Puts):** Put IV curve (red) + Put efficiency (yellow, dotted)
- **Key lines:** Spot price (white dotted), Call Wall, Put Wall, Gamma Flip (dashed)
- **Hover tooltip:** Strike, IV %, Delta, Charm, Efficiency
- **Loading spinner:** Synced with GEX chart during initial option chain fetch

**Data Computation (`gex_calculator.py`):**
- Added **Black-Scholes delta calculation** — no scipy dependency (uses `math.erf` for norm CDF)
  - `_norm_cdf()` — standard normal CDF
  - `_bsm_delta()` — European option delta at any S, K, T, σ, r
  - `_compute_charm_fd()` — delta decay rate via 15-minute finite-difference

- Extended `GEXResult` dataclass to hold per-strike IV, delta, charm, and efficiency data
- Updated `compute_gex()` signature to accept `time_to_expiry_years` and `risk_free_rate` parameters
- Added `_build_smile_data()` function — formats smile data for frontend (strike-level IV, delta, charm, efficiency)

**Time-to-Expiry Calculation (`server.py`):**
- For 0DTE: minutes remaining until 16:00 ET close, converted to trading-year fractions
- For multi-day expirations: calendar days remaining × (390 min/day) / (390 × 252 trading days/year)
- Passed to `compute_gex()` for charm calculation

**Frontend (`static/index.html`):**
- New `initSmileChart()`, `updateSmileChart()` functions
- Grid layout: 3 rows (price:gex:smile = 1:1:1)
- Responsive margins and font sizing for mobile/desktop

### Synchronized Horizontal Zoom Between GEX & Smile Charts
Both charts compute a **common x-axis range** from the smile data strikes and apply it to their respective x-axes.

**Sync Logic:**
- GEX chart zoom event → updates Smile chart's xaxis + xaxis2 range
- Smile chart zoom event → updates GEX chart's xaxis range
- Both charts always show identical strike price positions (pixel-perfect alignment)
- Example: strike 5600 is now at the same horizontal pixel location in both charts

**Implementation:**
- Event listeners on `plotly_relayout` for both charts
- Sync applies to both zoom and auto-range operations
- Common range calculated as `[min(strikes) - 1%, max(strikes) + 1%]` for padding

### Enhanced GEX Chart Metrics
**Updates to GEX chart:**
- Added **Net GEX line** (yellow) overlaid on call/put bars for visual clarity
- Enhanced top-right annotation box with:
  - **Call OI** (green) / **Put OI** (red) — total for all strikes
  - **P/C OI Ratio** — put OI / call OI (green if ≤1, red if >1)
  - **Call GEX %** — call GEX / gross GEX (green if ≥50%, red if <50%)
- Hover tooltips now include:
  - Call/Put GEX values
  - Call/Put OI per strike
  - Call/Put volume per strike

**Extended `GEXResult` dataclass:**
- Added `call_oi_by_strike`, `put_oi_by_strike`, totals
- Added `call_vol_by_strike`, `put_vol_by_strike`, totals
- Added IV, delta, charm maps: `call_iv_by_strike`, `put_iv_by_strike`, etc.

### Tightened Strike Filtering
Changed default `std_dev_range` from **8.0 to 5.0** in `chain_fetcher.py`:
- Covers ±5 daily standard deviations (~99.99% of probability mass)
- Reduces fetch time by ~30-40% compared to ±8σ
- Lower memory footprint, faster computation

### Minor Updates
- Updated FastAPI title: "SPX 0DTE GEX Dashboard" → "SPX 0DTE Option Dashboard" (reflects broader feature set)
- Updated [README.md](README.md) title to match

---

## Session: April 14-15, 2026 — Monthly SPX GEX Toggle

### 0DTE ↔ Monthly SPX GEX Mode Toggle on Dashboard

**Goal:** Add a segmented toggle ("0DTE | Monthly") on the Dashboard GEX chart panel so both the GEX-by-strike chart and IV Smile chart can display either the current 0DTE SPXW chain or the monthly SPX option chain (3rd Friday expiry). The price chart and header badges remain fixed to 0DTE data.

**Implementation:**

#### `chain_fetcher.py`
- `fetch_option_chain()` now accepts a `trading_class: str = 'SPXW'` parameter; the IB `Option` contract constructor uses the passed value instead of hardcoded `'SPXW'`.
- Added `_monthly_qualification_cache = QualificationCache()` — a separate qualification cache for SPX contracts to prevent collisions with the SPXW cache. Cache selection is driven by `trading_class`.
- `clear_qualification_cache(monthly: bool = False)` — clears either cache.
- Added `get_monthly_chain_params(ib, underlying)` — calls `reqSecDefOptParamsAsync`, filters for `tradingClass='SPX'` and `exchange='SMART'`, returns expirations/strikes.
- Added `find_monthly_expiration(expirations)` — calculates the 3rd Friday of the current month using `timedelta`. If that date is already past, returns next month's 3rd Friday. Falls back to the first expiration ≥ today. Verified: April 2026 → `20260417`.

#### `app_state.py`
- Added 8 new fields: `gex_mode`, `monthly_expiration`, `monthly_expirations`, `monthly_strikes`, `monthly_gex_result`, `monthly_latest_gex`, `monthly_chain_data`, `monthly_last_fetch_ts`.

#### `ib_connection.py`
- Added `setup_monthly_chain_info(ib, state)` function — calls `get_monthly_chain_params()` and `find_monthly_expiration()` at startup to populate `state.monthly_expirations`, `state.monthly_strikes`, `state.monthly_expiration`.

#### `chain_manager.py`
- Added `MONTHLY_CACHE_TTL = 600` (10 minutes).
- Added `monthly_gex_fetch(ib, state, broadcast_fn)` — on-demand async function that:
  - Returns cached data immediately if fresh (< TTL).
  - Otherwise calls `fetch_option_chain(..., trading_class='SPX')`, handles OI=0 fallback, computes `tte_years` (minutes-to-close for same-day expirations, else calendar days/252), calls `compute_gex()`, stores in `state.monthly_*` fields.
  - Broadcasts `{"type": "monthly_gex", ...}` and `{"type": "monthly_gex_progress", ...}`.

#### `ws_handler.py`
- `init` payload extended with `"gex_mode"`, `"monthly_gex"`, and `"monthly_expiration"`.
- New message handlers:
  - `set_gex_mode:monthly` → sets `state.gex_mode = "monthly"`, fires `asyncio.create_task(monthly_gex_fetch(...))`.
  - `set_gex_mode:0dte` → sets `state.gex_mode = "0dte"`, re-broadcasts cached 0DTE GEX if available.

#### `server.py`
- Startup lifespan and `/api/reconnect_ib` endpoint call `await setup_monthly_chain_info(ib, state)` after `setup_chain_info`.
- `/api/state` response includes `"gex_mode"`, `"monthly_gex"`, `"monthly_expiration"`.

#### `static/index.html`
- GEX chart title replaced with `<span id="gexChartLabel">` + segmented toggle:
  ```html
  <span class="gex-mode-toggle" id="gexModeToggle">
      <button class="gex-mode-btn active" data-mode="0dte" onclick="setGexMode('0dte')">0DTE</button>
      <button class="gex-mode-btn" data-mode="monthly" onclick="setGexMode('monthly')">Monthly</button>
  </span>
  ```
- IV Smile chart title wrapped in `<span id="smileChartLabel">` for dynamic text updates.

#### `static/js/state.js`
- Added 3 fields: `gexMode: '0dte'`, `monthlyGex: null`, `monthlyExpiration: ''`.

#### `static/js/charts.js`
- `updateGexChart()` and `updateSmileChart()` now resolve `gexData = state.gexMode === 'monthly' ? state.monthlyGex : state.gex` before rendering — all `state.gex.*` references replaced with `gexData.*`.
- Added `setGexMode(mode)` — validates mode, updates `state.gexMode`, calls `updateGexModeToggle()`, sends `set_gex_mode:<mode>` over WS, re-renders charts.
- Added `updateGexModeToggle()` — syncs `.active` class on toggle buttons; updates `gexChartLabel` and `smileChartLabel` text to include monthly expiration date when in Monthly mode.
- Added `handleMonthlyGexProgress(data)` — shows/hides `gexLoading`/`smileLoading` overlays during monthly fetch; suppressed if `monthlyGex` data already cached.

#### `static/js/strategy-builder.js`
- Added `monthly_gex` message case — stores `state.monthlyGex`, formats expiration display string, calls `updateGexModeToggle()`, triggers chart re-renders if in Monthly mode.
- Added `monthly_gex_progress` message case — calls `handleMonthlyGexProgress(msg.data)`.
- `handleInit()` restores `gex_mode`, `monthlyGex`, `monthlyExpiration` from init payload and calls `updateGexModeToggle()`.

#### `static/css/charts.css`
- Added `.gex-mode-toggle` and `.gex-mode-btn` styles — segmented button control with dark theme (`#1e293b` background, `#22c55e` active state with `#0f172a` text).

**Design Decisions:**
- Monthly data is fetched **on-demand** (not looped) to conserve IB market data lines.
- 10-minute TTL prevents redundant full chain fetches while keeping data reasonably fresh.
- Separate qualification caches prevent SPXW/SPX contract metadata from colliding.
- Price chart (1st graph) and header badges are always driven by 0DTE data regardless of mode.

**Files:** `chain_fetcher.py`, `chain_manager.py`, `app_state.py`, `ib_connection.py`, `ws_handler.py`, `server.py`, `static/index.html`, `static/js/charts.js`, `static/js/strategy-builder.js`, `static/js/state.js`, `static/css/charts.css`

**Result:** Toggle appears in the GEX chart title bar. Clicking "Monthly" triggers an on-demand fetch of the SPX monthly chain (3rd Friday expiry), renders GEX-by-strike and IV Smile for that contract, and labels both chart titles with the expiration date. Clicking "0DTE" instantly reverts to the live 0DTE SPXW data. 91/92 tests pass (1 pre-existing BSM precision failure unrelated to this feature).

---

## Architecture Notes

- **IB data flow:** `ib.pendingTickersEvent` (async) → `on_pending_tickers` → updates `state.spx_price` / `state.es_price` → derives ES-based SPX when not in RTH.
- **Chain loop cadence:** every `CHAIN_REFRESH_SECONDS` (default 60 s); skipped during the CBOE daily maintenance gap (17:00–20:15 ET).
- **Vol estimate:** `compute_annual_vol()` fetches 30 days of daily bars from IB and computes annualised historical vol; falls back to 20% if unavailable.
- **Mode labels:** `state.data_mode` = `"live"` | `"historical"` | `"initializing"` — broadcast in every `status` and `gex` WebSocket message.

---

## Native API spike

Task 1 of the native ibapi migration: spike latency probe comparing native `ibapi` vs `ib_insync` against TWS paper (`127.0.0.1:7497`). Throwaway probe lives in `tests/spikes/spike_native_latency.py` (not wired into the app). Run with `python tests/spikes/spike_native_latency.py` (native) or `python tests/spikes/spike_native_latency.py --insync`.

**Method:** The brief's far-OTM SPXW call (strike 100, exp 20260918) is **not listed** — TWS returns error 200 "No security definition has been found". Per the controller ruling, the probe falls back to qualifying AAPL and placing a resting GTC buy-limit at $5.00 (AAPL ~$200 — can never fill), measuring orderStatus latency identically, then cancelling. Every run exercised the fallback. `details_ms` times the successful `reqContractDetails` request itself (native from `req_t0`, insync from the `reqContractDetailsAsync` call), so both sides measure the same round trip. The brief's `time.sleep(8)` was raised to a `TOTAL_TIMEOUT = 12 s` cap; runs complete in ~1 s (insync), ~1 s (native, immediate error path) or ~5.5 s (native, watchdog path when the error-200 response took >5 s).

**Latencies (single-shot, 1 order each, paper):**

| metric | native ibapi | ib_insync |
|---|---|---|
| connect → nextValidId | 5.8 / 7.8 / 9.6 ms | 117.1 / 120.2 / 313.4 ms |
| reqContractDetails (AAPL) | 80.8 / 81.2 ms | 73.9 / 75.0 / 83.7 / 84.0 ms |
| placeOrder → orderStatus(PreSubmitted) | 115.7 / 121.2 / 121.5 ms | 108.0 / 112.4 / 226.6 ms |

**Result:** premise validated. Native `ibapi` is dramatically faster at connection establishment — `connect→nextValidId` ~6–10 ms vs ~117–320 ms for ib_insync (roughly 15–50×). `reqContractDetails` and `placeOrder→orderStatus` latencies are on par (~80 ms and ~115–120 ms native vs ~75–84 ms and ~108–227 ms insync); both are dominated by TWS/SMART network round-trip time, with ib_insync showing noticeably higher variance. No latency penalty in native ibapi that would block the migration; the one caveat is that an unlisted-contract `reqContractDetails` produces error 200 and can take up to ~5 s to respond, which the client wrapper will need to treat as a "no contract found" condition.

*Note (Task 19):* the throwaway probe `tests/spikes/spike_native_latency.py` was deleted per the Task-19 controller ruling — its purpose was served and it was the last ib_insync dependency besides the explicitly manual `tests/manual_spread_probe.py`.

---

## Native API migration — snapshot latency

Task 19 (full-suite parity + extended paper smoke, 2026-08-21). Paper TWS on `127.0.0.1:7497`, expiry `20260821`, 720 strikes available, 191 quote rows broadcast.

### Full suite
`python -m pytest -v` → **165 passed, 1 failed** (~10 s). The single failure is the pre-existing `test_chain_fetcher.py::test_compute_gex_uses_bsm_gamma_when_ib_gamma_missing` — a BSM-gamma math-tolerance failure (`abs(0.5924) < 0.01`; off by ~0.59). Confirmed pre-existing: the test and `gex_calculator.py` both exist at the migration baseline (`62ab676`) and `gex_calculator.py` is untouched by the migration.

### ib_insync grep
No `ib_insync` import remains in production source. Remaining matches after deleting the spike are docstring/comment references ("No ib_insync." in `chain_fetcher.py`/`ib_connection.py`) and one real import in `tests/manual_spread_probe.py:27` (`from ib_insync import ...`) — an explicitly manual probe (docstring: "not part of the automated pytest suite") that `test_manual_spread_probe.py` imports; it is the last live ib_insync dependency to resolve in Task 20 (hard cut).

### Chain snapshot latency (native bridge)
| metric | measured |
|---|---|
| full snapshot `starting` → `done` | **~30 s** |
| `qualifying` → `done` | ~20 s |
| 8 fetch batches (`fetching` 1/8→8/8) | ~17.5 s (~2.2 s/batch) |
| `computing` → `done` | ~0.02 s |
| post-reconnect snapshot | ~31 s |

vs the pre-migration ~60 s, the native bridge roughly **halves** full-snapshot time. The 6 s per-batch timeout ceiling is **not** the binding constraint — batches complete in ~2.2 s each. The bottleneck is the contract count (8 batches × ~50 contracts) plus ~10 s in the pre-qualify phase (`compute_annual_vol` over 30 days of daily bars + SPXW contract qualification).

### Order path (paper, driven over `ws://127.0.0.1:8000/ws`)
- **place** AAPL GTC buy-limit $5 → `order_status PreSubmitted` id 263, ack in ~0.43 s.
- **cancel** → `Cancelled` in ~0.10 s (IB code 202 "Order Canceled").
- **bracket stop-loss attach** (stopLoss 4.00/4.00) → parent id 264 `PreSubmitted` with message referencing stop child `orderId=265` (STP LMT). Child held at PreSubmitted (parent transmit=False, matching unit-test behavior `test_stop_order_stays_presubmitted_until_parent_fills`); on parent cancel the stop child cascaded to `Cancelled` ("Stop order cancelled (parent Cancelled)"). One benign race observed: IB code 10148 ("OrderId 265 ... cannot be cancelled, state: Cancelled") — the watcher tried to cancel the child just after IB had already cancelled it.

### Reconnect
`POST /api/reconnect_ib {"port": 7497}` → **HTTP 200** `{"status":"ok","port":7497}` in ~14.6 s. Streaming resumed (status / gex / chain_progress / chain_quotes all flowing; 0 actionable IB errors in the observation window) and a fresh snapshot completed in ~31 s.

### Shutdown
CTRL_BREAK_EVENT (SIGBREAK) → `Shutdown signal received (SIGBREAK); stopping server gracefully...` → `Shutting down...` → `Disconnected from IB` → `Server shutdown complete`; **exit rc=0**.

### Environment note (not a migration regression)
At startup the TWS data farms were mid-reconnect: historical bars and live ticks returned error 162 ("Historical Market Data Service ... connected from a different IP address"), 10197 ("No market data during competing live session") and 2103 ("Market data farm connection is broken") for the first ~3 min, so the startup snapshot wait timed out with `spx_price=0`. The app's retry loop recovered once a live SPX tick landed (spot 7676.40) and full snapshots then completed normally. The native bridge surfaced and logged every error; the app followed its documented retry path.

---

## Task 20 — hard cut: ib_insync removed (2026-08-21)

`ib_insync` is fully removed from the dependency surface. `requirements.txt` now installs the native `ibapi` client from the local TWS API source (`-e file:///C:/TWS%20API/source/pythonclient`, equivalent `pip install -e "C:\TWS API\source\pythonclient"`); `README.md` documents `ibapi` in the stack table and Quick Start.

**Probe removal:** `tests/manual_spread_probe.py` and its test `tests/test_manual_spread_probe.py` were deleted. The probe was an explicitly manual tool ("not part of the automated pytest suite"), built entirely on ib_insync's async object model (`IB()`, `connectAsync`, `qualifyContractsAsync`, `reqMktData`, `placeOrder`→`Trade`, `errorEvent +=`), and passed an ib_insync `IB()` into native `handle_place_order`/`handle_cancel_order`/`get_chain_params` — object models that no longer line up after Tasks 2–19. Its combo-construction logic (`build_payload`) is now implemented natively in `order_manager._place_multi_leg`; the other tested helpers were consumed only by the probe itself. Nothing in production referenced it.

**Verification:** `python -m pytest -v` → all pass except the pre-existing `test_chain_fetcher.py::test_compute_gex_uses_bsm_gamma_when_ib_gamma_missing` gex-math failure. `grep -rn "ib_insync" --include="*.py" .` → **0 matches** (docstring/comment references in `chain_fetcher.py`, `ib_connection.py`, and `tests/spikes/smoke_bridge_mock.py` were reworded). `python -c "import ibapi"` OK. `python -c "import server"` boots cleanly with ib_insync absent from the code path.

- Discord support: in-process bot (query / arm-disarm / live candidates, curated alert stream). Orders remain web-only — see `.superpowers/sdd/2026-08-25-discord-support/`.

## Session: September 30, 2026 - Trade log analysis port

- Ported the trade-log analysis engine from `trade_pnl_dashboard` into
  `spx_trade_desk/tradelog/` (`io/`, `domain/`, `analysis/`, `report/`), moving
  modules rather than rewriting them; the source repo's own 103-test suite passes
  with import-path changes only.
- Extracted `_build_calendar_matrix` out of the Streamlit UI module into
  `tradelog/domain/calendar.py`, so the MCP server no longer needs streamlit or
  plotly to build calendars (asserted by a subprocess isolation test).
- Added `spx_trade_desk/mcp/` — a FastMCP stdio server exposing 11 tools — and
  registered it in `.mcp.json` (Claude Code prompts for approval on first use).
- Added `tradelog/analysis/tagging.py`: scores reconstructed spreads against
  `config/strategies.json` entry conditions as pass / fail / unverifiable, with
  the short delta implied from the spread's own credit. Read-only.
- Added `pandas`, `pdfplumber`, `mcp` to `requirements.txt`; committed the SPX/VIX
  seed CSVs under `reports/data/` and gitignored `reports/output/`.
- Removed the duplicated OCC symbol builder in the PDF loader in favour of the
  shared `parse_option_symbol.build_occ_symbol`.
- Whole-branch review fix pass: the compliance tool now loads SPX/VIX closes so the
  delta gate is decidable (it previously reported every strategy as matching 0 fills,
  because a missing market frame left the delta permanently unverifiable); unpaired
  shorts are unverifiable rather than false failures; `exit_audit` measures a paired
  spread against its net credit (the live engine's stop rule) and labels the basis;
  outputs carry a `source` column because spread ids restart per file.
- Known minor gaps, deferred deliberately: `strategy_config_fingerprint(<directory>)`
  raises instead of reporting "no strategies configured"; the summary's
  `failure_counts` counts only failures, so a row with 0 failures and N unverifiable can
  read as clean to a skimmer; and no test pins a realistic credit/delta pair against a
  realistic band (the solver's own round-trip test covers its correctness).

## Session: September 30, 2026 - Trade log: `.xlsx` workbook loader

- Added `tradelog/io/load_xlsx.py`: reads the consolidated IBKR + E*Trade trade-log
  workbook (tabs `Index Options` / `Other Options` / `Stock & ETF` / `Other Transactions`)
  into the standard 11-column transaction frame, and routed `.xlsx` / `.xlsm` through the
  MCP server (`_load_file_from_path`, `_load_file_from_bytes`, pass 2 of `_load_and_merge`).
  Pass it by path, or as `data_base64` in `file_contents`.
- The sheet's conventions differ from every other loader's input, so the loader converts
  them: quantity is positive in the sheet and is signed here (Buy +, Sell -), because the
  engine's expire-inference only fires on a negative Sell quantity; `Net Amount` is already
  signed and is taken verbatim; `Buy*` / `Sell*` order types (Buy Open, Sell To Open,
  Buy To Close, ...) collapse to Buy / Sell while Cash Settlement, Dividend and Other Fee
  pass through by name.
- Commission is taken as recorded, which means different things per broker: IBKR's column
  includes all fees, while E*Trade's is only the broker's own charge (exchange fees are
  already in the recorded fill price). So commission is the column's magnitude and
  `gross_amount` is net with it added back, for both. The E*Trade CSV loader instead
  reports the whole gap between `qty x price` and the net as commission, so commission
  totals (and commission drag) differ between loading the same E*Trade trades as CSV and
  as workbook; that is known and accepted. Realized P&L uses `net_amount` and is the
  same either way.
- E*Trade option symbols (`SPXW MAR 10 '25 $5100 PUT`) are rebuilt as OCC from
  `Description` with the E*Trade CSV loader's own pattern. E*Trade rows take the same
  account id as an E*Trade CSV (the real id of a loaded E*Trade PDF, so those still dedup).
- Columns are matched by header name, so dashboard cells beside the ledger are ignored; a
  tab without the ledger header is skipped; each tab's data ends at its first blank `Date`.
- Decision: the workbook is a standalone ledger. Its IBKR account id is masked
  (`U***12345`), so it cannot be matched to a QFX statement's account; loading both would
  double count, and `_load_and_merge` now warns when it sees that combination. Mapping the
  masked id onto a real QFX account was considered and deliberately not built.
- The workbook carries no balances, so capital falls back to `initial_capital` or the
  $100,000 default, as with an E*Trade CSV. `analyze_strategy_compliance` stays QFX-only (no
  intraday timestamps in the workbook); `generate_monthly_report` accepts the workbook, see the
  next entry.
- Added `openpyxl>=3.1` to `requirements.txt` (it was installed but undeclared).
- Tests: `tests/test_tradelog_io_xlsx.py` (37), built from a synthetic workbook, no real
  statement data. Covers the shape, every conversion above, input forms (path / bytes /
  buffer / base64), bad input becoming a warning, the QFX double-count warning,
  `get_transaction_summary` / `compute_daily_pnl` end to end, and that the same E*Trade
  trades load with identical identity columns (symbol, quantity, price, net) from the
  workbook and from the E*Trade CSV, with commission deliberately not compared.
  Each conversion rule was mutation-checked: breaking it makes a test fail.
- Known, pre-existing, not changed: the E*Trade CSV loader has no `Buy To Close` mapping,
  so it would load such a row with zero P&L (the workbook loader handles it). (The bare
  `KeyError: 'is_option'` that `generate_monthly_report` raised for any non-QFX input is fixed
  in the next entry.)

## Session: October 1, 2026 - Repository hygiene audit (public repo)

- Scope: the working tree, ignored files, every commit on every ref, PR/issue text, and the
  repo's forks. Method: path sweep, secret-pattern scan of each history diff, and a search
  for every `.env` value across all revisions.
- No credential ever reached git. The Discord token and IDs live only in the git-ignored
  `.env`; none appears in any revision, PR or issue.
- Found and fixed: the live parameters of one strategy were quoted in the strategy-tuning
  skill docs (knobs table, eval prompts, a BEFORE/AFTER example) and a real strategy name
  was used as test data; a partially masked real broker account id and real commission
  totals were in the in-progress `.xlsx` docs and tests. All replaced with placeholders
  (`MyStrategy`, "see config", the synthetic account id `U***12345`).
- Policy: tracked docs, tests and skills never quote values read from
  `config/strategies.json`, a broker statement or the account panel. Test account ids are
  synthetic. A screenshot of the live Account tab is acceptable only for a paper account.
- `.gitignore` now also covers `.env.*`, `*.tmp` (the stores write `config/strategies.tmp`
  and `.env.tmp` while saving), `config/strategies.*`, statement types (`*.qfx *.ofx *.qbo
  *.xlsx *.xlsm *.xls *.pdf`) and directories, key material, `.mcp.json`,
  `.claude/settings.local.json`, `.playwright-mcp/`. `.mcp.json` pins a machine-specific
  interpreter path, so it is untracked; copy `.mcp.json.example`. `docs/superpowers/` was
  already ignored but still tracked; it is now untracked (files stay on disk).
- GitHub: history was rewritten with `git filter-branch` (index-filter, 225 commits, five
  branches force-pushed; a full bundle backup was taken first) to drop the values and
  `.mcp.json` from every commit. Limits a push cannot fix: GitHub's own `refs/pull/*` heads
  for three merged PRs still hold the pre-rewrite commits, and one third-party fork copied
  the skill docs before the rewrite. The first needs a GitHub Support request.
- Follow-up: `*.csv` is now ignored except `reports/data/` and `tests/fixtures/` (IBKR and
  E*Trade exports are CSV). A local `.git/hooks/pre-commit` (POSIX sh, not versioned, not
  pushed) rejects staged statement/data files (`csv tsv pdf xlsx xlsm xls qfx ofx qbo`
  outside those two folders), anything under the repo-root `data/` directory (local market data,
  added October 5, 2026; `reports/data/` is unaffected) and secrets (`.env*`, `config/strategies.*`,
  `config/sim_smile.json`, `.mcp.json`, key files) even after `git add -f`. Deliberate
  override: `git commit --no-verify`. A fresh clone does not have the hook.

## Session: October 1, 2026 - Monthly report from the `.xlsx` trade log

- `generate_monthly_report` / `build_report` now accept the trade-log workbook as well as a QFX statement.
  Any other file type is rejected up front with a message naming the file and the accepted types (this
  replaces the bare `KeyError: 'is_option'` a CSV used to produce). Design:
  `docs/superpowers/specs/2026-10-01-xlsx-monthly-report-design.md` (local planning doc).
- Decision: **position direction is not inferred.** A date-only ledger cannot say whether a contract that was
  both bought and sold in one day was a short bought back or a long sold. Two structural rules were tried on a
  real year-long ledger and rejected: the "higher strike of a matched spread is the short" rule disagreed with
  an independent net-position signal more often than not, and anchoring on one-sided legs gave clear evidence
  for only a minority of the fully closed contracts. Those contracts are exactly the stops and early exits, so
  a wrong label would corrupt the analysis that needs direction. A workbook report is therefore day-level.
- Workbook report: SPX/SPXW option rows only (stocks, dividends, fees and other underlyings are excluded);
  sections 1-6, the day-level bootstrap and Monte Carlo are exact; sections 7 (structure), 9 (stops/re-entry)
  and 11 (Kelly) show a "Needs QFX timestamps" notice and the gap-stress table is omitted;
  `report_data` carries `source` and `unavailable_sections` and nulls for the unavailable blocks. A provenance
  box states the source, accounts, scope, capital (assumed unless `initial_capital` is passed) and coverage
  (contract-days and how many closed within the same day).
- New tool parameters: `account_filter` (default `"All"`) and `initial_capital` (default 100,000, workbook
  only; ignored with a warning for a QFX). `month` slices one month and the earlier months in the same
  workbook feed the cross-month table and pooled significance. `ytd_*` is rejected with a workbook.
- Structure: `tradelog/report/report_inputs.py` holds `ReportInputs` and the QFX / workbook loaders;
  `build_report` consumes the bundle and the position-dependent computation moved verbatim into
  `_position_analytics`. The QFX HTML and `report_data` are unchanged, pinned by a golden snapshot
  (`tests/test_tradelog_report_characterization.py`, written before the refactor, market data faked).
- Tests: `tests/test_tradelog_report_inputs.py`, `tests/test_tradelog_report_workbook.py`, shared invented
  workbook in `tests/ledger_fixture.py` (no real data). Full suite (browser e2e excluded): 853 passed, 2 failed. Both failures are pre-existing and identical on
  pristine master (`test_chain_fetcher::test_compute_gex_uses_bsm_gamma_when_ib_gamma_missing`,
  `test_market_hours::TestIsFomcDay::test_known_fomc_date`: `params.yaml` lists only 2026-01-28 for the January
  meeting while the test expects both days).
- Known and unchanged: the bundled SPX/VIX cache ends 2026-07-31, and an online run (`offline=False`)
  rewrites it; the E*Trade CSV loader's missing `Buy To Close` mapping.

## Session: October 1, 2026 - Review of the workbook loader and report

- A line-by-line review of the `.xlsx` loader and the workbook report found four defects, fixed with tests
  (the regression tests fail against the old code):
  - the caller-supplied `label` was interpolated into the section-8 HTML unescaped (workbook branch, and the
    same pre-existing line on the QFX branch); it now goes through `esc()`;
  - a header repeated further right on the sheet (a dashboard) shadowed the ledger column because the last
    occurrence won; the first occurrence now wins;
  - rows whose Date is not a valid date (an Excel serial number, malformed text) were dropped with no trace;
    they are now counted, logged, returned as a warning by the MCP loaders and `generate_monthly_report`, and
    stated in the report's provenance box (`source.skipped_rows`);
  - the `generate_monthly_report` tool tests wrote into the real `reports/output/`; they now use a temp dir.
- Open, not fixed (low): a blank `Date` still ends a tab's data block by design; `build_report`'s `ValueError`
  is reported to the MCP client as a plain error (a dedicated exception type would not mask internal bugs); the
  CLI prints a traceback instead of the message and has no `--account` / `--initial-capital`; `.ofx` is
  rejected by the extension gate; the loader reads each whole sheet before slicing; ytd validation exists in
  both the tool and `load_report_inputs`; the older server tests still write into `reports/output/`.

## Session: October 1, 2026 - `analyze_strategy_compliance` hung over MCP on Windows

- Symptom: the first `analyze_strategy_compliance` call from Claude Code never returned, while the same
  function called in-process finished in under 2 s. Every other tool answered normally.
- Root cause (reproduced with a stdio client and a `faulthandler` stack dump of the server): the tool
  imported `tradelog.analysis.tagging` lazily, and tagging imports `scipy.optimize`. The server's main
  thread was stuck loading scipy's BLAS extension (`scipy.linalg.blas`, `create_module`). On Windows,
  FastMCP's stdio transport keeps a worker thread in a synchronous `ReadFile` on the stdin pipe while a
  tool runs; the DLL's runtime initialisation queries the std handles and waits behind that read, which
  only returns when the client sends another message. The client was waiting for the reply, so neither
  side moved. The server was not slow; it was deadlocked.
- Fix: `spx_trade_desk/mcp/server.py` imports `strategy_analysis`, `tagging` and `REPORT_DATA_DIR` at
  module load, before `mcp.run()` starts the reader thread, with a comment saying why imports must never
  move back into a tool body. Pre-importing scipy alone made the same call return in 1.4 s.
- Tests: `tests/test_tradelog_mcp_stdio.py` (2). One pins that importing the server already loads
  `scipy.optimize` and the tagging module (cross-platform); the other drives a real stdio session and
  calls the tool with a 60 s timeout. Both failed before the fix (the stdio one by timing out) and pass
  after it. Scoped run (MCP stdio, tagging, server tools, workbook report, characterization): 111 passed.
