# Section 1 Plan

## Scope and intent

This system is a personal China commodity volatility desk terminal. It calibrates option volatility surfaces, computes desk analytics and spread monitoring, and monitors configured structured products. It refreshes on a 30-minute cadence during each product's own trading sessions and supports an audited ad-hoc product request.

The fixed default universe is SC, M, LH, TA, MA, PP, CU, AL and ZN. SC is explicitly confirmed. The prompt referred to an unnamed spread-desk site's watchlist and left `{site watchlist tickers}` unresolved; those missing site members are therefore not invented. The peer groups fix M in agriculture, LH in livestock, TA/MA/PP in chemicals and CU/AL/ZN in metals. User additions are restricted to domestic products listed on INE, SHFE, DCE, CZCE or GFEX and resolved through a point-in-time contract master.

Every run must state a decision, an as-of timestamp, an evidence rule and a numeric score. Vague tasks are rejected before any source call.

## Research contract

The machine-readable contract is `config/research_contract.json`. Every run binds:

- task identifier, explicit decision question, as-of timestamp and universe;
- allowed evidence: timestamped market data, point-in-time contract masters, dated exchange notices, timestamped news and immutable raw captures;
- forbidden evidence: post-as-of revisions represented as contemporaneous captures, model knowledge after the evaluation cutoff, future news, leaked labels and silently revised cleaned series;
- output schema: surface state, rationale, evidence citations, uncertainty and risk notes;
- scoring rubric and pass thresholds;
- latency, token, tool-call, retry, fit and replica budgets;
- risk limits and human-review triggers;
- immutable artifacts: raw snapshots, cleaned snapshots, run log, source hashes, trace, state diff and scorecard.

Historical retrieval from an exchange file dated before the as-of timestamp is labelled `historical_official_replay`. Its retrieval timestamp is never disguised as a contemporaneous capture. Evidence eligibility uses verified source publication time or trading-day publication cut-off together with immutable capture hashes.

## Point-in-time evidence and seed evaluation

Every factual output claim carries evidence identifiers whose `available_at` is no later than the run's `as_of`. Missing evidence is emitted as an uncertainty or rejection reason code, never filled by assumption. A separate `oracle_audit` evaluation mode may attach future evidence solely to test the leakage harness; it must fail production eligibility and is followed by removal of that evidence until the case matches production.

The seed evaluation family asks for the first published settlement IV of a newly listed option month from an as-of timestamp before listing. The known label is the exchange's first official settlement IV observation; pre-listing evidence excludes that observation. Prediction outputs include point estimate, interval, rationale, citations and uncertainty.

## Data source plan

- Co-primary zero-auth source: vendored direct-HTTP functions from `simonlin1212/a-stock-data`, pinned to commit `2e7f3cb9fca45304b4d28dd75767f6bbeb6fac6f`, with no runtime akshare dependency on that path. Exchange-official daily futures and options, Delta and IV where published, and position rankings are the EOD chain and validation target.
- DCE futures daily history and real-time quotes: Sina daily K-lines and Sina real-time futures. The DCE website returned HTTP 412 to scripted daily-option requests.
- Intraday option chains: Sina's underlying JSON commodity-option endpoint (the endpoint used by AkShare's commodity Sina functions), which supplied bid and ask for M, PP, LH, SC, CU, TA and MA in pre-build tests. Series discovery uses Sina's per-product option page. AkShare wrappers are optional adapters, feature-detected by signature and availability.
- Live findings recorded before design: AkShare 1.20.97 does not expose `option_current_em` or `futures_zh_spot`; AkShare 1.20.39 does. `option_hist_dce` returned HTTP 412 and `option_margin` failed SSL certificate verification. GFEX's official daily option endpoint omitted `impliedVolatility`, causing strict a-stock-data parsing to raise. These paths switch to configured fallbacks and surface degraded badges rather than failing silently.
- Every product names primary, fallback and validation sources in `config/products.json`. A failed run switches source with a logged reason code.

## Calendar plan

Base exchange holiday files are vendored from DolphinDBModules `marketHoliday` release 1.0.1 (commit `ba9f0922bea958aa30ffa1f3282e88ad548af3ac`): SHFE, XDCE (mapped to DCE), CZCE, XINE (mapped to INE) and CCFX (mapped to CFFEX). GFEX weekday closures are built from official GFEX notices for 2025, 2026 and 2027. A-share calendars are not used as futures-session calendars.

Mandatory rules: 21:00 night sessions belong to the next trading day; early-morning continuation after midnight belongs to that same attributed trading day; holiday-eve night sessions are suppressed before Spring Festival, Labour Day and National Day; session windows and night-end times are product-specific. LH has no night session; CZCE TA and MA night sessions end at 23:00; SC ends at 02:30.

Market calendar and contract lifecycle are separate. Expiry rules, OI-gated strike/series listing, strike listing range and exercise style carry source citations, publication dates and effective contract/date boundaries. Point-in-time expiry supplied explicitly by a contract master overrides a derived rule. Rules whose historical boundary is unverified are flagged.

## Verified product facts before design

All nine default products were checked against current exchange contract pages or official revisions on 2026-12-26:

| Product | Exchange | Style | Current option last-trading-day rule | Verification |
|---|---|---|---|---|
| SC | INE | American | 13th-to-last trading day of month before futures delivery month | Official INE contract page |
| M, PP, LH | DCE | American | 12th trading day of month before futures delivery month | Official DCE contract pages |
| TA, MA | CZCE | American | From month 2401: third-to-last trading day on or before 15th calendar day of prior month; earlier contracts: 3rd trading day of prior month | Official CZCE revision and current pages |
| CU, AL, ZN | SHFE | American | Fifth-to-last trading day of month before futures delivery month | Official SHFE pages |

Verified current listing OI thresholds: SC 5,000 lots effective 2025-11-10 (10,000 before that); TA and MA 10,000; ZN 5,000 effective 2025-11-10. CU, AL, PP and LH numeric OI thresholds are marked `null` and `unverified` rather than assumed. The prompt's example of CU/AU/RU European-to-American changes was not supported by an effective-dated SHFE switch notice in our checks; current pages state American style, and no unverified historical switch date is fabricated. Exchange holiday and notice adjustments override formula-derived LTDs where an explicit master date exists.

## Facts flagged, never assumed

- The unnamed site's watchlist and seed URL were not supplied. Seed fallback 2026-09-21 is recorded as requested but not used to fabricate a watchlist.
- Public calendars can lag newly announced ad-hoc closure adjustments; exchange date-specific master dates take precedence.
- Public option chains do not publish full point-in-time contract-master history or complete auto-exercise conversions.
- Pricelib 1.1.1's `LocalVolSurface` accepts local-volatility values and leaves its `dupire_formula` method unimplemented; local-vol mode therefore requires our own Dupire conversion with explicit positivity safeguards.
