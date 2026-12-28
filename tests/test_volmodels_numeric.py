import numpy as np

from cnvol.pricing import black76_price
from cnvol.smile import eval_model_slice
from cnvol.volmodels import (bs_cf, cos_call_prices, crr_call_prices, eval_heston_iv,
                             fit_heston_smile, fit_numeric_smile, heston_call_prices,
                             pde_call_price_grid)

F, T, R = 580.0, 0.25, 0.02
K = np.array([480.0, 520.0, 550.0, 580.0, 610.0, 640.0, 680.0])
IS_CALL = K >= F


def test_fourier_cos_prices_match_black76():
    exact = black76_price(F, K, T, R, 0.28, np.ones_like(K, dtype=bool))
    cos = cos_call_prices(F, K, T, R, bs_cf(0.28, T), N=64)
    assert np.max(np.abs(cos - exact)) < 1e-6


def test_binomial_and_pde_prices_approximate_black76():
    exact = black76_price(F, K, T, R, 0.28, np.ones_like(K, dtype=bool))
    crr = crr_call_prices(F, K, T, R, 0.28, steps=120)
    pde = pde_call_price_grid(F, K, T, R, np.array([0.28]))[0]
    assert np.max(np.abs(crr - exact)) < 0.02 * F
    assert np.max(np.abs(pde - exact)) < 0.005 * F


def test_heston_reduces_to_black_scholes_with_small_vol_of_vol():
    exact = black76_price(F, K, T, R, 0.28, np.ones_like(K, dtype=bool))
    heston = heston_call_prices(F, K, T, R, 0.28 ** 2, 2.0, 0.28 ** 2, 0.01, 0.0)
    assert np.max(np.abs(heston - exact)) < 0.02


def test_fit_numeric_models_returns_smile_params():
    prices = black76_price(F, K, T, R, 0.28, IS_CALL)
    for model in ("PDE", "FOURIER", "BINOMIAL"):
        res = fit_numeric_smile(model, F, T, K, prices, IS_CALL, np.ones(len(K)), R)
        assert res["params"]["numeric_model"]
        iv = eval_model_slice(model, res["params"], F, T, np.array([F * 0.9, F, F * 1.1]))
        assert np.all(np.isfinite(iv)) and np.all(iv > 0.05)


def test_fit_heston_smile_recovers_synthetic_smile():
    hp = {"v0": 0.05, "kappa": 1.2, "theta": 0.07, "sigma": 0.5, "rho": -0.6}
    iv = eval_heston_iv(F, K, T, R, hp)
    assert np.all(np.isfinite(iv)) and np.all(iv > 0.1)
    res = fit_heston_smile(F, T, R, K, iv, np.ones(len(K)), None, restart_cap=1)
    assert res["rmse_vol"] is not None and res["rmse_vol"] < 0.005
    params = dict(res["params"], r=R)
    model_iv = eval_model_slice("HESTON", params, F, T, np.array([F * 0.9, F, F * 1.1]))
    assert np.all(np.isfinite(model_iv)) and np.all(model_iv > 0.1)


def test_view_state_carries_basis_rows():
    from cnvol.pipeline import build_view_state
    state = {"seq": 1, "products": {}, "basis": {"headers": ["Exchange"], "rows": [["SHFE", "au", "au2701", "au2701",
             "786.4", "0", "0", "1180", "4559", "2027-01-15", "18", "-", "-", "2026-12-28"]],
             "updated_at": "2026-12-28T22:00:00+08:00", "source": "openctp", "error": None, "count": 1}}
    spec = {"panels": [], "glossary": {}}
    view = build_view_state(state, spec)
    assert len(view["basis_rows"]) == 1 and view["basis_rows"][0][2] == "au2701"
    assert view["basis_meta"]["source"] == "openctp" and view["basis_meta"]["count"] == 1
