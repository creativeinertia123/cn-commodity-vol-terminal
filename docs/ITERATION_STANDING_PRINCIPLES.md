# Iteration Standing Principles — Implementation and Evidence Map

Run environment for live evidence: Python 3.11.11, TqSdk 3.10.6, `as_of` 2026-12-25T23:15:00+08:00 (EOD mode, trade date 2026-12-25). TqSdk auth supplied only via `TQ_AUTH_USER` and `TQ_AUTH_PASSWORD` process environment variables.

## P1 — Parallelism (driver-worker process pools)

- Implementation: `src/cnvol/parallel_pool.py` (`DriverWorkerPool` over non-daemon spawn `ProcessPoolExecutor`, single absolute deadline in `map`, flat top-level worker functions, `sys.path` worker initializer).
- Shared engine pool created once per service (`pipeline.py` `self.pool`, `worker_processes: 6` in `config/budgets.json`). `run_watchlist` orchestrates products on `ThreadPoolExecutor` driver threads submitting to the shared pool. Workers never create nested process pools; `structures.run` and `greeks.run` accept `pool` and run worker tasks with local sub-steps on that worker.
- Parallel task pools cover:
  - Source chain fetches: `worker_fetch_chain` in pool (`sources.py` `fetch_chain`).
  - Kline pulls: `futures_kline_batch` partitions over `worker_kline_partition` (spread futures and desk history); seed history partitions over `worker_desk_seed_partition` (3 partitions merged on driver by `merge_desk_seed_partitions`).
  - Dupire grids: `dupire_local_vol_grid_parallel` partitions row blocks over `worker_dupire_block`; structure local-vol grids also execute inside `worker_price_structure` pool workers.
  - Monte Carlo paths: `autocall_probability_parallel` partitions antithetic path blocks over `worker_mc_path_block` on pool (`structures.run` calls `autocall_probability_parallel` inside pool structure workers for block-level autonomy, and standalone parallel MC verified across pool PIDs in tests).
  - Structure repricing: `worker_price_structure` across pool, with driver-side entry store persistence under lock. Structure rows now record `worker_pid` (verified different from parent in `artifacts/local_vol_pool_verification.json`).
  - Desk runs and Greek bumps: `run_watchlist` runs product desk runs on parallel driver orchestration threads; `GreeksEngine.run` submits leg bundles and reference strike/expiry bumps to pool (`parallel_bump_execution == process_worker_pool`).
  - Registry refresh: `scripts/refresh_registry.py` submits `worker_registry_exchange` per exchange in parallel over process pool.
- TqSdk session lifecycle: one persistent `TqApi` per pool worker process reused sequentially on that worker's main thread. Measured 6 concurrent persistent sessions all stable over repeated rounds. Root-cause fixes verified by tests and live runs: no cross-thread `call_with_timeout` around TqSdk calls (avoids TqSdk close-inside-coroutine error), native `tq_deadline` `wait_update` clamp (avoids TqSdk default `25 + 60*n` second kline timeouts wedging pool workers), single absolute deadline in `DriverWorkerPool.map` (avoids sequential `3 x 60 s` timeout accumulation).
- Tests: `test_process_pool_dupire_and_mc_antithetic_workers`, `test_structures_and_greeks_parallel_and_experimental_flags`, `tests/test_iteration_tqsdk_parallel_ui.py`.

## P2 — UI governed by Hallmark and deslop

