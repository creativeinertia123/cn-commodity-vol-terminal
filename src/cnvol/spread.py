from __future__ import annotations

from datetime import date, datetime, timedelta
from itertools import combinations
from typing import Any

import numpy as np

from .calendar import series_yyyymm
from .sources import SourceRouter
from .util import TZ_SHANGHAI, clean_json, to_iso


class SpreadDeskEngine:
    """Calendar spread near-minus-far analytics using strictly past observations for z-scores."""

    version = "1.0.0"

    def __init__(self, products_cfg: dict[str, dict[str, Any]], spreads_cfg: dict[str, Any], artifacts_dir=None) -> None:
        self.products = products_cfg
        self.cfg = spreads_cfg
        from .util import ROOT
        self.artifacts_dir = artifacts_dir or (ROOT / "artifacts")

    def run(self, product: str, as_of: datetime, snapshot: dict[str, Any], router: SourceRouter,
            limit_locked: bool = False) -> dict[str, Any]:
        cfg_p = self.products[product]
        prod_u = product.upper()
        local_date = as_of.astimezone(TZ_SHANGHAI).date()
        # Use snapshot EOD trade_date where available so historical replay stays on that date.
        snap_td = snapshot.get("source_meta", {}).get("trade_date")
        trade_date = date.fromisoformat(snap_td) if snap_td and snapshot["source_meta"].get("price_basis") == "settle" else local_date
        # Candidate futures contracts: active option-underlying series plus official futures top-OI contracts.
        contracts: dict[str, tuple[str, str]] = {}  # symbol4 -> (yyyymm, series_label)
        for row in snapshot.get("rows", []):
            yyyymm = series_yyyymm(str(row["underlying"]), as_of.date())
            sym4 = f"{prod_u}{yyyymm[2:]}"
            contracts[sym4] = (yyyymm, str(row["underlying"]).upper())
        official_rows: list[dict[str, Any]] = []
        if cfg_p["exch"] != "DCE":
            try:
                fmap = router.official_futures_map(cfg_p["exch"], trade_date)
                for key, fr in fmap.items():
                    import re
                    m = re.match(rf"^{prod_u}(\d{{4}})$", key)
                    if m and _fnum(fr.get("open_interest")) and _fnum(fr.get("open_interest")) > 0:
                        contracts.setdefault(key, (series_yyyymm(key, trade_date), fr["symbol"]))
                official_rows = list(fmap.values())
            except Exception:
                pass
        # Keep nearest contracts first, with a generous cap to bound K-line calls and pair count.
        sorted_syms = sorted(contracts, key=lambda s: contracts[s][0])
        max_legs = 14
        active_syms = sorted_syms[:max_legs]
        from .calendar import MarketCalendar
        cal_local = MarketCalendar()
        live_info = cal_local.active_window(as_of, cfg_p)
        settle_snapshot = snapshot.get("source_meta", {}).get("price_basis") == "settle"
        live_prices_active = bool(live_info.get("open")) and not settle_snapshot
        if live_prices_active:
            trade_date = date.fromisoformat(live_info["trading_day"])
        hist_by_sym: dict[str, dict[str, dict[str, Any]]] = {}
        for s in active_syms:
            try:
                bars = router.futures_kline(s, end=trade_date.isoformat() if not live_prices_active else None)
                # Strictly historical dates <= evaluation trade date; past-only windows filter < trade_date later.
                hist_by_sym[s] = {b["date"]: b for b in bars if b["date"] <= trade_date.isoformat()}
            except Exception:
                hist_by_sym[s] = {}
        current_prices: dict[str, tuple[float, str, float | None]] = {}
        # Live session intraday indicative estimates use Sina bid/ask mid; closed sessions use K-line settle/close.
        live_fut_map = {}
        if live_prices_active:
            try:
                fdf = router.astock.futures_realtime(sorted(active_syms))
                for fr in fdf.to_dict("records"):
                    live_fut_map[str(fr.get("symbol", "")).upper()] = fr
            except Exception:
                live_fut_map = {}
        for s in active_syms:
            if live_prices_active:
                fr = live_fut_map.get(s) or {}
                b, a, l = _fnum(fr.get("bid")), _fnum(fr.get("ask")), _fnum(fr.get("last"))
                lp = (b + a) / 2.0 if b and a and a >= b else l
                if lp is not None:
                    current_prices[s] = (lp, "indicative", _fnum(fr.get("open_interest")))
                    continue
        for s in active_syms:
            fr = next((x for x in official_rows if str(x.get("symbol", "")).upper() in (s, contracts[s][1])), None)
            if fr and _fnum(fr.get("settle")) is not None:
                current_prices[s] = (_fnum(fr["settle"]), "settle", _fnum(fr.get("open_interest")))
                continue
            h = hist_by_sym.get(s, {})
            latest_date = max(h.keys()) if h else None
            if latest_date:
                b = h[latest_date]
                p = _fnum(b.get("settle")) if _fnum(b.get("settle")) is not None else _fnum(b.get("close"))
                basis = "settle" if _fnum(b.get("settle")) is not None and latest_date == trade_date.isoformat() else "indicative_close"
                if p is not None:
                    current_prices[s] = (p, basis, _fnum(b.get("open_interest")))

        pairs = []
        raw_pairs = list(combinations(sorted(current_prices, key=lambda s: contracts[s][0]), 2))
        max_pairs = int(self.cfg.get("max_pairs_per_product", 120))
        pairs_capped = len(raw_pairs) > max_pairs
        for near, far in raw_pairs[:max_pairs]:
            # Past aligned dates strictly before evaluation trade date.
            hn = hist_by_sym.get(near, {})
            hf = hist_by_sym.get(far, {})
            past_dates = sorted(d for d in set(hn) & set(hf) if d < trade_date.isoformat())
            hist_len = int(self.cfg.get("history_length", 120))
            past_dates = past_dates[-hist_len:]
            p_sp = np.array([(_fnum(hn[d].get("settle")) or _fnum(hn[d].get("close")) or np.nan) -
                             (_fnum(hf[d].get("settle")) or _fnum(hf[d].get("close")) or np.nan) for d in past_dates], dtype=float)
            valid_hist = p_sp[np.isfinite(p_sp)]
            cp_n, basis_n, oi_n = current_prices[near]
            cp_f, basis_f, oi_f = current_prices[far]
            spread_now = cp_n - cp_f
            z_scores = {}
            min_hist = int(self.cfg.get("min_history", 60))
            for w in self.cfg.get("z_windows", [7, 10, 14, 20, 28, 56]):
                key = f"z_{int(w)}d"
                if limit_locked or len(valid_hist) < min_hist or len(valid_hist) < int(w):
                    z_scores[key] = None
                else:
                    win = valid_hist[-int(w):]
                    sd = float(np.std(win, ddof=1)) if len(win) > 1 else 0.0
                    z_scores[key] = float((spread_now - np.mean(win)) / sd) if sd > 1e-12 else 0.0
            ref_w = int(self.cfg.get("reference_window", 20))
            z_ref = z_scores.get(f"z_{ref_w}d")
            stretch_flag = bool(z_ref is not None and abs(z_ref) >= float(self.cfg.get("stretch", 2.0))) and not limit_locked
            last_past = float(valid_hist[-1]) if len(valid_hist) else None
            delta_d = spread_now - last_past if last_past is not None else None
            pair_basis = "settle" if (basis_n == basis_f == "settle" and as_of.astimezone(TZ_SHANGHAI).time().hour >= 17) else "indicative"
            # Rolling overlays computed on past spread series only.
            ma5 = float(np.mean(valid_hist[-5:])) if len(valid_hist) >= 5 else None
            ma20 = float(np.mean(valid_hist[-20:])) if len(valid_hist) >= 20 else None
            poly = [[i, round(float(v), 4)] for i, v in enumerate(valid_hist[-60:].tolist())]
            pairs.append({"pair": f"{near}-{far}", "near": near, "far": far, "near_yyyymm": contracts[near][0], "far_yyyymm": contracts[far][0],
                          "near_price": cp_n, "far_price": cp_f, "spread": spread_now, "delta_d": delta_d,
                          "oi_near": oi_n, "oi_far": oi_f, "z_scores": z_scores, "z_ref": z_ref,
                          "stretch": stretch_flag, "z_invalidated_reason": ("limit_locked_or_insufficient_history" if z_ref is None else None),
                          "history_obs": int(len(valid_hist)), "min_history_required": min_hist,
                          "curve_shape": "Backwardation" if spread_now > 0 else ("Contango" if spread_now < 0 else "Flat"),
                          "price_basis": pair_basis, "ma5": ma5, "ma20": ma20, "sparkline": poly})

        # Term structure from current contract prices and past-only volume roll detection.
        curve = [{"contract": s, "price": current_prices[s][0], "oi": current_prices[s][2],
                  "price_basis": current_prices[s][1]} for s in sorted(current_prices, key=lambda s: contracts[s][0])]
        term_label = "Unknown"
        if len(curve) >= 2:
            p0, p1 = curve[0]["price"], curve[1]["price"]
            term_label = "Backwardation" if p0 > p1 else ("Contango" if p0 < p1 else "Flat")
        # Volume dominance across past dates only; compare most recent past day with prior past day.
        roll = {"roll_signal": False, "from_contract": None, "to_contract": None, "basis": "past_volume_only"}
        dates_all = sorted({d for h in hist_by_sym.values() for d in h if d < trade_date.isoformat()})
        if len(dates_all) >= 2:
            def dom(dstr: str):
                vv = {s: (_fnum(hist_by_sym[s][dstr].get("volume")) or 0.0) for s in active_syms if dstr in hist_by_sym[s]}
                return max(vv, key=vv.get) if vv else None
            d_prev2, d_prev1 = dates_all[-2], dates_all[-1]
            dom1, dom2 = dom(d_prev2), dom(d_prev1)
            if dom1 and dom2 and dom1 != dom2:
                v1 = _fnum(hist_by_sym[dom2][d_prev1].get("volume")) or 0.0
                v2 = _fnum(hist_by_sym.get(dom1, {}).get(d_prev1, {}).get("volume")) or 0.0
                if v1 > v2:
                    roll = {"roll_signal": True, "from_contract": dom1, "to_contract": dom2, "basis": "past_volume_only",
                            "observed_on": d_prev1}
        # 5d and 20d moving average overlays for the front pair (precomputed polylines).
        overlay = []
        if pairs:
            h0 = pairs[0]["sparkline"]
            vals = [v for _, v in h0]
            overlay = [{"x": i, "ma5": (float(np.mean(vals[max(0, i - 4):i + 1])) if vals else None),
                        "ma20": (float(np.mean(vals[max(0, i - 19):i + 1])) if vals else None)} for i in range(len(vals))]

        # Optional separate intraday indicative estimate on top of official settle pairs during night/day sessions.
        intraday_indicative = []
        if settle_snapshot and live_info.get("open") and hasattr(router, "astock"):
            try:
                fdf = router.astock.futures_realtime(sorted(active_syms))
                lmap = {str(r.get("symbol", "")).upper(): r for r in fdf.to_dict("records")}
                lpr = {}
                for s in current_prices:
                    fr = lmap.get(s) or {}
                    b, a, l = _fnum(fr.get("bid")), _fnum(fr.get("ask")), _fnum(fr.get("last"))
                    lp = (b + a) / 2.0 if b and a and a >= b else l
                    if lp is not None:
                        lpr[s] = lp
                intraday_indicative = [{"pair": p["pair"], "indicative_spread": lpr[p["near"]] - lpr[p["far"]],
                                        "settle_spread": p["spread"], "price_basis": "indicative"}
                                       for p in pairs if p["near"] in lpr and p["far"] in lpr][:60]
            except Exception:
                intraday_indicative = []

        # Persist immutable futures bar observations consumed by this spread run for network-free replay.
        raw_history_path, raw_history_sha = None, None
        try:
            from .snapshot import write_immutable_parquet
            import pandas as pd
            all_bars = [dict(b, symbol_leg=s) for s, h in hist_by_sym.items() for b in h.values()]
            main_sym = f"{prod_u}0"
            try:
                for b in router.futures_kline(main_sym, end=None if live_prices_active else trade_date.isoformat()):
                    all_bars.append(dict(b, symbol_leg=main_sym))
            except Exception:
                pass
            raw_meta = {"product": product, "as_of": to_iso(as_of), "trade_date": trade_date.isoformat(), "row_count": len(all_bars)}
            hp, hsh = write_immutable_parquet(pd.DataFrame(all_bars), self.artifacts_dir / "raw_spread", f"{product}_{trade_date.isoformat()}", raw_meta)
            raw_history_path, raw_history_sha = str(hp), hsh
        except Exception:
            raw_history_path, raw_history_sha = None, None

        spread_state = {"schema_version": "1.0.0", "product": product, "as_of": to_iso(as_of), "trade_date": trade_date.isoformat(),
                        "raw_history_path": raw_history_path, "raw_history_sha256": raw_history_sha,
                        "intraday_indicative_estimates": intraday_indicative,
                        "pairs": sorted(pairs, key=lambda x: (x["stretch"] is False, -abs(x["z_ref"] or 0.0)))[:max_pairs],
                        "pair_count": len(pairs), "pairs_capped": pairs_capped,
                        "curve": curve, "term_label": term_label, "overlays": overlay, "roll": roll,
                        "contract_universe": ("official_futures_and_option_underlyings" if cfg_p["exch"] != "DCE" else "option_underlying_contracts_dce_fallback"),
                        "limit_locked": limit_locked,
                        "health": ("amber" if (limit_locked or not pairs or any(p["price_basis"] == "indicative" for p in pairs)) else "green"),
                        "notes": ["Z-score windows use strictly past dates before trade_date and require min_history",
                                  "Indicative prices are not exchange settlement"]}
        return spread_state


def _fnum(v: Any) -> float | None:
    try:
        f = float(v)
        return f if np.isfinite(f) else None
    except Exception:
        return None
