"""DeltaLab engine migrated into the terminal: delta-hedge backtests on TqSdk daily bars."""
from __future__ import annotations

import math
from typing import Any

import numpy as np

from .hedge import FixedFreqStrategy, HedgeBacktest, SigmaBandStrategy
from .option_vanilla import OptionVanilla


def _fmt(v: Any, nd: int = 2) -> str:
    try:
        f = float(v)
        return f"{f:.{nd}f}" if math.isfinite(f) else ""
    except Exception:
        return ""


class DeltaLabEngine:
    """Vanilla BSM option with finite-difference Greeks, hedged dynamically on TqSdk daily closes."""

    version = "1.0.0"
    default_horizon_days = 21

    def run(self, product: str, surface_state: dict[str, Any], router: Any, as_of_iso: str) -> dict[str, Any]:
        product = product.upper()
        atm_tenors = surface_state.get("atm_tenors") or {}
        iv = atm_tenors.get("30") or atm_tenors.get("60") or atm_tenors.get("90")
        if iv is None:
            slices = surface_state.get("slices") or []
            iv = float(np.mean([s["atm_iv"] for s in slices if s.get("atm_iv") is not None])) if slices else None
        if iv is None or not math.isfinite(float(iv)) or float(iv) <= 0:
            return {"ok": False, "error": "NO_SURFACE_ATM_IV", "summary_rows": [], "daily_rows": [], "chart": {}}
        bars = []
        try:
            raw = router.futures_kline(f"{product}0", end=as_of_iso[:10])
            for b in raw:
                px = b.get("settle") or b.get("close")
                if b.get("date") and b["date"] <= as_of_iso[:10] and px is not None and float(px) > 0:
                    bars.append({"date": str(b["date"]), "price": float(px)})
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "error": f"TQSDK_KLINE_FAILED: {type(exc).__name__}: {str(exc)[:120]}",
                    "summary_rows": [], "daily_rows": [], "chart": {}}
        bars.sort(key=lambda x: x["date"])
        bars = bars[-(self.default_horizon_days + 1):]
        if len(bars) < 5:
            return {"ok": False, "error": "INSUFFICIENT_TQSDK_HISTORY", "summary_rows": [], "daily_rows": [], "chart": {}}
        horizon = len(bars) - 1
        prices = [b["price"] for b in bars]
        dates = [b["date"] for b in bars]
        S0 = prices[0]
        strike = round(S0 / 5.0) * 5.0 if S0 > 50 else round(S0, 2)
        r_rate = 0.02
        specs = [
            ("Short Call Daily", FixedFreqStrategy(1), 1, 1),
            ("Short Call Band", SigmaBandStrategy(k=0.5, sigma_source="implied"), 1, 1),
            ("Long Call Daily", FixedFreqStrategy(1), -1, 1),
            ("Long Put Band", SigmaBandStrategy(k=0.5, sigma_source="realized"), -1, -1),
        ]
        summary_rows: list[list[str]] = []
        chart_series: list[dict[str, Any]] = []
        daily_rows: list[list[str]] = []
        first_res: dict[str, Any] | None = None
        for name, strat, pos, cp in specs:
            opt = OptionVanilla(s0=S0, k=strike, t_days=horizon, sigma=float(iv), cp=cp, r=r_rate, q=0.0)
            bt = HedgeBacktest(opt, prices, tc_rate=0.0, position=pos, quantity=1.0, multiplier=0.0,
                               strategy=strat, slippage_bps=0.0)
            res = bt.run()
            if first_res is None:
                first_res = res
            summary_rows.append([name, _fmt(res["option_pnl"], 3), _fmt(res["hedge_pnl"], 3), _fmt(res["total_pnl"], 3),
                                 _fmt(res["hedging_error"], 3), _fmt(res["total_tc"], 3),
                                 _fmt(res["max_drawdown"], 3), str(res["hedge_count"])])
            chart_series.append({
                "name": name,
                "cum_pnl": [round(float(x), 4) for x in res["cumulative_pnl"].tolist()],
                "delta_target": [round(float(x), 4) for x in (res["delta"] * 1.0 * pos).tolist()],
                "shares": [round(float(x), 4) for x in res["shares"].tolist()],
                "gamma": [round(float(x), 6) for x in res["gamma"].tolist()],
                "vega": [round(float(x), 6) for x in res["vega"].tolist()],
                "theta": [round(float(x), 6) for x in res["theta"].tolist()],
            })
        if first_res is not None:
            for i in range(len(dates)):
                daily_rows.append([dates[i], _fmt(prices[i], 2), _fmt(first_res["opt_value"][i], 3),
                                   _fmt(first_res["delta"][i], 4), _fmt(first_res["shares"][i], 3),
                                   _fmt(first_res["hedge_daily"][i], 3), _fmt(first_res["option_daily"][i], 3),
                                   _fmt(first_res["cumulative_pnl"][i], 3)])
        return {
            "ok": True, "schema_version": "1.0.0", "engine": "DeltaLab_vanilla_bsm_delta_hedge",
            "engine_badge": "DeltaLab BSM", "product": product, "as_of": as_of_iso,
            "source": "tqsdk_kline_main_continuous",
            "underlying_series": f"KQ.m@{product}0 daily settlement/last close", "horizon_days": horizon,
            "entry_date": dates[0], "expiry_date": dates[-1], "spot_entry": S0, "spot_last": prices[-1],
            "strike": strike, "implied_vol": float(iv), "realised_vol": first_res["realized_vol"] if first_res else None,
            "vol_spread": (float(iv) - first_res["realized_vol"]) if first_res else None,
            "summary_rows": summary_rows, "daily_rows": daily_rows,
            "chart": {"dates": dates, "spot": [round(p, 3) for p in prices], "series": chart_series},
        }
