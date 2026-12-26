from __future__ import annotations

import time
from typing import Any

import numpy as np
from scipy.optimize import brentq
from scipy.special import ndtr

try:  # Optional measured hotspot path; NumPy fallback remains complete.
    from numba import njit
except Exception:  # pragma: no cover
    njit = None


if njit is not None:
    @njit(cache=False)
    def _rollback_kernel(vals, s, d, p, pd, disc, cp, K, american):
        mrows = vals.shape[0]
        scale = np.ones(mrows)
        for m in range(mrows):
            scale[m] = 1.0 / d[m]
        for i in range(vals.shape[1] - 2, -1, -1):
            width = i + 1
            for m in range(mrows):
                pm = p[m]
                pdm = pd[m]
                dm_scale = scale[m]
                sc = scale[m]
                cm = cp[m]
                km = K[m]
                ds = disc[m]
                for j in range(width):
                    v = ds * (pm * vals[m, j + 1] + pdm * vals[m, j])
                    if american:
                        ex = cm * (s[m, j] * sc - km)
                        if ex > v:
                            v = ex
                    vals[m, j] = v
            for m in range(mrows):
                scale[m] = scale[m] / d[m]
        return vals[:, 0]
else:
    _rollback_kernel = None

SQRT2PI_INV = 1.0 / np.sqrt(2.0 * np.pi)


def norm_pdf(x: np.ndarray | float) -> np.ndarray:
    return SQRT2PI_INV * np.exp(-0.5 * np.asarray(x) ** 2)


def black76_price(F: np.ndarray | float, K: np.ndarray | float, T: np.ndarray | float,
                  r: float, sigma: np.ndarray | float, is_call: np.ndarray | float,
                  american_approximation: bool = False) -> np.ndarray:
    """Vectorised Black-76 futures option price. Pre-filter only for American inversion."""
    F = np.asarray(F, dtype=float)
    K = np.asarray(K, dtype=float)
    T = np.asarray(T, dtype=float)
    s = np.maximum(np.asarray(sigma, dtype=float), 1e-12)
    cp = np.where(np.asarray(is_call, dtype=bool), 1.0, -1.0)
    sq = s * np.sqrt(np.maximum(T, 1e-12))
    d1 = (np.log(np.maximum(F, 1e-12) / np.maximum(K, 1e-12)) + 0.5 * s * s * T) / sq
    d2 = d1 - sq
    df = np.exp(-r * T)
    return df * cp * (F * ndtr(cp * d1) - K * ndtr(cp * d2))


def black76_vega(F: np.ndarray, K: np.ndarray, T: np.ndarray, r: float, sigma: np.ndarray) -> np.ndarray:
    T = np.maximum(T, 1e-12)
    sq = np.maximum(sigma, 1e-12) * np.sqrt(T)
    d1 = (np.log(np.maximum(F, 1e-12) / np.maximum(K, 1e-12)) + 0.5 * sigma * sigma * T) / sq
    return np.exp(-r * T) * F * norm_pdf(d1) * np.sqrt(T)


def black76_iv_prefilter(prices: np.ndarray, F: float, K: np.ndarray, T: float, r: float,
                         is_call: np.ndarray, vol_min: float = 0.01, vol_max: float = 3.0,
                         steps: int = 8) -> tuple[np.ndarray, np.ndarray]:
    """Vectorised Black-76 Newton pre-filter; approximation error is measured by exact tree residual later."""
    prices = np.asarray(prices, dtype=float)
    K = np.asarray(K, dtype=float)
    is_call = np.asarray(is_call, dtype=bool)
    intrinsic_eu = np.exp(-r * T) * np.where(is_call, np.maximum(F - K, 0.0), np.maximum(K - F, 0.0))
    valid = np.isfinite(prices) & (prices > intrinsic_eu + 1e-10) & (F > 0) & (K > 0) & (T > 0)
    v = np.clip(np.full_like(prices, 0.30), vol_min, vol_max)
    for _ in range(steps):
        p = black76_price(F, K, T, r, v, is_call)
        vega = np.maximum(black76_vega(F, K, T, r, v), 1e-10)
        v = np.clip(v - (p - prices) / vega, vol_min, vol_max)
    ok, _ = black76_root_flags(prices, F, K, T, r, is_call, vol_min, vol_max)
    valid &= ok
    return np.where(valid, v, np.nan), np.where(valid, "BLACK_PRE_FILTER_OK", "BLACK_PREFILTER_NO_ROOT")


