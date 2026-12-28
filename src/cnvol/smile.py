from __future__ import annotations

import hashlib
import math
import time
from typing import Any

import numpy as np
from scipy.optimize import least_squares

from .pricing import invert_tree_iv
from .volmodels import NUMERIC_MODELS, eval_heston_iv


def sabr_iv(F: np.ndarray | float, K: np.ndarray | float, T: float,
            alpha: float, beta: float, rho: float, nu: float) -> np.ndarray:
    F = np.asarray(F, dtype=float)
    K = np.asarray(K, dtype=float)
    alpha = max(float(alpha), 1e-8)
    nu = max(float(nu), 1e-5)
    rho = float(np.clip(rho, -0.999999, 0.999999))
    log_fk = np.log(np.maximum(F, 1e-12) / np.maximum(K, 1e-12))
    fk = F * K
    pow_fk = np.power(np.maximum(fk, 1e-20), (1.0 - beta) / 2.0)
    z = (nu / alpha) * pow_fk * log_fk
    root = np.sqrt(np.maximum(1.0 - 2.0 * rho * z + z * z, 1e-16))
    ratio = (root + z - rho) / (1.0 - rho)
    x = np.log(np.maximum(ratio, 1e-16))
    z_over_x = np.where(np.abs(z) < 1e-8, 1.0 - rho * z * 0.5, z / np.where(np.abs(x) < 1e-16, 1e-16, x))
    b = beta
    corr = (np.square(1.0 - b) / 24.0 * alpha * alpha / np.power(np.maximum(fk, 1e-20), 1.0 - b)
            + rho * b * nu * alpha / (4.0 * pow_fk)
            + (2.0 - 3.0 * rho * rho) / 24.0 * nu * nu)
    iv = (alpha / pow_fk) * z_over_x * (1.0 + corr * max(T, 1e-8))
    return np.maximum(iv, 1e-5)


def svi_total_variance(k: np.ndarray | float, params: list[float] | np.ndarray) -> np.ndarray:
    a, b, rho, m, s = [float(x) for x in params]
    k = np.asarray(k, dtype=float)
    return a + b * (rho * (k - m) + np.sqrt(np.square(k - m) + s * s))


def svi_iv(F: np.ndarray | float, K: np.ndarray | float, T: float, params: list[float]) -> np.ndarray:
    F = np.asarray(F, dtype=float)
    K = np.asarray(K, dtype=float)
    k = np.log(np.maximum(K, 1e-12) / np.maximum(F, 1e-12))
    w = np.maximum(svi_total_variance(k, params), 1e-10)
    return np.sqrt(w / max(T, 1e-10))


def svi_butterfly_min_g(params: list[float], k_min: float, k_max: float) -> float:
    lo, hi = min(k_min - 0.5, -0.8), max(k_max + 0.5, 0.8)
    kg = np.linspace(lo, hi, 201)
    w = svi_total_variance(kg, params)
    if np.any(w <= 1e-10):
        return -1.0
    h = kg[1] - kg[0]
    wp = np.gradient(w, h)
    wpp = np.gradient(wp, h)
    g = np.square(1.0 - kg * wp / (2.0 * w)) - 0.25 * np.square(wp) * (1.0 / w + 0.25) + 0.5 * wpp
    return float(np.min(g))


def chain_fingerprint(strikes: np.ndarray, prices: np.ndarray, F: float, tol_rel: float = 0.002) -> str:
    # Log-price bins catch relative moves even on low-premium OTM wings.
    q = np.round(np.log(np.maximum(np.asarray(prices, dtype=float), 1e-8)) / max(tol_rel, 1e-5)).astype(np.int64)
    ks = np.round(np.asarray(strikes, dtype=float), 6)
    fb = int(round(math.log(max(F, 1e-8)) / max(tol_rel, 1e-5)))
    payload = repr((fb, list(zip(ks.tolist(), q.tolist()))))
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


