# CnVol — China Commodity Volatility Engine and RB Windows Terminal

Version 1.1.0 iteration of the China commodity options volatility research and desk terminal. TqSdk (`tqsdk==3.10.6`) is the sole market-data vendor; AkShare is removed from runtime dependencies and the Windows bundle. The Windows client is a native .NET 8 WinForms single-file executable connected to the local Python engine over WebSocket (`ws://127.0.0.1:8765`).

## Standing principles implemented

- **P1 parallelism:** PySpark-like driver-worker architecture (`src/cnvol/parallel_pool.py`). Chain probes/fetches, daily kline partitions, Dupire grids, antithetic Monte Carlo path blocks, structure repricing, Greek bump tasks, desk own-history seed partitions and registry refresh batches run as top-level functions on a shared non-daemon `ProcessPoolExecutor` (spawn context). Orchestration runs on plain driver threads, never nested process pools. Each pool worker holds one persistent `TqApi` session inside its own process (closed via `atexit` on process exit), and every TqSdk call is bounded on the worker's own thread by `tq_deadline`, which clamps TqSdk's internal `wait_update` deadlines (TqSdk's multi-kline default is `25 + 60*n_symbols` seconds).
- **P2 UI:** governed by Nutlope/hallmark and gustavo-henriq/antislop-ui-ux-skill. All fonts Calibri, warm paper background (`#F4F1EA`), single accent (`#1F5C8B`), solid hairline rules, level-1 headings and level-1 body/table text only, no top notes, footnotes or endnotes. `.deslop/` project records and `.hallmark/` preflight/log records are committed. HTML verification prototype in `design/prototype/` ran `sloplint --scope app --render` to 0 fails and 0 reflex flags.
- **P3 data:** TqSdk sole vendor. `seed/` dumped market JSON and `calendars/` manual holiday CSV/JSON directories were removed from the repo and are excluded from bundles. `ak_compat.py` is a diagnostic alias resolver only. Our `BrowserHttpSession` sends a browser User-Agent on the first attempt and refuses `verify=False`. Missing official settlement uses last price with `settlement_flag=False` and `price_basis=last_as_settlement`. Missing official IV uses our Leisen-Reimer American tree `iv_ours` while `iv_official` stays `null`.
- **EXE icon:** black square background with white `RB` in Calibri (`scripts/make_rb_icon.py`), set as `<ApplicationIcon>` and embedded manifest resource (7 `RT_ICON` sizes plus 1 `RT_GROUP_ICON` verified in the published PE).

## TqSdk setup and vendor redistribution terms

Credentials are read only from environment variables (`TQ_AUTH_USER`, `TQ_AUTH_PASSWORD`). They are never written into config files, traces or code, and `scrub_secret` masks them in logged error strings.

PowerShell (user-level persistent):

```powershell
[Environment]::SetEnvironmentVariable('TQ_AUTH_USER', '<your-tq-account>', 'User')
[Environment]::SetEnvironmentVariable('TQ_AUTH_PASSWORD', '<your-tq-password>', 'User')
```

Shell:

```bash
export TQ_AUTH_USER='<your-tq-account>'
export TQ_AUTH_PASSWORD='<your-tq-password>'
```

TqSdk market-data terms permit machine-readable data use in your own program and restrict external redistribution/resale. Consequently:

- Repositories created by `scripts/ensure_github_repo.py` and `scripts/push_release.sh` are **private** by default.
- Parquet never travels through MCP or git. Immutable Parquet and product state archives ship inside the evidence zip uploaded as a GitHub Release asset via REST (`push_release.sh`).
- For a public target repo, `package_evidence.py --public-repo` omits market Parquet so vendor rows are not redistributed. The committed sandbox evidence zip is private-mode (full replay inputs).

## Local Python usage

Python 3.11 (engine tested on Python 3.11.11 with pinned `pyproject.toml` versions; Windows runtime bundles CPython 3.11.9 NuGet). Install with `pip install -e ".[dev]"` (no AkShare).

```bash
python scripts/refresh_registry.py
python -m cnvol.cli guide-sync
python -m pytest tests -q
```

Run SC baseline and then expand watchlist with TqSdk credentials in env (run from a real script file so multiprocessing spawn works, or use the CLI):

```bash
python -m cnvol.cli baseline --as-of 2026-12-25T23:15:00+08:00 --mode eod
python -m cnvol.cli review-baseline --reviewer "ci automated reviewer" --approve --reviewer-type automated
python -m cnvol.cli run-once --mode eod --as-of 2026-12-25T23:15:00+08:00
python -m cnvol.cli ex-post
```

Check exact CLI flag names with `python -m cnvol.cli <subcommand> --help`.

## Windows bundle installation and execution

1. Extract `CommodityVolTerminal_Windows_x64_Terminal.zip` and `CommodityVolEngine_Windows_x64_Runtime.zip` into the **same** folder (merge their contents).
2. Set `TQ_AUTH_USER` and `TQ_AUTH_PASSWORD` user environment variables (PowerShell lines above), then open a fresh terminal or sign out/in if required so Explorer sees them.
3. Double-click `CommodityVolTerminal.exe` (or `START_WINDOWS.cmd`). No separate Python or .NET install is needed. The GUI loads local cache immediately, starts the bundled engine on `ws://127.0.0.1:8765` and receives diff pushes over WebSocket.

Bundle facts (cross-assembled on Linux):

- 253 Windows `.pyd` binaries, 0 Linux `.so` binaries in `runtime`.
- TqSdk 3.10.6 present, AkShare folder absent (0 matches), `akshare_in_runtime: false`.
- No `seed/`, no manual `calendars/` holiday CSVs or `holiday_periods.json`, empty `app/state/` on first launch.
- `BUILD_MANIFEST.json` ships with `windows_native_execution_tested: false`. The `windows-native-build-and-smoke` GitHub Actions job on `windows-latest` rebuilds native Windows Calibri icon resources, runs the GUI smoke hook (`CNVOL_SMOKE_EXIT=1`, `CNVOL_SMOKE_SECONDS=6`), asserts cold start <= 2000 ms and measured paint p95 <= 16 ms via `scripts/update_build_manifest_from_smoke.py`, and only then packages release zips with green flags.

## Dropdown registry and watchlist user store

- Top dropdown lists all 90 tickers from `config/product_registry.json` (`SHFE`, `INE`, `DCE`, `CZCE`, `GFEX` commodity and `CFFEX` financial). Only user-initiated changes (`SelectionChangeCommitted` in C#) send `registry_select` with `action=select` and `source=tqsdk_registry_dropdown`.
- Selection persists into `state/watchlist_user.json` under `watchlist_user.confirmed` with `symbol`, `source` and `date`. Non-empty `watchlist_user.confirmed` supersedes the nine-product `seed_fallback` (`2026-09-21`) seed watchlist.
- Unverified lifecycle tickers (and CFFEX financial futures outside commodity scope) keep `ltd_rule: null` and `oi_thresholds_lots: null` and fail closed with explicit reason codes. Dropdown selection of an unverified ticker is saved (`selected_calibration_blocked`) without ever asserting unverified thresholds. DCE pre-2024 LTD backfill is kept strictly under `pre_2024_ltd_rule` with `rule_source: memory_backfill` and is not used for live calibration.

## Ground truth, licensing, Greeks flags and human release gate

- Formula ground truth is Haug Black-76 closed form and QuantLib `BlackCalculator` (`src/cnvol/ground_truth.py`). Reference repositories (`delta`, `OptionGreeks` unlicensed; `optionlab` GPL-3.0) are fetched read-only into gitignored `vendor/reference/.checkouts` pinned by commit SHA (`PINNED_COMMIT.json`) and used audit-only. `optionlab` is GPL-isolated (temporary parent path, removed from `sys.modules` after the check) and never imported at runtime. `scripts/check_licenses.py` scans the runtime dependency closure and blocks GPL-family licences, AkShare and optionlab.
- `iv_ours` and `iv_official` are stored separately. `own_iv_validated` requires median LR repricing relative error <= 1e-3 and TqSdk delta cross-check MAD <= 0.12 over at least 5 non-NaN TqSdk delta samples. If TqSdk's delta engine yields no delta (LH on EOD snapshots where `underlying_quote.last_price` is NaN), status is honestly labelled `own_iv_reprice_only_delta_ref_unavailable` (amber health and `TQSDK_DELTA_REFERENCE_UNAVAILABLE` reason code) rather than `own_iv_validated`.
- Higher-order Greeks (`vanna`, `charm`, `vomma`, `speed`, `zoma`) are central-difference outputs on bumped own surfaces flagged `experimental` in state and Guide; halved-bump check is information-only and never changes flags. Autocall probabilities run seeded antithetic MC (default 8192 paths) in worker path blocks, report SE, check antithetic variance reduction and double path count on high SE up to cap. Calendar spread exposure is labelled proxy; `pricelib` free mode carries `BSM approximation` badge and commodity carry `q = r - ln(F/S)/T`.
- Exercise stress output carries `label: "convention demonstration"`.
- Automated review records (`review_baseline --reviewer-type automated`) and human review records (`review-human` / `record_human_review`, `human_review.json`) are distinct. `release_approved_aggregate` stays `false` until a human approval record exists together with a passing baseline scorecard and Guide gate. Desktop status text displays `Release pending human review` (plain words, no badge strip).

## Credentialed GitHub push and release (`push_release.sh`, G14/G15)

GitHub MCP remained unavailable to this sandbox despite reconnect, and no GitHub token or git credentials existed in the environment, so remote repo creation and push were not executed here. A credentialed user can push from a full checkout:

```bash
# Optional human sign-off for release approval (otherwise release aggregate stays blocked and default push refuses):
PYTHONPATH=src python -m cnvol.cli review-human --reviewer "<reviewer-name>" --approve --notes "Reviewed traces"

# Push bundle/tag, upload evidence zip via REST, trigger CI (creates private repo if missing):
GITHUB_TOKEN='<github-pat>' bash scripts/push_release.sh <owner>/<repo> v1.1.0

# Or create an explicit draft prerelease while release aggregate remains blocked:
ALLOW_PRERELEASE_DRAFT=1 GITHUB_TOKEN='<github-pat>' bash scripts/push_release.sh <owner>/<repo> v1.1.0
```

`push_release.sh` runs pytest, Guide check and licence scan first; requires human release approval unless `ALLOW_PRERELEASE_DRAFT=1` (draft prerelease path, exit code 4 otherwise); packages evidence via REST upload with browser User-Agent; commits `release/SHA256_MANIFEST.json` before cutting `dist/CnVolRepository.bundle`; pushes `main` and tag without storing token in git remote config; verifies remote `main` equals local `main` via fetch; uploads bundle, `SHA256SUMS.txt`, evidence zip and Windows zips as release assets; and dispatches `ci-and-windows-build.yml`. TqSdk redistribution rules mean public repos omit market Parquet from the evidence zip while private repos include cleaned/spread Parquet for exact offline replay.

## Key verification results (TqSdk live run, EOD trade date 2026-12-25, as_of 2026-12-25T23:15+08)

- SC baseline: `ok=true`, latency 10.59 s (budget 25 s), scorecard weighted score 1.0, `passed=true`. Automated review approved for expansion; `release_approved_aggregate=false` pending human review.
- 9-product TqSdk watchlist: all 9 `ok=true` and `pit_valid=true`, all 9 seeded from TqSdk history on first run (`tqsdk_history_seed`, 47–166 days per product) with non-null `vrp30` and `iv30` own-history z-scores. 8/9 `own_iv_validated` (median LR repricing error 3.8e-6 to 9.4e-6, delta MAD 0.018–0.089 vs TqSdk delta reference); LH amber `own_iv_reprice_only_delta_ref_unavailable` as explained above. 629 uncapped spread pairs in total (`pairs_capped=false`), SC 190 pairs from all 20 active contracts.
- Performance honesty: watchlist cold parallel wall cycle 57.08 s. Five products green within the 25 s per-product cycle budget (SC 1.87 s, PP 13.61 s, ZN 14.69 s, M 16.93 s, CU 22.51 s); LH 16.75 s within cycle budget but amber on missing TqSdk delta reference; AL 27.70 s and MA 35.55 s exceeded 25 s cycle budget and are flagged amber `PERFORMANCE_BUDGET_EXCEEDED` (never hidden). TA 28.26 s also flagged amber on cycle budget.
- GFEX `lc` via TqSdk: 1,708 option rows, 1,708 official settlements (`settlement_flag=True`), official IV omitted by TqSdk payload (`iv_official` null on all rows), `iv_ours` LR inversion produced valid IV on 1,699 rows (median 0.4098).
- Replay: socket-blocked offline replay with TqSdk credentials removed matched archived surfaces on 9/9 products with `max_atm_iv_abs_diff_vs_archive = 0.0` and `network_calls_used = 0`. Checkout-plus-extracted-zip G15 replay verified separately (`docs/BUILD_VERIFICATION.json` and external verification summary).
- Tests and gates: 27 Python tests passed, 15 C# protocol self-tests passed, C# publish 0 warnings/0 errors, licence closure gate passed (39 runtime distributions, 0 GPL, no AkShare/optionlab), Guide drift gate passed, Hallmark `sloplint --scope app --render` 0 fails / 0 reflex / 0 waivers (1 finish WARN F25 at 375 px mobile width).
- System.Text.Json DOM parse benchmark on a real 206.6 KB view payload (9 products): p50 2.563 ms, p95 3.619 ms, max 8.46 ms over 200 samples (Linux .NET 8). Native WinForms paint p95 is measured by the desktop telemetry hook on Windows CI, not asserted from Linux.

Full documentation: `docs/ITERATION_STANDING_PRINCIPLES.md`, `docs/HONEST_GAPS_LEDGER.md`, `docs/SECTION_4_EX_POST_CONTROL.md`, `docs/UI_DESIGN_SWEEP.md`, `docs/verification_tests.txt`.
