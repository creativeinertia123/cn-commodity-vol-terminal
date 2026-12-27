# CnVol: RB China Commodity Volatility Terminal

## (1) What's this about?

CnVol is a China commodity options volatility research engine and a native Windows desktop terminal for trading desks and structured product teams. The Python engine pulls live and end-of-day market data solely from **TqSdk** (`tqsdk==3.10.6`), fits a blended volatility surface per product (SABR for near-dated slices and SVI for further-dated slices), computes implied volatility and Greeks with a Leisen–Reimer American futures tree, scans every listed futures calendar spread without a pair cap, prices structured products with `pricelib`, and serves point-in-time state to a native **.NET 8 WinForms** client over local WebSocket (`ws://127.0.0.1:8765`).

The desktop interface uses Calibri throughout on a warm paper background (`#F4F1EA`) with a single accent colour. Each screen carries one level-1 heading and level-1 table or body text, with no footnotes, top note bars or bottom status strips. The executable icon is a black square with two white Calibri letters `RB`.

The screens below were rendered from the shared desktop design tokens, layout and view model populated by a real TqSdk end-of-day run (`as_of` 2026-12-25T23:15:00+08:00, trade date 2026-12-25). They mirror the nine native client tabs.

**Vol Surface**: fitted slices by expiry, ATM implied volatility, 10% skew, strike count, fitted model badge, stale-cycle count and fit time, with smile polylines alongside.

