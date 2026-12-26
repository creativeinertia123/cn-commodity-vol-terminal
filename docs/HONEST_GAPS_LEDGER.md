# Honest Gaps Ledger

Failure switches source or degrades with an explicit label. It never silently becomes settlement data.

Machine-readable mirror: `docs/honest_gaps_ledger.json`. Every gap lists impact, fallback and owner.

## G01 akshare_api_surface

- **Gap**: AkShare 1.20.97 removed option_current_em and futures_zh_spot, both present in AkShare 1.20.39.
- **Impact**: Code written against the 1.20.39 EastMoney spot and realtime futures function names raises AttributeError on the pinned version.
- **Fallback**: Direct Sina option-chain JSON endpoints, direct Sina batch futures quotes through vendored a-stock-data futures_realtime, feature detection with inspect, and logged source switching.
- **Owner**: Engine data-source maintainer

## G02 dce_anti_bot_and_tls

- **Gap**: DCE official option history endpoint called by AkShare option_hist_dce returns HTTP 412 anti-bot (DceBlockedError). Parameter naming also varies across AkShare versions (date vs trade_date). Separately, AkShare option_margin fails SSL certificate verification against www.iweiai.com.
- **Impact**: M, LH and PP official option settlement IV/delta validation is source_unavailable in live runs; option margin reference data is unavailable from that endpoint.
- **Fallback**: Signature inspection for trade_date/date, immediate switch to Sina option chain labelled degraded_sina_indicative with amber health and mid/last pricing, never marked settle. TLS verification is never disabled for option_margin; that margin source stays disabled.
- **Owner**: Data-source maintainer

## G03 dce_futures_universe_and_settle

- **Gap**: vendored a-stock-data official futures_daily coverage for DCE contracts is not complete for every listed DCE futures contract, and Sina K-line settlement history completeness varies.
- **Impact**: DCE spread desk pairs are built from contracts active in the option-underlying chain plus official positive-OI futures rather than every listed DCE futures contract. Some pairs have shorter official settle history than target 120 bars.
- **Fallback**: Combine option-underlying active contracts with official positive-OI futures, cap pairs at 120, require min_history 60 per window, store history_obs on every pair, and label non-settlement prices indicative.
- **Owner**: Spread desk maintainer

## G04 gfex_missing_iv

- **Gap**: GFEX official daily option payload omits impliedVolatility. Strict parsers in a-stock-data options_daily and AkShare option_hist_gfex raise missing-field errors on GFEX responses.
- **Impact**: Exchange-published IV comparison is unavailable when GFEX omits impliedVolatility.
- **Fallback**: gfex_official_tolerant direct POST to GFEX loadList (trade_type=1) parses official clearPrice settlement and delta, and our own Leisen-Reimer inversion computes IV. Exchange validation reports source_unavailable for IV when absent.
- **Owner**: Data-source maintainer

## G05 product_lifecycle_coverage

- **Gap**: Only nine products (SC, M, LH, TA, MA, PP, CU, AL, ZN) have verified PRODUCTS lifecycle and session configs. OI strike-listing thresholds for CU, AL, PP and LH are unverified (null). DCE pre-2024 last-trading-day rule history is incomplete. Historical style switches for CU, AU and RU are not verified and were not invented. Some CZCE historical FAQ/footnote pages conflict where revision effective dates are unclear.
- **Impact**: Arbitrary new domestic tickers can be validated and saved to user watchlist, but calibration for unconfigured products fails closed with PRODUCT_LIFECYCLE_NOT_CONFIGURED or PRODUCT_RULE_NOT_VERIFIED. Unverified OI listing thresholds are not asserted.
- **Fallback**: Fail closed with explicit reason codes and audit log. Require verified effective-dated rule plus official citation added to config/products.json before enabling calibration for a new product. Calendar uses exchange-published dates where supplied.
- **Owner**: Product rules analyst (quant research)

## G06 unnamed_site_watchlist

- **Gap**: The prompt referenced an unnamed external site watchlist without supplying its URL or ticker list. Trailing prompt text 'query aksjs' was also ambiguous.
- **Impact**: External watchlist membership could not be imported verbatim; seed confirmed watchlist defaults to SC until user confirmation. 'query aksjs' was interpreted as checking AkShare endpoints.
- **Fallback**: Explicit default universe of nine verified products drawn from the prompt's named peer groups plus SC, seed_fallback date 2026-09-21 preserved in config, and user watchlist add/remove via UI or CLI. Correct 'query aksjs' interpretation on user clarification.
- **Owner**: Desk lead / product owner

## G07 holiday_and_intraday_timestamp_limits

- **Gap**: Public holiday CSV files published through 2027 can lag ad-hoc exchange closures. Sina option-chain JSON lacks an exchange quote timestamp and official settlement field, and limit-locked detection depends on available bid/ask and volume fields.
- **Impact**: An unscheduled exchange closure after calendar publication could mislabel session open. Sina quotes use HTTP Date response receipt time as quote_ts, so feed latency within the HTTP response cannot be separated from exchange event time.
- **Fallback**: Manual GFEX official notices plus explicit holiday_periods.json no-night dates, exchange published master expiry dates override formula LTD where available, timestamp guard rejects underlying quotes timestamped after option receipt, and stale/locked rejection plus cross/empty quote rejection.
- **Owner**: Calendar and market-data maintainers

## G08 pricelib_local_vol_and_pins

