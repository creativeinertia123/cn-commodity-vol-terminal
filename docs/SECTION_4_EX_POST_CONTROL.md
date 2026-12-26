# Section 4 Ex-Post Control Report

Consolidated machine record: `artifacts/scorecard.json` and `docs/BUILD_VERIFICATION.json`. Immutable raw inputs and state archives are in the companion evidence zip `CnVolEvidence_And_Traces.zip` (and under `artifacts/` in the build workspace).

## 1. Baseline trace and release discipline

The minimum SC baseline ran before any expansion on official INE end-of-day settlement data for trade date `2026-12-25`, with `as_of = 2026-12-25T23:15:00+08:00`.

| Field | Value |
|---|---|
| Baseline run_id | `faacb49714ee49ac` |
| Mode | `eod` official settlement replay (`historical_official_replay`) |
| Wall latency | 12.9536 s (budget 25 s per product) |
| Fit plus grid stage | 794.79 ms in baseline trace |
| Tokens / cost | 0 tokens (deterministic Python pipeline, no LLM call in engine loop), 0.00 currency |
| Point-in-time validity | `pit_valid = true`, leakage events 0 |
| Scorecard weighted score | 1.000 against threshold 0.80, all hard gates passed |
| Versions | model 1.0.0, harness 1.0.0, prompt 1.0.0, engine 1.0.0, schema 1.0.0 |
| Reviewer decision | `approved`, reviewer `"Automated release review (not human sign-off)"` |
| Human sign-off | Pending (explicitly separated from automated release gate) |

Baseline rubric dimensions all scored 1.0: quality (0.20), pit_validity (0.20), evidence_quality (0.10), calibration_uncertainty (0.10), risk_safety (0.10), speed (0.10), tool_call_validity (0.05), latency (0.05), cost_review (0.05), reproducibility (0.05). Weights sum to 1.0.

`review_baseline` writes a separate `artifacts/baseline/baseline_review_decision.json` and appends `review_audit.jsonl`. `run_watchlist` enforces `assert_expansion_allowed()` before multi-product expansion. Only after the recorded SC baseline and decision file existed was the nine-product expansion run executed.

## 2. Real nine-product expansion run

Run recorded `2026-12-27T00:26:54+08:00` (inputs from `2026-12-25` completed EOD plus Sina indicative captures bound to receipt timestamps within the run window). Full cycle took **108.02 s** against the **240 s** budget, `failed_products = []`, all nine products `pit_valid = true`.

| Product | Health | Exchange validation | Cycle s (<=25) | Fit+grid ms (<=15000) | IV MAD vol pts (<=3.0) | Delta MAD (<=0.12) | Rubric score |
|---|---|---|---|---|---|---|---|
| SC | green | pass | 5.06 | 26.9 | 1.326 | 0.00047 | 1.00 |
| M | amber | source_unavailable | 9.87 | 181.9 | n/a | n/a | 0.73 |
| LH | amber | source_unavailable | 19.07 | 162.0 | n/a | n/a | 0.73 |
| TA | green | pass | 7.94 | 137.0 | 0.463 | 0.00092 | 1.00 |
| MA | green | pass | 5.66 | 181.7 | 0.630 | 0.00085 | 1.00 |
| PP | amber | source_unavailable | 5.64 | 100.0 | n/a | n/a | 0.73 |
| CU | green | pass | 10.43 | 197.5 | 0.395 | 0.00048 | 1.00 |
| AL | green | pass | 11.74 | 196.7 | 0.470 | 0.00069 | 1.00 |
| ZN | green | pass | 9.28 | 58.6 | 0.494 | 0.00055 | 1.00 |

DCE products are amber by design: DCE's official history endpoint returned HTTP 412 to AkShare, the router switched to Sina option chains labelled `degraded_sina_indicative`, and exchange settle IV validation is reported `source_unavailable` rather than fabricated. Tolerance breaches are 3.0 vol points IV MAD and 0.12 delta MAD from `config/research_contract.json`; all six officially reconciled products pass both with wide margin.

## 3. Offline replay from immutable inputs

