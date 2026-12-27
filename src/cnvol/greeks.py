from __future__ import annotations

import time
from collections import defaultdict
from typing import Any

import numpy as np

from .parallel_pool import DriverWorkerPool
from .pricing import black76_price, lr_price_scalar
from .smile import BlendedSurface, ShiftedSurface
from .util import clean_json


def price_leg(surface, F_override: float | None, K: float, T: float, r: float, is_call: bool, style: str, steps: int = 201) -> float:
    F = float(F_override if F_override is not None else surface.forward_at(T))
    iv = float(np.asarray(surface.iv(max(T, 1e-6), K)))
    return lr_price_scalar(F, K, max(T, 1e-6), r, iv, is_call, style.lower() == "american", steps)


def _compute_leg_bundle(surface: BlendedSurface, leg: dict[str, Any], r: float, cfg: dict[str, Any],
                        with_halved: bool = True) -> dict[str, float]:
    K = float(leg["strike"])
    T = float(leg["T"])
    style = leg.get("style", "american")
    is_call = str(leg["option_type"]).upper() == "C"
    scale = float(leg.get("quantity", 1.0)) * float(leg.get("multiplier", 1.0))
    ds_rel = float(cfg.get("spot_bump_rel", 0.01))
    dv = float(cfg.get("vol_bump_abs", 0.01))
    dt_days = float(cfg.get("time_bump_days", 1.0))
    dr = float(cfg.get("rate_bump_abs", 0.01))
    F0 = surface.forward_at(T)

    def compute_bumps(ds_b: float, dv_b: float) -> dict[str, float]:
        def px(spot_rel=0.0, vol_shift=0.0, dt_shift=0.0, dr_shift=0.0) -> float:
            s = ShiftedSurface(surface, parallel_vol_shift=vol_shift, spot_gap_rel=spot_rel, annual_sessions=243.0)
            t_eff = max(T - dt_shift / 365.0, 1e-5)
            return price_leg(s, None, K, t_eff, r + dr_shift, is_call, style) * scale

        p0 = px()
        pu = price_leg(ShiftedSurface(surface, spot_gap_rel=ds_b), None, K, T, r, is_call, style) * scale
        pd = price_leg(ShiftedSurface(surface, spot_gap_rel=-ds_b), None, K, T, r, is_call, style) * scale
        delta = (pu - pd) / (2.0 * F0 * ds_b)
        gamma = (pu - 2.0 * p0 + pd) / (F0 * ds_b) ** 2
        vu, vd = px(vol_shift=dv_b), px(vol_shift=-dv_b)
        vega = (vu - vd) / 2.0
        theta = (px(dt_shift=dt_days) - px(dt_shift=-dt_days)) / (2.0 * dt_days)
        rho = (px(dr_shift=dr) - px(dr_shift=-dr)) / 2.0
        out = {"pv": p0, "delta": delta, "gamma": gamma, "vega": vega, "theta": theta, "rho": rho}
        h = F0 * ds_b
        if cfg.get("experimental_second_order", True):
            vpp = px(spot_rel=ds_b, vol_shift=dv_b)
            vpm = px(spot_rel=ds_b, vol_shift=-dv_b)
            vmp = px(spot_rel=-ds_b, vol_shift=dv_b)
            vmm = px(spot_rel=-ds_b, vol_shift=-dv_b)
            out["vanna"] = (vpp - vpm - vmp + vmm) / (4.0 * h * dv_b)
            def delta_at_time(dt_s: float) -> float:
                t_eff = max(T - dt_s / 365.0, 1e-5)
                su = ShiftedSurface(surface, spot_gap_rel=ds_b)
                sd = ShiftedSurface(surface, spot_gap_rel=-ds_b)
                return (price_leg(su, None, K, t_eff, r, is_call, style) - price_leg(sd, None, K, t_eff, r, is_call, style)) * scale / (2.0 * h)
            out["charm"] = (delta_at_time(dt_days) - delta_at_time(-dt_days)) / (2.0 * dt_days)
            out["vomma"] = (vu - 2.0 * p0 + vd) / (dv_b * dv_b)
            out["second_order_status"] = "experimental"
        if cfg.get("experimental_third_order", True):
            p2u = px(spot_rel=2 * ds_b)
            p2d = px(spot_rel=-2 * ds_b)
            out["speed"] = (-p2u + 2 * pu - 2 * pd + p2d) / (2.0 * h ** 3)
            def gamma_at_v(vs):
                su = ShiftedSurface(surface, spot_gap_rel=ds_b, parallel_vol_shift=vs)
                sd = ShiftedSurface(surface, spot_gap_rel=-ds_b, parallel_vol_shift=vs)
                return (price_leg(su, None, K, T, r, is_call, style) * scale - 2 * px(vol_shift=vs)
                        + price_leg(sd, None, K, T, r, is_call, style) * scale) / (h * h)
            zoma = (gamma_at_v(dv_b) - gamma_at_v(-dv_b)) / (2.0 * dv_b)
            out.update({"speed": out["speed"], "zoma": zoma, "zomma": zoma, "third_order_status": "experimental"})
        iv_here = float(np.asarray(surface.iv(T, K)))
        bup = float(black76_price(F0 + F0 * ds_b, K, T, r, iv_here, is_call))
        bdn = float(black76_price(F0 - F0 * ds_b, K, T, r, iv_here, is_call))
        out["cross_check_delta_deviation"] = out["delta"] - ((bup - bdn) / (2 * F0 * ds_b) * scale)
        return out

    out = compute_bumps(ds_rel, dv)
    if with_halved:
        half_b = compute_bumps(ds_rel * 0.5, dv * 0.5)
        # G11: halved-bump check is information-only; experimental flags never change with convergence.
        out["halved_bump_info"] = {
            "information_only": True, "experimental_flags_unchanged": True,
            "delta_abs_change": abs(half_b["delta"] - out["delta"]),
            "gamma_abs_change": abs(half_b["gamma"] - out["gamma"]),
            "vega_abs_change": abs(half_b["vega"] - out["vega"]),
        }
    return clean_json(out)


