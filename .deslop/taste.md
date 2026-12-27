# User taste — CnVol Volatility Workbench

## Screen roles

- Vol Surface: this screen exists to compare fitted volatility slices and model badges across expiries at a glance. It is not the screen for long methodology prose. (2026-12-27)
- Spread Desk: this screen exists to scan every uncapped calendar/inter-delivery pair from the TqSdk futures universe with settlement basis. It is not the screen for capped watchlist summaries. (2026-12-27)
- Greeks: this screen exists to show central-difference Greek aggregates and scenario P&L with higher-order experimental labelling in plain level-1 text. It is not the screen for badge footnotes. (2026-12-27)
- Data Health: this screen exists to show per-product source health, settlement flag counts, rejects and fit/cycle timings. It is not the screen for hidden status tooltips. (2026-12-27)
- Desk Guide: this screen exists to show flat level-1 operating prose from guide.txt with no footnote markers. (2026-12-27)

## Choices

- Approved directly by Standing Principle P2 in the user iteration: all fonts Calibri; eye-friendly warm paper background `#F4F1EA`; layout carries only level-1 headings and level-1 text; no endnotes, footnotes or top notes; layout does the explaining. (2026-12-27)
- Approved directly by user prompt: EXE icon is a black background with two white Calibri letters `RB`. (2026-12-27)
- Chosen single accent `#1F5C8B` with warm paper and surface tokens matching WinForms `UiTokens.cs` so HTML verification and native client share one palette. (2026-12-27)
- Interactive deslop stop points (Stop 1 to Stop 5 asking the user for choices) were pre-answered by the explicit P2 and icon constraints and the harness directive to execute the iteration without pausing for further questions; recorded here as pre-approved taste rather than skipped silently. (2026-12-27)

## Rejections / vetoes

- Rejected bottom StatusStrip footnotes and top badge strips (removed from `MainForm.cs`). (2026-12-27)
- Rejected middle-dot joined status strings and decorative status dots; release review state reads in plain words ("Release pending human review"). (2026-12-27)
- Rejected sub-panel captions in Greeks/Structures grids; separate grids share level-1 table anatomy. (2026-12-27)
- Rejected purple/blue gradients, glass blur, pill badges, emoji icons, eyebrow kickers and tracked uppercase table headers. (2026-12-27)

## Second check and outside look (self-run from screenshots, 2026-12-27)

Deslop outside reviewers were not spawned as independent subagents in this harness; the outside-look pass was run by the same model on fresh 1440x900 and 375px screenshots rendered by Hallmark's own sloplint render tier plus supplementary Playwright shots of Spread Desk and Data Health. This is a self-run review from screenshots, stated plainly rather than labelled independent.

Findings fixed:
1. Vol Surface `Skew` column showed Python list strings such as `[0.33518783913532024]` on screenshot. Root cause: `m_left` array minus `m_right` scalar in `calibration.py` produced a 1-element numpy array for `skew_10pct_vol_points`. Fixed at source to scalar float and added `_scalar_skew` guard in `build_view_state` for existing archives.
2. Sloplint render gate FAIL 40: control border contrast 1.39:1 against toolbar background. Fixed `.control` border to `var(--color-muted)`.
3. Sloplint render gate FAIL 56: two sticky `top:0` selectors (`th` and `th.num`). Fixed by applying a single `position: sticky; top: 0` on `thead`.
4. Redundant `Mode Free` text line below the Vol Surface table removed (filler label).
5. Chart SVG bottom-left vol label and strike-range label nearly touched at 1440x900. Strike range moved right-aligned and bottom vol label aligned on one baseline.

Remaining known note:
- Sloplint render finishes with 0 fails, 0 reflex, 0 waivers and 1 finish-tier WARN F25 at 375px phone width (2 secondary numeric columns off-screen in an 8-column financial grid with pinned first column). Accepted because the shipping surface is a desktop Windows workbench and full data stays reachable by horizontal scroll with `Expiry` pinned.
