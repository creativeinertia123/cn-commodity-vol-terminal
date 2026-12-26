import numpy as np

from cnvol.calibration import CalibrationEngine
from cnvol.greeks import GreeksEngine
from cnvol.pricing import black76_price, invert_tree_iv, lr_price_scalar
from cnvol.smile import BlendedSurface
from cnvol.util import load_json, ROOT


def test_lr_tree_and_vectorised_newton(budgets):
    F, T, r, vol = 570.0, 45 / 243, 0.02, 0.32
    K = np.linspace(450, 700, 40)
    C = K >= F
    b76 = black76_price(F, K, T, r, np.full_like(K, vol), C)
    tree = np.array([lr_price_scalar(F, float(k), T, r, vol, bool(c), False, 201) for k, c in zip(K, C)])
    assert np.max(np.abs(tree - b76) / np.maximum(b76, 1.0)) < 2e-4
    # Self-consistent American inversion
    from cnvol.pricing import lr_price_grid
    am_prices = lr_price_grid(np.full(len(K), F), K, T, r, np.full((len(K), 1), vol), C, True, 201)[:, 0]
    iv, reasons, summary = invert_tree_iv(am_prices, F, K, T, r, C, "american", budgets)
    assert np.nanmax(np.abs(iv - vol)) < 1e-4 and summary["n_rejected"] == 0
    # Below immediate exercise floor returns NaN with explicit reason code.
    bad = am_prices.copy()
    bad[0] = max(K[0] - F, 0.0) - 10.0  # OTM call negative price also invalid
    bad[1] = max(F - K[1], 0.0) - 5.0 if K[1] < F else -1.0
    iv2, reasons2, _ = invert_tree_iv(bad, F, K, T, r, C, "american", budgets)
    assert np.isnan(iv2[0]) and reasons2[0] in ("BELOW_IMMEDIATE_EXERCISE_FLOOR", "EMPTY_OR_INVALID_QUOTE")


def test_hybrid_seam_monotone_and_incremental(synthetic_sc_snapshot, products_cfg, budgets):
    ce = CalibrationEngine(products_cfg, budgets)
    s1 = ce.run("SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"])
    models = [(sl["tenor_days"], sl["model"]) for sl in s1["slices"]]
    for tenor, model in models:
        if tenor < 55:
            assert model == "SABR"
    # Far liquid slices should be SVI unless butterfly fallback explicitly reasoned.
    far = [sl for sl in s1["slices"] if sl["tenor_days"] >= 55 and sl["n_strikes"] >= 8]
    assert far and all(sl["model"] == "SVI" for sl in far)
    assert isinstance(s1["seam_location"], dict)
    grid = s1["surface_grid"]
    W = np.asarray(grid["w_grid"])
    assert np.all(np.diff(W, axis=0) >= -1e-12), "calendar total variance must be non-decreasing in T"

    s2 = ce.run("SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"], prior_state=s1)
    assert all(not sl["refit"] and sl["staleness_cycles"] == 1 for sl in s2["slices"])

    import copy
    moved = copy.deepcopy(synthetic_sc_snapshot)
    target_exp = moved["rows"][0]["expiry"]
    for r in moved["rows"]:
        if r["expiry"] == target_exp:
            r["price"] *= 1.03
    s3 = ce.run("SC", moved, moved["as_of"], prior_state=s2)
    for sl in s3["slices"]:
        if sl["expiry"] == target_exp:
            assert sl["refit"] and sl["staleness_cycles"] == 0
        else:
            assert not sl["refit"] and sl["staleness_cycles"] == 2


def test_bumped_greeks_signs_and_scenarios(synthetic_sc_snapshot, products_cfg, budgets):
    ce = CalibrationEngine(products_cfg, budgets)
    surf = ce.run("SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"])
    ge = GreeksEngine(load_json(ROOT / "config/greeks.json"))
    pos = [{"symbol": "x", "product": "SC", "strike": 570.0, "T": 0.2, "option_type": "C", "quantity": 1, "multiplier": 1, "style": "european", "expiry": "2026-12-01"}]
    out = ge.run("SC", surf, pos)
    leg = out["legs"][0]
    assert leg["delta"] > 0 and leg["gamma"] > 0 and leg["vega"] > 0 and leg["theta"] < 0
    assert out["higher_order_status"] == "experimental"
    p_up = next(x["pnl"] for x in out["scenarios"] if x["scenario"] == "Parallel vol up 5")
    assert p_up > 0