- Font: Calibri everywhere. Static test asserts no `Consolas` in C#, and `new Font(` / `Color.FromArgb(` appear only in `UiTokens.cs` (all font constructors there use Calibri).
- Colour and background: warm paper `#F4F1EA` canvas, `#FBFAF7` surface, `#EAE6DE` toolbar neutral, `#D4CEC2` solid hairline rule, one accent `#1F5C8B`. Heatmap uses single-accent ramp `UiTokens.Blend(Surface, Accent, n)`; polylines use single-accent lightness ramp. Zero `LinearGradient` in C#.
- Level-1 only: one level-1 heading per view (`_heading` never overwritten with seam/badge notes; one `<h1>` in HTML prototype). Removed bottom `StatusStrip` footnote bar and top badge strip. Release gate shown in plain words (`Release pending human review` vs `Release approved`). Guide tab `Desk Guide` uses flat `guide.txt` prose with no `##` headings or `[^` footnotes (`verify_guide` checks `guide_txt_level1_only`).
- Labels: `LabelRules.IsValidLabel` checks labels (<= 3 words, no punctuation) consistent with Guide glossary. Guide sync and `guide-check` pass with `panel_spec_hash` matching (`5733deee...`).
- Hallmark/deslop artefacts: `.hallmark/preflight.json`, `.hallmark/log.json`, `.deslop/profile.md`, `recipes.md`, `taste.md`, `design/prototype/` (`tokens.css`, `base.css`, `app.css` with stamp and critique block on line 1, `index.html`, `app.js`, `data.js`).
- Sweep: `sloplint --scope app --genre modern-minimal --render` (puppeteer-core + Chromium) exit code 0, `0` fails, `0` reflex, `0` waivers, `1` finish WARN F25 at 375 px mobile width. Screenshots reviewed in `docs/ui_screenshots/` and documented in `docs/UI_DESIGN_SWEEP.md`.
- Paint budget: native WinForms grid is virtualised (`BufferedGrid` virtual mode, double-buffered), heatmap and polylines measure paint duration into p95 telemetry (`WriteTelemetry` writes `panel_paint_p95_ms`, `paint_budget_ms: 16`, `cold_start_ms`, `cold_start_budget_ms: 2000`, `font_family: Calibri`). Linux cross-build does not fabricate Windows paint/cold-start measurements.

## P3 — TqSdk sole vendor, no manual or dumped data

- `pyproject.toml` runtime dependencies contain `tqsdk==3.10.6` and no `akshare` (also removed from `dev` extras). `scripts/check_licenses.py` confirms `akshare` absent from the 39-distribution runtime dependency closure.
- AkShare references in `src/` remain only in `ak_compat.py` as a lazy diagnostic resolver (`legacy_signature` imports akshare only when explicitly invoked in diagnostic mode; `SourceRouter` never touches it). `SourceRouter.astock` raises `RuntimeError`.
- Deleted from git and working tree: `seed/engine_state.json`, `seed/view_state.json`, `calendars/holiday_periods.json` and all manual exchange holiday CSVs. `server.py` startup and `cli.py serve` never copy dumped seed JSON. Windows bundle has empty `state/`, zero seed files and zero manual holiday files (verified in both split zips).
- Browser User-Agent on first attempt: `http_client.py` `BrowserHttpSession` sets `BROWSER_UA` before first `requests` call and rejects `verify=False` with `ValueError`. Verified against a local `http.server` recording attempt-1 headers. REST GitHub helper and Sina optional fallback also set browser UA on first attempt. Raw HTTP Sina fallback is off by default (`allow_http_fallback=False`).
- Settlement and IV rules: official TqSdk settlement via `query_symbol_settlement` sets `settlement_flag=True` and `price_basis=settle`; missing settlement uses last price/close with `settlement_flag=False` and `price_basis=last_as_settlement`. `iv_ours` and `iv_official` are separate fields with `iv_official=None` where TqSdk payload omits IV.

## G01 — TqSdk replaces AkShare surface

- `SourceRouter` routes chains, futures klines and calendar through TqSdk worker functions on the process pool. `ak_compat.py` alias map covers legacy names (`option_current_em`, `futures_zh_spot`, `option_hist_dce`, `option_hist_gfex`, `futures_zh_daily_sina`, `futures_daily`, `option_margin`). `option_margin` stays disabled and TLS verification is never disabled. Live SC chain fetch measured 3.8 s standalone for 264 options.