![Vol Surface](https://github.com/creativeinertia123/cn-commodity-vol-terminal/releases/download/readme-assets/01_vol_surface.png)

**VRP Panel**: constant-maturity 30, 60 and 90 day ATM implied volatility against realised volatility, giving VRP and its own-history and cross-sectional peer z-scores.

![VRP Panel](https://github.com/creativeinertia123/cn-commodity-vol-terminal/releases/download/readme-assets/02_vrp_panel.png)

**Skew Term**: 25-delta risk reversal, skew z-score, term slope, curve shape label and term structure polyline.

![Skew Term](https://github.com/creativeinertia123/cn-commodity-vol-terminal/releases/download/readme-assets/03_skew_term.png)

**Spread Desk**: every calendar and inter-delivery pair built from the full listed TqSdk futures universe (no pair cap; 190 pairs shown for SC), with spread change, 20-day z-score, stretch flag, curve shape and price basis (`settle` or last-price-as-settlement).

![Spread Desk](https://github.com/creativeinertia123/cn-commodity-vol-terminal/releases/download/readme-assets/04_spread_desk.png)

**Greeks**: central-difference Greeks computed by bumping and repricing our own fitted surface, with parallel reference surface bumps across strikes and expiries and an expiry ladder. The default repository position book is empty; the screenshot shows the archived non-zero reference bump summary, strike/expiry bump grid and expiry ladder from that run. Higher-order Greeks remain flagged experimental in the engine state.

![Greeks](https://github.com/creativeinertia123/cn-commodity-vol-terminal/releases/download/readme-assets/05_greeks.png)

**Structures**: structured product repricing (snowball, phoenix, vanilla and other `pricelib` types) with PV, live-versus-entry PnL, barrier distance, next autocall date and countdown, autocall probability with standard error, and pricing mode badge. The screenshot shows two demonstration local-volatility structures priced on our own Dupire grid (`LocalVolSurface` mode; free BSM mode carries a `BSM approximation` badge).

![Structures](https://github.com/creativeinertia123/cn-commodity-vol-terminal/releases/download/readme-assets/06_structures.png)

**Candidates**: research candidate presets ranked by signal z-score with rich wing, plain-language expression and review state. Candidates are research prompts only and require human review before any trade action.

![Candidates](https://github.com/creativeinertia123/cn-commodity-vol-terminal/releases/download/readme-assets/07_candidates.png)

**Data Health**: per-product feed health, vendor source, settlement vintage, staleness age, rejected quote count, surface fit time and cycle time, plus point-in-time evidence and release review status. Here `SC`, `CU`, `M`, `PP` and `ZN` are Green, while `LH` is Amber on missing TqSdk reference delta and `AL`, `MA` and `TA` are Amber on the 25 s cycle budget flag.

![Data Health](https://github.com/creativeinertia123/cn-commodity-vol-terminal/releases/download/readme-assets/08_data_health.png)

**Desk Guide**: flat level-1 operating guide generated from `config/panel_specs.json` and kept drift-checked against panel labels by CI.

![Desk Guide](https://github.com/creativeinertia123/cn-commodity-vol-terminal/releases/download/readme-assets/09_desk_guide.png)

## (2) What's in the src code?

**Python engine (`src/cnvol/`)**

- `tqdata.py`: TqSdk adapter and top-level process-worker functions. Discovers active futures and option chains via `query_quotes` and `query_options`, batches quotes with `get_quote_list`, fetches official exchange settlements via `query_symbol_settlement`, reads master expiry from `query_symbol_info.expire_datetime`, pulls daily klines and trading calendar rows, and computes TqSdk-based desk history seed partitions and reference deltas. One persistent `TqApi` session per pool worker process; credentials only from environment variables; `scrub_secret` masks secrets in error strings.
- `sources.py` and `ak_compat.py`: `SourceRouter` routes all market data through TqSdk (`astock` raises an error). `ak_compat.py` is a diagnostic alias map only and is never called by live routing. `allow_http_fallback` is off by default; if explicitly enabled, raw HTTP uses browser User-Agent on the first attempt and last price as settlement.
- `http_client.py`: HTTP session enforcing browser User-Agent on every attempt including the first, and rejecting `verify=False`.
- `parallel_pool.py`: PySpark-like driver-worker pool over non-daemon spawn `ProcessPoolExecutor` workers running flat top-level functions, with a single absolute timeout in `map` and partition helpers. Orchestration runs on driver threads so workers never create nested process pools.
- `calendar.py` and `master.py`: exchange trading calendar and holiday-eve night suspension from TqSdk trading flags (no manual holiday files), TqSdk master expiry overrides over formula LTD, domestic ticker validation, lifecycle fail-closed rules and `watchlist_user.confirmed` persistence superseding the seeded watchlist.
- `snapshot.py`: groups cleaned option rows by exchange master expiry, applies crossed, locked, empty, stale and underlying-timestamp guards, flags settlement versus last-as-settlement (`settlement_flag`, `price_basis`), runs vectorised Leisen–Reimer `iv_ours` inversion and writes immutable Parquet.
- `pricing.py`, `smile.py`, `calibration.py`: Black-76 and Leisen–Reimer American tree pricing/inversion, SABR and SVI smile models, slice fitting with prior-slice carry, `iv_ours` and `iv_official` separation, and validation against TqSdk reference delta or official IV when present.
- `spread.py`: full listed futures spread matrix with no pair cap, per-window `min_history` (60 sessions for short series) and `history_obs` tracking on every pair.
- `structures.py`: own finite-difference Dupire local volatility with denominator guards and `[0.02, 2.5]` clipping, `pricelib` structure repricing (free BSM approximation and local-vol modes) with commodity carry `q = r - ln(F/S)/T`, and antithetic autocall Monte Carlo on worker path blocks with SE and auto-bump on high SE.
- `greeks.py`: central-difference Greeks from bumped own surface repricing, parallel reference bump tasks across strikes and expiries, and higher-order outputs (`vanna`, `charm`, `vomma`, `speed`, `zoma`) permanently flagged experimental with an information-only halved-bump check.
- `desk.py`: VRP, realised volatility, 25-delta risk reversal, own-history and peer z-scores, and research candidates with file IO locking.
- `pipeline.py` and `server.py`: service orchestration, SC minimum baseline gate, automated versus human review records, `release_approved_aggregate` gate, parallel watchlist orchestration, WebSocket snapshot/diff broadcasting and optional startup warm-up.
- `expost.py`, `research.py`, `autoresearch.py` and `ground_truth.py`: ex-post cross-checks, TqSdk seed boundary benchmark with future-label injection test, stress cases (exercise stress labelled convention demonstration), offline replay, evidence ledger, and Haug plus QuantLib formula ground truth.
- `guide.py`, `scheduler.py`, `cli.py`, `util.py`: flat level-1 Guide generation and drift checks, session-aware scheduling, command-line interface and atomic/immutable persistence helpers.

**Desktop client (`desktop/`)**

- `desktop/CnVolTerminal/`: native .NET 8 WinForms executable (`CommodityVolTerminal.exe`). `UiTokens.cs` is the single colour and Calibri font source; `MainForm.cs` owns registry dropdown, command box, tabs, WebSocket client and telemetry; `DeskPanelView.cs` and `GridAndCharts.cs` render virtualised grids, heatmap and smile polylines; `Program.cs` starts the bundled Python engine concurrently with UI construction; `rb_icon.ico` is the embedded black `RB` icon.
- `desktop/src/CnVolProtocol/`: WebSocket message types, diff/patch application, label rules and colour convention logic (`Bloomberg` or `Chinese` flag in `appsettings.json`).
- `desktop/tools/ProtocolSelfTest/`: 15 protocol and label self-tests run in CI and locally with `dotnet run`.

**Configuration, scripts, tests and CI**

- `config/`: product lifecycle rules (`products.json`), 90-ticker TqSdk registry (`product_registry.json`), budgets, spreads, watchlist, positions (empty by default), Greek parameters, structure templates and panel/Guide specifications.
- `schemas/`: JSON schemas for state and message contracts. `cache/` holds the programmatic TqSdk trading calendar cache only (no manual holidays). `vendor/tqsdk/` vendors the official TqSdk skill pack used during implementation; `vendor/reference/manifest.json` lists commit-pinned audit reference repositories materialised on demand into gitignored checkouts.
- `scripts/`: registry/calendar refresh (`refresh_registry.py`), GPL/AkShare licence gate (`check_licenses.py`), icon generator (`make_rb_icon.py`), Windows bundle assembly and split zip packaging (`assemble_windows_bundle.py`, `package_split_bundle.py`), evidence and SHA-256 manifest packaging (`package_evidence.py`), native smoke manifest updater (`update_build_manifest_from_smoke.py`), reference checkout fetcher and GitHub REST / `push_release.sh` release tooling.
- `tests/`: 27 Python tests covering pricing, calibration, calendar/master rules, watchlist persistence, process-pool parallelism, licence gate, UI token and icon constraints, WebSocket diffs, replay and ex-post gates. `design/prototype/` holds the Hallmark/deslop HTML verification prototype; `.deslop/` and `.hallmark/` hold its design governance records.
- `.github/workflows/ci-and-windows-build.yml`: Linux test, licence, cross-check and optional live TqSdk job plus `windows-latest` native build and smoke job. On tagged releases (`v*`) green split bundles are attached to the GitHub Release.

## (3) How to use?

**Run the pre-built Windows terminal (no Python or .NET install needed)**

1. Download `CommodityVolTerminal_Windows_x64_Terminal.zip` and `CommodityVolEngine_Windows_x64_Runtime.zip` from a GitHub Release built by CI, or assemble them locally with the scripts below.
2. Extract **both** zip files into the same user-writable folder so `runtime/`, `app/` and `CommodityVolTerminal.exe` sit side by side.
3. Set your TqSdk credentials as environment variables (never write them into JSON configs):

```powershell
[Environment]::SetEnvironmentVariable('TQ_AUTH_USER', '<your-tq-account>', 'User')
[Environment]::SetEnvironmentVariable('TQ_AUTH_PASSWORD', '<your-tq-password>', 'User')
```

4. Open a fresh terminal (or sign out and back in) so user environment variables propagate, then double-click `CommodityVolTerminal.exe` or `START_WINDOWS.cmd`. The GUI paints from local cache immediately, starts the bundled engine on `ws://127.0.0.1:8765` and updates over WebSocket.
5. Use the top dropdown to pick from all 90 registered domestic futures tickers. Selecting a ticker writes `state/watchlist_user.json` (`watchlist_user.confirmed` with source and date), which supersedes the nine-product seeded watchlist. Unverified lifecycles save your selection but fail closed on calibration with an explicit reason code.

**Assemble the Windows zips from source**

```bash
dotnet publish desktop/CnVolTerminal/CnVolTerminal.csproj -c Release -r win-x64 --self-contained true -o publish/terminal
python scripts/make_rb_icon.py --out desktop/CnVolTerminal/rb_icon.ico
# Install Windows cp311 wheels into a target dir and download NuGet python 3.11.9 nupkg, then:
python scripts/assemble_windows_bundle.py --python-nupkg python311.nupkg --cross-site-packages win_site_packages --terminal-dir publish/terminal --work-dir build/bundle_work --skip-zip
python scripts/package_split_bundle.py --bundle-dir build/bundle_work/CommodityVolTerminal_Windows --out-dir dist
```

Cross-assembled bundles on non-Windows hosts keep `windows_native_execution_tested: false` in `BUILD_MANIFEST.json`. The `windows-latest` CI job runs the native GUI smoke test and flips cold-start (<= 2000 ms) and paint p95 (<= 16 ms local budget, <= 32 ms shared-runner tolerance) flags only on a passing run before packaging its release zips.

**Run the Python engine from source**

Requires Python 3.11 (tested on 3.11.11) and TqSdk credentials exported in your shell environment (`export TQ_AUTH_USER=...` and `export TQ_AUTH_PASSWORD=...` on Linux/macOS). Run multiprocessing scripts from real files rather than stdin so spawn workers start cleanly.

```bash
pip install -e ".[dev]"
python scripts/refresh_registry.py          # parallel TqSdk registry and trading calendar refresh
python -m cnvol.cli guide-sync
python -m cnvol.cli guide-check
python scripts/check_licenses.py
python -m pytest tests -q

# Run SC minimum baseline at a specific EOD timestamp, then approve for expansion (automated review only):
python -m cnvol.cli baseline --as-of 2026-12-25T23:15:00+08:00 --mode eod
python -m cnvol.cli review-baseline --reviewer "my automated check" --approve --reviewer-type automated
python -m cnvol.cli run-once --mode eod --as-of 2026-12-25T23:15:00+08:00

# Ex-post controls, offline replay and WebSocket server:
python -m cnvol.cli ex-post
python -m cnvol.cli replay --as-of 2026-12-26T00:00:00+08:00
python -m cnvol.cli serve --host 127.0.0.1 --port 8765
```

**Human release approval and pushing a release**

Automated baseline review only unlocks watchlist expansion. `release_approved_aggregate` and non-draft releases stay blocked until a human review record exists:

```bash
PYTHONPATH=src python -m cnvol.cli review-human --reviewer "<your-name>" --approve --notes "Reviewed traces"
GITHUB_TOKEN='<github-pat>' bash scripts/push_release.sh <owner>/<repo> v1.1.0

# Or create a draft prerelease while human release approval is still pending:
ALLOW_PRERELEASE_DRAFT=1 GITHUB_TOKEN='<github-pat>' bash scripts/push_release.sh <owner>/<repo> v1.1.0
```

`push_release.sh` runs tests, Guide and licence gates first, commits `release/SHA256_MANIFEST.json`, builds and verifies `CnVolRepository.bundle`, pushes `main` and the tag, verifies remote `main` matches local `main`, uploads the git bundle, `SHA256SUMS.txt`, evidence zip and split Windows zips via GitHub REST, and triggers CI. New repositories created by the script are **private** by default to respect TqSdk market-data redistribution terms. Raw market Parquet never travels through git or MCP; private evidence zips carry the immutable Parquet needed for exact offline replay, while public target repos omit market Parquet (`--public-repo`).

**CI behaviour**

GitHub Actions runs automatically on pushes to `main`, pull requests, tags matching `v*` and manual `workflow_dispatch`. Offline tests, licence scan, cross-checks and Windows native GUI smoke run without any secrets. Adding repository Actions secrets `TQ_AUTH_USER` and `TQ_AUTH_PASSWORD` additionally enables live TqSdk baseline, expansion and ex-post runs in the Linux job. README screenshots live in `docs/screenshots/` and were rendered on Linux from the shared HTML verification view populated by real TqSdk engine outputs, because WinForms cannot execute on Linux.
