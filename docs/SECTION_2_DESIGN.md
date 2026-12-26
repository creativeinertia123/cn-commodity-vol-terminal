# Section 2 Design

All decisions below are fixed before implementation. Section 3 changes none of them; deviations found during implementation must be handled by versioned contract extension or recorded as release blockers.

## Engine definition and map

An engine is a stateless, versioned callable with a declared input and output schema. Persistent state enters explicitly as `prior_state` and exits in the returned state object. No engine holds mutable module-level cache as authority. The scheduler chains engines per product and per cycle; an ad-hoc validated ticker invokes the identical chain for one product.

Topology: fixed watchlist or validated user ticker plus sources and calendar files feed `SnapshotEngine`; `CalibrationEngine` and `SmileFitEngine` produce versioned `SurfaceState`; downstream stateless engines produce `SpreadState`, `GreeksState`, `StructuresState`, `DeskState` and `HealthState`. `SchedulerEngine` owns session timing and idempotency only. Every state object carries `schema_version`, `product`, `as_of`, `run_id`, `data_vintage`, `source`, `health` and `staleness`.

## Architecture choice: local engine plus native desktop over WebSocket

Choice: a local Python 3.11 engine process with immutable Parquet state and an atomic JSON state store, streaming versioned messages to a native .NET 8 WinForms Windows client over `ClientWebSocket`. Default bind is loopback `127.0.0.1:8765`; an explicit config can point the client to another desk host.

Why WebSocket push against a website or polling: native tables and custom-drawn heatmaps avoid browser layout and JavaScript serialisation costs; WebSocket subscriptions push only changed panel paths instead of polling whole chains; reconnect requests one full snapshot then returns to deltas. Polling was rejected because 30-minute background cycles coexist with interactive ad-hoc requests and alerts, making change-driven push simpler to bound. A website was rejected for terminal cold-start, native keyboard handling and Bloomberg range-paste behaviour. All state schemas and wire messages are versioned; additive fields are treated as depended-on and never removed silently (Hyrum rule).

## Input-output contracts

- Ingest: `PRODUCTS`, calendars and notices in; point-in-time `ContractMaster` and session schedule out. Every rule record has `publication_date`, `effective_from`/`effective_contract`, `citation`, and `verification_status`.
- Validation: ticker string, `as_of`, master and watchlist files in; `{approved, product, exchange, reason_code, audit_event}` out. Approved user entries persist in a reversible local watchlist; add, remove and rejection are audited. Foreign and unresolvable codes fail closed.
- Snapshot: product config, sources, master and `as_of` in; immutable raw Parquet, immutable cleaned Parquet, reject table and run log out. Cleaned tables never overwrite raw captures.
- Calibrate and fit: cleaned chain, timestamp-synchronised underlying price, `T` from session calendar, `r`, `PRODUCTS` and `BUDGETS`, plus explicit `prior_state` in; IV table, per-slice SABR/SVI parameters, blended total-variance surface and model badges/seam location out.
- Spread desk: contract settle/close series, volume, OI, `as_of` and `prior_spread` in; near-minus-far pairs, OI, z-scores over past observations only, stretch flags, delta D, term label, 5d/20d overlays, roll signals and saved spread state out.
- Greeks: surface, positions/open-structure option legs, prior state and `GREEKS` bumps in; bumped-surface first/second-order greeks, expiry ladder, scenarios, per-leg decomposition and attribution out.
- Structures: `STRUCTURES`, surface, spot/futures price, spread state and entry store in; pricelib PV and greeks, barrier proximity, next autocall and countdown, estimated autocall probability with uncertainty, calendar-spread exposure proxy, engine-mode badge and live-minus-entry P&L out.
- Desk: surface, underlying history, past desk snapshots and peer surfaces in; 30/60/90d constant-maturity ATM IV, matching-window RV, `VRP = IV / RV - 1`, 25-delta risk reversal, term slope, own-history and peer z-scores, and ranked candidate trades out.
- Ad-hoc: user ticker in; validation result, one budgeted calibration cycle and cached incremental surface state out, or queue record with next session timestamp when market is closed.

Schemas live in `schemas/` with top-level `schema_version = "1.0.0"`. Unknown wire versions are rejected with reason code.

## Desktop contract

