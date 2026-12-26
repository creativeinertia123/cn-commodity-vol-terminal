# China Commodity Volatility Terminal

A point-in-time China commodity option volatility engine and native Windows desktop terminal. A Python 3.11 stateless engine pushes versioned JSON snapshots and JSON-pointer diffs over a local WebSocket to a .NET 8 WinForms client. The default binding is loopback `ws://127.0.0.1:8765`.

The repository contains a completed SC baseline, an approved baseline gate followed by a nine-product expansion run on real exchange and Sina captures, offline replay from immutable Parquet inputs, a WebSocket server, and a cross-compiled self-contained Windows x64 executable.

## Deliverables in release packages

Two split archives merge into one Windows folder:

1. `CommodityVolTerminal_Windows_x64_Terminal.zip` contains `CommodityVolTerminal.exe` (self-contained .NET 8 WinForms, roughly 161.8 MB uncompressed), settings, guide files, initial real-capture state, launcher and build manifest.
2. `CommodityVolEngine_Windows_x64_Runtime.zip` contains the full CPython 3.11.9 Windows runtime with pinned binary wheels under `runtime/`, and the engine source, configs, calendars, schemas, seed state and baseline records under `app/`.

To run on Windows x64:

1. Extract the Terminal zip into a writable folder, for example `C:\CnVol\`.
2. Extract the Runtime zip into the same folder. Confirm `C:\CnVol\runtime\python.exe` and `C:\CnVol\app\src\cnvol` exist beside `CommodityVolTerminal.exe`.
3. Double-click `CommodityVolTerminal.exe` or `START_WINDOWS.cmd`. No separate Python or .NET installation is needed. The terminal renders bundled initial state immediately, starts the local engine when port 8765 is free, and connects by WebSocket.

`CommodityVolTerminal.exe` can also be inspected on its own, though running it without `runtime/` falls back to an already running local engine on `ws://127.0.0.1:8765`.

## Verified results

- Python tests: 16 passing under Python 3.11.11 with deprecation warnings treated as errors.
- C# protocol tests: 15 passing on Linux and configured for Windows CI. Initial state JSON parse p95 on the builder was about 7.3 ms against a 2000 ms budget.
- Guide release check: passing with zero drift across panel specs, `guide.json` and `guide.txt`.
- Baseline: SC EOD baseline at `2026-12-25T23:15:00+08:00` scored 1.0 on the fixed rubric with all hard gates passing. Approval is explicitly recorded as automated release review, with human sign-off still open.
- Expansion cycle: 9 products (`SC, M, LH, TA, MA, PP, CU, AL, ZN`) in 108.02 s against the 240 s full-cycle budget, zero failed products and all `pit_valid=true`. Per-product latencies were 5.06 to 19.07 s against the 25 s per-product budget. Surface fit plus grid times were 26.9 to 197.5 ms against the 15000 ms budget.
- Exchange reconciliation: INE and SHFE/CZCE official-settlement products passed configured IV and delta MAD tolerances. DCE products (`M, LH, PP`) ran amber on Sina indicative chains after DCE returned HTTP 412 to the official/AkShare endpoint; exchange settlement IV validation is reported `source_unavailable` for those products.
- Offline replay: 9 of 9 products rebuilt from archived immutable Parquet inputs with zero network calls, exact surface archive parity and `0.0` maximum ATM IV difference. SC replayed two chronological runs including warm-start prior state.
- Cross-checks, five stress cases and the Pareto benchmark all executed. The real pre-listing seed case for `SC2704` predicted 42.7521% settle IV before listing against an actual first exchange settle IV of 44.9919% (2.24 vol points absolute error, 80% interval covered). Human reviewer labels remain pending.
- Windows binary: cross-compiled PE32+ x86-64 GUI executable plus 251 Windows `.pyd` extension modules and zero Linux `.so` files. Windows GUI execution itself has not run on the Linux builder and is delegated to the included `windows-latest` GitHub Actions job.

See `docs/HONEST_GAPS_LEDGER.md`, `docs/SECTION_4_EX_POST_CONTROL.md`, `docs/verification_tests.txt` and `docs/BUILD_VERIFICATION.json` for complete details.

## Architecture

