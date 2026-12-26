from __future__ import annotations

import asyncio
import json
import threading
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from websockets.asyncio.server import serve

from . import HARNESS_VERSION, SCHEMA_VERSION
from .pipeline import VolTerminalService, build_view_state
from .scheduler import SchedulerEngine
from .smile import BlendedSurface
from .greeks import GreeksEngine
from .util import ROOT, TZ_SHANGHAI, atomic_write_json, deep_diff, iso_now, load_json, to_iso

WIRE_VERSION = "1.0.0"


@dataclass
class ClientSub:
    panels: set[str] = field(default_factory=lambda: {"vol", "vrp", "skew", "spread", "greeks", "structures", "candidates", "health"})
    products: set[str] | None = None
    seq: int = 0


class EngineHub:
    def __init__(self, service: VolTerminalService | None = None) -> None:
        self.service = service or VolTerminalService()
        self.scheduler = SchedulerEngine(self.service)
        self.panel_specs = load_json(ROOT / "config/panel_specs.json")
        self.guide = load_json(ROOT / "artifacts/guide.json") or load_json(ROOT / "desktop/CnVolTerminal/guide.json")
        self.clients: dict[Any, ClientSub] = {}
        self.prev_view = build_view_state(self.service.state, self.panel_specs)
        self.wire_seq = int(self.prev_view.get("seq", 0))
        self.op_lock = asyncio.Lock()
        self.state_lock = threading.RLock()
        self.pending_push = False
        self.saved_file = self.service.state_dir / "saved_spreads.json"

    def _filter_ops_for(self, ops: list[dict[str, Any]], sub: ClientSub) -> list[dict[str, Any]]:
        out = []
        for op in ops:
            path = op.get("path", [])
            if path and path[0] in ("seq", "updated_at"):
                continue
            if len(path) >= 3 and path[0] == "products":
                prod, panel = path[1], path[2]
                if sub.products is not None and prod not in sub.products:
                    continue
                if panel not in sub.panels and panel != "meta" and panel != "health":
                    continue
                out.append(op)
            elif len(path) == 2 and path[0] == "products":
                if sub.products is not None and path[1] not in sub.products:
                    continue
                val = {k: v for k, v in op.get("value", {}).items() if k in sub.panels or k in ("meta", "health")}
                o2 = dict(op, value=val)
                out.append(o2)
            elif path and path[0] in ("health_rows", "candidate_index", "alerts"):
                if path[0] == "candidate_index" or "candidates" in sub.panels or "health" in sub.panels:
                    out.append(op)
            else:
                out.append(op)
        return out

    async def broadcast_diff(self) -> None:
        new_view = build_view_state(self.service.state, self.panel_specs)
        old_view = self.prev_view
        ops = deep_diff(old_view, new_view)
        self.prev_view = new_view
        if not ops or not self.clients:
            return
        self.wire_seq += 1
        seq = self.wire_seq
        dead = []
        for ws, sub in list(self.clients.items()):
            fops = self._filter_ops_for(ops, sub)
            if not fops:
                continue
            msg = {"type": "diff", "wire_version": WIRE_VERSION, "base_seq": sub.seq, "seq": seq, "ops": fops}
            try:
                await ws.send(json.dumps(msg, ensure_ascii=False))
                sub.seq = seq
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.clients.pop(ws, None)

    async def _send_snapshot(self, ws: Any, sub: ClientSub) -> None:
        view = build_view_state(self.service.state, self.panel_specs)
        self.prev_view = view
        self.wire_seq += 1
        sub.seq = self.wire_seq
        if sub.products is not None:
            view["products"] = {k: v for k, v in view["products"].items() if k in sub.products}
        for pv in view["products"].values():
            for k in list(pv.keys()):
                if k not in sub.panels and k not in ("meta", "health"):
                    del pv[k]
        await ws.send(json.dumps({"type": "snapshot", "wire_version": WIRE_VERSION, "seq": sub.seq,
                                  "server_time": iso_now(), "view": view}, ensure_ascii=False))

    async def _run_blocking(self, fn, *args, **kwargs):
        async with self.op_lock:
            return await asyncio.to_thread(fn, *args, **kwargs)

    async def handle_message(self, ws: Any, msg: dict[str, Any]) -> None:
        sub = self.clients.get(ws)
        if sub is None:
            return
        mtype = msg.get("type")
        if mtype in ("hello", "subscribe"):
            if msg.get("panels"):
                sub.panels = set(msg["panels"])
            if msg.get("products") is not None:
                sub.products = {str(x).upper() for x in msg["products"]} or None
            await self._send_snapshot(ws, sub)
            return
        if mtype == "ping":
            await ws.send(json.dumps({"type": "pong", "wire_version": WIRE_VERSION, "time": iso_now(), "seq": sub.seq}))
            return
        if mtype == "telemetry":
            from .util import append_jsonl
            append_jsonl(self.service.state_dir / "desktop_telemetry.jsonl", {**msg, "received_at": iso_now()})
            return
        if mtype == "ticker":
            action = str(msg.get("action", "validate"))
            val = str(msg.get("value", msg.get("ticker", "")))
            res = await self._run_blocking(self.service.ticker_request, val, action)
            await ws.send(json.dumps({"type": "ticker_result", "wire_version": WIRE_VERSION, "result": res}, ensure_ascii=False))
            await self.broadcast_diff()
            return
        if mtype == "command":
            text = str(msg.get("value", "")).strip()
            parts = text.split()
            cmd = parts[0].upper() if parts else ""
            ack = {"type": "command_ack", "wire_version": WIRE_VERSION, "command": text, "ok": True}
            if cmd == "ADD" and len(parts) >= 2:
                res = await self._run_blocking(self.service.ticker_request, parts[1], "add")
                ack["result"] = res
                await self.broadcast_diff()
            elif cmd in ("DEL", "REM", "REMOVE") and len(parts) >= 2:
                res = await self._run_blocking(self.service.ticker_request, parts[1], "remove")
                ack["result"] = res
            elif cmd == "RUN":
                target = parts[1].upper() if len(parts) > 1 else None
                if target:
                    res = await self._run_blocking(self.service.run_product, target, mode="auto", ad_hoc=True)
                    ack["result"] = {"product": target, "ok": res["ok"], "run_id": res["run_id"]}
                else:
                    res = await self._run_blocking(self.service.run_watchlist, None, "auto", None, True)
                    ack["result"] = res["full_cycle"]
                await self.broadcast_diff()
            elif cmd == "SAVE" and len(parts) >= 2:
                saved = load_json(self.saved_file, {})
                saved[parts[1]] = {"name": parts[1], "product": msg.get("product") or parts[2] if len(parts) > 2 else msg.get("product"), "saved_at": iso_now()}
                atomic_write_json(self.saved_file, saved)
                ack["result"] = saved[parts[1]]
            elif cmd == "RECALL" and len(parts) >= 2:
                saved = load_json(self.saved_file, {})
                ack["result"] = saved.get(parts[1], {"error": "Saved spread not found"})
            await ws.send(json.dumps(ack, ensure_ascii=False))
            return
        if mtype == "spread_save":
            saved = load_json(self.saved_file, {})
            saved[str(msg.get("name", "DEFAULT"))] = {"name": msg.get("name"), "product": msg.get("product"), "pairs": msg.get("pairs", []), "saved_at": iso_now()}
            atomic_write_json(self.saved_file, saved)
            await ws.send(json.dumps({"type": "spread_saved", "name": msg.get("name")}))
            return
        if mtype == "spread_recall":
            saved = load_json(self.saved_file, {})
            await ws.send(json.dumps({"type": "spread_recall_result", "result": saved.get(str(msg.get("name")), {})}, ensure_ascii=False))
            return
        if mtype == "dismiss_trade":
            key = str(msg.get("key", ""))
            ok = await self._run_blocking(self.service.desk.dismiss_candidate, key, str(msg.get("reason", "user dismiss")))
            await ws.send(json.dumps({"type": "dismiss_ack", "key": key, "ok": ok}))
            await self.broadcast_diff()
            return
        if mtype == "drilldown":
            prod = str(msg.get("product", "")).upper()
            expiry = str(msg.get("expiry", ""))
            rows = await self._run_blocking(self._compute_drilldown, prod, expiry)
            await ws.send(json.dumps({"type": "drilldown", "product": prod, "expiry": expiry, "rows": rows}, ensure_ascii=False))
            return

    def _compute_drilldown(self, product: str, expiry: str) -> list[list[str]]:
        from .pipeline import fmt
        st = self.service.state.get("products", {}).get(product)
        if not st:
            return []
        surface = BlendedSurface.from_dict(st["surface_state"]["surface_grid"])
        sl = next((s for s in st["surface_state"]["slices"] if s["expiry"] == expiry), None)
        if not sl:
            return []
        ge = GreeksEngine(self.service.greeks_cfg)
        legs_cfg = [p for p in self.service.positions_cfg.get("positions", []) if p.get("product") == product and p.get("expiry") == expiry]
        if not legs_cfg:
            # Reference ATM straddle one-lot drill-down when no configured book legs exist.
            K_atm = round(surface.forward_at(sl["T"]), 4)
            legs_cfg = [{"symbol": f"REF-{int(K_atm)}-C", "strike": K_atm, "option_type": "C", "T": sl["T"], "quantity": 1, "multiplier": 1, "style": "american"},
                        {"symbol": f"REF-{int(K_atm)}-P", "strike": K_atm, "option_type": "P", "T": sl["T"], "quantity": 1, "multiplier": 1, "style": "american"}]
        out = []
        for leg in legs_cfg:
            e = dict(leg, T=leg.get("T") or sl["T"])
            g = ge.leg_greeks(surface, e, float(st["surface_state"].get("r", 0.02)))
            out.append([e["symbol"], str(e.get("option_type", "")), fmt(e["strike"]), fmt(g["pv"]), fmt(g["delta"], 4), fmt(g["gamma"], 5), fmt(g["vega"])])
        return out

    async def ws_handler(self, ws: Any) -> None:
        sub = ClientSub()
        self.clients[ws] = sub
        try:
            async for raw in ws:
                try:
                    msg = json.loads(raw)
                    if not isinstance(msg, dict):
                        continue
                    await self.handle_message(ws, msg)
                except Exception as exc:
                    try:
                        await ws.send(json.dumps({"type": "error", "wire_version": WIRE_VERSION, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}))
                    except Exception:
                        break
        finally:
            self.clients.pop(ws, None)

    async def background_loop(self, run_scheduler: bool = True) -> None:
        while True:
            try:
                if run_scheduler:
                    await self._run_blocking(self.scheduler.run_due)
                    await self._run_blocking(self.scheduler.process_ad_hoc_queue)
                await self.broadcast_diff()
            except Exception as exc:
                from .util import append_jsonl
                append_jsonl(self.service.state_dir / "server_errors.jsonl", {"at": iso_now(), "error": str(exc)[:300]})
            await asyncio.sleep(30.0)


async def run_server(host: str = "127.0.0.1", port: int = 8765, run_scheduler: bool = True, service: VolTerminalService | None = None) -> None:
    hub = EngineHub(service)
    async with serve(hub.ws_handler, host, port, max_size=8 * 1024 * 1024, ping_interval=20, ping_timeout=20):
        task = asyncio.create_task(hub.background_loop(run_scheduler))
        print(f"cnvol WebSocket engine listening on ws://{host}:{port} (scheduler={run_scheduler})", flush=True)
        try:
            await asyncio.Future()
        finally:
            task.cancel()
