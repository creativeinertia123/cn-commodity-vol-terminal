"""Numerical volatility models: Heston (Fourier/COS calibrated), and Black-76 IV engines
built from a Fourier cosine expansion, a Crank-Nicolson finite difference PDE and a
Cox-Ross-Rubinstein binomial tree. All models fit slice data in price/IV space."""
from __future__ import annotations

import math
from typing import Any

import numpy as np
from scipy.optimize import least_squares
from scipy.special import gammaln

from .pricing import black76_price, black76_vega

NUMERIC_MODELS = {
    "FOURIER": "cos",
    "PDE": "crank_nicolson",
    "BINOMIAL": "crr",
}


def black76_implied_vol(prices: np.ndarray, F: float, K: np.ndarray, T: float, r: float,
                        is_call: np.ndarray, vol_min: float = 0.005, vol_max: float = 3.0,
                        iters: int = 40) -> np.ndarray:
    """Vectorised Black-76 implied vol by bracketed Newton; NaN where no root exists."""
    prices = np.asarray(prices, dtype=float)
    K = np.asarray(K, dtype=float)
    is_call = np.asarray(is_call, dtype=bool)
    T = max(float(T), 1e-8)
    intrinsic = math.exp(-r * T) * np.maximum(np.where(is_call, F - K, K - F), 0.0)
    pmax = black76_price(F, K, T, r, vol_max, is_call)
    valid = np.isfinite(prices) & (prices > intrinsic + 1e-10) & (prices <= pmax + 1e-8) & (K > 0)
    lo = np.full(K.shape, vol_min)
    hi = np.full(K.shape, vol_max)
    v = np.clip(np.full(K.shape, 0.25), lo, hi)
    for _ in range(iters):
        p = black76_price(F, K, T, r, v, is_call)
        vega = np.maximum(black76_vega(F, K, T, r, v), 1e-10)
        lo = np.where(p < prices, np.maximum(lo, v), lo)
        hi = np.where(p > prices, np.minimum(hi, v), hi)
        v_new = v + (prices - p) / vega
        bad = (~np.isfinite(v_new)) | (v_new <= lo) | (v_new >= hi)
        step_v = np.where(bad, 0.5 * (hi - lo), np.abs(v_new - v))
        v = np.where(bad, 0.5 * (lo + hi), v_new)
        if valid.any() and float(np.max(step_v[valid])) < 1e-6:
            break
    return np.where(valid, v, np.nan)


def _call_to_flag_prices(call: np.ndarray, F: float, K: np.ndarray, T: float, r: float,
                         is_call: np.ndarray) -> np.ndarray:
    df = math.exp(-r * T)
    return np.where(is_call, call, call - df * (F - K))


def bs_cf(sigma: float, T: float):
    """Characteristic function of y = ln(F_T/F) under Black-76 (futures log-return)."""
    s2T = max(float(sigma), 1e-6) ** 2 * max(float(T), 1e-8)

    def cf(u: np.ndarray) -> np.ndarray:
        u = np.asarray(u, dtype=float)
        return np.exp(1j * u * (-0.5 * s2T) - 0.5 * s2T * u * u)

    return cf


def _cf_moments(cf) -> tuple[float, float]:
    h = 1e-4
    f0 = complex(cf(np.array([0.0]))[0])
    fp = complex(cf(np.array([h]))[0])
    fm = complex(cf(np.array([-h]))[0])
    c1 = float(np.imag((fp - fm) / (2.0 * h)))
    m2 = float(-np.real((fp - 2.0 * f0 + fm) / (h * h)))
    return c1, max(m2 - c1 * c1, 1e-9)


def cos_call_prices(F: float, K: np.ndarray, T: float, r: float, cf, N: int = 64, L: float = 10.0,
                    moments: tuple[float, float] | None = None) -> np.ndarray:
    """Fourier cosine (COS, Fang-Oosterlee) call prices on futures for strikes K."""
    K = np.atleast_1d(np.asarray(K, dtype=float))
    T = max(float(T), 1e-8)
    c1, c2 = moments if moments is not None else _cf_moments(cf)
    sd = math.sqrt(max(c2, 1e-10))
    a = c1 - L * sd
    b = c1 + L * sd
    d = b - a
    k = np.arange(N, dtype=float)
    om = k * math.pi / d
    phi = cf(om)
    weight = np.real(phi * np.exp(-1j * om * a))
    weight[0] *= 0.5
    logkf = np.log(K / max(F, 1e-12))
    c = np.maximum(a, logkf)[None, :]
    w = om[:, None]
    exp_b = math.exp(b)
    exp_c = np.exp(c)
    cos_b = np.cos(w * (b - a))
    sin_b = np.sin(w * (b - a))
    cos_c = np.cos(w * (c - a))
    sin_c = np.sin(w * (c - a))
    with np.errstate(divide="ignore", invalid="ignore"):
        chi = (cos_b * exp_b - cos_c * exp_c + w * (sin_b * exp_b - sin_c * exp_c)) / (1.0 + w * w)
        psi = (sin_b - sin_c) / w
    chi[0, :] = exp_b - exp_c[0, :]
    psi[0, :] = b - c[0, :]
    vk = F * chi - K[None, :] * psi
    prices = math.exp(-r * T) * (2.0 / d) * (weight @ vk)
    return prices