```
Exchange official EOD (vendored a-stock-data, no akshare dependency)
        + GFEX direct official endpoint
        + Sina option chain JSON and futures quotes (degraded fallback)
        + AkShare adapters with signature and source switching
                         |
                         v
SnapshotEngine  --> immutable content-hashed raw Parquet + cleaned Parquet
                         |
CalibrationEngine  --> Leisen-Reimer PP2 American futures tree
                         vectorised damped Newton, brentq only on unresolved strikes
                         hybrid SABR (near / <8 strikes) + SVI (far)
                         total-variance seam blend and calendar monotonicity
                         log-price fingerprint incremental warm-start refits
                         |
       +-----------------+-------------------+----------------+
       v                 v                   v                v
SpreadDeskEngine   GreeksEngine        StructuresEngine     DeskEngine
settle calendar    central FD on own   pricelib 1.1.1 BSM    Moontower style
z 7..56, stretch2  bumped surface     + LocalVolSurface    IV/RV VRP, RR,
roll, saved        only; higher-order  pinned version;      commodity z,
spreads            experimental        autocall MC + SE     presets, dismiss
       \                 |                   |                /
        \                v                   v               /
         +------> VolTerminalService (stateless engines, explicit prior_state)
                             |
              state/engine_state.json (atomic os.replace)
              build_view_state() precomputed charts/tables
                             |
                EngineHub WebSocket (ws://127.0.0.1:8765)
                   snapshot + filtered JSON diff by seq
                             |
                             v
          CommodityVolTerminal.exe (.NET 8 WinForms)
          virtual DataGridView, dirty-panel 16 ms coalescing,
          engine-precomputed heatmaps/polylines, lazy drilldown,
          detachable panels, local cold-start cache
```

Engine functions are stateless and versioned (`1.0.0` for model, harness, prompt, engine and schema versions). State commits use atomic file replacement. Every product run writes an immutable JSON state archive with hashes of its Parquet inputs and the positions used. If a run fails, `_commit_failure` keeps the previous surface, marks health red and flags staleness.

### Point-in-time and research contract

`config/research_contract.json` is fixed before implementation. Every task declares `decision`, `as_of`, `universe`, `evidence_rule` and `score_threshold`. `EvidenceLedger` compares parsed UTC instants (never raw ISO strings with mixed offsets) and rejects or logs post-`as_of` evidence. Live receipts whose official/source timestamp lands within 60 s of run start rebind the effective `as_of` transparently to preserve point-in-time truth. Evidence labels distinguish `published_at` (source publication) from `captured_at` (local retrieval) and mark historical replays as `historical_official_replay`.

### Market calendar and lifecycle

Holiday calendars come from `DolphinDBModules` exchange CSVs mapped to SHFE, DCE, CZCE, INE and CFFEX, plus a manually curated GFEX calendar from official 2025 to 2027 holiday notices. Explicit no-night dates before Spring Festival, Labour Day and National Day suppress holiday-eve night sessions. Evening sessions from 21:00 on a trading evening belong to the next trading day; post-midnight continuation on cross-midnight products stays on that trading day's session.

Last-trading-day rules, option exercise styles, strike listing rules, OI strike-listing thresholds, session windows and citations live in `config/products.json` with `effective_from` and `effective_to` dates. Unverified rules are left `null` and fail closed with explicit reason codes rather than guessed values.

### Greeks and structures conventions

- First-order Greeks (`delta`, `gamma`, `vega` per 1 vol point, `theta` per calendar day, `rho` per 1% rate) are computed solely by central finite differences bumping and repricing on the desk's own surface through the American futures tree.
- Second and third order names (`vanna`, `charm`, `vomma`, `speed`, `zoma` with `zomma` alias) are flagged experimental in both state and Guide.
- Structures call `pricelib==1.1.1` `pv_and_greeks()` in default free mode and carry badge `BSM approximation`. `pricelib` is pinned. Non-free engine switches write before/after PV logs. Local-vol mode maps commodity carry `q = r - ln(F/S)/T` onto the dividend field of `LocalVolSurface` and computes Dupire local vol from our blended total-variance grid with positivity guards and clipping diagnostics. Autocall probability is a seeded Monte Carlo estimate with standard error.

## Local development and engine CLI

Requires Python `>=3.11.5,<3.12` (tested on 3.11.11 and pinned Windows runtime 3.11.9). The `pricelib==1.1.1` pin forces `numpy==1.26.4`, `numba==0.59.1`, `scipy==1.13.0`, `pandas==2.2.2` and `pyarrow==17.0.0`. Newer PyArrow builds require NumPy 2 and will break `pricelib`.

