from __future__ import annotations

import datetime as dt
import math
import time
from pathlib import Path
from typing import Any

import numpy as np

from .smile import BlendedSurface
from .util import ROOT, append_jsonl, atomic_write_json, clean_json, load_json, to_iso


def _add_months(d: dt.date, months: int) -> dt.date:
    y = d.year + (d.month - 1 + months) // 12
    m = (d.month - 1 + months) % 12 + 1
    import calendar
    day = min(d.day, calendar.monthrange(y, m)[1])
    return dt.date(y, m, day)


def commodity_carry_q(spot: float, forward: float, T: float, r: float) -> float:
    if spot <= 0 or forward <= 0 or T <= 1e-8:
        return 0.0
    return float(r - math.log(forward / spot) / T)


def dupire_local_vol_grid(surface: BlendedSurface, expirations: np.ndarray, strikes: np.ndarray,
                         r: float) -> tuple[np.ndarray, dict[str, Any]]:
    """Compute local volatility from our blended total variance surface using finite-difference Dupire."""
    w = np.zeros((len(expirations), len(strikes)))
    for i, T in enumerate(expirations):
        w[i] = surface.iv(float(T), strikes) ** 2 * float(T)
    dk = np.log(strikes[1] / strikes[0]) if len(strikes) > 1 else 0.01
    lv2 = np.zeros_like(w)
    neg_denom = 0
    neg_numer = 0
    for i, T in enumerate(expirations):
        k = np.log(strikes / max(surface.forward_at(float(T)), 1e-12))
        wi = np.maximum(w[i], 1e-8)
        wp = np.gradient(w[i], dk)
        wpp = np.gradient(wp, dk)
        if i == 0:
            wt = (w[1] - w[0]) / max(expirations[1] - expirations[0], 1e-5)
        elif i == len(expirations) - 1:
            wt = (w[-1] - w[-2]) / max(expirations[-1] - expirations[-2], 1e-5)
        else:
            wt = (w[i + 1] - w[i - 1]) / max(expirations[i + 1] - expirations[i - 1], 1e-5)
        wt = np.maximum(wt, 1e-8)
        denom = 1.0 - (k / wi) * wp + 0.25 * (0.25 + 1.0 / wi) * wp * wp + 0.5 * wpp
        neg_denom += int(np.sum(denom <= 0.05))
        neg_numer += int(np.sum(wt <= 0.0))
        raw = np.where(denom > 0.05, wt / np.maximum(denom, 0.05), wt)
        lv2[i] = np.clip(raw, 0.02 ** 2, 2.5 ** 2)
    diag = {"negative_or_small_denominator_points": neg_denom, "nonpositive_variance_rate_points": neg_numer,
            "clipped_to_vol_range": [0.02, 2.5], "formula": "Dupire finite difference on blended total variance"}
    return np.sqrt(lv2), diag


