# Honest Gaps Ledger — TqSdk Iteration

## Superseded by TqSdk paths (closed in this iteration)

| Prior v1 gap | Status now | Evidence |
|---|---|---|
| AkShare runtime dependency and endpoint removals/drift | Closed: AkShare removed from `pyproject.toml` runtime and dev dependencies, removed from Windows bundle, `SourceRouter` never imports it. `ak_compat.py` kept solely as diagnostic resolver. | `scripts/check_licenses.py` (`passed: true`, 0 `akshare` in 39-distribution closure); zip audit 0 AkShare entries |
| DCE HTTP 412 and `trade_date`/`date` signature drift | Closed for DCE primary path: native TqSdk quotes, `query_symbol_settlement` and `get_kline_serial` in process pool. Live DCE products M, LH, PP ran with official settlement on all rows. | Live `M`, `LH`, `PP` `price_basis: settle`; chain worker meta |
| GFEX official IV omission breaking parser / primary source | Closed for primary data path: GFEX fetched natively via TqSdk; generalised omission rule computes `iv_ours` by LR inversion on settlement (or last price with flag) and keeps `iv_official: null`. | GFEX `lc` probe: 1,708 rows, 1,708 settlements, 1,699 valid `iv_ours` |
| Manual holiday CSVs and `holiday_periods.json` files | Closed: `calendars/` deleted from git and excluded from bundles; calendar and holiday-eve night rule use TqSdk `get_trading_calendar` flags only. | `cache/tq_trading_calendar.json` source `tqsdk.get_trading_calendar`; bundle audit 0 manual calendar files |
| Dumped `seed/engine_state.json` / `view_state.json` vendor snapshots | Closed: `seed/` deleted from git, server startup no longer copies seed state, bundle `initial_state.json` is an empty shell and bundle `state/` is empty. | `seed/` absent from tree and zips |
| Optional HTTP requests without browser UA on attempt 1 | Closed in `BrowserHttpSession` and GitHub REST helpers; verified attempt-1 UA in local server test. | `test_browser_user_agent_on_first_attempt_and_tls_enforced` |
| `pricelib` free mode valuing on global last business date instead of `as_of` | Fixed: `_price_one` calls `pl.set_evaluation_date(as_of_date)` before building and pricing any structure. | Unit test `test_structures_and_greeks_parallel_and_experimental_flags` and local-vol PV checks |
| `skew_10pct_vol_points` 1-element array stringified in `vol` table | Fixed: `m_left` cast to `float` in `calibration.py`, defensive `_scalar_skew` in `build_view_state`. Found by screenshot review. | Prototype `Skew` column now shows `0.34`, `0.00`, `0.01` |

## Remaining honest gaps and limitations (not hidden)

1. **TqSdk redistribution terms vs public evidence sharing.** TqSdk terms permit internal program use and restrict external redistribution of machine-readable market data. New repos are created private by default and private evidence zips include immutable cleaned/spread Parquet for exact replay. Public repos use `--public-repo` evidence zips without market Parquet and rely on users running TqSdk themselves. Raw uncleaned chain Parquet stays local in both modes.

2. **`-MS-` monthly serial options excluded from TqSdk bulk settlement batch.** TqSdk `query_symbol_settlement` returns HTTP 422 for `-MS-` symbols. `_settlement_map` filters them out so standard series never hang or fail; `-MS-` rows that lack official settlement in batch use quote price with explicit `settlement_flag` / `price_basis` labelling rather than fake settlements.

3. **TqSdk quote payload does not supply official exchange IV.** All live TqSdk rows had `iv_official = null`. `own_iv_validated` therefore means our `iv_ours` LR IV reprices input price with median relative error <= 1e-3 and its model delta matches TqSdk's `query_option_greeks` delta within MAD <= 0.12, not that an exchange-published IV existed. `iv_official` stays `null` and separate.

4. **LH (and any day-only contract with NaN `underlying_quote.last_price` on weekend snapshots) cannot obtain a TqSdk delta reference.** TqSdk `query_option_greeks` hardcodes `q.underlying_quote.last_price` and returned NaN deltas for LH even with explicit vol `v`. LH is labelled `own_iv_reprice_only_delta_ref_unavailable` with health amber and reason `TQSDK_DELTA_REFERENCE_UNAVAILABLE`, never marked `own_iv_validated` with a null delta check.

5. **Unverified product lifecycle rules fail closed.** Only 9 products carry fully verified LTD and OI lifecycle configs. Other commodity tickers (and CFFEX financial futures outside commodity scope) have `ltd_rule: null` and `oi_thresholds_lots: null` and cannot calibrate until verified; dropdown selection is persisted without calibrating. DCE pre-2024 LTD backfill is memory-sourced (`rule_source: memory_backfill`) and never asserted.

6. **Pool cold-cycle tail latency on AL, MA, TA.** Persistent worker sessions and overlapping seed pulls brought the cold parallel 9-product watchlist wall down to 57.08 s and 5 products green within the 25 s per-product cycle budget (SC 1.87 s). AL (27.70 s), MA (35.55 s) and TA (28.26 s) still exceeded the 25 s per-product budget on first-wave pool/login and multi-symbol option kline server latency, and are flagged amber `PERFORMANCE_BUDGET_EXCEEDED`. No numbers were trimmed to fit budget.

7. **Seed IV history basis vs EOD fitted settlement surface.** Own-history seed IVs are LR inversions on TqSdk daily option closes paired with series underlying futures daily closes and filtered to strikes within 0.65–1.35 times F, labelled `iv_ours_lr_on_tqsdk_option_close_vs_series_future_close`. Daily close IVs and smoothed settlement-surface ATM IVs differ slightly in basis, which is recorded in provenance rather than smoothed over. `term_slope` own z is `None` on seed records where `term_slope` is not populated by seed.

8. **Higher-order Greeks remain experimental and halved-bump is information-only.** Fixed by specification even where numerical convergence looks clean. `BSM approximation` badge stays on free-mode `pricelib` structures; local-vol Dupire coverage is limited to `pricelib` types with local-vol builder support.

9. **Windows native execution and native Calibri icon render pending CI on `windows-latest`.** Windows bundles here were cross-assembled on Linux with cp311 wheels (253 `.pyd`, 0 `.so`) and the exe was cross-published on Linux. Linux icon generation used a metric-compatible Carlito fallback to render `RB`; Windows CI regenerates the icon with native Windows Calibri before publishing. `windows_native_execution_tested` and cold-start/paint flags stay `false`/`null` until CI smoke passes and `update_build_manifest_from_smoke.py` flips them.

10. **Human review and release aggregate intentionally pending.** Automated baseline review passed for expansion, but `release_approved_aggregate` remains `false` and private benchmark reviewer label stays `pending_human_label` until a human runs `review-human`. Draft prerelease via `ALLOW_PRERELEASE_DRAFT=1` never marks release aggregate approved.

11. **GitHub push not executed from this sandbox.** Despite user reconnecting GitHub, the harness reported GitHub MCP server `github` unavailable for this turn and no `GITHUB_TOKEN`/`GH_TOKEN` or git credential existed in the sandbox. All push/release code (`push_release.sh`, REST helpers) was written, syntax-checked and unit-tested for gate logic but not run against a remote repository here; no remote URL or release link is claimed.

12. **Hallmark F25 mobile table note.** HTML verification prototype passes `sloplint --render` with 0 fails and 0 reflex at desktop viewports, with one finish-tier WARN F25 at 375 px width (8-column financial grid wider than a phone screen, first column pinned, full data reachable by horizontal scroll). Native WinForms target is a desktop wide-grid terminal.
