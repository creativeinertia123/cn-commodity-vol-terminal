from __future__ import annotations

import math
import time
from collections import Counter, defaultdict
from typing import Any

import numpy as np

from .pricing import black76_vega, invert_tree_iv, lr_price_grid, lr_price_scalar
from .smile import (BlendedSurface, VOLLIB_MODELS, _sabr_fit, _svi_fit, chain_fingerprint,
                    eval_model_slice, fit_vollib_smile)
from .volmodels import NUMERIC_MODELS, fit_heston_smile, fit_numeric_smile
from .util import ROOT, clean_json, load_json, sha256_json


class CalibrationEngine:
    """Stateless chain IV inversion, hybrid SABR/SVI calibration and incremental fit."""

    version = "1.0.0"

    def __init__(self, products_cfg: dict[str, dict[str, Any]], budgets: dict[str, Any] | None = None,
                 research_contract: dict[str, Any] | None = None) -> None:
        self.products = products_cfg
        self.budgets = load_json(budgets) if isinstance(budgets, str) else (budgets or load_json(ROOT / "config/budgets.json"))
        self.contract = research_contract or load_json(ROOT / "config/research_contract.json")

    MODELS = ("AUTO", "SABR", "SVI", "BLACK", "BLACK_SCHOLES", "BLACK_SCHOLES_MERTON",
              "HESTON", "PDE", "FOURIER", "BINOMIAL")

    def run(self, product: str, snapshot: dict[str, Any], as_of_iso: str, prior_state: dict[str, Any] | None = None,
            r: float = 0.02, budgets: dict[str, Any] | None = None, model_choice: str = "AUTO") -> dict[str, Any]:
        budgets = budgets or self.budgets
        choice = str(model_choice or "AUTO").upper()
        if choice not in self.MODELS:
            choice = "AUTO"
        cfg = self.products[product]
        t_start = time.perf_counter()
        rows = list(snapshot.get("rows", []))
        if not rows:
            raise RuntimeError(f"Empty cleaned chain for {product}; prior state preserved by caller")
        if any(bool(x.get("limit_locked")) for x in rows):
            if prior_state and prior_state.get("surface_grid"):
                frozen = dict(prior_state)
                frozen["limit_locked"] = True
                frozen["as_of"] = as_of_iso
                frozen["health"] = "amber"
                frozen["health_note"] = "Limit-locked chain: calibration frozen on last good surface"
                return frozen
            raise RuntimeError("LIMIT_LOCKED_CHAIN_NO_PRIOR_SURFACE")

        annual = float(cfg["session_window"].get("annual_sessions", 243))
        groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for row in rows:
            groups[(row["series_key"], row["expiry"])].append(row)
        prior_slices = {s["series_key"]: s for s in (prior_state or {}).get("slices", [])}
        slices_out = []
        total_inversion_summary = Counter()
        iv_reason_counts: Counter = Counter()
        model_iv_by_symbol: dict[str, float] = {}

        # Sort slices by expiry/T.
        ordered_keys = sorted(groups.keys(), key=lambda k: groups[k][0]["T"])
        for skey, exp_iso in ordered_keys:
            grows = groups[(skey, exp_iso)]
            # Deduplicate strike if multiple series labels map to same strike: prefer higher OI and mid quote.
            by_strike: dict[float, dict[str, Any]] = {}
            for row in grows:
                st = float(row["strike"])
                if st not in by_strike or (row.get("open_interest") or 0) > (by_strike[st].get("open_interest") or 0):
                    by_strike[st] = row
            crows = [by_strike[k] for k in sorted(by_strike)]
            F = float(np.median([x["underlying_price"] for x in crows]))
            T = float(np.median([x["T"] for x in crows]))
            K = np.array([x["strike"] for x in crows], dtype=float)
            P = np.array([x["price"] for x in crows], dtype=float)
            C = np.array([x["option_type"] == "C" for x in crows], dtype=bool)
            style = crows[0].get("style", cfg["style"])
            iv, reasons, inv_sum = invert_tree_iv(P, F, K, T, r, C, style, budgets)
            for k, v in inv_sum.items():
                if isinstance(v, (int, float)) and k.startswith("n_"):
                    total_inversion_summary[k] += int(v)
            for code, cnt in Counter(reasons).items():
                iv_reason_counts[code] += int(cnt)
            for row, ivv in zip(crows, iv):
                if np.isfinite(ivv):
                    model_iv_by_symbol[row["symbol"]] = float(ivv)
            valid = np.isfinite(iv) & (iv > 0.005) & (iv < 3.0)
            Kv, ivv, rowsv = K[valid], iv[valid], [crows[i] for i in range(len(crows)) if valid[i]]
            from datetime import date as _date
            tenor_days = float((_date.fromisoformat(exp_iso) - __import__("cnvol.util", fromlist=["parse_ts"]).parse_ts(as_of_iso).date()).days)
            strikes_n = len(Kv)
            auto_sabr = (tenor_days < float(cfg.get("sabr_max_tenor", 55))) or (strikes_n < int(cfg.get("svi_min_strikes", 8)))
            force_sabr = (choice == "SABR") or (choice == "AUTO" and auto_sabr)
            fp = chain_fingerprint(Kv, np.array([x["price"] for x in rowsv]), F, float(budgets.get("incremental_price_tol_rel", 0.002))) if strikes_n >= 2 else "empty"
            prior = prior_slices.get(skey)
            max_age = int(budgets.get("max_slice_age_cycles", 6))
            fit_ms = 0.0
            same_choice = (prior or {}).get("model_choice", "AUTO") == choice
            if prior and same_choice and prior.get("fingerprint") == fp and strikes_n >= 2 and int(prior.get("staleness_cycles", 0)) + 1 < max_age:
                model = prior["model"]
                params = dict(prior["params"])
                fit_ms = float(prior.get("last_fit_ms", 0.0))
                staleness = int(prior.get("staleness_cycles", 0)) + 1
                refit = False
                rmse = prior.get("rmse_vol")
                extra = {k: v for k, v in prior.items() if k in ("butterfly_min_g", "restart_count", "carry_reason")}
            else:
                refit = True
                staleness = 0
                if strikes_n < 3:
                    # Too few valid roots for multi-parameter fit: constant ATM IV slice labelled approximation.
                    atm_iv = float(ivv[0]) if len(ivv) else float(np.nanmedian(iv)) if np.any(np.isfinite(iv)) else 0.25
                    model = "SABR"
                    params = {"alpha": atm_iv * F ** 0.5, "beta": 0.5, "rho": 0.0, "nu": 0.05, "flat_fallback": True}
                    rmse = None
                    extra = {"carry_reason": "INSUFFICIENT_STRIKES_FLAT_SLICE"}
                    fit_ms = 0.0
                elif choice in VOLLIB_MODELS or choice in NUMERIC_MODELS or choice == "HESTON":
                    vols_w = np.array([max(1.0, float(x.get("volume") or 1.0)) for x in rowsv])
                    vega_w = black76_vega(np.full(strikes_n, F), Kv, np.full(strikes_n, T), r, ivv)
                    weights = np.maximum(vega_w, 1e-6) * np.sqrt(vols_w)
                    t0 = time.perf_counter()
                    model = choice
                    fallback_reason = None
                    try:
                        if choice == "HESTON":
                            sfit = fit_heston_smile(F, T, r, Kv, ivv, weights,
                                                    prior if prior and prior.get("model") == "HESTON" else None,
                                                    restart_cap=int(budgets.get("restart_cap", 3)))
                            params = dict(sfit["params"], r=float(r))
                            rmse = sfit["rmse_vol"]
                            extra = {"heston_params": clean_json(sfit["params"])}
                        elif choice in NUMERIC_MODELS:
                            sfit = fit_numeric_smile(choice, F, T, Kv, P[valid], C[valid], weights, r)
                            params = sfit["params"]
                            rmse = sfit["rmse_vol"]
                            extra = {"numeric_model": params["numeric_model"]}
                        else:
                            sfit = fit_vollib_smile(model, F, T, Kv, P[valid], C[valid], weights, r)
                            params = sfit["params"]
                            rmse = sfit["rmse_vol"]
                            extra = {"vollib_model": params["vollib_model"]}
                    except Exception as exc:
                        fallback_reason = f"{type(exc).__name__}: {str(exc)[:140]}"
                        sfit = _sabr_fit(F, T, Kv, ivv, weights, prior if prior and prior.get("model") == "SABR" else None, budgets, cfg.get("sabr_max_tenor", 55))
                        model = "SABR"
                        params = {k: v for k, v in sfit.items() if k not in ("model", "rmse_vol")}
                        rmse = sfit["rmse_vol"]
                        extra = {"carry_reason": fallback_reason or f"{choice}_FALLBACK_SABR"}
                    fit_ms = (time.perf_counter() - t0) * 1000.0
                else:
                    vols_w = np.array([max(1.0, float(x.get("volume") or 1.0)) for x in rowsv])
                    vega_w = black76_vega(np.full(strikes_n, F), Kv, np.full(strikes_n, T), r, ivv)
                    weights = np.maximum(vega_w, 1e-6) * np.sqrt(vols_w)
                    t0 = time.perf_counter()
                    model = "SABR" if force_sabr else "SVI"
                    fallback_reason = None
                    try:
                        if model == "SABR":
                            sfit = _sabr_fit(F, T, Kv, ivv, weights, prior, budgets, cfg.get("sabr_max_tenor", 55))
                            params = {k: v for k, v in sfit.items() if k not in ("model", "rmse_vol")}
                            rmse = sfit["rmse_vol"]
                            extra = {}
                        else:
                            sfit = _svi_fit(F, T, Kv, ivv, weights, prior, budgets)
                            params = {"params": sfit["params"]}
                            rmse = sfit["rmse_vol"]
                            extra = {"butterfly_min_g": sfit["butterfly_min_g"], "restart_count": sfit["restart_count"]}
                    except Exception as exc:
                        fallback_reason = f"{type(exc).__name__}: {str(exc)[:140]}"
                        sfit = _sabr_fit(F, T, Kv, ivv, weights, prior if prior and prior.get("model") == "SABR" else None, budgets, cfg.get("sabr_max_tenor", 55))
                        model = "SABR"
                        params = {k: v for k, v in sfit.items() if k not in ("model", "rmse_vol")}
                        rmse = sfit["rmse_vol"]
                        extra = {"carry_reason": fallback_reason or "SVI_FAILED_FALLBACK_SABR"}
                    fit_ms = (time.perf_counter() - t0) * 1000.0
                    if model == "SVI":
                        extra["butterfly_min_g"] = sfit.get("butterfly_min_g")
            strike_min, strike_max = (float(np.min(Kv)), float(np.max(Kv))) if strikes_n else (F * 0.8, F * 1.2)
            # Forward ATM log-moneyness skew estimate at +/-10% strikes.
            m_left = float(eval_model_slice(model, params, F, T, np.array([F * 0.9]))[0])
            m_mid = float(eval_model_slice(model, params, F, T, np.array([F]))[0])
            m_right = float(eval_model_slice(model, params, F, T, np.array([F * 1.1]))[0])
            skew = (m_right - m_left) * 100.0
            s_out = {"series_key": skey, "expiry": exp_iso, "T": T, "tenor_days": tenor_days, "F": F,
                     "model": model, "params": clean_json(params), "n_strikes": strikes_n,
                     "rmse_vol": rmse, "atm_iv": m_mid, "skew_10pct_vol_points": skew,
                     "strike_min": strike_min, "strike_max": strike_max, "fingerprint": fp,
                     "staleness_cycles": staleness, "refit": refit, "fit_ms": fit_ms, "model_choice": choice,
                     **clean_json(extra)}
            slices_out.append(s_out)

        if not slices_out:
            raise RuntimeError(f"No calibratable slices for {product}")
        slices_out.sort(key=lambda s: s["T"])
        sv_slices = [s for s in slices_out if s["model"] == "SVI"]
        seam_tenor = float(sv_slices[0]["tenor_days"]) if sv_slices else None
        blended = BlendedSurface(slices_out, float(slices_out[0]["F"]), seam_tenor)

        # Constant-maturity 30/60/90 calendar-day ATM IV mapped through remaining exchange sessions.
        from datetime import timedelta as _timedelta
        from .calendar import MarketCalendar
        _asof_date = __import__("cnvol.util", fromlist=["parse_ts"]).parse_ts(as_of_iso).date()
        _mc = MarketCalendar()
        atm_tenors = {}
        for d in (30, 60, 90):
            target_d = _asof_date + _timedelta(days=d)
            sess = len(_mc.trading_days_between(_asof_date, target_d, cfg["exch"]))
            td = max(sess / annual, 1e-6)
            atm_tenors[str(d)] = float(blended.iv(td, blended.forward_at(td)))
        # Precomputed chart polylines and heatmap cells; desktop only draws.
        polylines = []
        heat_rows = []
        moneyness_grid = np.linspace(0.75, 1.25, 21)
        heat_matrix = []
        for s in slices_out:
            Ks = np.linspace(s["strike_min"], s["strike_max"], 35)
            iv_curve = blended.iv(s["T"], Ks)
            polylines.append({"expiry": s["expiry"], "model": s["model"],
                              "points": [[round(float(k), 4), round(float(v), 6)] for k, v in zip(Ks, iv_curve)]})
            Km = blended.forward_at(s["T"]) * moneyness_grid
            hiv = blended.iv(s["T"], Km)
            heat_rows.append({"expiry": s["expiry"], "label": s["expiry"], "values": [round(float(x), 6) for x in hiv]})
            heat_matrix.append([float(x) for x in hiv])
        hm = np.asarray(heat_matrix)
        hmin, hmax = float(np.min(hm)), float(np.max(hm))
        heat_cells = []
        for i in range(hm.shape[0]):
            for j in range(hm.shape[1]):
                normv = (float(hm[i, j]) - hmin) / max(hmax - hmin, 1e-8)
                heat_cells.append([i, j, float(hm[i, j]), normv])

        fit_total_ms = (time.perf_counter() - t_start) * 1000.0
        over_fit_budget = any(s["fit_ms"] > float(budgets.get("fit_budget_ms", 15000)) for s in slices_out) or fit_total_ms > float(budgets.get("fit_budget_ms", 15000))
        surface_state = {"schema_version": "1.0.0", "product": product, "as_of": as_of_iso, "budgets": clean_json(budgets),
                         "r": r, "annual_sessions": annual, "slices": slices_out,
                         "model_badges": [{"expiry": s["expiry"], "tenor_days": round(s["tenor_days"], 2), "model": s["model"]} for s in slices_out],
                         "seam_location": ({"tenor_days": seam_tenor, "left_model": "SABR", "right_model": "SVI"} if seam_tenor is not None else "none"),
                         "seam_tenor_days": seam_tenor, "surface_grid": blended.to_dict(), "model_choice": choice,
                         "atm_tenors": atm_tenors, "chart": {"polylines": polylines, "heatmap_rows": heat_rows,
                                                             "heatmap_columns": [round(float(x), 2) for x in moneyness_grid],
                                                             "heatmap_cells": heat_cells},
                         "inversion_summary": dict(total_inversion_summary), "iv_reason_counts": dict(iv_reason_counts),
                         "total_fit_and_grid_ms": fit_total_ms, "fit_budget_ms": budgets.get("fit_budget_ms"),
                         "fit_budget_exceeded": over_fit_budget, "calendar_repair_max": blended.calendar_repair_max,
                         "uncertainty": {"note": "Fit uncertainty rises on sparse OTM wings, indicative mid quotes and slices with high RMSE or stale carried parameters",
                                         "max_slice_rmse_vol": max((s["rmse_vol"] or 0.0) for s in slices_out)},
                         "model_version": "1.0.0"}
        validation = validate_against_exchange(product, snapshot, surface_state, model_iv_by_symbol, r, blended, self.contract)
        surface_state["exchange_validation"] = validation
        surface_state["contract_iv"] = [
            {"symbol": row["symbol"], "series_key": row["series_key"], "iv_ours": model_iv_by_symbol.get(row["symbol"]),
             "iv_official": row.get("iv_official"), "price": row.get("price"), "settlement_flag": bool(row.get("settlement_flag"))}
            for row in snapshot.get("rows", [])
        ]
        return surface_state


