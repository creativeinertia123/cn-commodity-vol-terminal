from __future__ import annotations

import http.server
import json
import os
import struct
import subprocess
import sys
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest
from PIL import Image

from cnvol.ak_compat import ALIAS_MAP, resolve as ak_resolve
from cnvol.calendar import MarketCalendar
from cnvol.calibration import CalibrationEngine
from cnvol.desk import DeskEngine
from cnvol.greeks import GreeksEngine
from cnvol.http_client import BROWSER_UA, BrowserHttpSession
from cnvol.master import ContractMaster, TickerValidator
from cnvol.parallel_pool import DriverWorkerPool
from cnvol.pipeline import VolTerminalService
from cnvol.smile import BlendedSurface
from cnvol.structures import (
    StructuresEngine,
    dupire_local_vol_grid,
    dupire_local_vol_grid_parallel,
    autocall_probability_parallel,
)
from cnvol.util import ROOT, TZ_SHANGHAI, load_json


def test_tqsdk_sole_vendor_and_akshare_diagnostic_only():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    runtime_block = pyproject.split("[project.optional-dependencies]")[0]
    assert "akshare" not in runtime_block.lower()
    assert "tqsdk" in runtime_block.lower()
    src = (ROOT / "src/cnvol/sources.py").read_text(encoding="utf-8")
    assert "akshare" not in src.lower()
    from cnvol.sources import SourceRouter
    router = SourceRouter(load_json(ROOT / "config/products.json")["products"])
    with pytest.raises(RuntimeError):
        _ = router.astock
    res = ak_resolve("option_current_em", {"symbol": "sc"})
    assert res["diagnostic_only"] and res["tq_replacement"] and "TqApi" in res["tq_replacement"]
    assert "ak_compat" in Path(ak_resolve.__code__.co_filename).name


def test_browser_user_agent_on_first_attempt_and_tls_enforced():
    seen = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self.headers.get("User-Agent"))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        s = BrowserHttpSession(timeout_s=5)
        r = s.get(f"http://127.0.0.1:{srv.server_address[1]}/probe")
        assert r.status_code == 200 and r.text == "ok"
        assert seen == [BROWSER_UA] and BROWSER_UA.startswith("Mozilla/5.0")
        assert s.audit[0]["browser_ua_first_attempt"] is True
        with pytest.raises(ValueError):
            s.get(f"http://127.0.0.1:{srv.server_address[1]}/bad", verify=False)
    finally:
        srv.shutdown()


def test_process_pool_dupire_and_mc_antithetic_workers(synthetic_sc_snapshot, budgets):
    budgets2 = dict(budgets, structure_mc_paths=8192, autocall_se_target=0.015)
    surf = CalibrationEngine(load_json(ROOT / "config/products.json")["products"], budgets2).run(
        "SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"])
    surface = BlendedSurface.from_dict(surf["surface_grid"])
    exps = np.linspace(0.03, 0.6, 12)
    strikes = np.linspace(400, 750, 21)
    with DriverWorkerPool(max_workers=3, name="test-dupire") as pool:
        lv_par, d_par = dupire_local_vol_grid_parallel(surface, exps, strikes, 0.02, pool=pool, block_size=3)
        assert d_par["execution"] == "process_worker_blocks"
        assert d_par["worker_pids"] and all(p != os.getpid() for p in d_par["worker_pids"])
        p, se, mc_diag = autocall_probability_parallel(
            570, 570, 590, [], 3, 12, 0.02, 0.01, 0.3, 8192, 11, date(2026, 6, 1),
            pool=pool, se_target=0.02, max_paths=32768)
    lv_ser, _ = dupire_local_vol_grid(surface, exps, strikes, 0.02)
    assert np.allclose(lv_par, lv_ser, atol=1e-11)
    assert 0.0 <= p <= 1.0 and se >= 0.0
    assert mc_diag["antithetic_checked"] is True and mc_diag["paths_used"] >= 8192
    assert mc_diag["worker_pids"] and all(pid != os.getpid() for pid in mc_diag["worker_pids"])