Dark Bloomberg-style native window, detachable panels, monospaced tabular numerals, virtual-mode tables, precomputed sparkline polylines and heatmap cells supplied by the engine. Client code draws cells and polylines but does not calculate analytics on push. Expiry ladder and full scenario drill-down execute on open via an explicit command.

Cold start loads the last persisted state file before attempting connection. Target under 2 seconds from local state. Push handling parses off the UI thread, queues dirty panels only and coalesces repaints on a 16 ms timer. Target under 1 second from receipt to panel update and under 16 ms paint. Command line handling never blocks on HTTP or fit calls; requests run asynchronously on the engine and reply via messages.

Command line mnemonics switch panels and products, add/remove tickers, run cycles, recall saved spreads, set colour convention from the single `appsettings.json` flag, and dismiss candidates. Colour convention is either `Bloomberg` (green up, red down) or `Chinese` (red up, green down), never mixed.

Every non-Guide label is at most three words and contains letters/digits/spaces only (no punctuation). This includes panel titles, tab names, table headers, status labels and chart annotations. The Guide tab is generated from the same panel and label specification (`config/panel_specs.json`) and drift is a release blocker. The Guide contains an ordered desk walkthrough, per-panel explanation, reading method, worked example, misreadings and escalation triggers, day-one and first-week checklists, complete label glossary and intern observe/report versus act boundaries.

## Pricing and smile model

- Guards: immediate-exercise floor for American contracts, discounted European parity floor for European contracts, stale/locked quote rejection, crossed quotes rejected, root failure returns NaN plus reason code.
- Pricer: Leisen-Reimer binomial tree on futures options with 300 default steps (config range 200-500), American early exercise by default from product style. Futures risk-neutral drift is zero for tree stock/futures nodes, discounting uses `exp(-r T)` and immediate exercise uses futures settlement value `F-K` or `K-F`.
- Fast pre-filter: vectorised Black-76 Newton steps supply initial brackets and initial guesses only, with documented approximation error on American options. Production inversion is vectorised Leisen-Reimer Newton across all strikes of a slice with analytic numerical vega and active-mask convergence; scalar `brentq` runs only on indices still unconverged after the Newton budget.
- SABR for near slices: Hagan implied-volatility formula; beta fixed at 0.5 default; alpha anchored to ATM implied vol via initial `alpha = atm_iv * F^(1-beta)` and bounded around that anchor; rho bounded in `(-0.99, 0.99)`; nu floored positive. Multi-start restarts run on first fit or failed warm fit, capped by `BUDGETS.restart_cap`.
- SVI for far slices: raw five-parameter SVI in log-moneyness, Vega-weighted residuals (volume floor prevents zero-weight dropping), deterministic multi-start, bounds for `b > 0`, `|rho| < 1`, `sigma > 0`, and butterfly density checked on a strike grid. Failed or arbitrage-breaching SVI falls back to SABR with a reason code.
- Switchover: `T_days < sabr_max_tenor` (default 55 days, inside 45-60) OR strike count `< svi_min_strikes` (default 8) forces SABR. The seam is reported explicitly. Total variance at the far slice is blended over a smoothstep window around the seam; ATM total variance levels are aligned before blending so ATM vol is continuous. Across expiries total variance is interpolated linearly in `T` and constrained non-decreasing on the common total-variance grid; any repair adjustment is reported.
- `T` is remaining exchange sessions until expiry divided by configured annual sessions, with expiry-session floor one session when intraday expiry remains and exact zero after expiry. Explicit point-in-time master expiry dates take precedence over rules.
- Incremental calibration: explicit `prior_state` stores slice chain fingerprints and parameters. Unchanged fingerprints carry parameters forward with `staleness_cycles + 1`; changed slices refit warm-started. Forced refit occurs after `max_slice_age_cycles` or when staleness exceeds budget.

## Speed budgets and measurement

Surface fitting budgets: vectorised NumPy is the default. Optional Numba is used only behind a measured hotspot flag and benchmark comparison; no compiled extension is required before NumPy profiling. Full watchlist cycle target 240 seconds (inside the 5-minute maximum), per-product fit budget 15,000 ms, per-product cycle target 25,000 ms. `BUDGETS` holds these values, restart cap, inversion iterations and tolerances.