def worker_leg_greeks_task(payload: dict[str, Any]) -> dict[str, Any]:
    surface = BlendedSurface.from_dict(payload["surface_grid"])
    leg = payload["leg"]
    g = _compute_leg_bundle(surface, leg, float(payload["r"]), payload["greeks_cfg"], with_halved=True)
    return {"kind": payload.get("kind", "leg"), "index": payload.get("index", 0), "leg": leg, "greeks": g,
            "worker_pid": __import__("os").getpid()}


class GreeksEngine:
    """Bumped-surface central finite-difference Greeks executed as parallel strike/expiry worker tasks."""

    version = "1.1.0"

    def __init__(self, greeks_cfg: dict[str, Any]) -> None:
        self.cfg = greeks_cfg

    def leg_greeks(self, surface: BlendedSurface, leg: dict[str, Any], r: float) -> dict[str, float]:
        return _compute_leg_bundle(surface, leg, r, self.cfg, with_halved=True)

    def run(self, product: str, surface_state: dict[str, Any], positions: list[dict[str, Any]],
            structure_rows: list[dict[str, Any]] | None = None, prior_greeks: dict[str, Any] | None = None,
            r: float = 0.02, as_of_iso: str | None = None, pool: DriverWorkerPool | None = None) -> dict[str, Any]:
        t_start = time.perf_counter()
        legs_cfg = []
        for leg in positions:
            if leg.get("product", product) != product:
                continue
            T = float(leg.get("T") or surface_state.get("slices", [{}])[0].get("T", 30 / 243))
            legs_cfg.append(dict(leg, T=T))

        # Reference surface bump tasks across expiries and moneyness strikes run through the same worker pool.
        ref_tasks = []
        for s in surface_state.get("slices", []):
            F = float(s["F"])
            T = float(s["T"])
            for mult_k in (0.9, 1.0, 1.1):
                K = round(F * mult_k, 6)
                ref_tasks.append({"kind": "reference", "index": len(ref_tasks), "r": r, "surface_grid": surface_state["surface_grid"],
                                  "greeks_cfg": self.cfg,
                                  "leg": {"strike": K, "T": T, "option_type": "C", "quantity": 1.0, "multiplier": 1.0, "style": "american"}})

        leg_results: list[Any] = []
        ref_results: list[Any] = []
        if pool is not None:
            leg_payloads = [{"kind": "leg", "index": i, "leg": l, "r": r, "surface_grid": surface_state["surface_grid"], "greeks_cfg": self.cfg}
                            for i, l in enumerate(legs_cfg)]
            res = pool.map(worker_leg_greeks_task, leg_payloads + ref_tasks, return_exceptions=True) if (leg_payloads or ref_tasks) else []
            for r0 in res:
                if isinstance(r0, Exception):
                    leg_results.append({"error": type(r0).__name__, "leg": None})
                elif r0["kind"] == "leg":
                    leg_results.append(r0)
                else:
                    ref_results.append(r0)
        else:
            surf = BlendedSurface.from_dict(surface_state["surface_grid"])
            for l in legs_cfg:
                leg_results.append({"kind": "leg", "leg": l, "greeks": self.leg_greeks(surf, l, r)})
            for tp in ref_tasks:
                ref_results.append({"kind": "reference", "leg": tp["leg"], "greeks": self.leg_greeks(surf, tp["leg"], r)})

        legs = []
        for i, orig in enumerate(legs_cfg):
            item = leg_results[i] if i < len(leg_results) else {"error": "missing"}
            if "greeks" in item:
                g = item["greeks"]
                legs.append({"symbol": orig.get("symbol", "CUSTOM"), "expiry": orig.get("expiry"), "T": float(orig["T"]),
                             "strike": float(orig["strike"]), "option_type": orig.get("option_type"),
                             "quantity": orig.get("quantity", 1), **g})
            else:
                legs.append({"symbol": orig.get("symbol", "BAD_LEG"), "error": str(item.get("error"))[:120]})

        keys = ["delta", "gamma", "vega", "theta", "rho", "vanna", "charm", "vomma", "speed", "zoma"]
        net = {k: float(sum(l.get(k, 0.0) or 0.0 for l in legs if "error" not in l)) for k in keys}
        ladder_map: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for l in legs:
            if "error" not in l and l.get("expiry"):
                for k in keys[:5]:
                    ladder_map[l["expiry"]][k] += float(l.get(k, 0.0))
        str_sum = {k: 0.0 for k in ("delta", "gamma", "vega", "theta", "rho")}
        for st in (structure_rows or []):
            if st.get("underlying") != product and st.get("product") != product:
                continue
            for k in str_sum:
                str_sum[k] += float(st.get(k) or 0.0)
        net_all = {k: net[k] + str_sum[k] for k in str_sum}

        surf = BlendedSurface.from_dict(surface_state["surface_grid"])
        scenarios = [("Parallel vol up 5", {"parallel_vol_shift": 0.05}), ("Parallel vol down 5", {"parallel_vol_shift": -0.05}),
                     ("Skew twist up", {"skew_twist": 1.0}), ("Skew twist down", {"skew_twist": -1.0}),
                     ("Term flatten", {"term_flatten": 0.05}), ("Spot gap up 10", {"spot_gap_rel": 0.10}),
                     ("Spot gap down 10", {"spot_gap_rel": -0.10})]
        scenario_rows = []
        for label, shock in scenarios:
            sh = ShiftedSurface(surf, annual_sessions=243.0, **shock)
            pnl = 0.0
            for orig in positions:
                if orig.get("product", product) != product or "strike" not in orig:
                    continue
                T_val = float(orig.get("T") or surface_state["slices"][0]["T"])
                K_val, c_flag = float(orig["strike"]), str(orig.get("option_type", "C")).upper() == "C"
                sty = str(orig.get("style", "american"))
                qm = float(orig.get("quantity", 1)) * float(orig.get("multiplier", 1))
                pnl += (price_leg(sh, None, K_val, T_val, r, c_flag, sty) - price_leg(surf, None, K_val, T_val, r, c_flag, sty)) * qm
            scenario_rows.append({"scenario": label, "pnl": pnl})

        attribution = {"iv_change": 0.0, "realised_vs_implied_spread": 0.0, "delta": 0.0, "path_luck": 0.0,
                       "calendar_spread_pnl": 0.0, "unexplained_residual": 0.0, "data_quality_alert": False}
        if prior_greeks and legs:
            dpv = sum(float(l.get("pv", 0.0)) - float((prior_greeks.get("leg_pv_by_symbol") or {}).get(l["symbol"], l.get("pv", 0.0))) for l in legs if "error" not in l)
            p_atm = sum(float(s.get("atm_iv", 0.0)) for s in surface_state["slices"]) / max(len(surface_state["slices"]), 1)
            div_pct = (p_atm - float(prior_greeks.get("atm_iv_avg", p_atm))) * 100.0
            attribution["iv_change"] = prior_greeks.get("vega", 0.0) * div_pct
            attribution["delta"] = prior_greeks.get("delta", 0.0) * float(prior_greeks.get("last_dF", 0.0))
            attribution["path_luck"] = 0.5 * prior_greeks.get("gamma", 0.0) * (float(prior_greeks.get("last_dF", 0.0)) ** 2) + prior_greeks.get("theta", 0.0)
            resid = dpv - sum(attribution[k] for k in ("iv_change", "realised_vs_implied_spread", "delta", "path_luck", "calendar_spread_pnl"))
            attribution["unexplained_residual"] = resid
            attribution["data_quality_alert"] = abs(resid) > max(1000.0, 0.05 * abs(dpv))

        elapsed_ms = (time.perf_counter() - t_start) * 1000.0
        devs = [abs(l["cross_check_delta_deviation"]) for l in legs if "error" not in l and l.get("cross_check_delta_deviation") is not None]
        ref_rows = [{"expiry_T": rr["leg"]["T"], "strike": rr["leg"]["strike"],
                     **{k: rr["greeks"][k] for k in ("delta", "gamma", "vega", "theta", "rho")}} for rr in ref_results]
        halved_diffs = [l["halved_bump_info"]["delta_abs_change"] for l in legs if "halved_bump_info" in l]
        halved_diffs += [rr["greeks"]["halved_bump_info"]["delta_abs_change"] for rr in ref_results if "greeks" in rr and "halved_bump_info" in rr["greeks"]]
        out = {"schema_version": "1.1.0", "product": product, "as_of": as_of_iso or surface_state.get("as_of"),
               "net": net, "structure_greeks": str_sum, "net_including_structures": net_all,
               "leg_count": len(legs), "legs": legs, "leg_pv_by_symbol": {l["symbol"]: l.get("pv") for l in legs if "symbol" in l and "pv" in l},
               "reference_surface_bumps": ref_rows,
               "parallel_bump_execution": ("process_worker_pool" if pool is not None else "local_serial"),
               "reference_bump_task_count": len(ref_tasks), "reference_bump_worker_pids": sorted({x["worker_pid"] for x in ref_results if "worker_pid" in x}),
               "halved_bump_diagnostic": {"information_only": True, "experimental_flags_unchanged": True,
                                          "max_delta_abs_change": max(halved_diffs) if halved_diffs else 0.0},
               "atm_iv_avg": sum(float(s.get("atm_iv", 0.0)) for s in surface_state["slices"]) / max(len(surface_state["slices"]), 1),
               "expiry_ladder": [{"expiry": k, **v} for k, v in sorted(ladder_map.items())],
               "scenarios": scenario_rows, "attribution": clean_json(attribution),
               "cross_check_deviation_max": max(devs) if devs else 0.0,
               "cross_check_tolerance": self.cfg.get("tolerance", 0.01), "units": {"vega": "per 1 pct vol", "theta": "per calendar day"},
               "higher_order_status": "experimental", "experimental_flags_fixed": True,
               "compute_ms": elapsed_ms}
        return clean_json(out)