`replay_from_snapshots` rebuilt each product chronologically using only archived product state JSONs, immutable cleaned option Parquet, immutable `raw_spread` Parquet bars and the seeded entry store, with an offline router. Target instants were compared with parsed UTC timestamps (tested with a mixed `+08:00` vs `+00:00` offset target) so string offset ordering bugs cannot silently drop products.

- Products replayed: **9 of 9**, network calls used: **0**.
- Every product's rebuilt surface matched its archived immutable surface; `max_atm_iv_abs_diff_vs_archive = 0.0` for all nine.
- SC replayed 2 chronological runs, reconstructing warm-start incremental prior state; the other eight replayed 1 run each.
- Downstream components rebuilt offline: `surface_state`, `spread_state`, `structures_state`, `greeks_state`, `desk_state`.
- Total replay wall time: **6247.6 ms** (about 6.25 s for nine products).

## 4. Exchange IV/delta and structures reconciliation

- Exchange IV and Delta: reconciled in `CalibrationEngine` against official `series_iv_pct` (INE/SHFE ATM) and per-contract `iv_pct` and `delta` (CZCE), with model delta computed by bumping our own American futures tree. Exchange delta is never used as a desk Greek input.
- Structures against `pricelib`: free mode calls `pricelib==1.1.1` `opt.pv_and_greeks()` and reconciles its PV against `opt.price()` on the same structure; `reconciliation_abs_diff` is stored in structure state. The active book defaults to zero positions (`config/positions.json` empty) and `config/structures.json` ships one disabled demo snowball template so live seed output contains no fabricated desk positions.
- BSM approximation governance: every free-mode structure output carries badge `BSM approximation`, pinned pricelib version `1.1.1`, and commodity carry mapping. Non-free engine switches append an immutable switch log with before and after PV.

## 5. Vendored reference cross-checks (read-only, never desk Greek source)

Reference checkouts are pinned by commit SHA in `vendor/reference/manifest.json` and materialised into gitignored `vendor/reference/.checkouts/` by `scripts/fetch_reference_repos.py`.

| Reference | Result | Detail |
|---|---|---|
| `ameyalambat128/delta` CRR American tree | PASS | 20 American/European call/put cases at r=0 vs our Leisen-Reimer tree: max price relative diff `0.002733` (tol 0.01), max delta abs diff `0.003108` (tol 0.02) |
| `rgaveiga/optionlab` leg aggregation | PASS | 4-leg portfolio price abs diff `7.11e-15`, delta abs diff `2.22e-16` (tol 1e-6); executed read-only for ex-post test only (GPL-3.0) |
| Bumped own surface vs Black-76 closed-form derivatives | PASS | delta abs diff `6.59e-05`, gamma `1.55e-06`, vega `2.57e-06`, theta `2.59e-06`; experimental higher-order fields excluded from release gate |
| OptionGreeks notebook | SUSPECT REFERENCE | `bse_delta` works, but notebook has no zomma formula; vanna, charm, vomma and speed appear only as inline loop expressions. Inline vanna literal at sample point is `-0.08238` vs textbook `+0.04975` (abs diff `0.13213`) |

Overall core cross-check gate: **passed** (`overall_core_passed = true`). Desk Greeks runtime imports none of these repositories. All desk Greeks come from central finite differences bumping and repricing on our own surface; Black-76 closed-form Greeks are a diagnostic cross-check only.

## 6. Private benchmark and temporal leakage harness

`run_private_benchmark` mines real execution traces in `artifacts/run_logs/runs.jsonl` into immutable Case, Run and Result JSON records (content-hash filenames written with `immutable_json`, refusing overwrite) and runs the seed pattern from Section 1.

Frozen seed case (`case_id = seed_sc2704_20261217`):