## G02 — DCE native quotes, settlement and klines

- DCE options fetched natively through TqSdk (`query_options`, `get_quote_list`, `query_symbol_info`, `query_symbol_settlement`, `get_kline_serial`), avoiding DCE HTTP 412 and `trade_date`/`date` drift. Live DCE products `M`, `LH`, `PP` ran with 100% official TqSdk settlement (`price_basis: settle` on all rows, health price_basis settle). `-MS-` monthly serial symbols are excluded from bulk settlement chunks because TqSdk settlement endpoint returns HTTP 422 for them (documented gap); their option prices use TqSdk settlement/last from quote payloads with explicit flags.
- Browser UA fallback path and Sina last-price-as-settlement fallback implemented (`http_sina_last_price_fallback` in `tqdata.py`, optional flag). Margin remains off; SSL never disabled.

## G03 — Full listed DCE universe and uncapped spread pairs

- `spread.py` uses full TqSdk active futures universe from chain meta (`fut_contracts`, no 14-leg cap). `max_pairs_per_product` set to `null` in `config/spreads.json` (`pair_cap_rule: no_cap_full_tqsdk_universe`) and `build_view_state` no longer slices `spread_rows` (`[:120]` removed) so desktop virtual grid receives every pair.
- 120 bars kept as-is; `min_history` 60 per window; `history_obs` stored on every pair; bars without settlement flag use close/last with `price_basis` flag. Pair counts measured live: SC 190 (20 contracts), AL/CU/MA/PP/TA/ZN 66 each (12 contracts), M 28 (8 contracts), LH 15 (6 contracts), total 629 projected rows, `pairs_capped=false` on all 9.

## G04 — Official IV omission generalised and GFEX primary via TqSdk

- `calibration.py` `validate_against_exchange` and `snapshot.py` LR inversion generalise IV omission to all exchanges: `iv_official` from TqSdk quote field when present (TqSdk omits exchange IV in option quote payload so null across live samples), `iv_ours` from Leisen-Reimer PP2 American tree on settlement/last-as-settlement.
- Validation rule: when official IV absent, `own_iv_validated` only when median LR repricing relative error <= 1e-3, at least 5 matched non-NaN TqSdk reference deltas and delta MAD <= 0.12. Strict delta requirement added after live check caught `delta_mad=None` being treated as pass.
- Live results: 8 of 9 products `own_iv_validated` (repricing errors 3.8e-6–9.4e-6, delta MAD 0.0175–0.0890). LH returned 0 non-NaN TqSdk deltas even near ATM with explicit `v` passed to `query_option_greeks` because TqSdk's `TqOptionGreeksDataFrame` uses `underlying_quote.last_price`, which is NaN on LH day-only EOD snapshots. LH is labelled `own_iv_reprice_only_delta_ref_unavailable` (amber, `TQSDK_DELTA_REFERENCE_UNAVAILABLE`).
- GFEX `lc` primary via TqSdk probe: 1,708 options, 1,708 official settlements, 0 official IV fields populated, 1,699 valid `iv_ours` inversions (median IV 0.4098). Missing settlement falls back to last price (`settlement_flag=False`).

## G05 — Registry of every Chinese futures ticker

- `config/product_registry.json` has 90 entries (82 commodity tickers on SHFE, INE, DCE, CZCE, GFEX plus 8 CFFEX financial tickers), generated live by `scripts/refresh_registry.py` using parallel pool tasks `worker_registry_exchange`.
- Each entry carries `symbol`, `exchange`, `verification_state`, `verifier`, `date`, `citation` (plus TqSdk citation, tick size, volume multiple, session hint). Nine entries `verification_state: verified` with verified `ltd_rule`. Unverified entries have `ltd_rule: null`, `oi_thresholds_lots: null` and `calibration_fail_closed_reason` (`PRODUCT_RULE_NOT_VERIFIED` or `FINANCIAL_FUTURES_OUTSIDE_COMMODITY_SCOPE`). All 23 DCE entries carry `pre_2024_ltd_rule` with `rule_source: memory_backfill` and `verification_state: unverified_memory_backfill` — never used to assert thresholds.
- Registry refresh is a parallel process-pool batch job. Test `test_registry_90_entries_and_fail_closed_fields` verifies fields.

