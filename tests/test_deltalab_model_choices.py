from __future__ import annotations

from datetime import date, timedelta

from cnvol.calibration import CalibrationEngine
from cnvol.deltalab import DeltaLabEngine, FixedFreqStrategy, HedgeBacktest, OptionVanilla
from cnvol.util import ROOT, load_json


def _products():
    return load_json(ROOT / "config/products.json")["products"]


def test_vol_model_choices_auto_sabr_svi_flat(synthetic_sc_snapshot, budgets):
    auto = CalibrationEngine(_products(), budgets).run("SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"])
    assert auto["model_choice"] == "AUTO"
    sabr = CalibrationEngine(_products(), budgets).run("SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"], model_choice="SABR")
    assert sabr["model_choice"] == "SABR" and all(s["model"] == "SABR" for s in sabr["slices"])
    svi = CalibrationEngine(_products(), budgets).run("SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"], model_choice="SVI")
    assert svi["model_choice"] == "SVI" and all(s["model"] in ("SVI", "SABR") for s in svi["slices"])
    flat = CalibrationEngine(_products(), budgets).run("SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"], model_choice="FLAT")
    assert flat["model_choice"] == "FLAT" and all(s["model"] == "FLAT" for s in flat["slices"])


def test_deltalab_hedge_backtest_uses_tqsdk_kline(synthetic_sc_snapshot, budgets):
    surf = CalibrationEngine(_products(), budgets).run("SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"])

    class StubRouter:
        def futures_kline(self, symbol, end=None):
            d0 = date(2026, 5, 1)
            return [{"date": (d0 + timedelta(days=i)).isoformat(), "close": 570.0 + 0.5 * i + (i % 3)}
                    for i in range(40)]

    out = DeltaLabEngine().run("SC", surf, StubRouter(), synthetic_sc_snapshot["as_of"])
    assert out["ok"] and out["engine_badge"] == "DeltaLab BSM"
    assert len(out["summary_rows"]) == 4 and len(out["daily_rows"]) == 22
    assert all(len(r) == 8 for r in out["summary_rows"]) and all(len(r) == 8 for r in out["daily_rows"])
    assert len(out["chart"]["series"]) == 4 and len(out["chart"]["spot"]) == 22
    opt = OptionVanilla(s0=570.0, k=570.0, t_days=21, sigma=0.3, cp=1)
    res = HedgeBacktest(opt, out["chart"]["spot"], strategy=FixedFreqStrategy(1), position=1).run()
    assert set(("total_pnl", "hedging_error", "hedge_count", "max_drawdown")).issubset(res)
