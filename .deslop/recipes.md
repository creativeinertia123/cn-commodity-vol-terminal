# Project recipes — CnVol Volatility Workbench

## Palette

- Canvas / warm paper: `#F4F1EA` (`--color-paper`, matches `UiTokens.Canvas`)
- Surface: `#FBFAF7` (`--color-surface`, matches `UiTokens.Surface`)
- Toolbar neutral: `#EAE6DE` (`--color-paper-2`, matches `UiTokens.Toolbar`)
- Rule hairline: `#D4CEC2` (`--color-rule`, solid 1px only, matches `UiTokens.Rule`)
- Ink: `#1F252B` (`--color-ink`, matches `UiTokens.Ink`)
- Muted text: `#5B646C` (`--color-muted`, contrast > 5.5:1 on canvas)
- Accent: `#1F5C8B` (`--color-accent`, matches `UiTokens.Accent`) — primary action, selected tab, focus ring, chart primary series only
- Accent ink: `#FFFFFF` (`--color-accent-ink`) — text on filled accent button
- Semantic data ink only (never fills): positive/ok `#1B7A4B`, risk/error `#B33A3A`

## Fonts

- Heading: Calibri 700, 20px, line-height 1.3 (one `<h1>` per screen only)
- Text / table / controls / numbers: Calibri 400 (headers 700), 15px, line-height 1.45, tabular numerals via `font-variant-numeric: tabular-nums` and right alignment for numeric cells

## Surfaces

Flat single-layer surface, hairline rule, zero shadow, zero gradient:

```css
.panel { background: var(--color-surface); border-top: 1px solid var(--color-rule); }
```

## Components

- Workbench top bar: registry `<select>` (all 90 TqSdk tickers) + command `<input>` + level-1 status `<p>` text (connection and release review state in words, never dots or badges)
- Tabs: flat text buttons with 2px accent bottom border on selected tab; selected tab id written to URL hash (`#tab=...`)
- Table: full-width `<table>`, solid 1px header bottom rule and row rules, sticky `<thead>`, numeric columns right-aligned with `tabular-nums`, row hover on warm neutral, `:focus-visible` 2px solid accent outline
- Button / input / select: 34px height, 2px radius, Calibri 15px, hover/active/disabled/focus-visible states all styled; focus ring appears instantly without transition
- Chart region: clean SVG polylines and heatmap cells on surface with solid 1px rules and Calibri axis labels

## Local rules

- Density: 8px grid unit, 12px control gaps, 16px page padding; tables run full container width.
- Only level-1 headings and level-1 body/table text appear on every screen. Layout explains through grouping, alignment and whitespace.
- Approved finish dose: zero decoration (plain flat workbench, hairline structure only). Focus rings never transition.
- Motion is state only (`0.01ms` under `prefers-reduced-motion: reduce`; no entrance reveals).
