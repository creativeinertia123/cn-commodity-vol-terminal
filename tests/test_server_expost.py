import asyncio
import json
from datetime import datetime
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
from websockets.asyncio.server import serve

from cnvol.calendar import MarketCalendar
from cnvol.expost import run_cross_checks, replay_from_snapshots, run_stress_suite
from cnvol.autoresearch import AutoResearchSandbox
from cnvol.guide import verify_guide
from cnvol.pipeline import VolTerminalService, build_view_state
from cnvol.server import EngineHub
from cnvol.snapshot import write_immutable_parquet
from cnvol.util import ROOT, TZ_SHANGHAI, immutable_json, iso_now, load_json, to_iso, parse_ts
import websockets


def test_guide_release_check_no_drift():
    out = verify_guide()
    assert out["ok"], out


def test_websocket_subscription_diff_and_validation(tmp_path, products_cfg, synthetic_sc_snapshot, budgets):
    from cnvol.calibration import CalibrationEngine
    surf = CalibrationEngine(products_cfg, budgets).run("SC", synthetic_sc_snapshot, synthetic_sc_snapshot["as_of"])
    as_of_iso = synthetic_sc_snapshot["as_of"]

    async def scenario():
        import socket
        s = socket.socket(); s.bind(("127.0.0.1", 0)); port = s.getsockname()[1]; s.close()
        svc = VolTerminalService(state_dir=tmp_path / "state", artifacts_dir=tmp_path / "art")
        svc.state["products"]["SC"] = {
            "schema_version": "1.0.0", "product": "SC", "as_of": as_of_iso, "run_id": "test12345",
            "surface_state": surf, "spread_state": {"pairs": [], "term_label": "Flat"},
            "greeks_state": {"net": {}, "scenarios": [], "expiry_ladder": []}, "structures_state": [],
            "desk_state": {"own_z": {}, "peer_z": {}, "candidates": []}, "score": 0.9,
            "health": {"level": "green", "status": "Green", "source": "test", "last_run": as_of_iso, "data_vintage": "2026-06-01"}}
        svc.state["seq"] = 5
        hub = EngineHub(svc)
        async with serve(hub.ws_handler, "127.0.0.1", port) as server:
            async with websockets.connect(f"ws://127.0.0.1:{port}") as ws:
                await ws.send(json.dumps({"type": "hello", "panels": ["vol"], "products": ["SC"]}))
                snap = json.loads(await asyncio.wait_for(ws.recv(), 3))
                assert snap["type"] == "snapshot" and list(snap["view"]["products"]) == ["SC"]
                assert "greeks" not in snap["view"]["products"]["SC"]
                # Change only structure state: a vol-only subscriber receives no diff.
                svc.state["products"]["SC"]["structures_state"] = [{"name": "X", "pv": 1}]
                svc.state["seq"] += 1
                await hub.broadcast_diff()
                with pytest.raises(asyncio.TimeoutError):
                    await asyncio.wait_for(ws.recv(), 0.35)
                # Change model badges: vol diff arrives with matching base_seq.
                svc.state["products"]["SC"]["surface_state"]["model_badges"][0]["model"] = "SVI"
                svc.state["seq"] += 1
                await hub.broadcast_diff()
                diff = json.loads(await asyncio.wait_for(ws.recv(), 3))
                assert diff["type"] == "diff" and diff["base_seq"] == snap["seq"] and diff["seq"] > diff["base_seq"]
                # Foreign ticker validation over WebSocket is rejected with reason code.
                await ws.send(json.dumps({"type": "ticker", "action": "validate", "value": "CL"}))
                msg = json.loads(await asyncio.wait_for(ws.recv(), 3))
                assert msg["type"] == "ticker_result" and not msg["result"]["approved"] and msg["result"]["reason_code"] == "FOREIGN_PRODUCT"
        server.close()

    asyncio.run(scenario())