def test_structures_and_greeks_parallel_and_experimental_flags(tmp_path, synthetic_sc_snapshot, budgets):
    prods = load_json(ROOT / "config/products.json")["products"]
    budgets2 = dict(budgets, structure_mc_paths=4096, autocall_se_target=0.02)
    surf = CalibrationEngine(prods, budgets2).run("SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"])
    scfg = {
        "mode": "free", "entry_store": str(tmp_path / "entries.json"), "switch_log": str(tmp_path / "switch.jsonl"),
        "structures": [
            {"name": "SC SB", "type": "snowball", "underlying": "SC", "spot": 570, "knockin": 450, "knockout": 585,
             "autocall": 585, "tenor_months": 12, "lock_months": 3, "coupon": 0.12, "coupon_barrier": 450,
             "notional": 1000000, "mode": "free", "enabled": True},
            {"name": "SC VAN", "type": "vanilla", "option_type": "C", "underlying": "SC", "strike": 580,
             "tenor_months": 6, "maturity": 0.5, "spot": 570, "notional": 570, "mode": "free", "enabled": True},
        ],
    }
    positions = [{"symbol": "SC2702C580", "product": "SC", "expiry": "2026-07-01", "strike": 580.0,
                  "T": float(surf["slices"][1]["T"]), "option_type": "C", "quantity": 1, "multiplier": 1000, "style": "american"}]
    with DriverWorkerPool(max_workers=3, name="test-struct-greeks") as pool:
        st_rows = StructuresEngine(scfg, budgets2, prods).run("SC", surf, {"pairs": []}, synthetic_sc_snapshot["as_of"], pool=pool)
        g = GreeksEngine(load_json(ROOT / "config/greeks.json")).run(
            "SC", surf, positions, st_rows, r=0.02, as_of_iso=synthetic_sc_snapshot["as_of"], pool=pool)
    assert len(st_rows) == 2 and all("error" not in r for r in st_rows)
    for r in st_rows:
        assert r["engine_badge"] == "BSM approximation"
        assert r["reconciliation_abs_diff"] < 1e-6
    assert st_rows[0]["autocall_probability_se"] is not None
    assert st_rows[0]["autocall_mc_diagnostics"]["antithetic_checked"] is True
    assert st_rows[0]["calendar_spread_exposure"]["proxy_type"] == "spread_z_sensitivity_proxy"
    assert g["parallel_bump_execution"] == "process_worker_pool"
    assert g["reference_bump_task_count"] > 0 and g["reference_bump_worker_pids"]
    assert all(pid != os.getpid() for pid in g["reference_bump_worker_pids"])
    assert g["higher_order_status"] == "experimental" and g["experimental_flags_fixed"] is True
    assert g["halved_bump_diagnostic"]["information_only"] is True
    assert g["halved_bump_diagnostic"]["experimental_flags_unchanged"] is True
    gj = load_json(ROOT / "artifacts/guide.json", {})
    assert isinstance(gj, dict)


def test_registry_90_entries_and_fail_closed_fields():
    reg = {e["symbol"]: e for e in load_json(ROOT / "config/product_registry.json")["entries"]}
    assert len(reg) == 90
    verified = [k for k, v in reg.items() if v["verification_state"] == "verified"]
    assert len(verified) == 9 and "SC" in verified
    for sym, entry in reg.items():
        for f in ("symbol", "exchange", "verification_state", "verifier", "date", "citation"):
            assert entry.get(f), (sym, f)
        if entry["verification_state"] != "verified":
            assert entry["ltd_rule"] is None
            assert entry["oi_thresholds_lots"] is None
            assert entry["calibration_fail_closed_reason"]
    dce = [v for v in reg.values() if v["exchange"] == "DCE"]
    assert dce and all(v["pre_2024_ltd_rule"]["rule_source"] == "memory_backfill" for v in dce)