def autocall_probability(s0: float, s: float, knockout: float, dates: list[dt.date], lock_months: int,
                         tenor_months: int, r: float, q: float, vol: float, n_paths: int, seed: int,
                         as_of: dt.date) -> tuple[float, float]:
    """Seeded antithetic Monte Carlo estimate of probability of an autocall observation hit."""
    obs_dates = dates or [_add_months(as_of, m) for m in range(max(1, lock_months), tenor_months + 1)]
    obs_dates = sorted(set(d for d in obs_dates if d > as_of))
    if not obs_dates or vol <= 0:
        return (0.0, 0.0) if not obs_dates else (1.0, 0.0)
    # Time steps at observation dates; Brownian bridge discretisation between observations is not modelled.
    times = np.array([(d - as_of).days / 365.0 for d in obs_dates], dtype=float)
    steps_t = np.diff(np.concatenate([[0.0], times]))
    rng = np.random.default_rng(seed)
    half = max(n_paths // 2, 1)
    z = rng.standard_normal((half, len(obs_dates)))
    paths = np.empty((half * 2, len(obs_dates)))
    log_base = math.log(max(s, 1e-9)) + (r - q - 0.5 * vol * vol) * steps_t
    for j in range(len(obs_dates)):
        inc = np.sqrt(steps_t[j]) * vol
        if j == 0:
            prev1 = np.full(half, math.log(max(s, 1e-9)))
            prev2 = prev1.copy()
        else:
            prev1 = np.log(paths[:half, j - 1])
            prev2 = np.log(paths[half:, j - 1])
        paths[:half, j] = np.exp(prev1 + log_base[j] + inc * z[:, j])
        paths[half:, j] = np.exp(prev2 + log_base[j] - inc * z[:, j])
    # Autocall after lock: obs_dates already start at lock_months; probability of any observation >= knockout.
    hit = np.any(paths >= knockout, axis=1)
    p = float(np.mean(hit))
    se = float(math.sqrt(max(p * (1.0 - p), 0.0) / len(paths)))
    return p, se


class StructuresEngine:
    """pricelib-wired structured product monitor with free BSM and advanced LocalVolSurface modes."""

    version = "1.0.0"

    def __init__(self, structures_cfg: dict[str, Any], budgets: dict[str, Any], products_cfg: dict[str, dict[str, Any]]) -> None:
        self.cfg = structures_cfg
        self.budgets = budgets
        self.products = products_cfg
        self.entry_path = ROOT / self.cfg.get("entry_store", "state/structure_entries.json")
        self.switch_log_path = ROOT / self.cfg.get("switch_log", "state/model_switch_log.jsonl")

    def _build_lite(self, item: dict[str, Any], maturity: float, s: float, r: float, q: float, vol: float, as_of_date: dt.date):
        import pricelib as pl
        typ = str(item["type"]).lower()
        s0 = float(item.get("s0") or s)
        lock = int(item.get("lock_months", item.get("lock_term", 3)))
        ko = float(item.get("knockout", s0 * 1.03))
        ki = float(item.get("knockin", s0 * 0.8))
        coupon = float(item.get("coupon", 0.12))
        cb = item.get("coupon_barrier")
        if typ == "snowball":
            cls = {"standard": pl.StandardSnowball, "stepdown": pl.StepDownSnowball,
                   "floored": pl.FlooredSnowball, "early_profit": pl.EarlyProfitSnowball}.get(str(item.get("subtype", "standard")).lower(), pl.StandardSnowball)
            kw = dict(maturity=maturity, lock_term=lock, s0=s0, barrier_out=ko, barrier_in=ki, coupon_out=coupon,
                      s=s, r=r, q=q, vol=vol, start_date=as_of_date)
            if cb is not None and "coupon_div" in cls.__init__.__code__.co_varnames:
                kw["coupon_div"] = float(cb)
            return cls(**kw)
        if typ == "phoenix":
            return pl.Phoenix(maturity=maturity, lock_term=lock, s0=s0, barrier_out=ko, barrier_in=ki,
                              barrier_yield=float(item.get("barrier_yield", ki)), coupon=float(item.get("coupon", 0.008)),
                              s=s, r=r, q=q, vol=vol, start_date=as_of_date)
        if typ == "shark_fin":
            if item.get("shark_kind") == "single":
                return pl.BarrierOption(strike=float(item.get("strike", s0)), barrier=ko, rebate=float(item.get("rebate", 0.02)),
                                        callput=pl.CallPut.Call if item.get("direction", "up") == "up" else pl.CallPut.Put,
                                        inout=pl.InOut.Out, updown=pl.UpDown.Up if item.get("direction", "up") == "up" else pl.UpDown.Down,
                                        maturity=maturity, s=s, r=r, q=q, vol=vol, start_date=as_of_date)
            return pl.DoubleShark(maturity=maturity, strike=(float(item.get("strike_low", s0 * 0.95)), float(item.get("strike_high", s0 * 1.05))),
                                  bound=(ki, ko), rebate=(float(item.get("rebate_low", 0.03)), float(item.get("rebate_high", 0.03))),
                                  parti=(float(item.get("parti_low", 0.5)), float(item.get("parti_high", 0.5))),
                                  s=s, r=r, q=q, vol=vol, start_date=as_of_date)
        if typ == "vanilla":
            return pl.VanillaOption(strike=float(item.get("strike", s0)), callput=pl.CallPut.Call if item.get("option_type", "C") == "C" else pl.CallPut.Put,
                                    exercise_type=pl.ExerciseType.European, maturity=maturity, s=s, r=r, q=q, vol=vol, start_date=as_of_date)
        if typ == "asian":
            return pl.AsianOption(callput=pl.CallPut.Call if item.get("option_type", "C") == "C" else pl.CallPut.Put,
                                  ave_method=pl.AverageMethod.Arithmetic if hasattr(pl.AverageMethod, "Arithmetic") else list(pl.AverageMethod)[1],
                                  strike=float(item.get("strike", s0)), maturity=maturity, s=s, r=r, q=q, vol=vol, start_date=as_of_date)
        if typ == "digital":
            return pl.DigitalOption(strike=float(item.get("strike", s0)), rebate=float(item.get("rebate", 1.0)),
                                    callput=pl.CallPut.Call if item.get("option_type", "C") == "C" else pl.CallPut.Put,
                                    exercise_type=pl.ExerciseType.European, payment_type=pl.PaymentType.Expire,
                                    maturity=maturity, s=s, r=r, q=q, vol=vol, start_date=as_of_date)
        if typ == "accrual":
            return pl.Accumulator(s0=s0, barrier_out=float(item.get("knockout", s0 * 1.05)), strike=float(item.get("strike", s0 * 0.95)),
                                  leverage_ratio=float(item.get("leverage_ratio", 2.0)), maturity=maturity, s=s, r=r, q=q, vol=vol, start_date=as_of_date)
        if typ == "range_accrual":
            return pl.RangeAccural(s0=s0, upper_strike=ko, lower_strike=ki, payment=float(item.get("payment", 0.08)),
                                   maturity=maturity, s=s, r=r, q=q, vol=vol, start_date=as_of_date)
        raise ValueError(f"Unsupported structure type {typ}")

    def _build_local_vol_option(self, item: dict[str, Any], maturity: float, s: float, r: float, q: float,
                                surface: BlendedSurface, as_of_date: dt.date):
        import pricelib as pl
        pl.set_evaluation_date(as_of_date)
        expirations = np.array(sorted(set([max(x["T"], 1e-4) for x in surface_state_to_slices(surface)] + [maturity])), dtype=float)
        strikes = np.linspace(s * 0.5, s * 1.5, 51)
        volval, lv_diag = dupire_local_vol_grid(surface, expirations, strikes, r)
        lv = pl.LocalVolSurface(expirations=expirations, strikes=strikes, volval=volval)
        process = pl.GeneralizedBSMProcess(spot=pl.SimpleQuote(value=s, name="spot"), interest=pl.ConstantRate(value=r, name="r"),
                                           div=pl.ConstantRate(value=q, name="commodity_carry_q"), vol=lv)
        typ = str(item["type"]).lower()
        n_path = int(self.budgets.get("structure_mc_paths", 8192))
        use_mc = str(item.get("engine", "mc")).lower() == "mc"
        seed = int(self.budgets.get("structure_seed", 7))
        if typ == "snowball":
            opt = self._build_lite(item, maturity, s, r, q, 0.2, as_of_date)
            # Rebuild without lite process then set local vol engine.
            opt = pl.StandardSnowball(maturity=maturity, lock_term=int(item.get("lock_months", 3)), s0=float(item.get("s0", s)),
                                      barrier_out=float(item["knockout"]), barrier_in=float(item["knockin"]),
                                      coupon_out=float(item["coupon"]), start_date=as_of_date)
            engine = pl.MCAutoCallableEngine(process, n_path=n_path, antithetic_variate=True, seed=seed) if use_mc else pl.FdmSnowBallEngine(process)
        elif typ == "phoenix":
            opt = self._build_lite(item, maturity, s, r, q, 0.2, as_of_date)
            opt = pl.Phoenix(maturity=maturity, lock_term=int(item.get("lock_months", 1)), s0=float(item.get("s0", s)),
                             barrier_out=float(item["knockout"]), barrier_in=float(item["knockin"]),
                             barrier_yield=float(item.get("barrier_yield", item["knockin"])), coupon=float(item.get("coupon", 0.008)),
                             start_date=as_of_date)
            engine = pl.MCPhoenixEngine(process, n_path=n_path, antithetic_variate=True, seed=seed) if use_mc else pl.FdmPhoenixEngine(process)
        elif typ == "vanilla":
            opt = self._build_lite(item, maturity, s, r, q, 0.2, as_of_date)
            opt = pl.VanillaOption(strike=float(item.get("strike", s)), callput=pl.CallPut.Call if item.get("option_type", "C") == "C" else pl.CallPut.Put,
                                   exercise_type=pl.ExerciseType.European, maturity=maturity, start_date=as_of_date)
            engine = pl.MCVanillaEngine(process, n_path=n_path, antithetic_variate=True, seed=seed) if use_mc else pl.FdmVanillaEngine(process)
        else:
            raise ValueError(f"Local-vol pricelib wiring supports snowball, phoenix and vanilla in this build; got {typ}")
        opt.set_pricing_engine(engine)
        return opt, lv_diag

    def run(self, product: str, surface_state: dict[str, Any], spread_state: dict[str, Any],
            as_of_iso: str, prior_structures: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
        t_all = time.perf_counter()
        items = [x for x in self.cfg.get("structures", []) if x.get("enabled", True) and str(x.get("underlying", "")).upper() == product.upper()]
        if not items:
            return []
        import pricelib as pl
        surface = BlendedSurface.from_dict(surface_state["surface_grid"])
        as_of_dt = dt.datetime.fromisoformat(as_of_iso)
        as_of_date = as_of_dt.date()
        entries = load_json(self.entry_path, {})
        entries_changed = False
        prior_by_name = {x["name"]: x for x in (prior_structures or [])}
        out = []
        for item in items:
            t0 = time.perf_counter()
            name = item["name"]
            mode = str(item.get("mode", self.cfg.get("mode", "free"))).lower()
            spot_mkt = float(item.get("spot") or surface.forward_at(30.0 / 243.0))
            tenor_months = int(item.get("tenor_months", 12))
            maturity = max(0.05, float(item.get("maturity", tenor_months / 12.0)))
            lock_m = int(item.get("lock_months", 3))
            r = float(surface_state.get("r", 0.02))
            # Underlying quote for commodity forward: map carry to dividend-equivalent q.
            F0 = surface.forward_at(min(maturity, max(s["T"] for s in surface_state["slices"])))
            q = commodity_carry_q(spot_mkt, F0, min(maturity, max(s["T"] for s in surface_state["slices"])), r)
            vol_atm = float(np.mean([s["atm_iv"] for s in surface_state["slices"][:2]]))
            lv_diag = None
            native_greeks = None
            try:
                if mode == "local_vol":
                    opt, lv_diag = self._build_local_vol_option(item, maturity, spot_mkt, r, q, surface, as_of_date)
                    # Use pv_and_greeks reconciliation interface on same engine.
                    native_greeks = opt.pv_and_greeks()
                else:
                    mode = "free"
                    opt = self._build_lite(item, maturity, spot_mkt, r, q, vol_atm, as_of_date)
                    native_greeks = opt.pv_and_greeks()
                pv_unit = float(native_greeks["pv"])
                s0 = float(item.get("s0") or spot_mkt)
                notional = float(item.get("notional", s0))
                scale = notional / s0
                pv_notional = pv_unit * scale
                # Interface reconciliation: pv_and_greeks must agree with option.price on its configured/default engine.
                pv_direct = float(opt.price())
                recon_diff = abs(pv_direct - pv_unit)
                ko = float(item.get("knockout", spot_mkt * 1.03))
                ki = float(item.get("knockin", spot_mkt * 0.8))
                dates_raw = [str(d)[:10] for d in item.get("dates", [])]
                dates = [dt.date.fromisoformat(x) for x in dates_raw]
                future_autocall = sorted(d for d in dates if d >= as_of_date) if dates else [_add_months(as_of_date, m) for m in range(lock_m, tenor_months + 1)]
                next_ac = future_autocall[0] if future_autocall else None
                p_ac, se_ac = autocall_probability(s0, spot_mkt, ko, future_autocall, lock_m, tenor_months, r, q,
                                                    vol_atm, int(self.budgets.get("structure_mc_paths", 8192)),
                                                    int(self.budgets.get("structure_seed", 7)), as_of_date) if item["type"] in ("snowball", "phoenix") else (None, None)
                if name not in entries:
                    entries[name] = {"entry_date": as_of_iso, "entry_pv_notional": pv_notional, "entry_spot": spot_mkt,
                                     "mode": mode, "pricelib_version": getattr(pl, "__version__", "1.1.1")}
                    entries_changed = True
                entry = entries[name]
                # Spread-desk calendar spread exposure proxy from nearest underlying month pair z-scores.
                best_pair = min((p for p in spread_state.get("pairs", []) if p.get("z_ref") is not None), key=lambda p: abs(p.get("z_ref") or 0), default=None)
                cal_exposure = {"proxy_type": "spread_z_sensitivity_proxy", "pair": best_pair["pair"] if best_pair else None,
                                "pair_z_ref": best_pair.get("z_ref") if best_pair else None,
                                "proxy_value": (float(best_pair.get("z_ref") or 0.0) * 0.01 * notional * 0.1) if best_pair else None}
                prior_st = prior_by_name.get(name)
                if prior_st and (prior_st.get("mode") != mode or prior_st.get("engine") != item.get("engine")):
                    append_jsonl(self.switch_log_path, {"at": as_of_iso, "structure": name, "from_mode": prior_st.get("mode"),
                                                       "to_mode": mode, "from_engine": prior_st.get("engine"), "to_engine": item.get("engine"),
                                                       "before_pv": prior_st.get("pv"), "after_pv": pv_notional,
                                                       "human_review_required": True})
                scaled = {"delta": float(native_greeks.get("delta", 0.0)) * scale,
                          "gamma": float(native_greeks.get("gamma", 0.0)) * scale * spot_mkt / max(s0, 1e-9),
                          "vega": float(native_greeks.get("vega", 0.0)) * scale * 0.01,  # pricelib vega is per unit vol -> convert per 1 pct
                          "theta": float(native_greeks.get("theta", 0.0)) * scale,
                          "rho": float(native_greeks.get("rho", 0.0)) * scale * 0.01}
                out.append({"name": name, "product": product, "underlying": product, "type": item["type"],
                            "pv": pv_notional, "pv_per_unit": pv_unit, "entry_pv": float(entry["entry_pv_notional"]), "entry_date": entry.get("entry_date"),
                            "live_vs_entry_pnl": pv_notional - float(entry["entry_pv_notional"]), **scaled,
                            "pricelib_native_greeks": clean_json(native_greeks), "reconciliation_abs_diff": recon_diff,
                            "barrier_proximity_knockin_pct": abs(spot_mkt - ki) / max(spot_mkt, 1e-9),
                            "barrier_proximity_knockout_pct": abs(spot_mkt - ko) / max(spot_mkt, 1e-9),
                            "next_autocall": next_ac.isoformat() if next_ac else None,
                            "autocall_countdown_days": (next_ac - as_of_date).days if next_ac else None,
                            "autocall_probability": p_ac, "autocall_probability_se": se_ac,
                            "calendar_spread_exposure": cal_exposure, "mode": mode, "engine": item.get("engine", "default"),
                            "engine_badge": ("BSM approximation" if mode == "free" else "LocalVolSurface"),
                            "pricelib_version": getattr(pl, "__version__", "unknown"), "local_vol_diagnostics": lv_diag,
                            "spot_used": spot_mkt, "carry_q": q, "atm_vol_used": vol_atm, "compute_ms": (time.perf_counter() - t0) * 1000.0})
            except Exception as exc:
                out.append({"name": name, "product": product, "underlying": product, "type": item.get("type"), "error": f"{type(exc).__name__}: {str(exc)[:220]}",
                            "mode": mode, "engine_badge": ("BSM approximation" if mode == "free" else "LocalVolSurface"), "compute_ms": (time.perf_counter() - t0) * 1000.0})
        if entries_changed:
            atomic_write_json(self.entry_path, entries)
        return clean_json(out)


def surface_state_to_slices(surface: BlendedSurface) -> list[dict[str, Any]]:
    return [{"T": t, "F": f} for t, f in zip(surface.to_dict()["slice_T"], surface.to_dict()["slice_F"])]