def _sabr_fit(F: float, T: float, K: np.ndarray, iv: np.ndarray, weights: np.ndarray,
              prior: dict[str, Any] | None, budgets: dict[str, Any], max_tenor: float) -> dict[str, Any]:
    strikes = len(K)
    atm_idx = int(np.argmin(np.abs(np.log(K / F))))
    atm = float(iv[atm_idx])
    beta = 0.5
    alpha0 = prior.get("alpha") if prior and prior.get("beta") is not None else atm * (F ** (1.0 - beta))
    rho0 = float(prior.get("rho", -0.1)) if prior else -0.1
    nu0 = float(prior.get("nu", 0.6)) if prior else 0.6
    alpha0 = float(alpha0 or atm * (F ** (1.0 - beta)))
    wnorm = weights / max(float(np.sum(weights)), 1e-12) * len(weights)
    sw = np.sqrt(np.maximum(wnorm, 0.05))

    def resid(x: np.ndarray) -> np.ndarray:
        a, r, n = x
        pred = sabr_iv(F, K, T, a, beta, r, n)
        return (pred - iv) * sw

    starts = [[alpha0, np.clip(rho0, -0.9, 0.9), max(nu0, 0.05)]]
    restart_cap = int(budgets.get("restart_cap", 3))
    if not prior or prior.get("fit_failed"):
        for rho_try, nu_try in [(-0.35, 0.8), (0.25, 0.6), (-0.1, 1.1)][: max(0, restart_cap - 1)]:
            starts.append([alpha0, rho_try, nu_try])
    best = None
    bounds_lo = [alpha0 * 0.15, -0.95, 0.03]
    bounds_hi = [alpha0 * 4.0 + 1e-8, 0.95, 5.0]
    for x0 in starts:
        x0 = np.clip(x0, np.asarray(bounds_lo) + 1e-7, np.asarray(bounds_hi) - 1e-7)
        res = least_squares(resid, x0, bounds=(bounds_lo, bounds_hi), max_nfev=80, ftol=1e-8, xtol=1e-8)
        cost = float(np.sum(res.fun ** 2))
        if best is None or cost < best[0]:
            best = (cost, res.x)
    a, r, n = [float(v) for v in best[1]]
    pred = sabr_iv(F, K, T, a, beta, r, n)
    rmse = float(np.sqrt(np.mean(np.square(pred - iv))))
    return {"model": "SABR", "alpha": a, "beta": beta, "rho": r, "nu": n,
            "atm_anchor_iv": atm, "rmse_vol": rmse, "max_nu_floor": 0.03}