def crr_call_prices(F: float, K: np.ndarray, T: float, r: float, sigma: float, steps: int = 80) -> np.ndarray:
    """European Cox-Ross-Rubinstein binomial call prices on a futures underlying, vectorised over strikes."""
    K = np.atleast_1d(np.asarray(K, dtype=float))
    T = max(float(T), 1e-8)
    s = max(float(sigma), 1e-6)
    n = max(int(steps), 1)
    dt = T / n
    u = math.exp(s * math.sqrt(dt))
    d = 1.0 / u
    p = 1.0 / (1.0 + u)
    k = np.arange(n + 1, dtype=float)
    log_w = (gammaln(n + 1.0) - gammaln(k + 1.0) - gammaln(n - k + 1.0)
             + k * math.log(p) + (n - k) * math.log(1.0 - p))
    w = np.exp(log_w)
    f_nodes = F * np.exp(s * math.sqrt(dt) * (2.0 * k - n))
    payoff = np.maximum(f_nodes[None, :] - K[:, None], 0.0)
    return math.exp(-r * T) * (payoff @ w)


def pde_call_price_grid(F: float, K: np.ndarray, T: float, r: float, sigmas: np.ndarray,
                        is_call: np.ndarray | None = None, nx: int = 61, nt: int = 24) -> np.ndarray:
    """Crank-Nicolson finite difference call prices (in log forward space) for a sigma grid x strikes.

    Returns array of shape (len(sigmas), len(K)). Put prices follow from put-call parity when requested.
    """
    K = np.atleast_1d(np.asarray(K, dtype=float))
    sig = np.atleast_1d(np.asarray(sigmas, dtype=float))
    T = max(float(T), 1e-8)
    nk = len(K)
    ns = len(sig)
    nx = int(nx) if int(nx) % 2 == 1 else int(nx) + 1
    m = max(abs(float(np.log(np.min(K) / F))), abs(float(np.log(np.max(K) / F)))) + 4.0 * float(np.max(sig)) * math.sqrt(T) + 0.05
    x = np.linspace(-m, m, nx)
    dx = x[1] - x[0]
    centre = (nx - 1) // 2
    dt = T / int(nt)
    # Columns: every (sigma, strike) pair.
    s2 = np.repeat(sig * sig, nk)
    kcol = np.tile(K, ns)
    ncol = len(s2)
    dx2 = dx * dx
    lower = s2 / (2.0 * dx2) + s2 / (4.0 * dx)
    diag = -s2 / dx2 - r
    upper = s2 / (2.0 * dx2) - s2 / (4.0 * dx)
    a_imp = np.broadcast_to(-0.5 * dt * lower, (nx, ncol)).copy()
    b_imp = np.broadcast_to(1.0 - 0.5 * dt * diag, (nx, ncol)).copy()
    c_imp = np.broadcast_to(-0.5 * dt * upper, (nx, ncol)).copy()
    a_exp = 0.5 * dt * lower
    b_exp = 1.0 + 0.5 * dt * diag
    c_exp = 0.5 * dt * upper
    spots = F * np.exp(x)  # (nx,)
    v = np.maximum(spots[:, None] - kcol[None, :], 0.0)
    upper_bound_spot = F * math.exp(m)
    a_imp[0, :] = 0.0
    c_imp[0, :] = 0.0
    b_imp[0, :] = 1.0
    a_imp[-1, :] = 0.0
    c_imp[-1, :] = 0.0
    b_imp[-1, :] = 1.0
    for step in range(1, int(nt) + 1):
        tau = step * dt
        df = math.exp(-r * tau)
        rhs = b_exp * v
        rhs[1:-1, :] += a_exp * v[:-2, :] + c_exp * v[2:, :]
        rhs[0, :] = 0.0
        rhs[-1, :] = df * (upper_bound_spot - kcol)
        # explicit boundary contribution at the far node for step-1 half-step is absorbed in rhs[-2]
        rhs[-2, :] += 0.0
        v = _thomas_vec(a_imp, b_imp, c_imp, rhs)
    call = v[centre, :].reshape(ns, nk)
    if is_call is not None:
        flag = np.asarray(is_call, dtype=bool)[None, :]
        dfT = math.exp(-r * T)
        call = np.where(flag, call, call - dfT * (F - K[None, :]))
    return call


