from __future__ import annotations

import copy
import json
import math
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from . import ENGINE_VERSION, HARNESS_VERSION, MODEL_VERSION, PROMPT_VERSION, SCHEMA_VERSION
from .calendar import MarketCalendar
from .calibration import CalibrationEngine
from .desk import DeskEngine
from .greeks import GreeksEngine
from .master import ContractMaster, TickerValidator
from .research import EvidenceLedger, validate_task
from .smile import BlendedSurface
from .snapshot import SnapshotEngine
from .sources import SourceRouter
from .spread import SpreadDeskEngine
from .structures import StructuresEngine
from .util import (ROOT, TZ_SHANGHAI, append_jsonl, atomic_write_json, clean_json, code_digest,
                   config_digest, iso_now, load_json, parse_ts, runtime_fingerprint, sha256_json, to_iso)


def fmt(v: Any, nd: int = 2) -> str:
    if v is None:
        return ""
    try:
        if hasattr(v, "ndim") and getattr(v, "ndim", 0) > 0:
            arr = v.reshape(-1) if hasattr(v, "reshape") else list(v)
            if len(arr) != 1:
                return str(v)[:40]
            v = arr[0]
        f = float(v)
        if not math.isfinite(f):
            return ""
        return f"{f:.{nd}f}"
    except Exception:
        return str(v)[:40]


def _health_word(level: str) -> str:
    return {"green": "Green", "amber": "Amber", "red": "Red"}.get(str(level).lower(), "Amber")


