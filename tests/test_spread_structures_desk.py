from datetime import date, datetime, timedelta

import numpy as np

from cnvol.calendar import MarketCalendar
from cnvol.desk import DeskEngine
from cnvol.spread import SpreadDeskEngine
from cnvol.structures import StructuresEngine
from cnvol.util import ROOT, TZ_SHANGHAI, load_json


class FakeRouter:
    def __init__(self, n_days=100, last_trade="2026-12-25"):
        self.bars = {}
        d = date(2026, 1, 1)
        end = date.fromisoformat(last_trade)
        days = []
        while d <= end:
            if d.weekday() < 5:
                days.append(d)
            d += timedelta(days=1)
        days = days[-n_days:]
        for sym, base, slope in (("SC2706", 580.0, 0.4), ("SC2709", 560.0, 0.1)):
            rows = []
            for i, day in enumerate(days):
                p = base + slope * i + (40.0 if i == len(days) - 1 and sym == "SC2706" else 0.0)
                rows.append({"date": day.isoformat(), "symbol": sym, "close": p, "settle": p, "volume": 100 + i, "open_interest": 500 + i})
            self.bars[sym] = rows

    def futures_kline(self, symbol, start=None, end=None):
        return [b for b in self.bars.get(symbol, []) if (not start or b["date"] >= start) and (not end or b["date"] <= end)]

    def official_futures_map(self, exchange, trade_date):
        return {}


def test_spread_z_uses_only_strictly_past_observations(products_cfg):
    cfg = {"z_windows": [7, 20], "reference_window": 20, "stretch": 2.0, "min_history": 60, "history_length": 120, "max_pairs_per_product": 50}
    snap = {"source_meta": {"trade_date": "2026-12-25", "price_basis": "settle"}, "rows": [
        {"underlying": "SC2706"}, {"underlying": "SC2709"}]}
    router = FakeRouter(100)
    as_of = datetime(2026, 12, 25, 23, 15, tzinfo=TZ_SHANGHAI)
    out = SpreadDeskEngine(products_cfg, cfg).run("SC", as_of, snap, router)
    assert out["pair_count"] == 1
    p = out["pairs"][0]
    # Past 20 observations exclude 2026-12-25; compute hand reference from bars.
    near = router.bars["SC2706"]
    far = router.bars["SC2709"]
    past_sp = [n["settle"] - f["settle"] for n, f in zip(near, far) if n["date"] < "2026-12-25"][-20:]
    expected_z = (p["spread"] - np.mean(past_sp)) / np.std(past_sp, ddof=1)
    assert abs(p["z_ref"] - expected_z) < 1e-10 and p["stretch"]
    # Insufficient past history invalidates windows even when windows themselves are 7d.
    router_short = FakeRouter(40)
    out2 = SpreadDeskEngine(products_cfg, cfg).run("SC", as_of, snap, router_short)
    assert out2["pairs"][0]["z_ref"] is None


def test_structures_pricelib_free_and_localvol(tmp_path, products_cfg, synthetic_sc_snapshot, budgets):
    from cnvol.calibration import CalibrationEngine
    surf = CalibrationEngine(products_cfg, budgets).run("SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"])
    scfg = {"mode": "free", "pricelib_version": "1.1.1", "entry_store": str(tmp_path / "entry.json"), "switch_log": str(tmp_path / "switch.jsonl"),
            "structures": [
                {"name": "SNOW", "type": "snowball", "underlying": "SC", "knockin": 450.0, "knockout": 585.0, "coupon": 0.12, "notional": 1_000_000, "mode": "free", "engine": "pde"},
                {"name": "VAN", "type": "vanilla", "underlying": "SC", "strike": 570.0, "option_type": "C", "notional": 570_000, "mode": "local_vol", "engine": "pde"}]}
    rows1 = StructuresEngine(scfg, budgets, products_cfg).run("SC", surf, {"pairs": []}, synthetic_sc_snapshot["as_of"])
    assert len(rows1) == 2 and not any("error" in r for r in rows1)
    snow = rows1[0]
    assert snow["engine_badge"] == "BSM approximation" and snow["pricelib_version"] == "1.1.1"
    assert snow["pv"] == snow["entry_pv"] and abs(snow["live_vs_entry_pnl"]) < 1e-6
    assert 0 <= (snow["autocall_probability"] or 0) <= 1 and snow["autocall_probability_se"] is not None
    van = rows1[1]
    assert van["mode"] == "local_vol" and van["engine_badge"] == "LocalVolSurface" and van["pv"] > 0


def test_desk_vrp_ratio_and_dismiss_persistence(tmp_path, products_cfg, synthetic_sc_snapshot, budgets):
    from cnvol.calibration import CalibrationEngine
    surf = CalibrationEngine(products_cfg, budgets).run("SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"])
    d = DeskEngine(products_cfg, router=None, state_dir=tmp_path)
    rec = d.run("SC", surf, {"pairs": [], "term_label": "Contango"}, synthetic_sc_snapshot["as_of"])
    expected_vrp = rec["iv_30"] / rec["rv_30"] - 1 if rec["rv_30"] else None
    if rec["rv_30"]:
        assert abs(rec["vrp_30"] - expected_vrp) < 1e-12
    # Dismissal survives store reload.
    store = {"active": [{"key": "SC:short_vega", "product": "SC", "preset": "short_vega", "status": "active"}]}
    import json
    (tmp_path / "candidates.json").write_text(json.dumps(store))
    assert d.dismiss_candidate("SC:short_vega", "unit test")
    saved = json.loads((tmp_path / "candidates.json").read_text())
    assert saved["active"][0]["status"] == "dismissed"


def test_candidate_presets_ranking_and_dismissal(tmp_path, products_cfg, synthetic_sc_snapshot, budgets):
    from cnvol.calibration import CalibrationEngine
    import copy
    surf = copy.deepcopy(CalibrationEngine(products_cfg, budgets).run("SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"]))
    bars = [{"date": f"2026-05-{i+1:02d}" if i < 28 else f"2026-06-{i-27:02d}", "settle": 570.0 + (0.2 if i % 2 else -0.2), "close": 570.0} for i in range(60)]

    class Shim:
        def futures_kline(self, symbol, start=None, end=None):
            return bars

    # 40 prior observations make VRP z high and IV30 z low, matching long_calendar preset.
    surf["desk_history_override"] = [{"product": "SC", "as_of": f"2026-05-{(i % 28) + 1:02d}T15:00:00+08:00", "vrp_30": 0.5 + (i % 3) * 0.01,
                                      "iv_30": 0.35 + (i % 4) * 0.002, "rr25": 0.0, "term_slope": 0.0} for i in range(40)]
    d = DeskEngine(products_cfg, router=Shim(), state_dir=tmp_path)
    rec = d.run("SC", surf, {"pairs": [{"z_ref": 0.4}], "term_label": "Flat"}, synthetic_sc_snapshot["as_of"])
    assert rec["candidates"], rec["own_z"]
    c = rec["candidates"][0]
    assert c["preset"] in ("long_calendar", "short_vega", "long_gamma", "short_calendar")
    assert c["rich_wing"] in ("Call wing", "Put wing", "Term wings") and c["expression"] and c["research_only"]
    assert d.dismiss_candidate(c["key"], "unit test dismissal")
    rec2 = d.run("SC", surf, {"pairs": [], "term_label": "Flat"}, "2026-06-03T23:15:00+08:00")
    assert all(x["key"] != c["key"] for x in rec2["candidates"])