def _thomas_vec(a: np.ndarray, b: np.ndarray, c: np.ndarray, d: np.ndarray) -> np.ndarray:
    n = b.shape[0]
    cp = np.empty_like(d)
    dp = np.empty_like(d)
    cp[0] = c[0] / b[0]
    dp[0] = d[0] / b[0]
    for i in range(1, n):
        denom = b[i] - a[i] * cp[i - 1]
        cp[i] = c[i] / denom
        dp[i] = (d[i] - a[i] * dp[i - 1]) / denom
    out = np.empty_like(d)
    out[-1] = dp[-1]
    for i in range(n - 2, -1, -1):
        out[i] = dp[i] - cp[i] * out[i + 1]
    return out


def heston_cf(u: np.ndarray, T: float, v0: float, kappa: float, theta: float, sigma: float, rho: float) -> np.ndarray:
    """Little-trap Heston characteristic function of y = ln(F_T/F) under the futures (zero-drift) measure."""
    u = np.asarray(u, dtype=float)
    iu = 1j * u
    kappa = float(kappa)
    theta = float(theta)
    sigma = max(float(sigma), 0.02)
    rho = float(np.clip(rho, -0.999, 0.999))
    v0 = max(float(v0), 1e-6)
    d = np.sqrt((rho * sigma * iu - kappa) ** 2 + sigma ** 2 * (iu + u * u))
    g = (kappa - rho * sigma * iu - d) / (kappa - rho * sigma * iu + d)
    edt = np.exp(-d * T)
    c = (kappa * theta / (sigma * sigma)) * ((kappa - rho * sigma * iu - d) * T - 2.0 * np.log((1.0 - g * edt) / (1.0 - g)))
    dcoef = (kappa - rho * sigma * iu - d) / (sigma * sigma) * (1.0 - edt) / (1.0 - g * edt)
    return np.exp(c + dcoef * v0)


def heston_cf_fn(T: float, v0: float, kappa: float, theta: float, sigma: float, rho: float):
    def cf(u: np.ndarray) -> np.ndarray:
        return heston_cf(u, T, v0, kappa, theta, sigma, rho)
    return cf


def heston_call_prices(F: float, K: np.ndarray, T: float, r: float, v0: float, kappa: float,
                       theta: float, sigma: float, rho: float, N: int = 48, L: float = 10.0) -> np.ndarray:
    cf = heston_cf_fn(T, v0, kappa, theta, sigma, rho)
    return cos_call_prices(F, K, T, r, cf, N=N, L=L)


def eval_heston_iv(F: float, K: np.ndarray, T: float, r: float, params: dict[str, Any]) -> np.ndarray:
    K = np.atleast_1d(np.asarray(K, dtype=float))
    call = heston_call_prices(F, K, T, r, params["v0"], params["kappa"], params["theta"],
                              params["sigma"], params["rho"])
    is_call = K >= F
    df = math.exp(-r * T)
    px = np.where(is_call, call, call - df * (F - K))
    return black76_implied_vol(px, F, K, T, r, is_call)


def fit_heston_smile(F: float, T: float, r: float, K: np.ndarray, iv: np.ndarray,
                     weights: np.ndarray, prior: dict[str, Any] | None, restart_cap: int = 2) -> dict[str, Any]:
    """Least-squares Heston calibration to slice implied vols via COS pricing."""
    K = np.asarray(K, dtype=float)
    iv = np.asarray(iv, dtype=float)
    ok = np.isfinite(iv) & (K > 0)
    if int(np.sum(ok)) < 3:
        raise RuntimeError("HESTON_INSUFFICIENT_VALID_IV")
    K, iv = K[ok], iv[ok]
    w = np.maximum(np.asarray(weights, dtype=float)[ok], 1e-12)
    wnorm = w / max(float(np.sum(w)), 1e-12) * len(w)
    sw = np.sqrt(np.maximum(wnorm, 0.05))
    atm = float(iv[int(np.argmin(np.abs(np.log(K / F))))])
    v_atm = float(np.clip(atm * atm, 0.004, 1.5))
    lo = np.array([1e-3, 0.05, 1e-3, 0.02, -0.95])
    hi = np.array([2.0, 10.0, 2.0, 3.0, 0.95])
    starts = [[v_atm, 1.5, v_atm, 0.6, -0.3]]
    if prior and all(k in prior for k in ("v0", "kappa", "theta", "sigma", "rho")):
        starts.insert(0, [float(prior[k]) for k in ("v0", "kappa", "theta", "sigma", "rho")])
    if restart_cap > 1:
        starts.append([v_atm, 0.5, v_atm, 0.3, 0.2])

    def resid(x: np.ndarray) -> np.ndarray:
        try:
            miv = eval_heston_iv(F, K, T, r, {"v0": x[0], "kappa": x[1], "theta": x[2], "sigma": x[3], "rho": x[4]})
        except Exception:
            return np.full(len(K), 10.0)
        err = np.where(np.isfinite(miv), miv - iv, 0.5)
        return err * sw

    best = None
    for x0 in starts[: max(1, int(restart_cap))]:
        x0 = np.clip(np.asarray(x0, dtype=float), lo + 1e-6, hi - 1e-6)
        try:
            res = least_squares(resid, x0, bounds=(lo, hi), max_nfev=60, ftol=1e-7, xtol=1e-7)
        except Exception:
            continue
        cost = float(np.sum(res.fun ** 2))
        if best is None or cost < best[0]:
            best = (cost, res.x)
        if best is not None:
            x_try = [float(v) for v in best[1]]
            pred_try = eval_heston_iv(F, K, T, r, {"v0": x_try[0], "kappa": x_try[1], "theta": x_try[2],
                                                    "sigma": x_try[3], "rho": x_try[4]})
            ok_try = np.isfinite(pred_try)
            if np.any(ok_try) and float(np.sqrt(np.mean(np.square(pred_try[ok_try] - iv[ok_try])))) < 0.002:
                break
    if best is None:
        raise RuntimeError("HESTON_FIT_FAILED")
    x = [float(v) for v in best[1]]
    params = {"v0": x[0], "kappa": x[1], "theta": x[2], "sigma": x[3], "rho": x[4]}
    pred = eval_heston_iv(F, K, T, r, params)
    valid = np.isfinite(pred)
    rmse = float(np.sqrt(np.mean(np.square(pred[valid] - iv[valid])))) if np.any(valid) else None
    return {"params": params, "rmse_vol": rmse}


