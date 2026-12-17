# Knob taxonomy (credit-spread engine, sim-consumed subset)

The simulator runs the REAL `Strategy` objects from `config/strategies.json`
(`sim_engine.extract_conditions` mirrors the live engine's bound semantics).
This file lists what the sim actually responds to, what it ignores, and what
each knob does mechanically — so diagnosis in Phase 2 starts from evidence,
not guesswork. Per-knob live values are deliberately not recorded here: read them
from your local `config/strategies.json` at experiment time.

## Sim-consumed strategy knobs (tunable via spx_trade_desk.sim.tune)

| Knob (dotted path) | Live value | Mechanism | Expected effect of moving it | Traps |
|---|---|---|---|---|
| `short_delta.min` / `.max` | see config | short leg's |abs delta| band; candidates must fit | Wider band (esp. higher max) = closer-to-money shorts = richer credit but more stop-outs and worse tails; lower max = farther OTM = safer, thinner credit, more `never` | Band edges beyond ~0.50 delta change put geometry; deltas come from the sim's z-model pricing tables (fitted from recorded chains), not the live chain |
| `spread_width.min` / `.max` | see config | width band in points; long leg = short − width | Narrower = less max loss per spread, more affordable qty for a budget, thinner credit; wider = fatter credit, uglier tails | Widths SNAP to the 5-pt ladder step (values inside a step are no-ops — identical stats are the tell) |
| `credit.min` / `.max` | see config | collected-credit band on the spread mid | Higher min = demands richer fills = fewer, better-priced entries; higher max is usually inert (mids rarely exceed it) | Credit is the entry fill: the tick-floored mid by default (`entry_fill="mid"`, less `entry_concession` ticks), or the conservative natural with `entry_fill="natural"` — a min above what the pricing tables offer yields `never` |
| `entry_window.start` / `.end` | see config | bar-index window when entry scanning is active | Earlier start catches morning vol (richer credit, more trend risk); later end = less afternoon time-in-trade; shrinking the window trades opportunity for focus | Quantized to bars (5m → 5-min resolution; 10:45→bar 15). Off-RTH values clamp silently |
| `volatility.vix_enabled` | see config | VIX-regime gate: `VIX_t = vix0 * sigma/sigma0`, bucket-tested per bar | Requiring calm (below ~15) skips stressed bars; requiring stress (above) trades only scared tape | Set `vix_enabled`, `vix_op` (`above`/`below`/`range`), `vix_value` TOGETHER; the VIX here is model-implied, not the real index |
| `exit.stop_multiplier` | see config | stop when spread mark ≥ credit × mult; the debit is the mark that tripped it (never below the trigger, so a jump fills at the jumped mark) + the stop slippage, capped at the width | Smaller mult = tighter stop = smaller losers, more whipsaw stops; larger/`inf`-like = ride to expiry | The stop level scales with entry credit, so richer fills tolerate wider stops. Slippage is `stop_slippage`: the default `"auto"` is the calibrated median ticks on replay and the fixed `stop_extra` dollars on the MC (the calibrated median is measured against the replay model's mid, so it is mostly that model's stop error); `"calibrated"` or ticks opt the MC in, `null` = `stop_extra` everywhere. Replay on model-priced days detects stops late: never tune this knob on that alone |
| `take_profit.pct` | see config | TP when mark ≤ credit × pct (mode forced to `pct_credit`) | Adding e.g. 0.5 banks half-credit winners early, converts some `expired` into `take_profit`, cuts tail time | Other TP modes are NOT simulated — only this pct form; `null` removes the TP |
| `budget` | see config | qty = floor(budget / (width × 100)) | Lower budget = fewer contracts = smaller absolute PnL AND smaller ruin numbers (per-trade PnL scales with qty) | Sizing changes shift ALL PnL metrics; compare risk RELATIVELY (win_rate, ruin_prob) when budget moves |
| `short_distance.min_sd` / `.max_sd` / `.min_points` | see config | short strike's distance below spot in VIX1D-implied standard moves of the time left (and a points floor); strikes outside are masked before ranking | Higher min = farther OTM shorts, thinner credit, fewer stops | Replay reads the raw 1-minute VIX1D; the MC derives it from ATM IV (warning without a library ratio). Not applied under `dynamic_k`. `null` = unbounded |
| `daily_stop_cap` | see config | no new entry once N stops filled today (any wave) | Lower cap = fewer re-entries into a bad day | Whole number ≥ 1; `null` = off |
| `waveN.start` / `.end` / `.budget` / `.carry_surplus` / `.min_lots` / `.max_lots` / `.reentries` / `.wait_for_previous` | see config | the wave's own window, size and re-entries (N = 1..the strategy's waves) | Moving a window shifts entry time; more re-entries add trades after stops | Only for waves the strategy has; `entry_window.*` is refused on a wave strategy; wave 1 can't carry or wait; adding/removing waves is a config edit, not a knob |