## G06 — Seeded nine watchlist and dropdown user store

- Nine verified products `SC, M, LH, TA, MA, PP, CU, AL, ZN` in `config/watchlist.json` `fixed_defaults` (SC included); `seed_fallback` date `2026-09-21` preserved.
- Dropdown in WinForms (`MainForm.cs` `_productBox`) populated from `registry_options` in `build_view_state` (all 90 symbols) and sends `{"type":"registry_select", ..., "action":"select", "source":"tqsdk_registry_dropdown"}` only on `SelectionChangeCommitted`. `server.py` handles both `ticker` and `registry_select` message types and forwards `source`.
- Persistence: `state/watchlist_user.json` with `confirmed: [{symbol, source, date, as_of}]` under store name `watchlist_user` (`watchlist_user.confirmed` field in config `user_confirmed_field`). Non-empty confirmed list supersedes seed in `TickerValidator.effective_watchlist()`.
- Verified live on `I`: `ticker_request("I", action="select")` returned `approved: true`, `calibration_approved: false`, `status: selected_calibration_blocked`, `reason_code: PRODUCT_RULE_NOT_VERIFIED`; `effective_watchlist()` became `["I"]`; file held `symbol: I, source: tqsdk_registry_dropdown, date: 2026-12-26`; `CL` rejected `FOREIGN_PRODUCT`. Test store cleaned afterwards.

## G07 — Exchange trading calendar and master expiry from TqSdk

- Calendar rows come from `TqApi.get_trading_calendar` cached programmatically in `cache/tq_trading_calendar.json` (`source: tqsdk.get_trading_calendar`, 1,826 rows covering 2023-01-01..2027-12-31; server supported range verified 2003-01-01 to 2027-12-31). No manual holiday CSV or JSON files exist in repo or bundle.
- Holiday-eve night suppression derived from TqSdk trading flags alone: suppress night on trading day `d` when calendar-day gap to next trading day exceeds 3. Verified CNY 2026-02-13 suppressed and next trading day 2026-02-24 (stress case `night_suppressed_2026_02_13: true`), normal Friday 2026-12-25 night session belongs to Monday 2026-12-28.
- Exchange master expiry override: `query_symbol_info` `expire_datetime` stored per series and passed to `ContractMaster.set_tq_master_expiry` (checked before formula LTD). Verified SC2703 master expiry `2027-02-02` overriding formula rule in test and live chain meta (`tq_master_expiry_by_series_month`).
- Timestamp and quote guards: underlying quotes arriving after option receipt rejected on non-settlement rows; crossed bid/ask, locked limit (`limit_locked`), stale and empty quotes rejected in `snapshot.py`. Ledger `pit_valid=true` on all 9 live products (and PIT gate caught and rejected future night quote timestamps when settlement was temporarily unavailable during a test run — proving fail-closed leakage guard works).

## G08 — Own Dupire, carry, structure badges, process pools

- Own finite-difference Dupire on blended total variance (`structures.py` `_dupire_rows_for_block`), denominator guards with negative/small denominator and nonpositive variance rate diagnostic counts, local vol clipped to `[0.02, 2.5]`. Parallel block grid equals serial reference to 1e-12 in test.
- Commodity carry `q = r - ln(F/S)/T` (`commodity_carry_q`). `pricelib==1.1.1` pinned; valuation date explicitly set with `pl.set_evaluation_date(as_of_date)` inside `_price_one` (bug fixed after unit test exposed pricelib defaulting free mode to last business date).
- Snowball/phoenix/vanilla wired (free mode `BSM approximation` badge, local_vol mode `LocalVolSurface` badge using own Dupire). Local-vol pool verification: vanilla PV 41.8111 and snowball PV 1,003,100.84, `reconciliation_abs_diff` 0.0 vs `opt.price()`. Other types free BSM approximation. Calendar spread exposure `proxy_type: spread_z_sensitivity_proxy` labelled proxy. Higher-order flags tested in CI unit tests.