def black76_root_flags(prices: np.ndarray, F: float, K: np.ndarray, T: float, r: float,
                       is_call: np.ndarray, vol_min: float, vol_max: float) -> tuple[np.ndarray, np.ndarray]:
    pmin = black76_price(F, K, T, r, np.full_like(K, vol_min), is_call)
    pmax = black76_price(F, K, T, r, np.full_like(K, vol_max), is_call)
    ok = (prices >= pmin - 1e-8) & (prices <= pmax + 1e-8)
    return ok, pmax


def _pp(z: np.ndarray, n: int) -> np.ndarray:
    den = n + 1.0 / 3.0 + 0.1 / (n + 1.0)
    inner = np.maximum(0.0, 0.25 - 0.25 * np.exp(-np.square(z / den) * (n + 1.0 / 6.0)))
    return 0.5 + np.sign(z) * np.sqrt(inner)


def lr_price_grid(F: np.ndarray, K: np.ndarray, T: float, r: float, sigma_grid: np.ndarray,
                  is_call: np.ndarray, american: bool = True, steps: int = 301) -> np.ndarray:
    """Vectorised Leisen-Reimer (Peizer-Pratt PP2) tree over strikes and vol candidates.

    Inputs F, K, is_call have shape (N,); sigma_grid has shape (N, V). Returns (N, V).
    Futures tree uses risk-neutral futures drift zero (R=1) and discounts payoffs by exp(-r dt).
    American exercise payoff is immediate futures settlement value.
    """
    F = np.asarray(F, dtype=float)[:, None]
    K = np.asarray(K, dtype=float)[:, None]
    sg = np.asarray(sigma_grid, dtype=float)
    if sg.ndim == 1:
        sg = sg[:, None]
    cp = np.where(np.asarray(is_call, dtype=bool), 1.0, -1.0)[:, None]
    n = int(steps)
    if n % 2 == 0:
        n += 1  # Leisen-Reimer centre alignment requires odd steps
    T_eff = max(float(T), 1e-10)
    dt = T_eff / n
    R = 1.0  # futures risk-neutral drift = 0
    sig = np.clip(sg, 1e-8, 10.0)
    d1 = (np.log(np.maximum(F, 1e-12) / np.maximum(K, 1e-12)) + 0.5 * sig * sig * T_eff) / (sig * np.sqrt(T_eff))
    d2 = d1 - sig * np.sqrt(T_eff)
    p_aux_up = _pp(d1, n)
    p_up = _pp(d2, n)
    p_aux_dn = _pp(-d1, n)
    p_dn = _pp(-d2, n)
    # Guard tree round-off collapse in deep wings.
    p_up = np.clip(p_up, 1e-12, 1.0 - 1e-12)
    p_dn = np.maximum(p_dn, 1e-12)
    u = R * np.clip(p_aux_up / p_up, 1e-6, 1e6)
    d = R * np.clip(p_aux_dn / p_dn, 1e-6, 1e6)
    # Keep u>d after extreme-parameter guards by reverting degenerate rows to CRR.
    bad = ~np.isfinite(u) | ~np.isfinite(d) | (u <= d)
    if np.any(bad):
        u_crr = np.exp(sig * np.sqrt(dt))
        u = np.where(bad, u_crr, u)
        d = np.where(bad, 1.0 / u_crr, d)
    p = (R - d) / (u - d)
    p = np.clip(p, 1e-12, 1.0 - 1e-12)
    pd = 1.0 - p
    disc = np.exp(-r * dt)
    j = np.arange(n + 1, dtype=float)
    log_u = np.log(u)[:, :, None]
    log_d = np.log(d)[:, :, None]
    s = F[:, :, None] * np.exp(log_d * (n - j)[None, None, :] + log_u * j[None, None, :])
    vals = np.maximum(cp[:, :, None] * (s - K[:, :, None]), 0.0)
    mrows = vals.shape[0] * vals.shape[1]
    vals_flat = np.ascontiguousarray(vals.reshape(mrows, n + 1))
    s_flat = np.ascontiguousarray(s.reshape(mrows, n + 1))
    d_flat = np.ascontiguousarray(d.ravel())
    p_flat = np.ascontiguousarray(p.ravel())
    pd_flat = np.ascontiguousarray(pd.ravel())
    cp_flat = np.ascontiguousarray(np.repeat(np.where(np.asarray(is_call, dtype=bool), 1.0, -1.0), vals.shape[1]))
    k_flat = np.ascontiguousarray(np.repeat(np.asarray(K, dtype=float).ravel(), vals.shape[1]))
    disc_arr = np.full(mrows, disc, dtype=np.float64)
    if _rollback_kernel is not None:
        out = _rollback_kernel(vals_flat, s_flat, d_flat, p_flat, pd_flat, disc_arr, cp_flat, k_flat, bool(american))
    else:  # NumPy fallback
        ss = s_flat
        vv = vals_flat
        dd = d_flat[:, None]
        pp = p_flat[:, None]
        ppd = pd_flat[:, None]
        for _ in range(n):
            ss = ss[:, :-1] / dd
            vv = disc * (pp * vv[:, 1:] + ppd * vv[:, :-1])
            if american:
                vv = np.maximum(vv, np.maximum(cp_flat[:, None] * (ss - k_flat[:, None]), 0.0))
        out = vv[:, 0]
    return out.reshape(vals.shape[0], vals.shape[1])


