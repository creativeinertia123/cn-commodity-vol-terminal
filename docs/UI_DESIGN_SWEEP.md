# UI Design Sweep — Hallmark and De-slop (P2)

## Scope and skills applied

Both referenced repositories were cloned and read during the build:
- `https://github.com/Nutlope/hallmark` (`skills/hallmark/SKILL.md`, `AGENTS.md`, `references/flow.md`, `gates.md`, `data-viz.md`; scripts `theme.mjs` and `sloplint.mjs` executed from this checkout).
- `https://github.com/gustavo-henriq/antislop-ui-ux-skill` (`skills/deslop/SKILL.md`, `reference/ai-aesthetics.md`, `reference/components.md`, `templates/`).

Two surfaces share one design system:
1. Native WinForms client (`desktop/CnVolTerminal/`): `UiTokens.cs`, `MainForm.cs`, `DeskPanelView.cs`, `GridAndCharts.cs`, `AppIcon.cs`.
2. HTML verification prototype (`design/prototype/`): `tokens.css`, `base.css`, `app.css`, `index.html`, `app.js`, `data.js` — populated with real rows from the live TqSdk run via `build_view_state`.

## Role sentences (recorded in `.deslop/taste.md`)

- Vol Surface: compare fitted volatility slices and model badges across expiries at a glance, not read methodology essays.
- Spread Desk: scan every uncapped calendar/inter-delivery pair from the TqSdk futures universe with settlement basis, not view a capped shortlist.
- Greeks: show central-difference Greek aggregates and scenario P&L with experimental higher-order flags in plain level-1 text.
- Data Health: inspect per-product source health, settlement basis, rejects and fit/cycle timings.
- Desk Guide: read flat level-1 operating prose from `guide.txt` with no footnotes.

## Token and typography parity

| Role | WinForms `UiTokens.cs` | HTML `tokens.css` |
|---|---|---|
| Warm paper canvas | `Canvas #F4F1EA` | `--color-paper #F4F1EA` |
| Surface | `Surface #FBFAF7` | `--color-surface #FBFAF7` |
| Toolbar neutral | `Toolbar #EAE6DE` | `--color-paper-2 #EAE6DE` |
| Solid hairline rule | `Rule #D4CEC2` | `--color-rule #D4CEC2` |
| Ink | `Ink #1F252B` | `--color-ink #1F252B` |
| Muted text | `Muted` | `--color-muted #56606A` |
| Single accent | `Accent #1F5C8B` | `--color-accent #1F5C8B` |
| Positive / risk ink | `#1B7A4B` / `#B33A3A` (direction text only) | `--color-ok` / `--color-risk` |

Font: Calibri only. WinForms uses Calibri 14 bold for the one level-1 heading, Calibri 11 regular body, Calibri 10.5 table headers, no `Consolas`. Static test enforces `new Font(` and `Color.FromArgb(` only inside `UiTokens.cs`. HTML uses `--font-display` and `--font-body` both `"Calibri", sans-serif` and one `--text-md` size for all level-1 text with `tabular-nums` on numeric columns.

## Layout anatomy (level-1 only)

- Top bar: registry `<select>` (all 90 tickers) + command input + plain text connection/release status (`Release pending human review` in words, never a badge bar or status dot).
- Tab strip: flat text buttons with 2px accent underline on the selected tab; tab state in URL hash (`#tab=...`).
- Stage: one `<h1>` (or one WinForms `_heading` label) and level-1 body/table content. Zero level-2 headings, captions, eyebrows, tracked uppercase labels, card-in-card frames, status dots, gradients, shadows, footnotes or top note bars.
- WinForms removed bottom `StatusStrip` completely. Greeks has three plain grids stacked without sub-caption labels. Data Health tab bug fixed (`case "health"` added in `DeskPanelView.Bind` — previously never populated).
- Guide tab renamed `Desk Guide`, flat read-only multiline Calibri box reading `guide.txt` (`verify_guide` confirms `guide_txt_level1_only: true`, no `##` or `[^` footnote tokens).

## Hallmark preflight, stamp and scaffold