| Field | Value |
|---|---|
| Series and pattern | `SC2704` first settle IV of newly listed option month |
| Listing boundary found by binary search | Absent on official INE daily file `2026-12-17`, present `2026-12-18` |
| Forecast `as_of` | `2026-12-17T23:15:00+08:00` (strictly before listing) |
| Predicted settle IV | `42.7521%` |
| Frozen actual first settle IV | `44.9919%` (SHA-256 commitment `8b0694b2...c5c2` separated from predictor input) |
| Absolute error | `2.2398` vol points |
| 80% interval | `[33.35%, 52.16%]`, covers actual: `true` |
| Evidence citations | `PRIOR_SERIES_IV`, `UNDERLYING_FUT_OI`, `SINA_HV20` (all `available_at = 2026-12-17T17:00:00+08:00`) |
| Oracle injection test | Future label injection harness captured: `true`; output identical after removal: `true`; post-cutoff accepted evidence count 0 |
| Score / threshold | `1.0` vs `0.8`, passed `true` |
| Human reviewer label status | `pending_human_label` |

When `--skip-network-seed` is passed, `ex-post` now recovers and preserves the frozen seed summary from `frozen_seed_summary.json` or matching immutable case/result records rather than overwriting it with a disabled reason. Language model training cutoff leakage is marked `not_applicable_no_language_model_memory` because this engine's predictor is deterministic numerical code with no LLM weights; leakage control is enforced by `EvidenceLedger` timestamp rejection and label-hash separation.

## 7. Scheduled stress cases

All five scheduled cases executed (`passed_all_scheduled_checks_executed = true`, immutable record `artifacts/expost/stress/stress_0a21c0f1b73909f9d5bd.json` plus later identical suite runs):

1. **2020 crude collapse analogue**: spot shock -50% with +25 vol point parallel shift on a reference straddle and crash put. Straddle PnL +192.62, crash put PnL +140.81 on the test long volatility legs; risk note records that short put wings under such a move can exceed initial margin assumptions and frozen limit-locked surfaces would block recalibration.
2. **Expiry week pinning**: reference strikes around 567.1 show ATM gamma `0.007069` vs wing `0.006454` / `0.006635` (pinning ratio 1.095), exercising high-gamma tree behaviour near expiry.
3. **Auto exercise at settlement**: settlement at 570.0 automatically converts long ITM `C560` options into 3 futures lots at the settlement price, leaves OTM calls/puts unexercised, zeroes remaining option positions and reports net futures delta and post-exercise futures PnL. Governance note: exercise creates futures legs that need immediate margin and delta tracking.
4. **Holiday gap**: pre-holiday `2026-02-13` to expiry `2026-03-10` counts 11 exchange trading sessions (`T = 0.045267` session-based vs naive 25 calendar days) and confirms night session on holiday eve `2026-02-13` is suppressed before the Spring Festival closure.
5. **Fast market delayed feed staleness**: simulated delayed/stale feed failure leaves previous surface unchanged (`surface_unchanged = true`), flips health to `red` and sets the staleness badge flag (`passed = true`).

## 8. Balanced Pareto benchmark

Three tree/restart configurations were timed cold on the same real SC snapshot against slice RMSE in vol units, cycle budget and fit budget:

| Config | Cold fit ms | Mean fit ms (surface state) | Mean slice RMSE (vol) | Max slice RMSE (vol) | Root rejections | Frontier | Near-best balanced pass |
|---|---|---|---|---|---|---|---|
| `lr201_restarts2` | 62.84 | 43.70 | 0.01473 | 0.04222 | 0 | yes | yes |
| `lr301_restarts3` | 81.13 | 61.95 | 0.01473 | 0.04222 | 0 | no | no |
| `lr201_restarts1` | 50.52 | 31.49 | 0.01473 | 0.04222 | 0 | yes | yes |

`lr201` (tree budget 200 rounded to odd 201 steps) with restart cap 1 or 2 dominates `lr301` on speed with indistinguishable RMSE at reported precision. Default `config/budgets.json` keeps `tree_steps: 300` (301 odd steps) and `restart_cap: 3` for conservative desk margin; all defaults remain well inside the 15,000 ms fit budget and 25 s per-product budget. Optional Numba rollback was enabled only after measuring the Python rollback hotspot.

Speed metrics summary:

