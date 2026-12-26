from __future__ import annotations

from collections import defaultdict
from typing import Any

import numpy as np

from .pricing import black76_price, lr_price_scalar
from .smile import BlendedSurface, ShiftedSurface
from .util import clean_json, to_iso


def price_leg(surface, F_override: float | None, K: float, T: float, r: float, is_call: bool, style: str, steps: int = 201) -> float:
    F = float(F_override if F_override is not None else surface.forward_at(T))
    iv = float(np.asarray(surface.iv(max(T, 1e-6), K)))
    return lr_price_scalar(F, K, max(T, 1e-6), r, iv, is_call, style.lower() == "american", steps)


class GreeksEngine:
    """Bumped-surface central finite-difference greeks and scenario repricing of our own fitted surface."""

    version = "1.0.0"

    def __init__(self, greeks_cfg: dict[str, Any]) -> None:
        self.cfg = greeks_cfg

    def leg_greeks(self, surface: BlendedSurface, leg: dict[str, Any], r: float) -> dict[str, float]:
        K = float(leg["strike"])
        T = float(leg["T"])
        style = leg.get("style", "american")
        is_call = str(leg["option_type"]).upper() == "C"
        qty = float(leg.get("quantity", 1.0))
        mult = float(leg.get("multiplier", 1.0))
        scale = qty * mult
        ds_rel = float(self.cfg.get("spot_bump_rel", 0.01))
        dv = float(self.cfg.get("vol_bump_abs", 0.01))
        dt_days = float(self.cfg.get("time_bump_days", 1.0))
        dr = float(self.cfg.get("rate_bump_abs", 0.01))

        def px(spot_rel=0.0, vol_shift=0.0, dt_shift=0.0, dr_shift=0.0) -> float:
            s = ShiftedSurface(surface, parallel_vol_shift=vol_shift, spot_gap_rel=spot_rel, annual_sessions=243.0)
            t_eff = max(T - dt_shift / 365.0, 1e-5)
            return price_leg(s, None, K, t_eff, r + dr_shift, is_call, style) * scale

        p0 = px()
        ds = ds_rel  # fraction of forward
        # Underlying spot price derivative uses forward shift proportional to F0.
        F0 = surface.forward_at(T)
        s_up = ShiftedSurface(surface, spot_gap_rel=ds_rel)
        s_dn = ShiftedSurface(surface, spot_gap_rel=-ds_rel)
        pu, pd = price_leg(s_up, None, K, T, r, is_call, style) * scale, price_leg(s_dn, None, K, T, r, is_call, style) * scale
        delta = (pu - pd) / (2.0 * F0 * ds_rel)
        gamma = (pu - 2.0 * p0 + pd) / (F0 * ds_rel) ** 2
        vu, vd = px(vol_shift=dv), px(vol_shift=-dv)
        vega = (vu - vd) / 2.0  # per 1 vol point (0.01 absolute IV)
        # Theta per calendar day: dV/dt_calendar, negative when long option loses value as days pass.
        theta = (px(dt_shift=dt_days) - px(dt_shift=-dt_days)) / (2.0 * dt_days)
        rho = (px(dr_shift=dr) - px(dr_shift=-dr)) / 2.0  # per 1% rate shift
        out = {"pv": p0, "delta": delta, "gamma": gamma, "vega": vega, "theta": theta, "rho": rho}
        if self.cfg.get("experimental_second_order", True):
            vpp = px(spot_rel=ds_rel, vol_shift=dv)
            vpm = px(spot_rel=ds_rel, vol_shift=-dv)
            vmp = px(spot_rel=-ds_rel, vol_shift=dv)
            vmm = px(spot_rel=-ds_rel, vol_shift=-dv)
            vanna = (vpp - vpm - vmp + vmm) / (4.0 * (F0 * ds_rel) * dv)
            def delta_at_time(dt_s: float) -> float:
                t_eff = max(T - dt_s / 365.0, 1e-5)
                su = ShiftedSurface(surface, spot_gap_rel=ds_rel)
                sd = ShiftedSurface(surface, spot_gap_rel=-ds_rel)
                return (price_leg(su, None, K, t_eff, r, is_call, style) - price_leg(sd, None, K, t_eff, r, is_call, style)) * scale / (2.0 * F0 * ds_rel)
            charm = (delta_at_time(dt_days) - delta_at_time(-dt_days)) / (2.0 * dt_days)
            vomma = (vu - 2.0 * p0 + vd) / (dv * dv)
            out.update({"vanna": vanna, "charm": charm, "vomma": vomma, "second_order_status": "experimental"})
        if self.cfg.get("experimental_third_order", True):
            # dGamma/dF (speed) and dGamma/dsigma (zomma/zoma requested name retained as alias).
            p2u = px(spot_rel=2 * ds_rel)
            p2d = px(spot_rel=-2 * ds_rel)
            h = F0 * ds_rel
            speed = (-p2u + 2 * pu - 2 * pd + p2d) / (2.0 * h ** 3)
            # Gamma at vol +/- bump for cross derivative.
            gu = None
            def gamma_at_v(vs):
                su = ShiftedSurface(surface, spot_gap_rel=ds_rel, parallel_vol_shift=vs)
                sd = ShiftedSurface(surface, spot_gap_rel=-ds_rel, parallel_vol_shift=vs)
                return (price_leg(su, None, K, T, r, is_call, style) * scale - 2 * px(vol_shift=vs)
                        + price_leg(sd, None, K, T, r, is_call, style) * scale) / (h * h)
            zoma = (gamma_at_v(dv) - gamma_at_v(-dv)) / (2.0 * dv)
            out.update({"speed": speed, "zoma": zoma, "zomma": zoma, "third_order_status": "experimental"})
        # Diagnostic cross-check only: Black-76 analytic delta on same surface IV, never used as desk value.
        iv_here = float(np.asarray(surface.iv(T, K)))
        bup = float(black76_price(F0 + F0 * ds_rel, K, T, r, iv_here, is_call))
        bdn = float(black76_price(F0 - F0 * ds_rel, K, T, r, iv_here, is_call))
        b_delta = (bup - bdn) / (2 * F0 * ds_rel) * scale
        out["cross_check_delta_deviation"] = delta - b_delta
        return clean_json(out)

    def run(self, product: str, surface_state: dict[str, Any], positions: list[dict[str, Any]],
            structure_rows: list[dict[str, Any]] | None = None, prior_greeks: dict[str, Any] | None = None,
            r: float = 0.02, as_of_iso: str | None = None) -> dict[str, Any]:
        t_start = __import__("time").perf_counter()
        surface = BlendedSurface.from_dict(surface_state["surface_grid"])
        legs = []
        for leg in positions:
            if leg.get("product", product) != product:
                continue
            try:
                K = float(leg["strike"])
                T = float(leg.get("T") or surface_state.get("slices", [{}])[0].get("T", 30 / 243))
                enriched = dict(leg, T=T)
                g = self.leg_greeks(surface, enriched, r)
                legs.append({"symbol": leg.get("symbol", "CUSTOM"), "expiry": leg.get("expiry"), "strike": K,
                             "option_type": leg.get("option_type"), "quantity": leg.get("quantity", 1), **g})
            except Exception as exc:
                legs.append({"symbol": leg.get("symbol", "BAD_LEG"), "error": f"{type(exc).__name__}: {str(exc)[:120]}"})
        keys = ["delta", "gamma", "vega", "theta", "rho", "vanna", "charm", "vomma", "speed", "zoma"]
        net = {k: float(sum(l.get(k, 0.0) or 0.0 for l in legs if "error" not in l)) for k in keys}
        ladder_map: dict[str, dict[str, float]] = defaultdict(lambda: defaultdict(float))
        for l in legs:
            if "error" not in l and l.get("expiry"):
                for k in keys[:5]:
                    ladder_map[l["expiry"]][k] += float(l.get(k, 0.0))
        # Include open structures' pricelib PV greeks in aggregate scenario and net book summary separately and combined.
        str_sum = {k: 0.0 for k in ("delta", "gamma", "vega", "theta", "rho")}
        for st in (structure_rows or []):
            if st.get("underlying") != product and st.get("product") != product:
                continue
            for k in str_sum:
                str_sum[k] += float(st.get(k) or 0.0)
        net_all = {k: net[k] + str_sum[k] for k in str_sum}

        scenarios = [
            ("Parallel vol up 5", {"parallel_vol_shift": 0.05}),
            ("Parallel vol down 5", {"parallel_vol_shift": -0.05}),
            ("Skew twist up", {"skew_twist": 1.0}),
            ("Skew twist down", {"skew_twist": -1.0}),
            ("Term flatten", {"term_flatten": 0.05}),
            ("Spot gap up 10", {"spot_gap_rel": 0.10}),
            ("Spot gap down 10", {"spot_gap_rel": -0.10}),
        ]
        scenario_rows = []
        for label, shock in scenarios:
            sh = ShiftedSurface(surface, annual_sessions=243.0, **shock)
            pnl = 0.0
            for leg in legs:
                if "error" in leg or leg.get("strike") is None:
                    continue
                T_leg = next((float(p.get("T")) for p in positions if p.get("symbol", "") == leg["symbol"]), None)
                # Store leg T explicitly to avoid lookup ambiguity.
                T_val = leg.get("T")
            # Recompute directly from position legs with explicit T.
            pnl = 0.0
            for orig in positions:
                if orig.get("product", product) != product or "strike" not in orig:
                    continue
                T_val = float(orig.get("T") or surface_state["slices"][0]["T"])
                K_val = float(orig["strike"])
                c_flag = str(orig.get("option_type", "C")).upper() == "C"
                sty = str(orig.get("style", "american"))
                qm = float(orig.get("quantity", 1)) * float(orig.get("multiplier", 1))
                p_old = price_leg(surface, None, K_val, T_val, r, c_flag, sty) * qm
                p_new = price_leg(sh, None, K_val, T_val, r, c_flag, sty) * qm
                pnl += p_new - p_old
            scenario_rows.append({"scenario": label, "pnl": pnl})

        # Daily attribution for option legs from prior greeks and prior leg PV when supplied.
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

        elapsed_ms = (__import__("time").perf_counter() - t_start) * 1000.0
        devs = [abs(l["cross_check_delta_deviation"]) for l in legs if "error" not in l and l.get("cross_check_delta_deviation") is not None]
        out = {"schema_version": "1.0.0", "product": product, "as_of": as_of_iso or surface_state.get("as_of"),
               "net": net, "structure_greeks": str_sum, "net_including_structures": net_all,
               "leg_count": len(legs), "legs": legs, "leg_pv_by_symbol": {l["symbol"]: l.get("pv") for l in legs if "symbol" in l and "pv" in l},
               "atm_iv_avg": sum(float(s.get("atm_iv", 0.0)) for s in surface_state["slices"]) / max(len(surface_state["slices"]), 1),
               "expiry_ladder": [{"expiry": k, **v} for k, v in sorted(ladder_map.items())],
               "scenarios": scenario_rows, "attribution": clean_json(attribution),
               "cross_check_deviation_max": max(devs) if devs else 0.0,
               "cross_check_tolerance": self.cfg.get("tolerance", 0.01), "units": {"vega": "per 1 pct vol", "theta": "per calendar day"},
               "higher_order_status": "experimental" if self.cfg.get("experimental_second_order") else "disabled",
               "compute_ms": elapsed_ms}
        return clean_json(out)