```bash
python3.11 -m venv .venv
source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install --upgrade pip
pip install -e ".[dev]"
python scripts/fetch_reference_repos.py   # read-only cross-check repos into gitignored path

# Run tests and guide gate
pytest tests
python -m cnvol.cli guide-check

# Baseline first, then expansion gate
python -m cnvol.cli baseline --as-of 2026-12-25T23:15:00+08:00 --mode eod
python -m cnvol.cli review-baseline --reviewer "<reviewer name>" --approve
python -m cnvol.cli run-once --mode auto

# Run local WebSocket engine (loads seed state when local state is empty)
python -m cnvol.cli serve --host 127.0.0.1 --port 8765

# Ticker validation and watchlist management (also exposed through UI commands)
python -m cnvol.cli ticker validate CU
python -m cnvol.cli ticker add CU
python -m cnvol.cli ticker remove CU

# Ex-post controls, stress and offline replay
python -m cnvol.cli ex-post --skip-network-seed
python -m cnvol.cli replay --as-of 2026-12-27T00:26:40+08:00 --out state/replay.json
```

`review-baseline` refuses approval if baseline hard gates or scorecard failed. Expansion through `run-once` refuses to run until `artifacts/baseline/baseline_review_decision.json` has `review_status: approved`, unless explicitly overridden with `--allow-unapproved-baseline` for an isolated test.

## Desktop build from source

Install .NET 8 SDK. On Linux, cross-publish uses `EnableWindowsTargeting=true`:

```bash
dotnet run --project desktop/tools/ProtocolSelfTest -c Release -- desktop/CnVolTerminal/initial_state.json
dotnet publish desktop/CnVolTerminal/CnVolTerminal.csproj -c Release -r win-x64 --self-contained true -o publish/terminal
python scripts/assemble_windows_bundle.py \
  --python-nupkg python.3.11.9.nupkg \
  --cross-site-packages win_site_packages \
  --terminal-dir publish/terminal \
  --work-dir /tmp/bundle_work \
  --zip-out /tmp/combined.zip
python scripts/package_split_bundle.py \
  --bundle-dir /tmp/bundle_work/CommodityVolTerminal_Windows \
  --out-dir dist
```

Cross-site packages are Windows cp311 wheels installed into a target directory with `pip install --platform win_amd64 --python-version 3.11 --implementation cp --abi cp311 --only-binary=:all: --target win_site_packages ...`. Keep the combined zip on a local filesystem without a 200 MB per-file cap; the two split zips merge into the same folder on Windows.

GitHub Actions workflow `.github/workflows/ci-and-windows-build.yml` runs Python tests, guide gate, ex-post controls, C# tests, Windows native publish, native Windows WebSocket + GUI smoke (`CNVOL_SMOKE_EXIT=1`, cold start <= 2000 ms), uploads split zip artifacts and attaches them to `v*` tagged releases. Live exchange calls from GitHub egress are kept in a non-blocking job step because public Chinese endpoints may geo-block or anti-bot cloud IPs.

## Terminal controls and commands

Keyboard-first navigation:

- `Ctrl K`: focus command line.
- `F1` to `F9`: switch panels (`Vol Surface`, `VRP Panel`, `Skew Term`, `Spread Desk`, `Greeks`, `Structures`, `Candidates`, `Data Health`, `Desk Guide`).
- `Ctrl C`: copy active table in Bloomberg-style tab-separated range-paste format.
- `Ctrl S`: export active table to RFC 4180 CSV.
- Detachable panels pop out into separate windows. Clicking a surface/expiry row opens a lazy drill-down window.

Command mnemonics in the top bar (press Enter):

| Mnemonic | Action |
|---|---|
| `SURF SC` | Open Vol Surface for SC |
| `VRP` | Open VRP Panel |
| `SKEW` | Open Skew Term |
| `SPRD` | Open Spread Desk |
| `GREEKS` | Open Greeks |
| `STR` | Open Structures |
| `CAND` | Open Candidates |
| `HLTH` | Open Data Health |
| `GUIDE` | Open Desk Guide |
| `ADD CU` | Validate domestic ticker, persist reversibly and run or queue |
| `DEL CU` | Remove user-added ticker (fixed watchlist protected) |
| `RUN SC` | Run one asynchronous product cycle |
| `RUN` | Run effective watchlist sequentially |
| `SAVE name` | Save current spread configuration |
| `RECALL name` | Recall saved spread configuration |

Colour convention is controlled by a single `colourConvention` flag in `appsettings.json`: `"Bloomberg"` (green up, red down, default) or `"Chinese"` (red up, green down). Invalid values throw on startup; mixed conventions never render. Every non-Guide label is capped at three words with letters, digits and spaces only, checked by both Python `guide.py` and C# `LabelRules`.

### Ticker scope

`ADD` validates domestic exchange suffixes or product prefixes on INE, SHFE, DCE, CZCE and GFEX against a point-in-time contract master. Foreign symbols (`CL`, `ES`, `XAU` etc.) and bare products without a verified lifecycle rule are rejected with reason codes. Adding a verified product outside the nine configured `PRODUCTS` lifecycles updates user watchlist state and audit trail but fails closed on calibration with `PRODUCT_LIFECYCLE_NOT_CONFIGURED` until its verified lifecycle rule is added to `config/products.json`. If the market is closed for a validated ad-hoc request, the run is queued and executed at next session open by `SchedulerEngine`.