def lr_price_scalar(F: float, K: float, T: float, r: float, sigma: float,
                    is_call: bool, american: bool = True, steps: int = 301) -> float:
    return float(lr_price_grid(np.array([F]), np.array([K]), T, r,
                               np.array([[sigma]]), np.array([is_call]), american, steps)[0, 0])


def invert_tree_iv(prices: np.ndarray, F: float, K: np.ndarray, T: float, r: float,
                   is_call: np.ndarray, style: str = "american", budgets: dict[str, Any] | None = None) -> tuple[np.ndarray, np.ndarray, dict[str, Any]]:
    """Vectorised Newton across all strikes with brentq fallback only on unresolved indices."""
    budgets = budgets or {}
    american = style.lower() == "american"
    steps = int(budgets.get("tree_steps", 300))
    n_lr = steps if steps % 2 == 1 else steps + 1
    vmin = float(budgets.get("vol_min", 0.01))
    vmax = float(budgets.get("vol_max", 3.0))
    max_iter = int(budgets.get("newton_max_iter", 12))
    tol = float(budgets.get("newton_tol", 1e-6))
    prices = np.asarray(prices, dtype=float)
    K = np.asarray(K, dtype=float)
    is_call = np.asarray(is_call, dtype=bool)
    cp = np.where(is_call, 1.0, -1.0)
    n = len(K)
    iv = np.full(n, np.nan)
    reasons = np.full(n, "UNPROCESSED", dtype=object)
    valid_quote = np.isfinite(prices) & (prices > 0) & np.isfinite(K) & (K > 0)
    # Immediate-exercise floor for American; discounted intrinsic for European.
    floor = np.maximum(cp * (F - K), 0.0) if american else np.exp(-r * T) * np.maximum(cp * (F - K), 0.0)
    upper = np.full(n, F if american else F * np.exp(-r * T)) if False else (F if american else F * np.exp(-r * T)) * np.ones(n)
    upper = np.where(is_call, F if american else F * np.exp(-r * T), (K if american else K * np.exp(-r * T)))
    reasons[~valid_quote] = "EMPTY_OR_INVALID_QUOTE"
    reasons[valid_quote & (prices < floor - max(1e-8, 1e-7 * F))] = "BELOW_IMMEDIATE_EXERCISE_FLOOR"
    reasons[valid_quote & (prices > upper + max(1e-8, 1e-7 * F))] = "ABOVE_PRICE_UPPER_BOUND"
    candidates = valid_quote & np.isnan(iv) & ~np.isin(reasons, ["BELOW_IMMEDIATE_EXERCISE_FLOOR", "ABOVE_PRICE_UPPER_BOUND"])
    if not np.any(candidates):
        return iv, reasons, {"n_newton_converged": 0, "n_brentq": 0, "n_rejected": int(n - np.sum(candidates))}

    # Endpoint model bounds guard, vectorised in one tree call.
    idx_c = np.flatnonzero(candidates)
    end_vals = lr_price_grid(np.full(len(idx_c), F), K[idx_c], T, r,
                             np.column_stack([np.full(len(idx_c), vmin), np.full(len(idx_c), vmax)]),
                             is_call[idx_c], american, n_lr)
    in_range = (prices[idx_c] >= end_vals[:, 0] - 1e-7 * F) & (prices[idx_c] <= end_vals[:, 1] + 1e-7 * F)
    reasons[idx_c[~in_range]] = "NO_ROOT_IN_RANGE"
    idx_c = idx_c[in_range]
    if not len(idx_c):
        return iv, reasons, {"n_newton_converged": 0, "n_brentq": 0, "n_rejected": int(n - np.sum(np.isfinite(iv)))}

    pre, _ = black76_iv_prefilter(prices[idx_c], F, K[idx_c], T, r, is_call[idx_c], vmin, vmax)
    atm_guess = float(np.nanmedian(pre[np.isfinite(pre)])) if np.any(np.isfinite(pre)) else 0.25
    v = np.where(np.isfinite(pre), pre, atm_guess)
    v = np.clip(v, vmin * 1.05, vmax * 0.95)
    lo = np.full(len(idx_c), vmin)
    hi = np.full(len(idx_c), vmax)
    active = np.arange(len(idx_c))
    converged = np.zeros(len(idx_c), dtype=bool)
    newton_iters = 0
    for it in range(max_iter):
        if not len(active):
            break
        newton_iters = it + 1
        av = np.clip(v[active], vmin, vmax)
        h = np.maximum(1e-4, av * 0.01)
        vm = np.clip(av - h, vmin, vmax)
        vp = np.clip(av + h, vmin, vmax)
        kk = K[idx_c][active]
        cc = is_call[idx_c][active]
        all_v = np.column_stack([vm, av, vp]).ravel()
        all_k = np.repeat(kk, 3)
        all_c = np.repeat(cc, 3)
        p3 = lr_price_grid(np.full(len(all_k), F), all_k, T, r, all_v[:, None], all_c, american, n_lr)
        p3 = p3.reshape(len(active), 3)
        price = p3[:, 1]
        vega = (p3[:, 2] - p3[:, 0]) / np.maximum(vp - vm, 1e-12)
        # Damped Newton, bracketed in price space.
        go_lo = price < prices[idx_c][active]
        lo[active] = np.where(go_lo, np.maximum(lo[active], av), lo[active])
        hi[active] = np.where(~go_lo, np.minimum(hi[active], av), hi[active])
        safe_vega = np.where(vega > 1e-9, vega, np.nan)
        step = (prices[idx_c][active] - price) / safe_vega
        cand = av + np.clip(np.nan_to_num(step, nan=0.0), -0.5, 0.5)
        bad_step = ~np.isfinite(step) | (cand <= lo[active]) | (cand >= hi[active])
        cand = np.where(bad_step, 0.5 * (lo[active] + hi[active]), cand)
        cand = np.clip(cand, lo[active], hi[active])
        done = (np.abs(cand - av) < tol) | (np.abs(p3[:, 1] - prices[idx_c][active]) < np.maximum(1e-9, 1e-6 * prices[idx_c][active]))
        v[active] = cand
        converged[active] = done
        active = active[~done]

    iv[idx_c] = np.where(converged, v, np.nan)
    reasons[idx_c[converged]] = "OK_TREE_NEWTON"
    unresolved = idx_c[~converged]
    n_brentq = 0
    for i in unresolved:
        # Scalar brentq fallback strictly limited to Newton failures.
        target = float(prices[i])
        try:
            root = brentq(lambda vv: lr_price_scalar(F, float(K[i]), T, r, float(vv), bool(is_call[i]), american, n_lr) - target,
                          vmin, vmax, xtol=1e-5, rtol=1e-5, maxiter=25)
            iv[i] = root
            reasons[i] = "OK_TREE_BRENTQ_FALLBACK"
            n_brentq += 1
        except Exception:
            reasons[i] = "NO_ROOT_NEWTON_AND_BRENTQ_FAILED"
    summary = {"n_newton_converged": int(np.sum(converged)), "n_brentq": n_brentq,
               "n_rejected": int(np.sum(~np.isfinite(iv))), "newton_iterations": newton_iters,
               "tree_steps_used": n_lr, "pricer": "LeisenReimer_PP2_vectorised"}
    return iv, reasons, summary