Desktop budgets: cold start 2,000 ms, push-to-panel update 1,000 ms, paint p95 under 16 ms, interactive target 60 fps. Over-budget events raise performance alerts and fail the speed scorecard even if numerical output is correct. Profiles are recorded in run traces (`cProfile` summary on demand and stage timers every run).

## Structured products

Pricelib is pinned to `pricelib==1.1.1` (Apache-2.0). Supported mapping: Snowball (`StandardSnowball`, with step-down/floored variants selectable by subtype), Phoenix (`Phoenix`), shark fin (`DoubleShark` for two-sided shark and `BarrierOption` with rebate for one-sided barrier-shark), vanilla (`VanillaOption`), Asian (`AsianOption`), digital (`DigitalOption`) and accruals (`Accumulator`, `RangeAccural`). Config fields include `name`, `type`, `underlying`, `spot`, `knockin`, `knockout`, `autocall`, `dates`, `coupon`, `coupon_barrier`, `notional`, `engine` and `mode`.

Default mode is `free`: BSM constant volatility using the pricelib default/analytic or fast PDE engine depending on product, labelled `BSM approximation` on the terminal. Advanced mode is explicit `local_vol`: Dupire local volatility computed from the blended SABR/SVI total-variance surface (guarded against negative density and small `dw/dt` division) and supplied to pricelib `LocalVolSurface` with MC or PDE engine. Commodity carry maps futures forward `F` and spot `S` to dividend-equivalent `q = r - ln(F/S)/T`, or `q=0` when underlying quote itself is the futures price and model is set to futures convention.

Engine switching to local vol or Heston logs before/after PV for every open structure in an immutable model-change record. Day-zero entry PV is persisted once and never overwritten. Autocall probability is estimated by a seeded antithetic simulation under the selected model and reported with standard error, never labelled model-free. Calendar-spread exposure is a clearly labelled spread-desk proxy from relevant spread z-score and DV01-equivalent tick sensitivity.

## Greeks and cross-checks

Desk greeks come solely from central finite differences that bump inputs and reprice our own fitted surface. Config units: spot bump relative `1%`; vol bump `1` vol point (`0.01` absolute IV), vega reported per 1% vol; theta per calendar day (configurable); rho per `1%` rate bump. First order: delta, gamma, vega, theta, rho. Second order: vanna, charm, vomma, plus third-order speed and zoma behind `experimental_second_order`/`experimental_third_order` flags. Spec lists vanna, charm, vomma, speed, zoma as second order; mathematically speed and zoma are third order, so labels and guide state their true order while keeping the requested names.

Scenario shocks reprice the whole shocked surface: parallel vol shift, skew twist, term flatten and spot gap. Book aggregation is per product, per expiry ladder and per open structure with per-leg decomposition (optionlab-style output shape). Read-only vendored references for ex-post cross-check only are ameyalambat128/delta (`crr_american_option_pricing.py`), rgaveiga/optionlab (strategy-level European comparison) and AmirDehkordi/OptionGreeks (scope verified; gaps recorded if third-order formulas absent). Their code is never imported as the desk greeks source. Deviations above `GREEKS.tolerance` log per run and create data-quality alerts.

## Spread desk

All active listed calendar pairs within a product are `near - far` from settle prices (Sina fallback closes labelled indicative when settle missing), with OI on both legs. Z-score windows default `7, 10, 14, 20, 28, 56`, computed only from observations with trading date strictly earlier than the evaluation date; minimum 60 past observations is enforced before flags are emitted (`min_history: 60`), and stored history length is 120. Stretch is `|z| >= 2` on configured reference window; delta D is today's spread minus previous past observation. Term structure labels contango when near < far and backwardation when near > far, with 5d and 20d overlays. Roll detection compares volume dominance only against past volume history. Saved spreads and watchlists persist locally. Intraday estimates carry `price_basis = indicative`. Limit-locked spread legs invalidate z windows.

## Desk analytics and P&L attribution

Constant maturities 30, 60 and 90 days interpolate ATM total variance linearly in log-time when adjacent maturities bracket target (or linearly in variance with explicit method field; design fixes variance-linear in T for `IV(T)` via `sqrt(w(T)/T)` with log-time interpolation of ATM variance as configured default `log_time`). Matching-window realised vol uses annualised standard deviation of log futures returns over the matching trading-day window. VRP is `IV / RV - 1`. 25-delta risk reversal is `IV_25C - IV_25P` using delta-sorted interpolation on the fitted slice. Term slope is `IV_90 - IV_30` in vol points.