class VolTerminalService:
    """Local engine coordinator. Engines remain stateless; prior state is passed explicitly."""

    def __init__(self, state_dir: Path | None = None, artifacts_dir: Path | None = None) -> None:
        self.root = ROOT
        self.state_dir = state_dir or (self.root / "state")
        self.artifacts_dir = artifacts_dir or (self.root / "artifacts")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.artifacts_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.state_dir / "engine_state.json"
        self.products = load_json(self.root / "config/products.json")["products"]
        self.watchlist_cfg = load_json(self.root / "config/watchlist.json")
        self.spreads_cfg = load_json(self.root / "config/spreads.json")
        self.greeks_cfg = load_json(self.root / "config/greeks.json")
        self.budgets = load_json(self.root / "config/budgets.json")
        self.structures_cfg = load_json(self.root / "config/structures.json")
        self.positions_cfg = load_json(self.root / "config/positions.json")
        self.research_cfg = load_json(self.root / "config/research_contract.json")
        self.calendar = MarketCalendar()
        self.master = ContractMaster(self.products, self.calendar)
        self.validator = TickerValidator(self.master)
        self.router = SourceRouter(self.products, self.state_dir, int(self.budgets.get("retries", 2)))
        self.snapshots = SnapshotEngine(self.products, self.master, router=self.router, artifacts_dir=self.artifacts_dir, calendar=self.calendar)
        self.calibration = CalibrationEngine(self.products, self.budgets, self.research_cfg)
        self.spreads = SpreadDeskEngine(self.products, self.spreads_cfg, artifacts_dir=self.artifacts_dir)
        self.greeks = GreeksEngine(self.greeks_cfg)
        self.structures = StructuresEngine(self.structures_cfg, self.budgets, self.products)
        self.desk = DeskEngine(self.products, self.router, self.state_dir)
        self.state = load_json(self.state_file, None) if self.state_file.exists() else self._empty_state()

    def _empty_state(self) -> dict[str, Any]:
        return {"schema_version": SCHEMA_VERSION, "engine_version": ENGINE_VERSION, "seq": 0,
                "updated_at": iso_now(), "products": {}, "candidates": [], "alerts": [], "saved_spreads": {}}

    def effective_watchlist(self) -> list[str]:
        return self.validator.effective_watchlist()

    def _research_task(self, product: str, as_of: datetime, decision: str | None = None) -> Any:
        raw = {"task_id": f"{product}-{as_of.strftime('%Y%m%d%H%M%S')}", "decision": decision or f"Decide whether {product} fitted volatility wings and spread signals merit desk review",
               "as_of": to_iso(as_of), "universe": [product], "evidence_rule": "as_of_available_sources_only_with_citations",
               "score_threshold": self.research_cfg["rubric"]["pass_score"], "prompt_version": PROMPT_VERSION}
        return validate_task(raw, self.research_cfg)

    def run_product(self, product: str, as_of: datetime | None = None, mode: str = "auto",
                    commit: bool = True, ad_hoc: bool = False) -> dict[str, Any]:
        product = product.upper()
        if product not in self.products:
            raise KeyError(f"Product {product} is not loaded in verified PRODUCTS master")
        as_of = as_of or datetime.now(TZ_SHANGHAI)
        as_of_iso = to_iso(as_of)
        task = self._research_task(product, as_of)
        requested_as_of_iso = to_iso(as_of)
        run_id = uuid.uuid4().hex[:16]
        t_start = time.perf_counter()
        prior_product = copy.deepcopy(self.state["products"].get(product))
        prior_surface = prior_product.get("surface_state") if prior_product else None
        prior_greeks = prior_product.get("greeks_state") if prior_product else None
        prior_structs = prior_product.get("structures_state") if prior_product else None
        self.router.last_calls = []
        timings = {}
        trace: dict[str, Any] = {"run_id": run_id, "product": product, "as_of": as_of_iso,
                                 "task": task.__dict__, "versions": {"model": MODEL_VERSION, "harness": HARNESS_VERSION,
                                                                    "prompt": PROMPT_VERSION, "engine": ENGINE_VERSION, "schema": SCHEMA_VERSION},
                                 "config_hash": config_digest(), "code_digest": code_digest(),
                                 "runtime": runtime_fingerprint(), "ad_hoc": ad_hoc, "stages": {}, "tool_calls": [],
                                 "artifacts": {}, "tokens": 0, "cost_currency": 0.0, "review_burden_minutes_estimate": 1.5}

        try:
            t0 = time.perf_counter()
            snap = self.snapshots.run(product, as_of, mode=mode)
            # Contemporaneous live runs bind evaluation cutoff to the last source response receipt within 60s.
            if mode in ("live", "auto") and snap.get("source_meta", {}).get("mode") in ("intraday_live", "degraded_sina_indicative"):
                ev_ts = parse_ts(snap["source_meta"].get("published_at") or as_of_iso)
                if ev_ts > as_of and (ev_ts - as_of).total_seconds() <= 60.0:
                    as_of = ev_ts
                    as_of_iso = to_iso(as_of)
                    task = self._research_task(product, as_of, task.decision)
                    trace["as_of"] = as_of_iso
                    trace["task"] = task.__dict__
            trace["requested_as_of"] = requested_as_of_iso
            timings["snapshot_ms"] = (time.perf_counter() - t0) * 1000.0
            t0 = time.perf_counter()
            surface = self.calibration.run(product, snap, as_of_iso, prior_state=prior_surface, budgets=self.budgets)
            timings["calibration_ms"] = (time.perf_counter() - t0) * 1000.0
            t0 = time.perf_counter()
            spread = self.spreads.run(product, as_of, snap, self.router, limit_locked=False)
            timings["spread_ms"] = (time.perf_counter() - t0) * 1000.0
            t0 = time.perf_counter()
            structures = self.structures.run(product, surface, spread, as_of_iso, prior_structures=prior_structs)
            timings["structures_ms"] = (time.perf_counter() - t0) * 1000.0
            t0 = time.perf_counter()
            positions = [p for p in self.positions_cfg.get("positions", []) if str(p.get("product", product)).upper() == product]
            greeks = self.greeks.run(product, surface, positions, structures, prior_greeks, r=float(surface.get("r", 0.02)), as_of_iso=as_of_iso)
            timings["greeks_ms"] = (time.perf_counter() - t0) * 1000.0
            t0 = time.perf_counter()
            desk = self.desk.run(product, surface, spread, as_of_iso)
            timings["desk_ms"] = (time.perf_counter() - t0) * 1000.0

            # Point-in-time evidence ledger: published_at or contemporaneous capture timestamp must be <= as_of.
            ledger = EvidenceLedger(as_of_iso, task.evidence_rule)
            s_meta = snap["source_meta"]
            ev_available = s_meta.get("published_at") or s_meta.get("captured_at") or as_of_iso
            # Capture timestamp of an official file fetched now cannot masquerade as contemporaneous, but its dated exchange release is evidence.
            ev_ok = ledger.add("MKT_CHAIN", "timestamped_market_data", ev_available,
                               s_meta.get("source_url") or s_meta["source"], snap["cleaned_sha256"], "raw_chain")
            # Contract rules verified on publication/verification date.
            cfg_p = self.products[product]
            pub_date = "2025-11-10" if product in ("SC", "ZN") else ("2022-09-27" if cfg_p["exch"] == "CZCE" else "2025-12-17")
            if pub_date > as_of_iso[:10] and product in ("SC", "ZN") and "2025-11-10" > as_of_iso[:10]:
                pub_date = cfg_p["verified_on"]
            ledger.add("RULE_MASTER", "point_in_time_contract_master", f"{pub_date}T00:00:00+08:00",
                       cfg_p["ltd_citation"], sha256_json(cfg_p["ltd_rule"]), "lifecycle_rule")
            ledger.add("CALENDAR_HOLIDAYS", "point_in_time_contract_master", "2025-12-18T00:00:00+08:00",
                       "DolphinDBModules MarketHoliday and exchange holiday notices", sha256_json(sorted(d.isoformat() for d in self.calendar.holidays[cfg_p["exch"]] if d.year in (as_of.year, as_of.year + 1))), "calendar")
            citations = [c["evidence_id"] for c in ledger.citation_bundle()]
            claims_ok, missing_cit = ledger.check_claims(citations)
            pit_valid = ev_ok and claims_ok and not ledger.leakage_events

            # Aggregate health and visible badges.
            cycle_ms = (time.perf_counter() - t_start) * 1000.0
            over_cycle = cycle_ms > float(self.budgets["per_product_cycle_budget_s"]) * 1000.0
            val = surface.get("exchange_validation", {})
            reasons = list(snap.get("source_attempts", []))
            health_level = snap["health"]
            if desk and val.get("status") == "over_tolerance":
                health_level = "red" if health_level == "red" else "amber"
                reasons.append({"reason_code": "EXCHANGE_VALIDATION_OVER_TOLERANCE", "validation": val})
            if not pit_valid:
                health_level = "red"
                reasons.append({"reason_code": "PIT_EVIDENCE_GATE_FAILED", "leakage_events": ledger.leakage_events})
            if over_cycle or surface.get("fit_budget_exceeded"):
                reasons.append({"reason_code": "PERFORMANCE_BUDGET_EXCEEDED", "cycle_ms": cycle_ms, "fit_ms": surface.get("total_fit_and_grid_ms")})
                if health_level == "green":
                    health_level = "amber"
            if greeks.get("cross_check_deviation_max", 0.0) > float(self.greeks_cfg.get("tolerance", 0.01)) and greeks.get("leg_count", 0) > 0:
                reasons.append({"reason_code": "GREEK_CROSS_CHECK_DEVIATION", "deviation": greeks["cross_check_deviation_max"]})
            if structures and any("error" in x for x in structures):
                reasons.append({"reason_code": "STRUCTURE_PRICING_ERROR", "errors": [x for x in structures if "error" in x]})
                if health_level == "green":
                    health_level = "amber"

            rationale = (f"{surface['model_badges'].__len__()} fitted slices with seam {surface['seam_location']}; "
                         f"exchange validation {val.get('status')}; spread term {spread.get('term_label')} on {spread.get('pair_count')} pairs")
            uncertainty = dict(surface.get("uncertainty", {}), price_basis=s_meta.get("price_basis"),
                               validation_status=val.get("status"), extra_uncertainties=([snap["health_note"]] if snap.get("health_note") else []))
            risk_notes = []
            if s_meta.get("price_basis") != "settle":
                risk_notes.append("Indicative chain prices are not exchange settlement")
            if val.get("status") != "pass":
                risk_notes.append(f"Exchange IV/Delta reconciliation status is {val.get('status')}")
            risk_notes.extend(["Higher-order greeks are experimental until cross-check sign-off", "Candidates are research prompts requiring human review"])

            pstate = {"schema_version": SCHEMA_VERSION, "product": product, "as_of": as_of_iso, "run_id": run_id,
                      "decision": task.decision, "surface_state": surface, "spread_state": spread,
                      "greeks_state": greeks, "structures_state": structures, "desk_state": desk,
                      "health": {"level": health_level, "status": _health_word(health_level), "source": s_meta["source"],
                                 "data_vintage": s_meta.get("trade_date"), "price_basis": s_meta.get("price_basis"),
                                 "last_run": as_of_iso, "cycle_ms": cycle_ms, "fit_ms": surface.get("total_fit_and_grid_ms"),
                                 "reject_count": len(snap.get("rejects", [])), "reasons": reasons,
                                 "pit_valid": pit_valid, "limit_locked": bool(surface.get("limit_locked", False)),
                                 "score": self._product_score(surface, pit_valid, over_cycle)},
                      "snapshots_archive": {"raw_file": Path(snap["raw_path"]).name, "cleaned_file": Path(snap["cleaned_path"]).name,
                                            "spread_history_file": Path(spread["raw_history_path"]).name if spread.get("raw_history_path") else ""},
                      "positions_used": clean_json(positions),
                      "rationale": rationale, "evidence_citations": citations, "evidence_ledger": ledger.citation_bundle(),
                      "uncertainty": uncertainty, "risk_notes": risk_notes, "timings_ms": timings,
                      "reject_reason_counts": _count_reasons(snap.get("rejects", []))}
            pstate["score"] = pstate["health"]["score"]
            trace["stages"] = timings
            trace["tool_calls"] = list(self.router.last_calls)
            trace["tool_call_count"] = len(trace["tool_calls"])
            trace["artifacts"] = {"raw_parquet": snap["raw_path"], "raw_sha256": snap["raw_sha256"],
                                  "cleaned_parquet": snap["cleaned_path"], "cleaned_sha256": snap["cleaned_sha256"]}
            trace["latency_ms"] = cycle_ms
            trace["latency_s"] = cycle_ms / 1000.0
            trace["pit_valid"] = pit_valid
            trace["leakage_events"] = ledger.leakage_events
            trace["final_output_summary"] = {"score": pstate["score"], "slices": len(surface["slices"]), "health": health_level,
                                              "validation": val, "fit_ms": surface.get("total_fit_and_grid_ms")}
            trace["scorecard"] = self.scorecard_for_trace(trace, surface)
            trace["ok"] = True

            if commit:
                self._commit_product(pstate, trace)
            return {"ok": True, "product": product, "run_id": run_id, "state": pstate, "trace": trace}
        except Exception as exc:
            cycle_ms = (time.perf_counter() - t_start) * 1000.0
            trace.update({"ok": False, "latency_ms": cycle_ms, "latency_s": cycle_ms / 1000.0,
                          "tool_calls": list(self.router.last_calls), "failure_class": type(exc).__name__,
                          "failure_detail": str(exc)[:500], "final_output_summary": None})
            if commit and prior_product:
                self._commit_failure(product, prior_product, trace, str(exc))
            append_jsonl(self.artifacts_dir / "run_logs" / "runs.jsonl", trace)
            return {"ok": False, "product": product, "run_id": run_id, "trace": trace, "error": str(exc)}

    def _product_score(self, surface: dict[str, Any], pit_valid: bool, over_cycle: bool) -> float:
        val = surface.get("exchange_validation", {})
        q = 1.0 if val.get("status") == "pass" else (0.55 if val.get("status") == "source_unavailable" else 0.3)
        s = 1.0 if not over_cycle and not surface.get("fit_budget_exceeded") else 0.0
        return float(round(0.6 * q + 0.2 * (1.0 if pit_valid else 0.0) + 0.2 * s, 4))

    def scorecard_for_trace(self, trace: dict[str, Any], surface: dict[str, Any]) -> dict[str, Any]:
        budgets = self.budgets
        weights = self.research_cfg["rubric"]["weights"]
        val = surface.get("exchange_validation", {})
        dims = {
            "quality": 1.0 if val.get("status") == "pass" else (0.65 if val.get("status") == "source_unavailable" else 0.25),
            "pit_validity": 1.0 if trace.get("pit_valid") else 0.0,
            "evidence_quality": 1.0 if trace.get("artifacts") and val else 0.4,
            "calibration_uncertainty": 1.0 if (surface.get("uncertainty", {}).get("max_slice_rmse_vol") or 0) < 0.05 else 0.6,
            "tool_call_validity": 1.0 if trace.get("tool_call_count", 0) <= budgets.get("tool_calls", 40) else 0.0,
            "latency": 1.0 if trace.get("latency_s", 999) <= self.research_cfg["budgets"]["run_latency_s"] else 0.0,
            "cost_review": 1.0 if trace.get("tokens", 0) == 0 else 0.5,
            "risk_safety": 1.0 if trace.get("pit_valid") else 0.0,
            "reproducibility": 1.0 if trace.get("config_hash") and trace.get("code_digest") else 0.0,
            "speed": 1.0 if (trace.get("latency_s", 999) <= self.research_cfg["budgets"]["run_latency_s"] and not surface.get("fit_budget_exceeded")) else 0.0,
        }
        score = sum(weights[k] * dims[k] for k in weights)
        hard_pass = dims["pit_validity"] == 1.0 and dims["risk_safety"] == 1.0 and dims["speed"] > 0 and trace.get("tool_call_count", 0) <= budgets.get("tool_calls", 40)
        return {"dimensions": dims, "weights": weights, "weighted_score": round(score, 4),
                "threshold": self.research_cfg["rubric"]["pass_score"], "hard_gates_passed": hard_pass,
                "passed": score >= self.research_cfg["rubric"]["pass_score"] and hard_pass}

    def _commit_product(self, pstate: dict[str, Any], trace: dict[str, Any]) -> None:
        new_state = copy.deepcopy(self.state)
        new_state["products"][pstate["product"]] = clean_json(pstate)
        # Desk peer z uses matched evaluation dates across loaded products.
        desks = {k: v["desk_state"] for k, v in new_state["products"].items() if v.get("desk_state")}
        self.desk.apply_peer_z(desks)
        for k, d in desks.items():
            if k in new_state["products"]:
                new_state["products"][k]["desk_state"] = d
                new_state["products"][k]["candidates"] = d.get("candidates", [])
        new_state["candidates"] = [c for v in new_state["products"].values() for c in v.get("desk_state", {}).get("candidates", [])]
        new_state["alerts"] = build_alerts(new_state["products"])
        new_state["seq"] = int(new_state.get("seq", 0)) + 1
        new_state["updated_at"] = iso_now()
        new_state["versions"] = {"model": MODEL_VERSION, "harness": HARNESS_VERSION, "prompt": PROMPT_VERSION,
                                 "engine": ENGINE_VERSION, "schema": SCHEMA_VERSION,
                                 "pricelib": self.structures_cfg.get("pricelib_version"), "config_hash": config_digest()}
        atomic_write_json(self.state_file, new_state)
        self.state = new_state
        # Immutable per-run product state archive supports point-in-time replay.
        from .util import immutable_json
        stamp = parse_ts(pstate["as_of"]).strftime("%Y%m%dT%H%M%S%z")
        immutable_json(self.artifacts_dir / "product_states" / pstate["product"] / f"{stamp}_{pstate['run_id']}.json", pstate)
        append_jsonl(self.artifacts_dir / "run_logs" / "runs.jsonl", trace)

    def _commit_failure(self, product: str, prior_product: dict[str, Any], trace: dict[str, Any], detail: str) -> None:
        new_state = copy.deepcopy(self.state)
        old = copy.deepcopy(prior_product)
        h = old.get("health", {})
        h.update({"level": "red", "status": "Red", "stale_from_failed_run": True, "failure_detail": detail[:200],
                  "last_failed_at": iso_now()})
        old["health"] = h
        new_state["products"][product] = old
        new_state["seq"] = int(new_state.get("seq", 0)) + 1
        new_state["updated_at"] = iso_now()
        new_state["alerts"] = build_alerts(new_state["products"])
        atomic_write_json(self.state_file, new_state)
        self.state = new_state

    def run_baseline(self, as_of: datetime, mode: str = "eod") -> dict[str, Any]:
        result = self.run_product("SC", as_of=as_of, mode=mode, commit=True)
        bdir = self.artifacts_dir / "baseline"
        bdir.mkdir(parents=True, exist_ok=True)
        summary = {"baseline_product": "SC", "recorded_at": iso_now(), "run_id": result["run_id"], "ok": result["ok"],
                   "trace_file": str(bdir / f"trace_{result['run_id']}.json"), "scorecard": result["trace"].get("scorecard"),
                   "latency_s": result["trace"].get("latency_s"), "fit_ms": (result["state"].get("surface_state", {}).get("total_fit_and_grid_ms") if result["ok"] else None),
                   "versions": result["trace"]["versions"], "artifacts": result["trace"].get("artifacts", {})}
        atomic_write_json(bdir / f"trace_{result['run_id']}.json", result["trace"])
        atomic_write_json(bdir / "latest_baseline.json", summary)
        if not (bdir / "baseline_review_decision.json").exists():
            atomic_write_json(bdir / "baseline_review_decision.json", {"review_status": "pending_review", "recorded_at": iso_now(), "baseline_run_id": result["run_id"]})
        return {**result, "baseline_summary": summary}

    def review_baseline(self, reviewer: str, approve: bool, notes: str = "") -> dict[str, Any]:
        bdir = self.artifacts_dir / "baseline"
        latest = load_json(bdir / "latest_baseline.json")
        if not latest or not latest.get("ok"):
            raise RuntimeError("Cannot review baseline: no successful SC baseline recorded")
        sc = latest.get("scorecard") or {}
        decision = {"review_status": "approved" if approve else "rejected", "reviewer": reviewer, "reviewed_at": iso_now(),
                    "baseline_run_id": latest["run_id"], "scorecard_passed_at_review": bool(sc.get("passed")), "notes": notes[:1000]}
        # Baseline release cannot be approved with failed PIT or speed budget gates.
        if approve and not sc.get("passed"):
            raise RuntimeError(f"Baseline release checklist failed: {sc}")
        atomic_write_json(bdir / "baseline_review_decision.json", decision)
        append_jsonl(bdir / "review_audit.jsonl", decision)
        return decision

    def assert_expansion_allowed(self) -> dict[str, Any]:
        dec = load_json(self.artifacts_dir / "baseline/baseline_review_decision.json", {})
        if dec.get("review_status") != "approved":
            raise RuntimeError("Expansion discipline blocked: SC minimum baseline must be recorded and approved first")
        return dec

    def run_watchlist(self, products: list[str] | None = None, mode: str = "auto", as_of: datetime | None = None,
                      enforce_baseline_gate: bool = True) -> dict[str, Any]:
        if enforce_baseline_gate:
            self.assert_expansion_allowed()
        plist = products or self.effective_watchlist()
        t0 = time.perf_counter()
        results = [self.run_product(p, as_of=as_of, mode=mode) for p in plist]
        full_s = time.perf_counter() - t0
        full_cycle = {"products": plist, "cycle_s": full_s, "budget_s": self.budgets["full_cycle_budget_s"],
                      "passed_budget": full_s <= float(self.budgets["full_cycle_budget_s"]),
                      "failed_products": [r["product"] for r in results if not r["ok"]],
                      "finished_at": iso_now()}
        atomic_write_json(self.state_dir / "last_full_cycle.json", full_cycle)
        return {"full_cycle": full_cycle, "results": results}

    def ticker_request(self, ticker: str, action: str = "add", as_of: datetime | None = None) -> dict[str, Any]:
        as_of = as_of or datetime.now(TZ_SHANGHAI)
        res = self.validator.submit(action, ticker, as_of)
        if action == "remove" and res.get("changed"):
            return {**res, "note": "Removed from user watchlist"}
        if not res.get("approved"):
            return res
        prod = res["product"]
        if prod not in self.products:
            # User-entered product outside the 9 verified PRODUCTS rules cannot calibrate silently.
            return {**res, "approved": False, "reason_code": "PRODUCT_LIFECYCLE_NOT_CONFIGURED",
                    "detail": f"{prod} is domestic and master-resolved for identity, but lacks configured session and lifecycle parameters for calibration"}
        aw = self.calendar.active_window(as_of, self.products[prod])
        if not aw["open"] and action == "add" and res.get("changed"):
            # Approved addition persists in watchlist; ad-hoc cycle itself queues to next session window.
            pass
        if not aw["open"]:
            nxt = to_iso(self.calendar.next_session_open(as_of, self.products[prod]))
            q = load_json(self.state_dir / "ad_hoc_queue.json", [])
            item = {"product": prod, "requested_ticker": ticker, "requested_at": to_iso(as_of), "next_session_open": nxt, "status": "queued"}
            if not any(x["product"] == prod and x["status"] == "queued" for x in q):
                q.append(item)
                atomic_write_json(self.state_dir / "ad_hoc_queue.json", q)
            return {**res, "status": "queued", "next_session_open": nxt,
                    "message": f"Market closed for {prod}; ad-hoc calibration queued to next session window"}
        result = self.run_product(prod, as_of=as_of, mode="live", commit=True, ad_hoc=True)
        return {**res, "status": "completed" if result["ok"] else "failed", "run_id": result["run_id"], "fit_ms": result.get("state", {}).get("surface_state", {}).get("total_fit_and_grid_ms")}