def model_delta(F: float, K: float, T: float, r: float, is_call: bool, iv: float, style: str) -> float:
    bump = max(F * 0.005, 1e-4)
    am = style.lower() == "american"
    pu = lr_price_scalar(F + bump, K, T, r, iv, is_call, am, 201)
    pd = lr_price_scalar(F - bump, K, T, r, iv, is_call, am, 201)
    return (pu - pd) / (2.0 * bump)


def validate_against_exchange(product: str, snapshot: dict[str, Any], surface: dict[str, Any],
                              model_iv_by_symbol: dict[str, float], r: float, blended: BlendedSurface,
                              contract: dict[str, Any]) -> dict[str, Any]:
    cfg_rows = snapshot.get("rows", [])
    limits = contract["risk_limits"]
    iv_diffs = []
    contract_iv_diffs = []
    delta_diffs = []
    repricing_rel_errs = []
    matched_iv = 0
    matched_delta = 0
    iv_ours_n = 0
    exch = cfg_rows[0].get("exchange") if cfg_rows else ""
    for s in surface["slices"]:
        srows = [x for x in cfg_rows if x["series_key"] == s["series_key"] and x.get("series_iv_pct") is not None]
        if srows and exch in ("SHFE", "INE"):
            vals = [float(x["series_iv_pct"]) for x in srows]
            siv = float(np.median(vals))
            diff = abs(s["atm_iv"] * 100.0 - siv)
            iv_diffs.append(diff)
            matched_iv += 1
    for row in cfg_rows:
        miv = model_iv_by_symbol.get(row["symbol"]) or row.get("iv_ours")
        if miv is not None and np.isfinite(miv):
            iv_ours_n += 1
        eiv = row.get("iv_official") if row.get("iv_official") is not None else row.get("iv_exchange_pct")
        if miv is not None and eiv is not None and row.get("series_iv_pct") is None:
            contract_iv_diffs.append(abs(miv * 100.0 - float(eiv)))
        if miv is not None:
            # Validate our IV by repricing on the same tree at the settlement/last-settlement input price.
            try:
                rp = lr_price_scalar(float(row["underlying_price"]), float(row["strike"]), float(row["T"]), r, float(miv),
                                     row["option_type"] == "C", row.get("style", "american").lower() == "american", 201)
                repricing_rel_errs.append(abs(rp - float(row["price"])) / max(abs(float(row["price"])), 1e-9))
            except Exception:
                pass
        if miv is not None and row.get("delta_exchange") is not None:
            md = model_delta(float(row["underlying_price"]), float(row["strike"]), float(row["T"]), r,
                             row["option_type"] == "C", miv, row.get("style", "american"))
            delta_diffs.append(abs(md - float(row["delta_exchange"])))
            matched_delta += 1
    use_iv_diffs = iv_diffs if iv_diffs else contract_iv_diffs
    iv_mad = float(np.mean(use_iv_diffs)) if use_iv_diffs else None
    delta_mad = float(np.mean(delta_diffs)) if delta_diffs else None
    iv_tol = float(limits["max_exchange_iv_mad_vol_points"])
    d_tol = float(limits["max_exchange_delta_mad"])
    median_reprice_err = float(np.median(repricing_rel_errs)) if repricing_rel_errs else None
    repricing_passed = median_reprice_err is not None and median_reprice_err <= 1e-3
    iv_official_absent = (matched_iv == 0 and len(contract_iv_diffs) == 0)
    if not iv_official_absent:
        status = "pass" if ((iv_mad is not None and iv_mad <= iv_tol) and (delta_mad is None or delta_mad <= d_tol)) else "over_tolerance"
        basis = "series_atm_iv_vs_series_iv" if iv_diffs else "contract_iv_vs_contract_iv"
    else:
        # G04: official IV omitted -> own LR IV stands and is validated by repricing and delta comparison.
        delta_ok = (delta_mad is not None and matched_delta >= 5 and delta_mad <= d_tol)
        if repricing_passed and iv_ours_n >= 5 and delta_ok:
            status = "own_iv_validated"
        elif iv_ours_n == 0:
            status = "source_unavailable"
        elif repricing_passed and matched_delta == 0:
            status = "own_iv_reprice_only_delta_ref_unavailable"
        else:
            status = "over_tolerance"
        basis = "iv_ours_lr_repricing_and_tqsdk_delta_validation"
    passed = status in ("pass", "own_iv_validated")
    return {"basis": basis, "exchange": exch, "iv_mad_vol_points": iv_mad, "iv_mad_tolerance": iv_tol,
            "n_iv_compared": matched_iv if iv_diffs else len(contract_iv_diffs),
            "contract_level_iv_mad_diagnostic": float(np.mean(contract_iv_diffs)) if contract_iv_diffs else None,
            "delta_mad": delta_mad, "delta_mad_tolerance": d_tol, "n_delta_compared": matched_delta,
            "iv_ours_count": iv_ours_n, "median_repricing_rel_error": median_reprice_err,
            "repricing_passed": repricing_passed, "iv_official_null_count": sum(1 for r0 in cfg_rows if r0.get("iv_official") is None),
            "passed": passed, "status": status}
