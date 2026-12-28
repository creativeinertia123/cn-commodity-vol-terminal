from __future__ import annotations

import time
from datetime import date, datetime
from itertools import combinations
from typing import Any

import numpy as np

from .calendar import series_yyyymm
from .util import ROOT, TZ_SHANGHAI, clean_json, to_iso


class SpreadDeskEngine:
    """Calendar spread analytics over full TqSdk listed futures universe; no pair cap, past-only z."""

    version = "1.1.0"

    def __init__(self, products_cfg: dict[str, dict[str, Any]], spreads_cfg: dict[str, Any], artifacts_dir=None) -> None:
        self.products = products_cfg
        self.cfg = spreads_cfg
        self.artifacts_dir = artifacts_dir or (ROOT / "artifacts")

    def run(self, product: str, as_of: datetime, snapshot: dict[str, Any], router,
            limit_locked: bool = False) -> dict[str, Any]:
        cfg_p = self.products[product]
        prod_u = product.upper()
        local_date = as_of.astimezone(TZ_SHANGHAI).date()
        meta = snapshot.get("source_meta", {})
        snap_td = meta.get("trade_date")
        settle_snapshot = meta.get("price_basis") == "settle"
        trade_date = date.fromisoformat(snap_td) if snap_td and meta.get("price_basis") == "settle" else local_date

        # Full listed TqSdk futures universe plus option underlyings (G03: no patched subset).
        contracts: dict[str, tuple[str, str]] = {}
        fut_meta_by_canon: dict[str, dict[str, Any]] = {}
        for f in meta.get("fut_contracts") or []:
            s = str(f["symbol"]).upper()
            yyyymm = str(f.get("yyyymm") or series_yyyymm(s, trade_date))
            contracts[s] = (yyyymm, s)
            fut_meta_by_canon[s] = f
        for row in snapshot.get("rows", []):
            yyyymm = series_yyyymm(str(row["underlying"]), as_of.date(), cfg_p["exch"])
            sym4 = f"{prod_u}{yyyymm[2:]}"
            contracts.setdefault(sym4, (yyyymm, sym4))

        official_rows: list[dict[str, Any]] = []
        try:
            fmap = router.official_futures_map(cfg_p["exch"], trade_date)
            for key, fr in (fmap or {}).items():
                import re
                m = re.match(rf"^{prod_u}(\d{{4}})$", key)
                if m and _fnum(fr.get("open_interest")) and _fnum(fr.get("open_interest")) > 0:
                    contracts.setdefault(key, (series_yyyymm(key, trade_date), fr["symbol"]))
            official_rows = list((fmap or {}).values())
        except Exception:
            pass

        sorted_syms = sorted(contracts, key=lambda s: (contracts[s][0], s))
        active_syms = sorted_syms  # No leg or pair cap.
        from .calendar import MarketCalendar
        cal_local = MarketCalendar()
        live_info = cal_local.active_window(as_of, cfg_p)
        live_prices_active = bool(live_info.get("open")) and not settle_snapshot
        if live_prices_active and snap_td is None:
            trade_date = date.fromisoformat(live_info["trading_day"])

        hist_len = int(self.cfg.get("history_length", 120))
        hist_by_sym: dict[str, dict[str, dict[str, Any]]] = {}
        kline_stats = None
        if hasattr(router, "futures_kline_batch"):
            from .sources import canonical_to_tq_futures
            req_items = []
            for s in active_syms:
                fm = fut_meta_by_canon.get(s) or {}
                tq_symbol = fm.get("tq_symbol")
                if not tq_symbol:
                    # exchange_http futures metadata arrives without a TqSdk symbol; map the canonical code.
                    try:
                        tq_symbol = canonical_to_tq_futures(s, self.products)[0]
                    except Exception:
                        tq_symbol = s
                req_items.append({"key": s, "tq_symbol": tq_symbol,
                                  "data_length": max(hist_len + 8, 130),
                                  "max_date": None if live_prices_active else trade_date.isoformat()})
            try:
                bars_map, kline_stats = router.futures_kline_batch(req_items, chunk_size=4)
                for s in active_syms:
                    hist_by_sym[s] = {b["date"]: b for b in bars_map.get(s, []) if b["date"] <= trade_date.isoformat()}
            except Exception:
                hist_by_sym = {}
        if not hist_by_sym or all(not v for v in hist_by_sym.values()):
            # Bounded fallback: a contended worker pool must not turn one missing batch into minutes of wait.
            fallback_deadline = time.perf_counter() + 45.0
            for s in active_syms:
                if time.perf_counter() >= fallback_deadline:
                    hist_by_sym.setdefault(s, {})
                    continue
                try:
                    bars = router.futures_kline(s, end=None if live_prices_active else trade_date.isoformat())
                    hist_by_sym[s] = {b["date"]: b for b in bars if b["date"] <= trade_date.isoformat()}
                except Exception:
                    hist_by_sym[s] = {}

        current_prices: dict[str, tuple[float, str, float | None]] = {}
        for s in active_syms:
            fm = fut_meta_by_canon.get(s)
            if fm and fm.get("settlement_flag") and _fnum(fm.get("settle")) is not None:
                current_prices[s] = (_fnum(fm["settle"]), "settle", _fnum(fm.get("open_interest")))
                continue
            if live_prices_active and fm and _fnum(fm.get("last_price")) is not None:
                # Non-settlement flag uses last price as settlement value with settlement_flag=False.
                current_prices[s] = (_fnum(fm["last_price"]), "last_as_settlement", _fnum(fm.get("open_interest")))
                continue
            if fm and not live_prices_active and _fnum(fm.get("last_price")) is not None and s not in current_prices:
                # Only use quote last fallback when kline does not supply a completed bar at trade_date.
                h0 = hist_by_sym.get(s, {})
                if trade_date.isoformat() not in h0:
                    current_prices[s] = (_fnum(fm["last_price"]), "last_as_settlement", _fnum(fm.get("open_interest")))
                    continue
            fr = next((x for x in official_rows if str(x.get("symbol", "")).upper() in (s, contracts[s][1])), None)
            if fr and _fnum(fr.get("settle")) is not None:
                current_prices[s] = (_fnum(fr["settle"]), "settle", _fnum(fr.get("open_interest")))
                continue
            h = hist_by_sym.get(s, {})
            latest_date = max(h.keys()) if h else None
            if latest_date:
                b = h[latest_date]
                p = _fnum(b.get("settle")) or _fnum(b.get("close"))
                basis = "settle" if _fnum(b.get("settle")) is not None and latest_date == trade_date.isoformat() else "last_as_settlement"
                if p is not None:
                    current_prices[s] = (p, basis, _fnum(b.get("open_interest")))

        pairs = []
        raw_pairs = list(combinations(sorted(current_prices, key=lambda s: (contracts[s][0], s)), 2))
        max_pairs = self.cfg.get("max_pairs_per_product")  # None means no cap.
        pairs_capped = False
        chosen_pairs = raw_pairs
        if max_pairs and int(max_pairs) > 0 and len(raw_pairs) > int(max_pairs):
            # Retained only when an explicit override config requests it; default config sets null.
            chosen_pairs = raw_pairs[:int(max_pairs)]
            pairs_capped = True

        min_hist = int(self.cfg.get("min_history", 60))
        for near, far in chosen_pairs:
            hn, hf = hist_by_sym.get(near, {}), hist_by_sym.get(far, {})
            past_dates = sorted(d for d in set(hn) & set(hf) if d < trade_date.isoformat())[-hist_len:]
            def _leg_settle_or_last(rec: dict[str, Any]) -> float:
                val = _fnum(rec.get("settle")) if rec.get("settlement_flag") else None
                if val is None:
                    val = _fnum(rec.get("close")) if rec.get("close") is not None else _fnum(rec.get("settle"))
                return float(val) if val is not None else float("nan")
            p_sp = np.array([_leg_settle_or_last(hn[d]) - _leg_settle_or_last(hf[d]) for d in past_dates], dtype=float)
            valid_hist = p_sp[np.isfinite(p_sp)]
            cp_n, basis_n, oi_n = current_prices[near]
            cp_f, basis_f, oi_f = current_prices[far]
            spread_now = cp_n - cp_f
            z_scores = {}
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
            pair_basis = "settle" if (basis_n == basis_f == "settle") else "last_as_settlement"
            ma5 = float(np.mean(valid_hist[-5:])) if len(valid_hist) >= 5 else None
            ma20 = float(np.mean(valid_hist[-20:])) if len(valid_hist) >= 20 else None
            poly = [[i, round(float(v), 4)] for i, v in enumerate(valid_hist[-60:].tolist())]
            pairs.append({"pair": f"{near}-{far}", "near": near, "far": far, "near_yyyymm": contracts[near][0], "far_yyyymm": contracts[far][0],
                          "near_price": cp_n, "far_price": cp_f, "spread": spread_now, "delta_d": delta_d,
                          "oi_near": oi_n, "oi_far": oi_f, "z_scores": z_scores, "z_ref": z_ref,
                          "stretch": stretch_flag, "z_invalidated_reason": ("limit_locked_or_insufficient_history" if z_ref is None else None),
                          "history_obs": int(len(valid_hist)), "history_length_target": hist_len, "min_history_required": min_hist,
                          "settlement_flag": pair_basis == "settle",
                          "curve_shape": "Backwardation" if spread_now > 0 else ("Contango" if spread_now < 0 else "Flat"),
                          "price_basis": pair_basis, "ma5": ma5, "ma20": ma20, "sparkline": poly})

        curve = [{"contract": s, "price": current_prices[s][0], "oi": current_prices[s][2],
                  "price_basis": current_prices[s][1]} for s in sorted(current_prices, key=lambda s: (contracts[s][0], s))]
        term_label = "Unknown"
        if len(curve) >= 2:
            p0, p1 = curve[0]["price"], curve[1]["price"]
            term_label = "Backwardation" if p0 > p1 else ("Contango" if p0 < p1 else "Flat")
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
                    roll = {"roll_signal": True, "from_contract": dom1, "to_contract": dom2, "basis": "past_volume_only", "observed_on": d_prev1}

        overlay = []
        if pairs:
            vals = [v for _, v in pairs[0]["sparkline"]]
            overlay = [{"x": i, "ma5": (float(np.mean(vals[max(0, i - 4):i + 1])) if vals else None),
                        "ma20": (float(np.mean(vals[max(0, i - 19):i + 1])) if vals else None)} for i in range(len(vals))]

        intraday_indicative = []
        if settle_snapshot and live_info.get("open"):
            mid_map = {}
            for s, fm in fut_meta_by_canon.items():
                b, a = _fnum(fm.get("bid")), _fnum(fm.get("ask"))
                if b and a and a >= b:
                    mid_map[s] = 0.5 * (b + a)
            intraday_indicative = [{"pair": p["pair"], "indicative_spread": mid_map[p["near"]] - mid_map[p["far"]],
                                    "settle_spread": p["spread"], "price_basis": "mid_indicative"}
                                   for p in pairs[:200] if p["near"] in mid_map and p["far"] in mid_map]

        raw_history_path, raw_history_sha = None, None
        try:
            from .snapshot import write_immutable_parquet
            import pandas as pd
            all_bars = [dict(b, symbol_leg=s) for s, h in hist_by_sym.items() for b in h.values()]
            main_sym = f"{prod_u}0"
            try:
                main_bars = router.futures_kline(main_sym, end=None if live_prices_active else trade_date.isoformat())
                for b in main_bars:
                    all_bars.append(dict(b, symbol_leg=main_sym))
            except Exception:
                main_bars = []
            raw_meta = {"product": product, "as_of": to_iso(as_of), "trade_date": trade_date.isoformat(),
                        "row_count": len(all_bars), "vendor": "TqSdk", "non_settlement_rule": "last_price_as_settlement"}
            hp, hsh = write_immutable_parquet(__import__("pandas").DataFrame(all_bars), self.artifacts_dir / "raw_spread",
                                              f"{product}_{trade_date.isoformat()}", raw_meta)
            raw_history_path, raw_history_sha = str(hp), hsh
        except Exception:
            pass

        health = "amber" if (limit_locked or not pairs or any(p["price_basis"] != "settle" for p in pairs)) else "green"
        spread_state = {"schema_version": "1.1.0", "product": product, "as_of": to_iso(as_of), "trade_date": trade_date.isoformat(),
                        "raw_history_path": raw_history_path, "raw_history_sha256": raw_history_sha,
                        "intraday_indicative_estimates": intraday_indicative,
                        "pairs": sorted(pairs, key=lambda x: (x["stretch"] is False, -abs(x["z_ref"] or 0.0))),
                        "pair_count": len(pairs), "pairs_capped": pairs_capped, "pair_cap_rule": "none",
                        "curve": curve, "term_label": term_label, "overlays": overlay, "roll": roll,
                        "kline_pool_stats": kline_stats,
                        "contract_universe": "tqsdk_full_listed_futures_universe",
                        "limit_locked": limit_locked, "health": health,
                        "notes": ["Z-score windows use strictly past dates before trade_date and require min_history per window",
                                  "Pairs without settlement flag use last price as settlement and carry settlement_flag=False",
                                  "Short pairs run on available history with history_obs recorded"]}
        return clean_json(spread_state)


def _fnum(v: Any) -> float | None:
    try:
        f = float(v)
        return f if np.isfinite(f) else None
    except Exception:
        return None