- `.hallmark/preflight.json` caches scan findings with exact source files (`UiTokens.cs`, C# layouts), what is preserved and what is introduced.
- Custom app scaffold generated via `node theme.mjs scaffold --custom --scope app` into staging; user-mandated Calibri and warm paper tokens replaced scaffold placeholders. Stamp line 1 carries `shape: app screen`, `theme: custom by request`, `posture: restrained`; pre-emit critique block follows on line 2 of first 40 lines; `.hallmark/log.json` logged via `theme.mjs log` with `scope: "app"`.
- Controls sized 36–38px height in HTML (within Hallmark 32–40px app control range), matching native 32–34px button/grid headers. Buttons/inputs/selects ship hover, instant `:focus-visible` (no ring transition), active, disabled and selected states. `prefers-reduced-motion: reduce` media block present; `html, body { overflow-x: clip; }`.
- Four region states (`loading` skeleton rows, `empty` with reset action, `error` with retry action, `full`) are drawable through the state selector or `?state=` URL parameter without cluttering the default full view.

## Sweep runs and fixes

Initial static `sloplint --scope app` run: 1 FAIL (24a off-scale padding `8px`), 1 REFLEX (24b `10px` off 4px scale), 2 WARN (F3 missing `text-wrap: balance` on `h1`, F23 missing meta description). All fixed (tokens `--space-xs`/`--space-sm`, `text-wrap: balance` added to `h1`, meta description added).

Render-tier runs used Hallmark's own `sloplint --render` with `puppeteer-core` installed into `/tmp/hm_tools` (`HALLMARK_PUPPETEER` env) and system Chromium via a `--no-sandbox` wrapper (`CHROME_PATH` env, needed only because sandbox runs as root):

1. First render run: 2 FAIL, 1 WARN, 5 screenshots written by Hallmark (`1280x800`, `1440x900`, `1920x1080`, `1440-full`, `375`).
   - FAIL 40: `.control` border `#D4CEC2` had 1.39:1 contrast against toolbar. Fixed border to `var(--color-muted)`.
   - FAIL 56: two sticky `top: 0` selectors (`th` + `th.num`). Fixed to single sticky element `thead`.
   - F25 WARN at 375px: table opened with 4 columns off-screen. Added first-column pinning (`left: 0`).
   - Additional screenshot finding (outside-look): `Skew` column showed list string `[0.33518783913532024]`. Fixed `m_left` float scalar in `calibration.py` and `_scalar_skew` guard in `build_view_state`. Also removed redundant `Mode Free` line and separated chart bottom axis labels.
2. Final render run after fixes: **exit code 0, `0` fails, `0` reflex, `0` warns except one finish-tier WARN F25 at 375px, `0` waivers, `render: "ran"`** (1 finish WARN total).

## Outside look disclosure and inspected screenshots

Per deslop fallback rules, no independent subagent was spawned. The outside-look pass was a self-run review in a fresh pass over the screenshots rendered by Hallmark's render tier plus two supplementary tab screenshots (Spread Desk and Data Health). It is stated as self-run, not claimed independent.

Committed screenshots in `docs/ui_screenshots/`:
- `vol_surface_1440x900.png` (Hallmark render tier output)
- `spread_desk_1440x900.png` (190 uncapped SC pairs projected, showing real rows, right-aligned tabular numbers, settlement basis column)
- `data_health_1440x900.png` (all 9 products from `tqsdk`, real health states, vintage, rejects, fit and cycle ms)

Observations from final screenshots: warm paper and Calibri consistent across chrome, tabs and tables; single level-1 heading above flat surface tables; numeric columns right-aligned and aligned cleanly; first column `Expiry` stays visible on 375px; no footnotes, top note bars or decorative cards.

Remaining finish note: F25 WARN at 375px phone width (2 secondary numeric columns off-screen in 8-column table despite pinned first column). Accepted for a desktop Windows terminal target; all columns reachable via horizontal scroll on narrow viewports. Not waived (waivers are for Reflex gates; this is an honest finish WARN).

## Windows native paint and cold-start budget (G13)

Native client instrumentation (`MainForm.WriteTelemetry`) records `cold_start_ms` (process start to initial view render), `panel_paint_p95_ms` (measured by grid/chart paint hooks), `paint_budget_ms: 16`, `cold_start_budget_ms: 2000` and `font_family: "Calibri"`. Smoke mode exits via `CNVOL_SMOKE_EXIT=1` after `CNVOL_SMOKE_SECONDS` (default 4–6 s). On Linux cross-build, `System.Text.Json` DOM parse p95 on a real 206.6 KB 9-product view payload was measured at 3.619 ms (p50 2.563 ms, max 8.46 ms, 200 samples after 30 warmup on .NET 8). That parse benchmark supports but does not substitute for Windows native paint p95: native Windows cold-start and paint assertions run and flip manifest flags only on the `windows-latest` CI job.