def _svi_fit(F: float, T: float, K: np.ndarray, iv: np.ndarray, weights: np.ndarray,
             prior: dict[str, Any] | None, budgets: dict[str, Any]) -> dict[str, Any]:
    k = np.log(K / F)
    w_target = np.square(iv) * T
    wmean = float(np.median(w_target))
    wnorm = weights / max(float(np.sum(weights)), 1e-12) * len(weights)
    sw = np.sqrt(np.maximum(wnorm, 0.1))

    def resid(x: np.ndarray) -> np.ndarray:
        pred = svi_total_variance(k, x)
        pen = max(0.0, 1e-4 - (x[0] + x[1] * x[4] * math.sqrt(max(1e-8, 1.0 - x[2] ** 2)))) * 100.0
        return np.concatenate([(pred - w_target) / max(wmean, 1e-5) * sw, [pen]])

    p0 = [max(0.05 * wmean, 1e-4), max(0.4 * wmean, 1e-4), -0.2, 0.0, 0.2]
    if prior and len(prior.get("params", [])) == 5:
        p0 = list(prior["params"])
    starts = [p0]
    for a_mul, rho0, m0 in [(1.5, -0.4, -0.1), (0.6, 0.25, 0.1)][: max(0, int(budgets.get("restart_cap", 3)) - 1)]:
        starts.append([max(p0[0] * a_mul, 1e-4), p0[1], rho0, m0, p0[4]])
    bounds_lo = [-2.0, 1e-6, -0.98, -3.0, 1e-3]
    bounds_hi = [10.0, 10.0, 0.98, 3.0, 4.0]
    candidates: list[tuple[float, np.ndarray, float]] = []
    for x0 in starts:
        x0 = np.clip(x0, np.asarray(bounds_lo) + 1e-8, np.asarray(bounds_hi) - 1e-8)
        try:
            res = least_squares(resid, x0, bounds=(bounds_lo, bounds_hi), max_nfev=100, ftol=1e-8, xtol=1e-8)
            pars = [float(v) for v in res.x]
            g_min = svi_butterfly_min_g(pars, float(np.min(k)), float(np.max(k)))
            cost = float(np.sum(res.fun ** 2)) + (1e4 * abs(min(g_min, 0.0)))
            candidates.append((cost, res.x, g_min))
        except Exception:
            continue
    if not candidates:
        raise RuntimeError("All SVI multi-start fits failed")
    candidates.sort(key=lambda z: z[0])
    good = [c for c in candidates if c[2] >= -1e-4]
    _, chosen, g_min = good[0] if good else candidates[0]
    if g_min < -1e-4:
        raise RuntimeError(f"SVI_BUTTERFLY_DENSITY_NEGATIVE min_g={g_min:.5f}")
    iv_pred = np.sqrt(np.maximum(svi_total_variance(k, chosen), 1e-12) / T)
    return {"model": "SVI", "params": [float(v) for v in chosen], "rmse_vol": float(np.sqrt(np.mean(np.square(iv_pred - iv)))),
            "butterfly_min_g": g_min, "restart_count": len(starts)}


VOLLIB_MODELS = {
    "BLACK": "black",
    "BLACK_SCHOLES": "black_scholes",
    "BLACK_SCHOLES_MERTON": "black_scholes_merton",
}


def _poly_iv(K: np.ndarray, F: float, params: dict[str, Any]) -> np.ndarray:
    arr = np.asarray(K, dtype=float)
    k = np.log(np.maximum(arr, 1e-12) / max(F, 1e-12))
    out = params["a"] + params.get("b", 0.0) * k + params.get("c", 0.0) * k * k
    return np.maximum(out, 0.005)


def fit_vollib_smile(model: str, F: float, T: float, K: np.ndarray, P: np.ndarray, C: np.ndarray,
                     weights: np.ndarray, r: float) -> dict[str, Any]:
    """Per-strike implied vol from vollib's pricing model, then weighted quadratic smile in log-moneyness."""
    from vollib.black.implied_volatility import implied_volatility as iv_black
    from vollib.black_scholes.implied_volatility import implied_volatility as iv_bs
    from vollib.black_scholes_merton.implied_volatility import implied_volatility as iv_bsm

    ivs = np.full(len(K), np.nan, dtype=float)
    for i in range(len(K)):
        flag = "c" if C[i] else "p"
        try:
            if model == "BLACK":
                iv = iv_black(float(P[i]), float(F), float(K[i]), float(r), float(T), flag)
            elif model == "BLACK_SCHOLES":
                iv = iv_bs(float(P[i]), float(F), float(K[i]), float(T), float(r), flag)
            else:
                iv = iv_bsm(float(P[i]), float(F), float(K[i]), float(T), float(r), float(r), flag)
            if np.isfinite(iv) and 0.005 < float(iv) < 3.0:
                ivs[i] = float(iv)
        except Exception:
            continue
    ok = np.isfinite(ivs)
    if int(np.sum(ok)) < 3:
        raise RuntimeError(f"VOLLIB_{model}_INSUFFICIENT_VALID_IV")
    k = np.log(np.maximum(K[ok], 1e-12) / max(F, 1e-12))
    w = np.maximum(weights[ok], 1e-12)
    A = np.column_stack([np.ones_like(k), k, k * k])
    coef, *_ = np.linalg.lstsq(A * np.sqrt(w)[:, None], ivs[ok] * np.sqrt(w), rcond=None)
    fitted = A @ coef
    rmse = float(np.sqrt(np.mean(np.square(fitted - ivs[ok]))))
    return {"params": {"a": float(coef[0]), "b": float(coef[1]), "c": float(coef[2]),
                       "vollib_model": VOLLIB_MODELS.get(model, model.lower())},
            "rmse_vol": rmse}