Not consumed in single-strategy mode (changing them in a spec is a no-op):
`hold_to_expire`, `auto_execute`, `armed`, `target_expiry`, `gth`,
`subsequent_triggers`; and, on the Monte Carlo only, `run_days`,
`short_day_enabled`, `run_on_fomc`, `run_on_nfp` (replay gates each real day
on them, as live). None of these is a whitelisted knob.

Loudly UNSUPPORTED (runner + sim refuse): non-`bull_put` direction, enabled
`trend` gates, enabled `atm_iv` gates, non-pct take-profit modes.

## Market stress dials (`stress` block — frozen within a round)

Two classes, and the difference matters for reading results:

- **Path dials** (change the spot/vol paths themselves ⇒ break common random
  numbers vs the baseline): `nu_override` (Student-t dof), `gamma_mult`
  (GJR leverage term), `atm_iv` (fan anchor; a calendar-unit annual IV, the IB / VIX-style number), `vol_cap_mult` (per-bar sigma
  cap). Use ONLY as whole-new-baseline comparisons in the robustness gate.
- **Pricing dials** (same paths, different option marks): `flat_iv`,
  `skew_beta`, `budget_beta`, `pricing_tier`, and
  fill knobs `stop_extra` / `stop_slippage` / `tick_size` / `ladder_range_pct`
  (`stop_extra` is the MC's stop slippage under the default `stop_slippage`
  `"auto"`; on replay it acts only when `stop_slippage` is `null` or no fill
  calibration exists). CRN-safe
  across variants, but keep them neutral while tuning strategy knobs — they
  answer model questions, not strategy questions. Results tuned under the
  pre-z-model pricer (SVI smile), or before the realism defaults, are not
  comparable; re-run them. A replay spec accepts only the four fill knobs.

## Cost planning

The exit engine is a per-path × per-bar Python loop with a full-ladder BSM per
bar: ~minutes at `n_paths=10000` on 5m bars, ~seconds at 400 (`--smoke`).
Calibration is cached in-process per (source, csv path, bar size, lookback, pricing
tier, pricing-model file hash, ET session date, after-close flag; see runner.md). A
calibration made without a VIX1D prior close is never cached, so such runs recalibrate
each time. Bars load once per invocation. A 6-variant round ≈ 6 × one run.

## Family-mode extension (future — do not implement ad hoc)

Single-strategy tuning is v1. The natural v2 extends the same loop to a
parent + children tree:

- The runner's stub injection already carries the WHOLE strategy tree
  (`state.strategies`), and `execute_pipeline` supports `mode="family"` via
  `run_family()` — children trigger on `parent_exit_reason` /
  `parent_unrealized_pnl` / `time_of_day` (trigger_logic must be `"any"`).
- New tunable knobs then include child `time_of_day` trigger windows, the
  parent-unrealized-pnl `loss_multiple`/`gain_multiple`, and per-child delta/
  width/credit bands — plus the budget INTERACTION (parent + children draw on
  separate budgets today; family PnL-day accounting differs from single mode).
- Spec schema already reserves a `strategies: [...]` list (single `strategy`
  key now); the runner will grow a `--mode family` flag rather than a new tool.
- Discipline stays identical: one knob per round, CRN discipline, robustness
  gate, propose-only diffs (children included).