def fit_numeric_smile(model: str, F: float, T: float, K: np.ndarray, P: np.ndarray, C: np.ndarray,
                      weights: np.ndarray, r: float) -> dict[str, Any]:
    """Implied vol from the chosen numerical pricing engine per strike, then weighted quadratic smile."""
    model = str(model).upper()
    if model not in NUMERIC_MODELS:
        raise RuntimeError(f"UNKNOWN_NUMERIC_MODEL:{model}")
    K = np.asarray(K, dtype=float)
    P = np.asarray(P, dtype=float)
    C = np.asarray(C, dtype=bool)
    iv_mkt = black76_implied_vol(P, F, K, T, r, C)
    ok0 = np.isfinite(iv_mkt)
    if int(np.sum(ok0)) < 3:
        raise RuntimeError(f"{model}_INSUFFICIENT_VALID_IV")
    lo = max(0.01, float(np.min(iv_mkt[ok0])) * 0.7 - 0.01)
    hi = min(3.0, float(np.max(iv_mkt[ok0])) * 1.3 + 0.01)
    if model == "PDE":
        grid = np.linspace(lo, hi, 13)
        prices_grid = pde_call_price_grid(F, K, T, r, grid, is_call=C)
    elif model == "BINOMIAL":
        grid = np.linspace(lo, hi, 41)
        calls = np.array([crr_call_prices(F, K, T, r, s) for s in grid])
        prices_grid = np.array([_call_to_flag_prices(calls[i], F, K, T, r, C) for i in range(len(grid))])
    else:
        grid = np.linspace(lo, hi, 41)
        calls = np.array([cos_call_prices(F, K, T, r, bs_cf(s, T), N=48) for s in grid])
        prices_grid = np.array([_call_to_flag_prices(calls[i], F, K, T, r, C) for i in range(len(grid))])
    ivs = np.full(len(K), np.nan, dtype=float)
    for j in range(len(K)):
        col = prices_grid[:, j]
        if not np.all(np.isfinite(col)):
            continue
        order = np.argsort(col)
        xs = col[order]
        if xs[-1] <= xs[0]:
            continue
        if P[j] < xs[0] or P[j] > xs[-1]:
            continue
        ivs[j] = float(np.interp(P[j], xs, grid[order]))
    ok = np.isfinite(ivs)
    if int(np.sum(ok)) < 3:
        raise RuntimeError(f"{model}_INSUFFICIENT_VALID_IV")
    k = np.log(np.maximum(K[ok], 1e-12) / max(F, 1e-12))
    w = np.maximum(np.asarray(weights, dtype=float)[ok], 1e-12)
    A = np.column_stack([np.ones_like(k), k, k * k])
    coef, *_ = np.linalg.lstsq(A * np.sqrt(w)[:, None], ivs[ok] * np.sqrt(w), rcond=None)
    fitted = A @ coef
    rmse = float(np.sqrt(np.mean(np.square(fitted - ivs[ok]))))
    return {"params": {"a": float(coef[0]), "b": float(coef[1]), "c": float(coef[2]),
                       "numeric_model": NUMERIC_MODELS[model]},
            "rmse_vol": rmse}