## Configuration files

- `config/research_contract.json`: task contract, allowed evidence, rubric weights, thresholds and risk limits.
- `config/products.json`: per-product exchange, peer group, style, LTD rules and effective history, session windows, SABR/SVI switch, source and validation source, multipliers and citations.
- `config/watchlist.json`: fixed defaults, confirmed seed watchlist, user store and audit paths.
- `config/budgets.json`: latency, fit, cold start, push, paint, tree steps, Newton and incremental-carry budgets.
- `config/spreads.json`: calendar spread windows 7/10/14/20/28/56, reference 20, stretch 2, minimum history 60, history length 120, settle refresh 23:15 GMT+8, pair cap 120.
- `config/greeks.json`: bump sizes, tolerances and experimental higher-order flags.
- `config/structures.json`: structure templates (empty active book by default; a disabled demo snowball template is included).
- `config/positions.json`: book positions schema (empty by default so no fake positions pollute live PnL).
- `config/panel_specs.json`: single source of truth for panel labels, columns and Guide content, hashed into `content_sha256`.

## WebSocket protocol (`wire_version: "1.0.0"`)

Client messages:

```json
{"type": "hello", "wire_version": "1.0.0", "panels": ["vol", "greeks"], "products": ["SC", "CU"]}
{"type": "subscribe", "panels": ["vol", "vrp"], "products": null}
{"type": "command", "value": "RUN SC"}
{"type": "ticker", "action": "add", "value": "CU"}
{"type": "spread_save", "name": "SC_NEAR_FAR", "product": "SC", "pairs": [["SC2702", "SC2703"]]}
{"type": "spread_recall", "name": "SC_NEAR_FAR"}
{"type": "dismiss_trade", "key": "<candidate_key>", "reason": "desk review"}
{"type": "drilldown", "product": "SC", "expiry": "2027-03-15"}
{"type": "telemetry", "cold_start_ms": 430, "panel_paint_p95_ms": 3.2, "push_update_ms": 80}
{"type": "ping"}
```

Server messages:

- `snapshot`: `{type, wire_version, seq, server_time, view}` filtered to subscribed products and panels.
- `diff`: `{type: "diff", wire_version, base_seq, seq, ops}` where `ops` are path/value operations filtered by subscription and excluding top-level `seq`/`updated_at` so envelope sequence stays monotonic.
- `command_ack`, `ticker_result`, `spread_saved`, `spread_recall_result`, `dismiss_ack`, `drilldown`, `pong`, `error`.

If the client sees `base_seq` unequal to its last `seq`, `ViewStateReducer` flags `NeedsResync` and requests a fresh snapshot.

## Repository layout

- `src/cnvol/`: stateless engine, pricing, smile, structures, Greeks, spreads, desk analytics, calibration, snapshots, sources, research ledger, server, scheduler, ex-post controls and CLI.
- `desktop/src/CnVolProtocol/`: cross-platform C# reducer, colour/label/export/command rules and paint tracker.
- `desktop/CnVolTerminal/`: WinForms executable project.
- `desktop/tools/ProtocolSelfTest/`: C# test runner and initial-state parse benchmark.
- `vendor/a_stock_data/`: exact MIT-licensed Python blocks vendored from `simonlin1212/a-stock-data` commit `2e7f3cb9fca45304b4d28dd75767f6bbeb6fac6f`.
- `calendars/`: DolphinDB holiday CSVs, generated GFEX CSV and explicit no-night holiday-eve dates.
- `schemas/`: versioned state and wire JSON schemas.
- `seed/`: bundled real-capture `engine_state.json` and slim `view_state.json`.
- `artifacts/`: text run traces, baseline records, ex-post JSONs and private benchmark records. Binary Parquet captures are distributed in the evidence zip and excluded from text git push batches.
- `tests/`: Python unit and integration tests.
- `docs/`: Section 1 plan, Section 2 design, Section 4 ex-post report, honest gaps ledger and build verification manifest.

## GitHub push status

GitHub MCP failed to connect in the build session and no local git credentials were available, so no remote push was performed. Once GitHub MCP is reconnected and a target `owner/repo` is supplied, push either with `git push` from a credentialled machine or with the `github-mcp-sync` workflow using staged batches from `git archive HEAD`, pilot blob-SHA verification and final clone-and-diff verification. Never push `.env` or credentials.