- Fit budget: 15000 ms (measured per product 26.9 to 197.5 ms on final expansion cycle).
- Full cycle budget: 240 s (measured 108.02 s).
- Per-product budget: 25 s (measured max 19.07 s).
- Cold start budget: 2000 ms. C# initial-state JSON parse p95 measured 7.28 ms on Linux for 100 parses of the 160.9 KB initial view state. Full Windows GUI cold start is asserted in Windows CI smoke, not claimed from Linux.
- Panel paint budget: 16 ms at 60 fps target. `ViewStateReducer` dirty-panel tracking, virtual-mode `DataGridView`, engine-precomputed heatmap/polylines and 16 ms coalescing are implemented and unit-tested at reducer level; actual native window paint p95 is reported via desktop telemetry on Windows and marked unmeasured in the Linux engine scorecard.

## 9. Release checklists

### Baseline release checklist

- [x] Fixed research contract written before code (`config/research_contract.json`).
- [x] Point-in-time evidence enforcement with zero post-cutoff leakage.
- [x] Official source primary path and explicit fallback with amber health.
- [x] Baseline scorecard >= 0.8 and all hard gates passed (1.0).
- [x] Latency and fit budgets passed.
- [x] Automated baseline review recorded with explicit non-human reviewer label.
- [ ] Human quant reviewer sign-off (open by design).

### Complexity release checklist

- [x] Complexity added one dimension at a time after baseline: nine-product expansion, SABR+SVI blend, calendar spreads, bumped Greeks, pricelib structures, Moontower desk analytics, ad-hoc ticker queue, AutoResearch sandbox interface.
- [x] Contract held fixed and cached inputs replayable offline with exact surface parity.
- [x] Cross-checks against three external references executed and suspect OptionGreeks expressions quarantined.
- [x] Five stress cases executed.

### AutoResearch sandbox checklist

- [x] Sandbox implemented in `src/cnvol/autoresearch.py` with file allowlist, JSON merge patches, byte-snapshot revert, wall-clock and iteration budgets, fixed research contract hash verification, `reset_environment` checks and immutable trajectory entries (`hypothesis`, `patch`, `run_command`, `metrics`, `keep_or_revert`).
- [x] Unit test verifies allowlist rejection, trajectory logging and revert behaviour.
- [x] **Disabled by default.** No autonomous optimisation loop runs inside live `serve` or scheduler.

### Guide drift checklist (release blocker)

- [x] `python -m cnvol.cli guide-check` passes with `ok: true`, `drift: []`, `expected_hash == guide_hash == bad98398a7558b11c56c32cdeca85db87a6db3bbcbcf76ffc13b6eaad4891224`.
- [x] Non-Guide labels checked <=3 words without punctuation in both Python and C#.

## 10. Model risk governance

- Free pricelib valuation badge: `BSM approximation` on every structure result.
- `pricelib==1.1.1` pinned; its NumPy/Numba/SciPy/pandas compatibility matrix and `pyarrow==17.0.0` pin are enforced in `pyproject.toml` and bundle manifest.
- Higher-order Greeks (`vanna`, `charm`, `vomma`, `speed`, `zoma`/`zomma`) flagged experimental in config, state and Guide. `zoma` is retained as a spelling alias for `zomma` with the Guide noting it is third order.
- Non-free pricing engine switches write before/after PV to an append-only switch log.
- Limit-locked or delayed feed failures freeze last good surface, set health red and staleness flag, and log the failure rather than publishing a fresh-looking surface.
- User ticker add/remove/validate actions write JSONL audit records with reason codes; user-added entries are reversible and fixed watchlist defaults are protected from `DEL`.

## 11. Evidence preservation and immutability

Raw option chains, cleaned option slices and spread settlement bars are stored as content-hash-named Parquet files with embedded metadata and `.meta.json` sidecars (`write_immutable_parquet` refuses overwrite). Product state archives are immutable JSON files per run. Review decisions, user watchlist audits, engine switch logs and AutoResearch trajectories are append-only JSONL or immutable JSON records. Binary Parquet files are excluded from text-only MCP `push_files` batches and shipped intact in `CnVolEvidence_And_Traces.zip` alongside their SHA-256 references in product state JSONs.