def test_tqsdk_master_expiry_override_and_holiday_gap_rule(products_cfg):
    now = datetime(2026, 2, 10, 10, 0, tzinfo=TZ_SHANGHAI)
    m = ContractMaster(products_cfg)
    m.set_tq_master_expiry("SC", "sc2703", "2027-02-02")
    r = m.validate("INE.sc2703C415", datetime(2026, 12, 1, 10, 0, tzinfo=TZ_SHANGHAI))
    assert r.expiry == "2027-02-02"

    # Explicit TqSdk trading flags independent of any cache file: CNY 2026-02-14..23 closed.
    flags = {}
    d = date(2026, 2, 1)
    while d <= date(2026, 3, 5):
        flags[d.isoformat()] = d.weekday() < 5 and not (date(2026, 2, 14) <= d <= date(2026, 2, 23))
        d += timedelta(days=1)
    cal = MarketCalendar(trading_flags=flags)
    assert cal.is_no_night_eve(date(2026, 2, 13), "SHFE") is True
    assert cal.is_no_night_eve(date(2026, 12, 25), "SHFE") is False


def test_watchlist_user_confirmed_supersedes_seed(tmp_path, products_cfg):
    cfgdir = tmp_path / "config"
    cfgdir.mkdir()
    (cfgdir / "watchlist.json").write_text(json.dumps(
        {"fixed_defaults": ["SC", "M"], "user_store": "state/watchlist_user.json", "audit_store": "state/watchlist_audit.jsonl"}))
    v = TickerValidator(ContractMaster(products_cfg), root=tmp_path)
    now = datetime(2026, 6, 1, 10, 0, tzinfo=TZ_SHANGHAI)
    assert v.effective_watchlist() == ["SC", "M"]
    r = v.submit("select", "I", now, source="tqsdk_registry_dropdown")
    assert r["approved"] and r["in_tqsdk_registry"] and r["calibration_approved"] is False
    assert r["reason_code"] == "PRODUCT_RULE_NOT_VERIFIED"
    saved = load_json(tmp_path / "state/watchlist_user.json")
    assert saved["confirmed"][0]["symbol"] == "I" and saved["confirmed"][0]["source"] == "tqsdk_registry_dropdown"
    assert saved["confirmed"][0]["date"] == "2026-06-01"
    assert v.effective_watchlist() == ["I"]
    bad = v.submit("select", "CL", now)
    assert not bad["approved"] and bad["reason_code"] == "FOREIGN_PRODUCT"


def test_desk_tqsdk_seed_first_run_z_and_pit_guard(tmp_path, synthetic_sc_snapshot, budgets):
    prods = load_json(ROOT / "config/products.json")["products"]
    surf = CalibrationEngine(prods, budgets).run("SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"])
    as_of = datetime.fromisoformat(synthetic_sc_snapshot["as_of"])
    seed = []
    for i in range(60):
        d = as_of - timedelta(days=(60 - i) * 2 + 1)
        seed.append({"product": "SC", "as_of": d.isoformat(), "iv_30": 0.28 + 0.002 * (i % 5),
                     "vrp_30": 0.05 + 0.01 * (i % 4), "rr25": -0.02 + 0.001 * (i % 6), "term_slope": -0.5 + 0.02 * (i % 7)})
    seed.append({"product": "SC", "as_of": (as_of + timedelta(days=1)).isoformat(), "iv_30": 9.9, "vrp_30": 99.0, "rr25": 9.0, "term_slope": 99.0})
    class _StubRouter:
        def futures_kline(self, symbol, end=None):
            d0 = date(2026, 2, 1)
            return [{"date": (d0 + timedelta(days=i)).isoformat(), "close": 560.0 + i * 0.5 + (i % 3), "settle": 560.0 + i * 0.5 + (i % 3)}
                    for i in range(120) if (d0 + timedelta(days=i)).isoformat() <= end]

    desk = DeskEngine(prods, router=_StubRouter(), state_dir=tmp_path).run(
        "SC", surf, {"pairs": [], "term_label": "Flat"}, synthetic_sc_snapshot["as_of"],
        tq_history_seed=seed, tq_seed_meta={"source": "tqsdk_kline_test"})
    assert desk["own_history_source"] == "tqsdk_history_seed"
    assert desk["own_z"]["n"] == 60
    assert desk["own_z"]["vrp30"] is not None and np.isfinite(desk["own_z"]["vrp30"]) and desk["own_z"]["iv30"] is not None