## G09 — Autocall MC, SE auto-bump, Greek parallel bumps, badges

- Antithetic MC seeded default 8192 paths (`structure_mc_paths`), path blocks across process workers (`worker_mc_path_block`), exact pair-mean SE plus naive SE reference and `variance_reduction_ratio_vs_independent`, `antithetic_checked: true`, auto-bump doubling path count on high SE (`se_auto_bump_rounds`, cap `autocall_max_paths: 65536`, target `autocall_se_target: 0.015`).
- Calendar spread exposure labelled proxy (`spread_z_sensitivity_proxy`); `BSM approximation` badge visible in `structures_state.engine_badge` and desktop Structures `Mode` column.

## G10 — Own-history seed from TqSdk historical data

- `worker_desk_seed_partition` (3 pool workers per product with persistent `TqApi` sessions) discovers active and recently expired TqSdk futures and their options (`query_options(..., expired=True/False)`), pulls TqSdk daily klines per series aligned to its underlying futures contract close, computes LR `iv_ours` per date and RR25, merges one record per trading day on driver, computes RV30 from TqSdk main continuous `KQ.m@` closes and `vrp_30`.
- All records carry `as_of` at `YYYY-MM-DDT15:00:00+08:00` and `tq_datetime_ns` strictly `< as_of`, `iv_basis` and `rv_basis` labels (`iv_ours_lr_on_tqsdk_option_close_vs_series_future_close`, `tqsdk_main_continuous_close`).
- Live result: 9/9 products `own_history_source: tqsdk_history_seed` on first real run with z-score sample sizes 92–166 days (SC 93, CU 140, ZN 108, LH 93, M 166, PP 149, MA 92, AL 154, TA 110). All `vrp30` and `iv30` z-scores non-null. Unit test also confirms post-`as_of` seed rows excluded.

## G11 — Stress labels, experimental higher-order Greeks, halved-bump info

- Exercise stress carries `label: "convention demonstration"` in `expost.py` output (verified in regenerated stress JSON).
- Higher-order Greeks (`vanna, charm, vomma, speed, zoma`) central-difference on bumped own surface, flagged `experimental` (`higher_order_status: "experimental"`, `experimental_flags_fixed: true`) in `greeks.json` state, Guide and UI regardless of convergence. Halved-bump diagnostic has `information_only: true`, `experimental_flags_unchanged: true`. Greek bumps across strikes and expiries run as pool tasks (`reference_bump_task_count` 9 to 33 per product live, `reference_bump_worker_pids` non-empty worker PIDs).

## G12 — Ground truth and reference repo licensing

- `src/cnvol/ground_truth.py` checks Haug Black-76 closed form and QuantLib `ql.BlackCalculator` against our Black-76 (`passed: true`, max price diff 5.68e-14, delta 4.44e-16, vega 1.14e-13). Ground truth and bumped-surface vs Black76 closed form included in `overall_core_passed` (`true`).
- Unlicensed `delta` (CRR) and `OptionGreeks` (notebook audit) and GPL-3.0 `optionlab` checkouts pinned by commit SHA in gitignored `vendor/reference/.checkouts` with `PINNED_COMMIT.json`. Read-only audit checks only; never imported at runtime. `scripts/fetch_reference_repos.py` uses codeload commit tarballs to avoid git pack flakiness. `optionlab` audit verified (`passed: true`) with isolated `sys.path` and `sys.modules` cleanup; `scripts/check_licenses.py` blocks GPL in runtime dependency closure (`passed: true`).