def eval_model_slice(model: str, params: dict[str, Any], F: float, T: float, K: np.ndarray) -> np.ndarray:
    if model == "SABR":
        return sabr_iv(F, K, T, params["alpha"], params.get("beta", 0.5), params["rho"], params["nu"])
    if model == "HESTON":
        return eval_heston_iv(F, np.atleast_1d(np.asarray(K, dtype=float)), T, float(params.get("r", 0.02)), params)
    if model in VOLLIB_MODELS or model in NUMERIC_MODELS:
        return _poly_iv(K, F, params)
    return svi_iv(F, K, T, params["params"])


class BlendedSurface:
    """Monotone-in-T total-variance grid interpolator built from calibrated slices."""

    def __init__(self, slices: list[dict[str, Any]], F_grid_anchor: float, seam_tenor_days: float | None,
                 calendar_repair_max: float = 0.0, t_grid: np.ndarray | None = None,
                 k_grid: np.ndarray | None = None, w_grid: np.ndarray | None = None) -> None:
        self.slices = slices
        self.F_ref = float(F_grid_anchor)
        self.seam_tenor_days = seam_tenor_days
        self.calendar_repair_max = calendar_repair_max
        if t_grid is None or k_grid is None or w_grid is None:
            t_grid, k_grid, w_grid, repair = self._build_grid(F_grid_anchor)
            self.calendar_repair_max = max(calendar_repair_max, repair)
        self.t_grid = np.asarray(t_grid, dtype=float)
        self.k_grid = np.asarray(k_grid, dtype=float)
        self.w_grid = np.asarray(w_grid, dtype=float)

    def _forward_at(self, T: float) -> float:
        if not self.slices:
            return self.F_ref
        ts = np.array([s["T"] for s in self.slices], dtype=float)
        lf = np.log(np.array([s["F"] for s in self.slices], dtype=float))
        return float(np.exp(np.interp(T, ts, lf)))

    def forward_at(self, T: float) -> float:
        return self._forward_at(T)

    def _build_grid(self, F_anchor: float) -> tuple[np.ndarray, np.ndarray, np.ndarray, float]:
        ts = np.array([s["T"] for s in self.slices], dtype=float)
        max_t = max(ts)
        min_t = min(ts)
        dense = np.linspace(min_t, max_t, max(40, int(max_t * 243) + 1))
        t_grid = np.unique(np.concatenate([dense, ts, [min_t]]))
        t_grid = np.sort(t_grid)
        k_grid = np.linspace(-0.65, 0.65, 81)
        W = np.empty((len(t_grid), len(k_grid)))
        for j, kv in enumerate(k_grid):
            # Common log-moneyness relative to each slice forward; at exact slice T this reproduces slice smile and ATM.
            slice_w = np.array([
                np.square(eval_model_slice(s["model"], s["params"], s["F"], s["T"],
                                           np.array([s["F"] * np.exp(kv)]))[0]) * s["T"]
                for s in self.slices
            ])
            # Total-variance interpolation across the SABR/SVI seam in log-time.
            W[:, j] = np.interp(np.log(np.maximum(t_grid, 1e-8)), np.log(np.maximum(ts, 1e-8)), slice_w)
        W_raw = W.copy()
        # Calendar no-arbitrage condition: total variance non-decreasing in T at fixed log-moneyness.
        W_mono = np.maximum.accumulate(np.maximum(W, 1e-10), axis=0)
        repair = float(np.max(np.abs(W_mono - W_raw)))
        return t_grid, k_grid, W_mono, repair

    def iv(self, T: float, K: np.ndarray | float) -> np.ndarray:
        scalar = np.ndim(K) == 0
        arr = np.atleast_1d(np.asarray(K, dtype=float))
        f_t = self._forward_at(T) if self.slices else self.F_ref
        logk = np.log(np.maximum(arr, 1e-12) / max(f_t, 1e-12))
        t_idx = int(np.clip(np.searchsorted(self.t_grid, T) - 1, 0, max(len(self.t_grid) - 2, 0)))
        t1 = self.t_grid[t_idx]
        t2 = self.t_grid[min(t_idx + 1, len(self.t_grid) - 1)]
        alpha = 0.0 if t2 == t1 else float(np.clip((T - t1) / (t2 - t1), 0.0, 1.0))
        w0 = np.interp(logk, self.k_grid, self.w_grid[t_idx])
        w1 = np.interp(logk, self.k_grid, self.w_grid[min(t_idx + 1, len(self.t_grid) - 1)])
        w = np.maximum((1.0 - alpha) * w0 + alpha * w1, 1e-10)
        out = np.sqrt(w / max(T, 1e-10))
        return float(out[0]) if scalar else out

    def to_dict(self) -> dict[str, Any]:
        return {"t_grid": self.t_grid.tolist(), "k_grid": self.k_grid.tolist(), "w_grid": self.w_grid.tolist(),
                "F_ref": self.F_ref, "slice_T": [float(s["T"]) for s in self.slices],
                "slice_F": [float(s["F"]) for s in self.slices],
                "seam_tenor_days": self.seam_tenor_days,
                "calendar_repair_max": self.calendar_repair_max}

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "BlendedSurface":
        dummy = [{"T": t, "F": f} for t, f in zip(d.get("slice_T", []), d.get("slice_F", []))]
        obj = cls(dummy, float(d["F_ref"]), d.get("seam_tenor_days"), float(d.get("calendar_repair_max", 0.0)),
                  np.asarray(d["t_grid"], dtype=float), np.asarray(d["k_grid"], dtype=float), np.asarray(d["w_grid"], dtype=float))
        return obj