def test_release_aggregate_requires_human_signoff(tmp_path):
    svc = VolTerminalService(state_dir=tmp_path / "state", artifacts_dir=tmp_path / "art")
    bdir = tmp_path / "art/baseline"
    bdir.mkdir(parents=True)
    (bdir / "latest_baseline.json").write_text(json.dumps({"ok": True, "run_id": "rb-test", "scorecard": {"passed": False}}))
    with pytest.raises(RuntimeError):
        svc.record_human_review("Tester", True)
    (bdir / "latest_baseline.json").write_text(json.dumps({"ok": True, "run_id": "rb-test", "scorecard": {"passed": True}}))
    svc.review_baseline("ci automated reviewer", True, reviewer_type="automated")
    agg = svc.release_approved_aggregate()
    assert agg["release_approved_aggregate"] is False
    assert agg["pending_human_label_flags_visible"] is True
    assert agg["automated_baseline_passed"] is True and agg["human_review_present_and_approved"] is False
    svc.record_human_review("Yeo", True, notes="Reviewed baseline traces")
    agg2 = svc.release_approved_aggregate()
    assert agg2["release_approved_aggregate"] is True and agg2["human_review_present_and_approved"] is True


def test_ground_truth_and_license_gate_pass():
    from cnvol.ground_truth import check_ground_truth
    gt = check_ground_truth()
    assert gt["passed"] and gt["max_price_abs_diff"] < 1e-10
    out = subprocess.run([sys.executable, str(ROOT / "scripts/check_licenses.py")], capture_output=True, text=True, timeout=90)
    assert out.returncode == 0, out.stdout + out.stderr


def test_ui_calibri_only_level1_layout_and_rb_icon():
    desk_dir = ROOT / "desktop/CnVolTerminal"
    cs_files = list(desk_dir.glob("*.cs")) + list((ROOT / "desktop/src").rglob("*.cs"))
    for f in cs_files:
        txt = f.read_text(encoding="utf-8")
        assert "Consolas" not in txt, f
        if f.name != "UiTokens.cs":
            assert "new Font(" not in txt, f
            assert "Color.FromArgb(" not in txt, f
    main_cs = (desk_dir / "MainForm.cs").read_text(encoding="utf-8")
    assert "registry_options" in main_cs and "SelectionChangeCommitted" in main_cs and "registry_select" in main_cs
    assert "StatusStrip" not in main_cs
    assert '"Engine {stateWord} my lord, {_selectedProduct} @ {dmy}"' in main_cs and 'd-M-yyyy' in main_cs
    csproj = (desk_dir / "CnVolTerminal.csproj").read_text(encoding="utf-8")
    assert "ApplicationIcon" in csproj and "EmbeddedResource" in csproj and "rb_icon.ico" in csproj

    ico_path = desk_dir / "rb_icon.ico"
    raw = ico_path.read_bytes()
    reserved, typ, count = struct.unpack("<HHH", raw[:6])
    assert reserved == 0 and typ == 1 and count >= 1
    im = Image.open(ico_path)
    im.size = (256, 256) if im.size != (256, 256) else im.size
    im = Image.open(ico_path).convert("RGBA")
    # Corner pixels pure black, both left (R) and right (B) glyph regions contain bright white.
    assert im.getpixel((2, 2))[:3] == (0, 0, 0)
    w, h = im.size
    arr = np.asarray(im)
    left_max = arr[int(h*0.25):int(h*0.75), int(w*0.12):int(w*0.45), :3].max()
    right_max = arr[int(h*0.25):int(h*0.75), int(w*0.55):int(w*0.88), :3].max()
    assert left_max > 220 and right_max > 220