def test_replay_from_immutable_snapshots_no_network(tmp_path, products_cfg, budgets):
    svc = VolTerminalService(state_dir=tmp_path / "state", artifacts_dir=tmp_path / "art")
    from cnvol.calibration import CalibrationEngine
    from cnvol.pricing import lr_price_grid
    asof1 = datetime(2026, 6, 1, 23, 15, tzinfo=TZ_SHANGHAI)
    asof2 = datetime(2026, 6, 2, 23, 15, tzinfo=TZ_SHANGHAI)  # equivalent UTC is 15:15Z (mixed offset regression)
    cal = MarketCalendar()
    cfg = products_cfg["SC"]
    prior_surf = None
    for idx, asof in enumerate((asof1, asof2)):
        rows = []
        T, _ = cal.time_to_expiry(__import__("datetime").date(2026, 9, 1), asof, cfg)
        K = np.linspace(450, 700, 8); iv = np.full(len(K), 0.30 + idx * 0.03)
        P = lr_price_grid(np.full(8, 570.0), K, T, 0.02, iv[:, None], K >= 570, True, 201)[:, 0]
        for i in range(8):
            rows.append({"symbol": f"SC2610{'C' if K[i] >= 570 else 'P'}{int(K[i])}", "product": "SC", "series": "sc2610", "series_key": "SC2610",
                         "underlying": "SC2610", "exchange": "INE", "expiry": "2026-09-01", "T": T, "strike": float(K[i]), "option_type": "C" if K[i] >= 570 else "P",
                         "price": float(P[i]), "volume": 10.0, "open_interest": 10.0, "style": "american", "underlying_price": 570.0, "limit_locked": False})
        cp, _ = write_immutable_parquet(pd.DataFrame(rows), svc.artifacts_dir / "cleaned", f"SC_{asof.date()}", {"as_of": to_iso(asof), "product": "SC"})
        bars = [{"symbol": "SC2610", "symbol_leg": "SC2610", "date": "2026-05-25", "settle": 570.0, "close": 570.0, "volume": 10},
                {"symbol": "SC2703", "symbol_leg": "SC2703", "date": "2026-05-25", "settle": 565.0, "close": 565.0, "volume": 10}]
        bp, _ = write_immutable_parquet(pd.DataFrame(bars), svc.artifacts_dir / "raw_spread", f"bars_{idx}", {"as_of": to_iso(asof)})
        surf = CalibrationEngine(products_cfg, budgets).run("SC", {"rows": rows}, to_iso(asof), prior_state=prior_surf)
        prior_surf = surf
        pstate = {"schema_version": "1.0.0", "product": "SC", "as_of": to_iso(asof), "run_id": f"replay{idx}123",
                  "surface_state": surf, "health": {"level": "green", "price_basis": "settle"},
                  "spread_state": {"curve": [{"contract": "SC2610", "price": 570.0, "oi": 10}, {"contract": "SC2703", "price": 565.0, "oi": 10}], "raw_history_path": str(bp)},
                  "snapshots_archive": {"cleaned_file": cp.name, "spread_history_file": bp.name},
                  "structures_state": [], "positions_used": []}
        stamp = asof.strftime("%Y%m%dT%H%M%S%z")
        immutable_json(svc.artifacts_dir / "product_states/SC" / f"{stamp}_{pstate['run_id']}.json", pstate)
    # Target given in UTC instant before asof2, equal to 2026-06-01 23:16 Shanghai.
    target_utc = datetime(2026, 6, 1, 15, 16, tzinfo=__import__("datetime").timezone.utc)
    replay = replay_from_snapshots(svc, target_utc)
    assert list(replay["products"]) == ["SC"]
    rec = replay["products"]["SC"]
    assert rec["replay_metadata"]["network_calls_used"] == 0 and rec["replay_metadata"]["surface_rebuilt_from_immutable_parquet_matches_archive"]
    assert rec["replay_metadata"]["runs_replayed_chronologically"] == 1


def test_core_cross_checks_and_autoresearch(tmp_path):
    svc = VolTerminalService(state_dir=tmp_path / "st", artifacts_dir=tmp_path / "art")
    cc = run_cross_checks(svc)
    assert cc["overall_core_passed"], cc
    # AutoResearch sandbox only modifies allowlisted file and reverts worse patches.
    ws = tmp_path / "ws"; ws.mkdir()
    (ws / "params.json").write_text(json.dumps({"x": 0.0}))
    (ws / "forbidden.json").write_text(json.dumps({"keep": 1}))
    def objective(path):
        x = json.loads((path / "params.json").read_text())["x"]
        return -(x - 1.0) ** 2
    sand = AutoResearchSandbox(ws, tmp_path / "traj.json", ["params.json"], {"in": "x", "out": "score"}, budget_s=10, max_iterations=4)
    out = sand.run([
        {"hypothesis": "Move closer to 1", "patch": {"x": 0.6}},
        {"hypothesis": "Bad move", "patch": {"x": -1.0}},
        {"hypothesis": "Forbidden file", "patch": {"x": 1.0}, "target_file": "forbidden.json"},
    ], objective)
    assert abs(out["final_training_metric"] - (-0.16)) < 1e-10 and out["reset_environment_verified"]
    decisions = [s["keep_or_revert"] for s in out["steps"]]
    assert decisions[0] == "KEEP" and decisions[1] == "REVERT" and decisions[2] == "REVERT_ERROR"
    assert json.loads((ws / "params.json").read_text())["x"] == 0.6