Z-scores compare against own trailing one-year observations strictly before evaluation time and cross-sectionally against the peer group at the same evaluation date. Commodity priors are explicit: VRP may be negative in backwardation; upside call skew is allowed in energy bull markets; seasonal harvest, heating and report-calendar notes are descriptive context, never hard-coded directional signals.

Four candidate presets use user-prescribed pairings:
- `long_calendar`: high VRP and low IV;
- `short_vega`: high VRP and high IV;
- `long_gamma`: low VRP and low IV;
- `short_calendar`: low VRP, high IV and steep term structure.

Candidates rank by maximum absolute signal z-score across vol, skew and spread classes. Each row names the richest wing (put wing, call wing or ATM/term wings) and the corresponding expression avoids selling ATM when one wing is rich. Persisted entries stay active until normalisation threshold is reached or manually dismissed, with audit events. Suggested trades are research candidates, not orders; human review is mandatory.

Attribution reports IV change, realised-versus-implied spread, delta P&L, path luck and calendar-spread P&L separately. Path luck absorbs only its explicitly defined gamma/theta residual for a stated horizon; any remaining reconciliation residual is reported separately and raises a data-quality alert above threshold.

## Scheduling, storage and health

Scheduler runs 30-minute buckets per product session, idempotent on `(product, session_bucket, source_vintage)` unless forced. A daily settle refresh at 23:15 GMT+8 refreshes EOD settlement chains where published. Failed runs switch source and serve last good atomic state with visible age/staleness badge. No partially updated product state is ever published.

Raw and cleaned Parquet files are content-hashed and immutable. Rolling JSONL run logs contain duration, stage durations, row counts, rejects and reason codes. Every run record stores model, harness and prompt versions, config hash, code commit/digest, trace, cost and latency. Agent topology defaults to one sequential deterministic loop; no LLM call is required in calibration. If an evidence-narrative agent is enabled later, it uses one sequential loop with trace capture and zero tokens is reported honestly only for the deterministic baseline.

Health strip per product is green, amber or red. Limit-locked chains freeze calibration and retain prior surface with `limit_locked` badge. Staleness badges appear on every panel. Attribution residual, validation deviation, cycle budget or fit budget breaches raise alerts.

## Ex-post control and governance

Validation reconciles model IV and Delta against exchange-published values: SHFE/INE per series (`series_iv_pct`, official Delta), CZCE per contract (`iv_pct`, Delta), DCE via `option_hist_dce` when reachable (currently unverified source on HTTP 412), GFEX official IV when published (currently absent in live payload, so source marked unavailable and contract fallback used). Report mean absolute deviation and pass fraction against configured tolerances.

Private benchmark stores immutable `Case`, `Run`, `Result`, `Artifact` records mined from real runs and reviewer labels, including prompts/tool calls/tool outputs/evidence/answers/cost/latency/failure classes. Seed first-settle-IV tasks are built from exchange history with strict pre-listing as-of cutoffs. Temporal leakage checks compare evidence availability before and after cutoff, first verify detection when future evidence is deliberately inserted, then verify passing behaviour once removed.

Scorecard dimensions are explicit and inspectable: quality/correctness, PIT validity, evidence/citations, calibration/uncertainty, tool-call validity, latency, token/compute/review cost, risk/safety, reproducibility, and speed (cycle vs budget, fit vs budget, p95 paint vs budget). Pareto comparison rejects configurations that improve one metric while silently worsening another without an approved frontier trade-off.

Model governance labels BSM `BSM approximation`, pins pricelib 1.1.1, logs every engine switch with before/after PV, flags unvalidated higher-order greeks experimental, and runs scheduled stress scenarios: 2020 crude-collapse analogue, expiry-week pinning, auto-exercise at settlement converting ITM options to futures legs, holiday gap and fast-market delayed feed.

AutoResearch, if enabled, is sandboxed with fixed external contracts, allowlisted modifiable files, reset tested, reversible patches, replayable logs and leakage/reward-hacking tests. It is disabled by default in this build.