class ShiftedSurface:
    """Scenario/bump wrapper over our fitted surface; exposes forward_at and iv for repricing."""

    def __init__(self, base: BlendedSurface, parallel_vol_shift: float = 0.0, skew_twist: float = 0.0,
                 term_flatten: float = 0.0, spot_gap_rel: float = 0.0, time_shift_days: float = 0.0,
                 annual_sessions: float = 243.0) -> None:
        self.base = base
        self.F_ref = base.F_ref * (1.0 + spot_gap_rel)
        self.parallel_vol_shift = parallel_vol_shift
        self.skew_twist = skew_twist
        self.term_flatten = term_flatten
        self.spot_gap_rel = spot_gap_rel
        self.time_shift_days = time_shift_days
        self.annual_sessions = annual_sessions

    def forward_at(self, T: float) -> float:
        return self.base.forward_at(max(T - self.time_shift_days / self.annual_sessions, 1e-6)) * (1.0 + self.spot_gap_rel)

    def iv(self, T: float, K: np.ndarray | float) -> np.ndarray:
        K_arr = np.asarray(K, dtype=float)
        T_base = max(T - self.time_shift_days / self.annual_sessions, 1e-6)
        # Preserve option strike K while new moneyness is evaluated on the shocked forward curve.
        K_equivalent = K_arr / max(1.0 + self.spot_gap_rel, 1e-6)
        base_iv = self.base.iv(T_base, K_equivalent)
        f_new = self.forward_at(T)
        k_rel = np.log(np.maximum(K_arr, 1e-12) / max(f_new, 1e-12)) / max(math.sqrt(max(T, 1e-4)) * 0.3, 0.05)
        t_anchor = 60.0 / self.annual_sessions
        term_adj = self.term_flatten * (t_anchor - T_base) / max(t_anchor, 1e-4)
        adj = self.parallel_vol_shift + self.skew_twist * k_rel * 0.1 + term_adj
        return np.maximum(base_iv + adj, 0.005)
