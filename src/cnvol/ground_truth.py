from __future__ import annotations

import math
from typing import Any

from scipy.special import ndtr


def _n(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def haug_black76_price(F: float, K: float, T: float, r: float, sigma: float, is_call: bool) -> float:
    """Haug Black-76 futures option closed form (discount factor exp(-rT))."""
    df = math.exp(-r * T)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * math.sqrt(T))
    d2 = d1 - sigma * math.sqrt(T)
    if is_call:
        return float(df * (F * float(ndtr(d1)) - K * float(ndtr(d2))))
    return float(df * (K * float(ndtr(-d2)) - F * float(ndtr(-d1))))


def haug_black76_delta(F: float, K: float, T: float, r: float, sigma: float, is_call: bool) -> float:
    """Haug futures-price delta (discounted by exp(-rT))."""
    df = math.exp(-r * T)
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * math.sqrt(T))
    return float(df * float(ndtr(d1))) if is_call else float(-df * float(ndtr(-d1)))


def haug_black76_vega(F: float, K: float, T: float, r: float, sigma: float) -> float:
    """Vega per unit volatility; divide by 100 for 1 vol point."""
    d1 = (math.log(F / K) + 0.5 * sigma * sigma * T) / (sigma * math.sqrt(T))
    return float(F * math.exp(-r * T) * _n(d1) * math.sqrt(T))


def quantlib_black76(F: float, K: float, T: float, r: float, sigma: float, is_call: bool) -> dict[str, float]:
    import QuantLib as ql
    df = math.exp(-r * T)
    payoff = ql.PlainVanillaPayoff(ql.Option.Call if is_call else ql.Option.Put, K)
    calc = ql.BlackCalculator(payoff, F, sigma * math.sqrt(T), df)
    return {"price": float(calc.value()), "delta": float(calc.deltaForward()), "vega": float(calc.vega(T))}


def check_ground_truth(cases: list[tuple[float, float, float, float, float]] | None = None) -> dict[str, Any]:
    cases = cases or [(570.0, 560.0, 45.0 / 243.0, 0.02, 0.28), (570.0, 620.0, 30.0 / 243.0, 0.02, 0.35),
                      (2800.0, 2900.0, 90.0 / 365.0, 0.025, 0.22)]
    rows = []
    max_p, max_d, max_v = 0.0, 0.0, 0.0
    for F, K, T, r, sig in cases:
        for call in (True, False):
            hp = haug_black76_price(F, K, T, r, sig, call)
            hd = haug_black76_delta(F, K, T, r, sig, call)
            hv = haug_black76_vega(F, K, T, r, sig)
            qlr = quantlib_black76(F, K, T, r, sig, call)
            from .pricing import black76_price
            bp = float(black76_price(F, K, T, r, sig, call))
            dp = abs(hp - qlr["price"])
            dd = abs(hd - qlr["delta"])
            dv = abs(hv - qlr["vega"])
            max_p, max_d, max_v = max(max_p, dp), max(max_d, dd), max(max_v, dv)
            rows.append({"F": F, "K": K, "call": call, "haug_price": hp, "our_black76": bp, "quantlib_price": qlr["price"],
                         "haug_quantlib_price_abs_diff": dp, "delta_abs_diff": dd, "vega_abs_diff": dv,
                         "our_black76_haug_abs_diff": abs(bp - hp)})
    return {"formula_sources": ["Haug Black-76 closed form", "QuantLib BlackCalculator (BSD-3-Clause reference)"],
            "max_price_abs_diff": max_p, "max_delta_abs_diff": max_d, "max_vega_abs_diff": max_v,
            "passed": max_p < 1e-8 and max_d < 1e-9 and max_v < 1e-6, "rows": rows}