def _count_reasons(rows: list[dict[str, Any]]) -> dict[str, int]:
    from collections import Counter
    return dict(Counter(str(r.get("reason_code", "UNKNOWN")) for r in rows))


def build_alerts(products_state: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    alerts = []
    for p, st in products_state.items():
        h = st.get("health", {})
        if h.get("level") == "red":
            alerts.append({"level": "red", "product": p, "code": "HEALTH_RED", "text": h.get("failure_detail") or "Product health red"})
        if h.get("limit_locked"):
            alerts.append({"level": "amber", "product": p, "code": "LIMIT_LOCKED", "text": "Calibration frozen on limit lock"})
        if h.get("price_basis") and h.get("price_basis") != "settle":
            alerts.append({"level": "amber", "product": p, "code": "INDICATIVE_DATA", "text": "Indicative prices in use"})
        for r in h.get("reasons", []):
            if r.get("reason_code") in ("PERFORMANCE_BUDGET_EXCEEDED", "EXCHANGE_VALIDATION_OVER_TOLERANCE"):
                alerts.append({"level": "amber", "product": p, "code": r["reason_code"], "text": r["reason_code"]})
        for st_row in st.get("structures_state", []):
            if st_row.get("barrier_proximity_knockin_pct") is not None and st_row["barrier_proximity_knockin_pct"] < 0.03:
                alerts.append({"level": "red", "product": p, "code": "BARRIER_PROXIMITY", "text": st_row["name"]})
    return clean_json(alerts)


def build_view_state(full_state: dict[str, Any], panel_specs: dict[str, Any]) -> dict[str, Any]:
    """Slim desktop-facing projection: precomputed polylines/cells and formatted rows only."""
    products_view = {}
    for p, st in sorted(full_state.get("products", {}).items()):
        s = st.get("surface_state") or {}
        sp = st.get("spread_state") or {}
        g = st.get("greeks_state") or {}
        ds = st.get("desk_state") or {}
        h = st.get("health") or {}
        vol_rows = [[x["expiry"], fmt(x["tenor_days"], 0), fmt(next((sl["atm_iv"] * 100 for sl in s.get("slices", []) if sl["expiry"] == x["expiry"]), 0), 2),
                     fmt(next((sl.get("skew_10pct_vol_points") for sl in s.get("slices", []) if sl["expiry"] == x["expiry"]), None)),
                     str(next((sl["n_strikes"] for sl in s.get("slices", []) if sl["expiry"] == x["expiry"]), "")),
                     x["model"], str(next((sl["staleness_cycles"] for sl in s.get("slices", []) if sl["expiry"] == x["expiry"]), 0)),
                     fmt(next((sl["fit_ms"] for sl in s.get("slices", []) if sl["expiry"] == x["expiry"]), None), 1)] for x in s.get("model_badges", [])]
        badges = " ".join(f"{x['model']} Slice{i+1}" for i, x in enumerate(s.get("model_badges", []))) or "No slices"
        seam = s.get("seam_location")
        seam_txt = f"{fmt(seam.get('tenor_days'), 0)} days" if isinstance(seam, dict) else "No SVI seam"
        oz, pz = ds.get("own_z", {}), ds.get("peer_z", {})
        vrp_rows = [[fmt(ds.get("iv_30"), 4), fmt(ds.get("iv_60"), 4), fmt(ds.get("iv_90"), 4), fmt(ds.get("rv_30"), 4),
                     fmt(ds.get("vrp_30"), 3), fmt(oz.get("vrp30"), 2), fmt(pz.get("vrp30"), 2)]]
        skew_rows = [[fmt(ds.get("rr25"), 2), fmt(oz.get("rr25"), 2), fmt(ds.get("term_slope"), 2), ds.get("term_label") or "", "Curve"]]
        spread_rows = [[x["near"], x["far"], fmt(x["spread"]), fmt(x["delta_d"]), fmt(x.get("z_ref")), "Yes" if x.get("stretch") else "No",
                        x.get("curve_shape", ""), x.get("price_basis", "")] for x in sp.get("pairs", [])[:120]]
        net = g.get("net_including_structures") or g.get("net") or {}
        greeks_rows = [[fmt(net.get("delta")), fmt(net.get("gamma"), 4), fmt(net.get("vega")), fmt(net.get("theta")), fmt(net.get("rho"))]]
        scenario_rows = [[x["scenario"], fmt(x["pnl"])] for x in g.get("scenarios", [])]
        struct_rows = [[x.get("name", ""), fmt(x.get("pv")), fmt(x.get("live_vs_entry_pnl")),
                        fmt((x.get("barrier_proximity_knockin_pct") or 0) * 100.0) + "pct" if x.get("pv") is not None else "",
                        x.get("next_autocall") or "", str(x.get("autocall_countdown_days") or ""),
                        (fmt((x.get("autocall_probability") or 0) * 100.0, 1) + "pct") if x.get("autocall_probability") is not None else "",
                        x.get("engine_badge", "")] for x in st.get("structures_state", [])]
        cand_rows = [[x.get("preset", "").replace("_", " "), x.get("product", ""), fmt(x.get("score_z")),
                      x.get("rich_wing", ""), x.get("expression", "")[:60], x.get("state", "")] for x in ds.get("candidates", [])]
        age_min = 0.0
        try:
            age_min = max(0.0, (parse_ts(iso_now()) - parse_ts(st["as_of"])).total_seconds() / 60.0)
        except Exception:
            pass
        products_view[p] = {
            "vol": {"rows": vol_rows, "badges": badges[:80], "seam": seam_txt, "model_rule": "SABR near SVI far",
                    "chart": s.get("chart", {}), "stale_badge": ("Frozen" if h.get("limit_locked") else "Stale" if age_min > 60 else "Current")},
            "vrp": {"rows": vrp_rows},
            "skew": {"rows": skew_rows, "chart": {"term_polyline": [[i, x["price"]] for i, x in enumerate(sp.get("curve", []))]}},
            "spread": {"rows": spread_rows, "term": sp.get("term_label") or "", "roll": ("Roll signal" if sp.get("roll", {}).get("roll_signal") else "No roll")},
            "greeks": {"rows": greeks_rows, "scenario_rows": scenario_rows, "ladder": g.get("expiry_ladder", []), "experimental": True},
            "structures": {"rows": struct_rows},
            "candidates": {"rows": cand_rows},
            "meta": {"as_of": st.get("as_of"), "run_id": st.get("run_id"), "score": st.get("score"), "mode": "Free" if not st.get("structures_state") else st["structures_state"][0].get("engine_badge", "Free")},
            "health": h,
        }
    # Global candidates and health rows across products, respecting configured label limits on headers.
    global_candidates = []
    for p, pv in products_view.items():
        for r in pv["candidates"]["rows"]:
            # Include key at end for dismiss action (not a display label).
            global_candidates.append({"product": p, "row": r})
    def _age_min(last_run: str | None) -> float:
        try:
            return round(max(0.0, (parse_ts(iso_now()) - parse_ts(last_run)).total_seconds() / 60.0), 1) if last_run else 0.0
        except Exception:
            return 0.0
    health_rows = [[p, (st.get("health") or {}).get("status", ""), (st.get("health") or {}).get("source", "")[:24],
                    (st.get("health") or {}).get("data_vintage") or "", fmt(_age_min((st.get("health") or {}).get("last_run")), 0),
                    str((st.get("health") or {}).get("reject_count", 0)), fmt((st.get("health") or {}).get("fit_ms"), 0),
                    fmt((st.get("health") or {}).get("cycle_ms"), 0)] for p, st in sorted(full_state.get("products", {}).items())]
    return clean_json({"schema_version": SCHEMA_VERSION, "seq": int(full_state.get("seq", 0)),
                       "updated_at": full_state.get("updated_at"), "products": products_view,
                       "health_rows": health_rows, "candidate_index": global_candidates,
                       "alerts": full_state.get("alerts", [])[:30], "versions": full_state.get("versions", {}),
                       "engine_status": "Connected" if products_view else "Awaiting baseline"})