- **Gap**: pricelib 1.1.1 LocalVolSurface.dupire_formula is a TODO (unimplemented) in the upstream package. pricelib 1.1.1 pins NumPy <=1.26.4, Numba <=0.59.1, SciPy <=1.13.0 and pandas <=2.2.2, and pyarrow 17 is needed because newer pyarrow requires NumPy 2. GeneralizedBSMProcess uses a dividend yield field for equity carry. pricelib pv_and_greeks PDE evaluation costs roughly 0.2 to 1 s per structure.
- **Impact**: Local-vol structures rely on our finite-difference Dupire implementation with numerical noise controls; dependency upgrades require a full compatibility matrix rebuild; advanced structure runs are slower than tree option repricing.
- **Fallback**: Own Dupire grid computed on blended total variance with denominator guards and clip to [0.02, 2.5] plus diagnostic flags. Commodity carry mapped as q = r - ln(F/S)/T. Local-vol structure wiring explicitly supports snowball, phoenix and vanilla; other structure types run in free BSM approximation mode. Pinned versions recorded in every structure state.
- **Owner**: Pricing model owner

## G09 simulated_and_proxy_structure_metrics

- **Gap**: Autocall probability and countdown metrics are Monte Carlo estimates (seeded antithetic GBM paths, default 8192 paths) and calendar spread exposure for structures is a spread-desk proxy.
- **Impact**: Probabilities carry Monte Carlo standard error and model assumption risk; proxy exposure is not a full pathwise cross-gamma risk decomposition.
- **Fallback**: Return probability together with standard error, label proxy fields explicitly in state and Guide, and keep BSM approximation badge visible.
- **Owner**: Structures quant

## G10 cold_start_desk_history

- **Gap**: Own-history z-scores for desk candidates require at least 20 past desk runs within 1 year. A fresh cold install has no historical desk state store and we refuse to backfill with fabricated surfaces.
- **Impact**: Initially candidates rely on peer z-scores (where peer groups have multiple configured products) and own-history z becomes populated only after real runs accumulate.
- **Fallback**: Persist real desk metrics on every run and compute own z strictly from parsed timestamps earlier than as_of; label sparse own-history context honestly.
- **Owner**: Desk analytics maintainer

## G11 option_exercise_master_and_experimental_greeks

- **Gap**: Public feeds do not provide full point-in-time contract master history or complete automatic exercise assignment flows. Higher-order Greeks vanna, charm, vomma, speed and zoma (alias zomma) are central-difference experimental outputs, and third-order zoma is labelled under the traditional zoma spelling with a Guide note on true order.
- **Impact**: Exercise stress cases model contract convention rather than replaying actual broker assignment events. Experimental Greeks have bump-discretisation sensitivity and must not feed automated limit logic without model sign-off.
- **Fallback**: Flag higher-order Greeks experimental in greeks.json, state and Guide; keep first-order Greeks as bumped-surface single desk source with Black-76 only as diagnostic cross-check; keep auto-exercise stress output labelled convention demonstration.
- **Owner**: Model risk owner

## G12 reference_licences_and_quality

- **Gap**: Vendored reference repos ameyalambat128/delta and OptionGreeks have no LICENSE file; rgaveiga/optionlab is GPL-3.0. OptionGreeks notebook lacks zomma and contains suspect inline vanna/charm formulas (inline vanna -0.08238 vs textbook +0.04975 at sample point).
- **Impact**: Unlicensed repos cannot be redistributed inside our git tree without legal ambiguity, and GPL-3.0 code must stay isolated from proprietary runtime distribution. OptionGreeks formulas cannot serve as reference truth.
- **Fallback**: Only gitignored on-demand read-only checkouts via scripts/fetch_reference_repos.py pinned by commit SHA and manifest; never imported by desk Greeks runtime. Cross-check against delta and optionlab is external audit only, and OptionGreeks is explicitly flagged suspect.
- **Owner**: Engineering lead / compliance

## G13 windows_native_execution_and_paint_budget

- **Gap**: Linux builder has no Wine, so cross-compiled Windows GUI and bundled Windows Python runtime were not executed locally. Panel paint p95 under live 60 fps load is only measurable on Windows desktop telemetry.
- **Impact**: Windows native cold-start budget (<2000 ms) and panel paint budget (<16 ms) remain unverified until run on a Windows machine. Initial-state JSON parse p95 on Linux is ~7.3 ms, which covers only JSON parsing.
- **Fallback**: Explicit BUILD_MANIFEST flag windows_native_execution_tested=false and speed scorecard panel_paint_status marked unmeasured in Linux process. Included GitHub Actions windows-latest job runs C# tests, native engine WebSocket smoke and GUI cold-start smoke with CNVOL_SMOKE_EXIT=1 and asserts cold_start_ms <= 2000. CI live-exchange step is non-blocking due possible cloud IP geo-blocking.
- **Owner**: Release engineer

## G14 human_review_and_github_push

- **Gap**: Baseline approval was recorded by an automated release reviewer (explicitly labelled reviewer_type automated) and seed forecast reviewer labels are pending_human_label. GitHub MCP server failed to connect in build session and no local git credentials or target owner/repo were provided.
- **Impact**: No human quant sign-off is implied and no GitHub push has occurred.
- **Fallback**: Store separate review records, audit logs and human-label pending flags; package git bundle, clean local commit, git-archive MCP batches and split Windows zips so a user with GitHub access can push and trigger native CI immediately.
- **Owner**: Release reviewer and repository owner

## G15 binary_parquet_push_integrity

- **Gap**: github-mcp-sync push_files sends inline text JSON and cannot safely transport multi-megabyte binary Parquet files.
- **Impact**: Text git repository excludes artifacts/raw, artifacts/cleaned and artifacts/raw_spread binary Parquet payloads, while product state JSONs retain their hashes and filenames.
- **Fallback**: Distribute all immutable Parquet inputs, product state archives and run logs in CnVolEvidence_And_Traces.zip. Replay from a full checkout plus extracted evidence zip reproduces archived surfaces exactly.
- **Owner**: Release engineer
