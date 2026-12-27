# Section 4 — Ex-Post Control (TqSdk Iteration Results)

All controls below were executed after the TqSdk-only rebuild and fresh live EOD runs (`as_of` 2026-12-25T23:15:00+08:00, TqSdk 3.10.6). Artefacts are written as immutable JSON records under `artifacts/expost/` and `artifacts/private_benchmark/`.

## 1. Formula ground truth and cross-checks

`run_cross_checks` produced `overall_core_passed: true` (`artifacts/expost/cross_check/`, latest record):

| Check | Result | Measured values |
|---|---|---|
| Haug + QuantLib ground truth (`check_ground_truth`) | `passed: true` | Max Black-76 price abs diff vs Haug and QuantLib 5.68e-14; delta abs diff 4.44e-16; vega abs diff 1.14e-13 |
| Bumped own surface vs Black-76 closed form | `passed: true` | Delta abs diff 6.59e-5, gamma 1.55e-6, vega 2.57e-6, theta 2.59e-6 (tolerance 0.005). Higher-order fields (`vanna`, `vomma`) shown as experimental diagnostics only and excluded from release gate |
| Vendored `delta` CRR audit (read-only checkout pinned `13c1262a...`, no licence file) | `passed: true`, audit-only | 20 cases; max price relative diff 0.00273 (<0.01); max delta abs diff 0.00311 (<0.02) |
| GPL-isolated `optionlab` leg aggregation audit (pinned `ea2fa69f...`) | `passed: true`, audit-only | Black-76 price/delta leg aggregation diff < 1e-5 tolerance; temporary parent path removed and `optionlab*` purged from `sys.modules` after check |
| Unlicensed `OptionGreeks` notebook audit (pinned `a3278464...`) | Audit-only observation | Notebook inline `vanna` spot-check differed from textbook reference (0.0821 abs difference on sample) — flagged suspect and never used as desk Greek source; desk Greeks come only from bumped own fitted surface |

`runtime_import_of_reference_for_desk_greeks` is `false`.

## 2. Private seed benchmark on real TqSdk listing boundary (no manual files)

`run_private_benchmark` ran `_run_tq_seed_benchmark` in a process worker via TqSdk:

- Case ID: `seed_tq_sc2702_20261019`, series `SC2702`, label contract `INE.sc2702C710`.
- Listing date discovered from TqSdk option daily kline earliest bar across sampled strikes: `2026-10-20`.
- Pre-listing `as_of`: `2026-10-19T19:30:00+08:00` (prior trading day, strictly before listing).
- Label: LR IV inverted from TqSdk official listing-day settlement (`label_kind: tqsdk_official_first_settlement_price_converted_to_LR_iv`) = **49.2133%** (`known_first_settle_iv_pct`).
- Predictor from strictly pre-listing TqSdk evidence (blend of prior series settlement IVs and pre-listing main continuous HV20): **45.1707%**.
- Absolute error: **4.0425 vol points**; interval covered: **true**; case score: **1.0**; `passed: true`.
- PIT ledger evidence timestamps all <= `as_of`; future label injection test: `harness_captured_future_injection: true` and `same_output_after_removal: true` (post-cutoff label rejected by EvidenceLedger and engine output unchanged after removal/rebuild).
- Review labelling: `human_reviewer_label_status: "pending_human_label"`. Case/Run/Result/Artifact immutable records written under `artifacts/private_benchmark/` with sha256 hashes and summary in `benchmark_summary_latest.json`.

## 3. Stress suite

Latest canonical stress run (`stress_4a93efdf8e5b90133009.json`) has `passed_all_scheduled_checks_executed: true` with all 5 cases `executed: true`:

1. `2020 crude collapse analogue` (spot shock -50%, vol shift +25 vol points): straddle P&L 191.88, crash put P&L 140.73 computed with explicit tail margin risk note.
2. `expiry week pinning`: strikes 547.1 / 567.1 / 587.1 with gammas 0.00667 / 0.00735 / 0.00688 and ATM-to-wing pinning ratio 1.102.
3. `auto exercise at settlement`: carries **`label: "convention demonstration"`**; 3 C560 lots convert to 3 futures lots at settlement 570.0, OTM P560 and C580 unexercised, governance note on immediate futures margin/delta tracking.
4. `holiday gap`: pre-holiday date `2026-02-13`, `session_based_T` 0.04527 (11 remaining exchange sessions) vs naive calendar days 25; TqSdk trading flags give next trading day `2026-02-24` and `night_suppressed_2026_02_13: true` with zero manual holiday files.
5. `fast market delayed feed staleness`: `passed: true`, `surface_unchanged: true` (frozen surface retained on stale feed), `health_level: "red"` and `staleness_badge_flag: true`.

## 4. Replay control (offline, zero network)

`replay_from_snapshots` was executed on the 9-product archive with all socket connections monkeypatched to raise and `TQ_AUTH_USER`/`TQ_AUTH_PASSWORD` removed from `os.environ`:

- Products replayed: AL, CU, LH, M, MA, PP, SC, TA, ZN (9/9).
- `max_atm_iv_abs_diff_vs_archive`: **0.0** on every product; `surface_rebuilt_from_immutable_parquet_matches_archive: true` on every product.
- `network_calls_used`: **0** across the entire replay.

Checkout-plus-extracted-evidence-zip replay verification (G15) is recorded in `docs/BUILD_VERIFICATION.json` after final bundle/evidence packaging.

## 5. Pareto benchmark

`run_pareto_benchmark` wrote configs around pinned `lr201` tree (`lr201_restarts2`, `lr201_restarts1`, etc.):

- Pareto frontier: `lr201_restarts2`, `lr201_restarts1` (mean fit time ~30–110 ms scale on local state, 0 rejected roots, `cycle_budget_ok: true`, `fit_budget_ok: true`).
- `panel_paint_status` explicitly states native Windows desktop telemetry measurement, never claimed from Linux engine process.

## 6. Review governance and release gate

- Automated review record: `baseline_review_decision.json` (`reviewer: "ci automated reviewer"`, `reviewer_type: "automated"`, `review_status: "approved"`, `human_signoff: false`) enabled baseline-first expansion discipline only.
- Human review file `artifacts/baseline/human_review.json` does not exist.
- `release_approved_aggregate()` returns `release_approved_aggregate: false`, `block_reason: HUMAN_REVIEW_REQUIRED_OR_GATE_NOT_PASSED`, `automated_baseline_passed: true`, `human_review_present_and_approved: false`, `guide_drift_gate_passed: true`, `pending_human_label_flags_visible: true`.
- `artifacts/scorecard.json` records all product metrics, baseline scorecard (weighted 1.0, latency 10.59 s) and `release_approved_aggregate: false`.