## G13 — Windows verification and GUI budget

- `.github/workflows/ci-and-windows-build.yml` `windows-native-build-and-smoke` job runs on `windows-latest`: C# self-tests, native Windows Calibri RB icon generation before `dotnet publish`, Windows cp311 cross wheels with TqSdk, GUI smoke instrumentation (`CNVOL_SMOKE_EXIT=1`, `CNVOL_SMOKE_SECONDS=6`) asserting `cold_start_ms <= 2000` and `panel_paint_p95_ms <= 32` (shared-runner tolerance; local budget 16 ms) and `font_family == Calibri` via `scripts/update_build_manifest_from_smoke.py`, run before `package_split_bundle.py` so zips include updated manifest.
- Local Linux delivery honestly keeps `windows_native_execution_tested: false`, `cold_start_passed: null`, `paint_p95_ms: null` in bundle manifest (`G13` native run deferred to CI; not fabricated). On Linux cross-checks: C# publish 0 warnings/0 errors, 15 self-tests pass, PE has 7 `RT_ICON` and 1 `RT_GROUP_ICON`, `System.Text.Json` parse p95 3.619 ms on 206.6 KB real view payload.

## G14 — Human release gate and credentialed push

- `review_baseline(..., reviewer_type="automated")` writes `baseline_review_decision.json` with `reviewer_type: "automated"`, `human_signoff: false` and never writes `human_review.json`. `record_human_review` writes `human_review.json` with `human_signoff: true` and refuses approval when baseline scorecard has not passed.
- `release_approved_aggregate()` requires human approved record plus passing baseline scorecard plus Guide drift gate. Verified live: after automated baseline review `release_approved_aggregate` was `false` (`HUMAN_REVIEW_REQUIRED_OR_GATE_NOT_PASSED`) and remains `false` in `view_state.release_review` and `artifacts/scorecard.json`; `pending_human_label_flags_visible: true`. Private benchmark label carries `human_reviewer_label_status: "pending_human_label"`.
- `scripts/push_release.sh` requires `GITHUB_TOKEN`/`GH_TOKEN`, runs tests/guide/licence gates, enforces human release gate (exit 4 unless `ALLOW_PRERELEASE_DRAFT=1` draft prerelease path), creates private repo if absent, commits `release/SHA256_MANIFEST.json`, builds verified git bundle containing that commit, pushes `main` and tag without saving token in git config, fetches and verifies remote `main` equals local `main`, uploads bundle, checksums, evidence zip and split zips via REST and dispatches CI.
- Sandbox execution status: GitHub MCP server remained unavailable this turn (per harness plugin status) and no token/git credential existed locally; remote creation and push were **not** performed or claimed.

## G15 — Parquet outside MCP, REST release asset, exact replay

- Parquet files are gitignored and never committed to git or sent over MCP. Evidence zip (`scripts/package_evidence.py`) carries immutable `artifacts/cleaned` Parquet, `artifacts/raw_spread` Parquet and `artifacts/product_states` JSONs for private mode, plus baseline/ex-post/benchmark records, `scorecard.json`, `guide.json`, `verification_tests.txt`, `BUILD_VERIFICATION.json` and UI screenshots. `EVIDENCE_MANIFEST.json` inside zip states mode and licence handling; `release/SHA256_MANIFEST.json` holds zip sha256 and per-entry sha256 for JSON/Parquet entries and is committed into text repo by `push_release.sh` (and committed in our local text tree as well). Evidence zip uploaded as GitHub Release asset via REST upload URL.
- Verified locally with socket connections blocked and TqSdk env removed: 9/9 products replayed from immutable Parquet with `surface_rebuilt_from_immutable_parquet_matches_archive: true`, `max_atm_iv_abs_diff_vs_archive: 0.0`, `network_calls_used: 0`. Also verified from a fresh checkout plus extracted evidence zip (results recorded in external verification summary and `docs/BUILD_VERIFICATION.json`).
