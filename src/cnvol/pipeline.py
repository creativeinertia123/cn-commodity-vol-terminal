from __future__ import annotations

import copy
import json
import math
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np

from . import ENGINE_VERSION, HARNESS_VERSION, MODEL_VERSION, PROMPT_VERSION, SCHEMA_VERSION
from .calendar import MarketCalendar
from .calibration import CalibrationEngine
from .deltalab import DeltaLabEngine
from .desk import DeskEngine
from .greeks import GreeksEngine
from .master import ContractMaster, TickerValidator
from .openctp import BASIS_HEADERS, OpenCtpClient
from .parallel_pool import DriverWorkerPool
from .tqdata import TQ_DOC_CITATION, tq_pid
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


COMMODITY_EXCHANGES = ("SHFE", "INE", "DCE", "CZCE", "GFEX")
DEFAULT_DAY_SESSIONS = [["09:00", "10:15"], ["10:30", "11:30"], ["13:30", "15:00"]]


def _tqsdk_session_window(entry: dict[str, Any]) -> dict[str, Any]:
    hint = entry.get("tq_session_window_hint") or {}
    day = [[str(a)[:5], str(b)[:5]] for a, b in (hint.get("day") or []) if len(str(a)) >= 5 and len(str(b)) >= 5]
    sw: dict[str, Any] = {"day": day or [list(x) for x in DEFAULT_DAY_SESSIONS], "annual_sessions": 243}
    night = hint.get("night") or []
    if night:
        start = str(night[0][0])[:5]
        end_raw = str(night[0][1])[:5]
        hh = int(end_raw[:2])
        if hh >= 24:
            hh -= 24
        sw["night_start"] = start
        sw["night_end"] = f"{hh:02d}:{end_raw[3:5]}"
    return sw


def tqsdk_product_cfg(entry: dict[str, Any]) -> dict[str, Any]:
    """Product config whose contract lifecycle (every option expiry) is supplied by TqSdk query_symbol_info."""
    return {
        "code": entry["symbol"], "exch": entry["exchange"], "peer": entry["exchange"].lower(),
        "style": "american", "ltd_rule": {"kind": "tqsdk_expire_datetime"},
        "style_verified": False, "rule_history_complete": True,
        "session_window": _tqsdk_session_window(entry),
        "primary_source": "tqsdk", "fallback_source": "tqsdk", "validation_source": "tqsdk",
        "sabr_max_tenor": 55, "svi_min_strikes": 8,
        "strike_listing_rule": {"range_limit_multiple": 1.5, "publication_basis": "exchange_notices_and_daily_chain"},
        "contract_multiplier": float(entry.get("volume_multiple") or 1.0),
        "price_unit_scale": 1.0,
        "ltd_citation": TQ_DOC_CITATION, "style_citation": TQ_DOC_CITATION,
        "lifecycle_source": "tqsdk_expire_datetime", "lifecycle_verifier": "tqsdk_vendor_symbol_info",
        "verified_on": entry.get("date"),
    }


def expand_products(products_cfg: dict[str, dict[str, Any]], registry_cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Every TqSdk-registered commodity product is runnable: TqSdk delivers each option's expire_datetime."""
    out = {k: dict(v) for k, v in products_cfg.items()}
    for e in registry_cfg.get("entries", []):
        sym = e.get("symbol")
        if not sym or sym in out or e.get("asset_class") != "commodity":
            continue
        if e.get("exchange") not in COMMODITY_EXCHANGES:
            continue
        out[sym] = tqsdk_product_cfg(e)
    return out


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
        self.registry_cfg = load_json(self.root / "config/product_registry.json", {})
        self.products = expand_products(self.products, self.registry_cfg)
        self.watchlist_cfg = load_json(self.root / "config/watchlist.json")
        self.spreads_cfg = load_json(self.root / "config/spreads.json")
        self.greeks_cfg = load_json(self.root / "config/greeks.json")
        self.budgets = load_json(self.root / "config/budgets.json")
        self.structures_cfg = load_json(self.root / "config/structures.json")
        self.positions_cfg = load_json(self.root / "config/positions.json")
        self.research_cfg = load_json(self.root / "config/research_contract.json")
        self.calendar = MarketCalendar(root=self.root)
        self.master = ContractMaster(self.products, self.calendar)
        self.validator = TickerValidator(self.master)
        self.pool = DriverWorkerPool(max_workers=int(self.budgets.get("worker_processes", 6)), name="engine-driver")
        self.router = SourceRouter(self.products, self.state_dir, int(self.budgets.get("retries", 2)), pool=self.pool, calendar=self.calendar)
        self._commit_lock = threading.RLock()
        self._desk_seed_cache: dict[str, tuple[str, list, dict]] = {}
        self._last_cal_refresh_mono = 0.0
        self.registry_options = []
        for e in self.registry_cfg.get("entries", []):
            sym = e["symbol"]
            commodity = e.get("asset_class", "commodity") == "commodity"
            runnable = commodity and sym in self.products and e.get("exchange") in COMMODITY_EXCHANGES
            self.registry_options.append({
                "symbol": sym, "exchange": e["exchange"],
                "verification_state": "verified" if runnable else e["verification_state"],
                "verifier": ("tqsdk_vendor_lifecycle" if runnable else e.get("verifier")),
                "asset_class": e.get("asset_class", "commodity"),
                "lifecycle_source": ("tqsdk_expire_datetime" if runnable else None),
                "reason_code": None if runnable else e.get("calibration_fail_closed_reason"),
                "text": f"{sym} ({e['exchange']})",
            })
        self.snapshots = SnapshotEngine(self.products, self.master, router=self.router, artifacts_dir=self.artifacts_dir, calendar=self.calendar, budgets=self.budgets)
        self.calibration = CalibrationEngine(self.products, self.budgets, self.research_cfg)
        self.spreads = SpreadDeskEngine(self.products, self.spreads_cfg, artifacts_dir=self.artifacts_dir)
        self.greeks = GreeksEngine(self.greeks_cfg)
        self.structures = StructuresEngine(self.structures_cfg, self.budgets, self.products)
        self.desk = DeskEngine(self.products, self.router, self.state_dir)
        self.deltalab = DeltaLabEngine()
        self.openctp = OpenCtpClient()
        self._product_locks: dict[str, threading.RLock] = {}
        self._locks_guard = threading.Lock()
        self._last_snapshots: dict[str, dict[str, Any]] = {}
        self.vol_models_file = self.state_dir / "vol_models.json"
        loaded_models = load_json(self.vol_models_file, {}) if self.vol_models_file.exists() else {}
        self.vol_models: dict[str, str] = {str(k).upper(): str(v).upper() for k, v in (loaded_models or {}).items()}
        self.state = load_json(self.state_file, None) if self.state_file.exists() else self._empty_state()

    def _empty_state(self) -> dict[str, Any]:
        return {"schema_version": SCHEMA_VERSION, "engine_version": ENGINE_VERSION, "seq": 0,
                "updated_at": iso_now(), "products": {}, "candidates": [], "alerts": [], "saved_spreads": {},
                "registry_options": self.registry_options}

    def close(self) -> None:
        try:
            if getattr(self, "_overlap_exec", None) is not None:
                self._overlap_exec.shutdown(wait=True, cancel_futures=True)
                self._overlap_exec = None
        except Exception:
            pass
        try:
            self.pool.close()
        except Exception:
            pass

    def _ensure_tq_calendar(self, as_of: datetime) -> None:
        if time.monotonic() - self._last_cal_refresh_mono < 1800.0:
            return
        res = self.router.refresh_calendar_from_tq()
        if res.get("ok"):
            self._last_cal_refresh_mono = time.monotonic()
        else:
            self._calendar_warning = res.get("error")

    def _get_desk_tq_seed(self, product: str, snap: dict[str, Any], surface: dict[str, Any], as_of_iso: str) -> tuple[list, dict]:
        trade_td = str(snap.get("source_meta", {}).get("trade_date") or as_of_iso[:10])
        cached = self._desk_seed_cache.get(product)
        if cached and cached[0] == trade_td:
            return cached[1], cached[2]
        seed_cache_file = self.state_dir / "desk_seed_cache" / f"{product}_{trade_td}.json"
        if seed_cache_file.exists():
            disk = load_json(seed_cache_file, {}) or {}
            if disk.get("records"):
                self._desk_seed_cache[product] = (trade_td, disk["records"], disk.get("meta") or {})
                return disk["records"], disk.get("meta") or {}
        exch = self.products[product]["exch"]
        pid_c = product.upper() if exch == "CZCE" else product.lower()
        main_tq = f"KQ.m@{exch}.{pid_c}"
        payload = {
            "product": product, "exch": exch, "as_of_iso": as_of_iso, "max_date": trade_td,
            "annual": float(self.products[product]["session_window"].get("annual_sessions", 243)),
            "main_tq_symbol": main_tq, "trading_rows": [{"date": k, "trading": v} for k, v in (self.calendar.trading_flags or {}).items()],
            "data_length": 70, "tree_steps": 201, "num_partitions": 4,
        }
        res = self.router.desk_history_seed(payload)
        recs = res.get("records") or []
        meta_seed = {k: res.get(k) for k in ("source", "earliest_tq_date", "latest_tq_date", "worker_pids", "partitions_ok", "partition_errors", "elapsed_ms", "error") if res.get(k) is not None}
        meta_seed["tqsdk_bar_rule"] = "Every seed record uses TqSdk option daily close IV and TqSdk series future close with bar timestamp strictly earlier than as_of"
        self._desk_seed_cache[product] = (trade_td, recs, meta_seed)
        if recs:
            try:
                seed_cache_file.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_json(seed_cache_file, {"product": product, "trade_date": trade_td, "records": recs, "meta": meta_seed})
            except Exception:
                pass
        return recs, meta_seed

    def effective_watchlist(self) -> list[str]:
        return self.validator.effective_watchlist()

    def runnable_watchlist(self) -> list[str]:
        """Watchlist symbols with a verified product lifecycle that the engine can actually run."""
        return [p for p in self.effective_watchlist() if p in self.products]

    def _research_task(self, product: str, as_of: datetime, decision: str | None = None) -> Any:
        raw = {"task_id": f"{product}-{as_of.strftime('%Y%m%d%H%M%S')}", "decision": decision or f"Decide whether {product} fitted volatility wings and spread signals merit desk review",
               "as_of": to_iso(as_of), "universe": [product], "evidence_rule": "as_of_available_sources_only_with_citations",
               "score_threshold": self.research_cfg["rubric"]["pass_score"], "prompt_version": PROMPT_VERSION}
        return validate_task(raw, self.research_cfg)

    def _lock_for(self, product: str) -> threading.RLock:
        with self._locks_guard:
            lock = self._product_locks.get(product)
            if lock is None:
                lock = threading.RLock()
                self._product_locks[product] = lock
            return lock

    def run_product(self, product: str, as_of: datetime | None = None, mode: str = "auto",
                    commit: bool = True, ad_hoc: bool = False) -> dict[str, Any]:
        product = str(product).upper()
        # Per-product lock only: different products and scheduler ticks run concurrently on separate threads.
        with self._lock_for(product):
            return self._run_product_impl(product, as_of, mode, commit, ad_hoc)

    def _run_product_impl(self, product: str, as_of: datetime | None = None, mode: str = "auto",
                          commit: bool = True, ad_hoc: bool = False) -> dict[str, Any]:
        product = product.upper()
        if product not in self.products:
            raise KeyError(f"Product {product} is not loaded in verified PRODUCTS master")
        as_of = as_of or datetime.now(TZ_SHANGHAI)
        self._ensure_tq_calendar(as_of)
        as_of_iso = to_iso(as_of)
        task = self._research_task(product, as_of)
        requested_as_of_iso = to_iso(as_of)
        run_id = uuid.uuid4().hex[:16]
        t_start = time.perf_counter()
        with self._commit_lock:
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
            if mode in ("live", "auto") and snap.get("source_meta", {}).get("mode") in ("intraday_live", "degraded_sina_indicative", "tqsdk_live", "last_as_settlement_fallback"):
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
            self._last_snapshots[product] = snap
            surface = self.calibration.run(product, snap, as_of_iso, prior_state=prior_surface, budgets=self.budgets,
                                           model_choice=self.vol_models.get(product, "AUTO"))
            timings["calibration_ms"] = (time.perf_counter() - t0) * 1000.0
            # The TqSdk historical seed shares the process-worker pool with the kline stages, so it starts
            # only after spread, greeks and the hedge backtest have their kline pulls; running it earlier
            # starved those stages into timeouts (and an empty hedge history).
            from concurrent.futures import ThreadPoolExecutor as _TPE
            if getattr(self, "_overlap_exec", None) is None:
                self._overlap_exec = _TPE(max_workers=4, thread_name_prefix="seed-overlap")
            t0 = time.perf_counter()
            spread = self.spreads.run(product, as_of, snap, self.router, limit_locked=False)
            timings["spread_ms"] = (time.perf_counter() - t0) * 1000.0
            t0 = time.perf_counter()
            structures = self.structures.run(product, surface, spread, as_of_iso, prior_structures=prior_structs, pool=self.pool)
            timings["structures_ms"] = (time.perf_counter() - t0) * 1000.0
            t0 = time.perf_counter()
            positions = [p for p in self.positions_cfg.get("positions", []) if str(p.get("product", product)).upper() == product]
            greeks = self.greeks.run(product, surface, positions, structures, prior_greeks, r=float(surface.get("r", 0.02)), as_of_iso=as_of_iso, pool=self.pool)
            timings["greeks_ms"] = (time.perf_counter() - t0) * 1000.0
            t0 = time.perf_counter()
            hedge = self.deltalab.run(product, surface, self.router, as_of_iso)
            timings["deltalab_ms"] = (time.perf_counter() - t0) * 1000.0
            t_seed_sub = time.perf_counter()
            seed_future = self._overlap_exec.submit(self._get_desk_tq_seed, product, snap, surface, as_of_iso)
            t0 = time.perf_counter()
            try:
                seed_recs, seed_meta = seed_future.result(timeout=150.0)
            except Exception as exc_seed:
                seed_recs, seed_meta = [], {"error": f"{type(exc_seed).__name__}: {str(exc_seed)[:160]}"}
            desk = self.desk.run(product, surface, spread, as_of_iso, tq_history_seed=seed_recs, tq_seed_meta=seed_meta)
            timings["desk_seed_ms"] = (time.perf_counter() - t_seed_sub) * 1000.0
            timings["desk_seed_overlap_wait_ms"] = (time.perf_counter() - t0) * 1000.0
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
            past_cal = {k: v for k, v in (self.calendar.trading_flags or {}).items() if k <= as_of.date().isoformat()}
            ledger.add("CALENDAR_TQSDK", "point_in_time_contract_master", f"{max(past_cal.keys()) if past_cal else as_of.date().isoformat()}T00:00:00+08:00",
                       TQ_DOC_CITATION + " (get_trading_calendar)", sha256_json(sorted(past_cal.items())), "tqsdk_trading_calendar")
            citations = [c["evidence_id"] for c in ledger.citation_bundle()]
            claims_ok, missing_cit = ledger.check_claims(citations)
            pit_valid = ev_ok and claims_ok and not ledger.leakage_events

            # Aggregate health and visible badges.
            cycle_ms = (time.perf_counter() - t_start) * 1000.0
            over_cycle = cycle_ms > float(self.budgets["per_product_cycle_budget_s"]) * 1000.0
            val = surface.get("exchange_validation", {})
            reasons = list(snap.get("source_attempts", []))
            health_level = snap["health"]
            if val.get("status") == "over_tolerance":
                health_level = "red" if health_level == "red" else "amber"
                reasons.append({"reason_code": "EXCHANGE_VALIDATION_OVER_TOLERANCE", "validation": val})
            elif val.get("status") == "own_iv_reprice_only_delta_ref_unavailable":
                if health_level == "green":
                    health_level = "amber"
                reasons.append({"reason_code": "TQSDK_DELTA_REFERENCE_UNAVAILABLE", "validation": val})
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
                risk_notes.append("Rows without settlement flag use last price as settlement (settlement_flag=False)")
            if val.get("status") != "pass":
                risk_notes.append(f"Exchange IV/Delta reconciliation status is {val.get('status')}")
            risk_notes.extend(["Higher-order greeks are experimental until cross-check sign-off", "Candidates are research prompts requiring human review"])

            pstate = {"schema_version": SCHEMA_VERSION, "product": product, "as_of": as_of_iso, "run_id": run_id,
                      "decision": task.decision, "surface_state": surface, "spread_state": spread,
                      "greeks_state": greeks, "hedge_state": hedge, "structures_state": structures, "desk_state": desk,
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
        q = 1.0 if val.get("status") in ("pass", "own_iv_validated") else (0.65 if val.get("status") == "source_unavailable" else (0.8 if val.get("status") == "own_iv_reprice_only_delta_ref_unavailable" else 0.3))
        s = 1.0 if not over_cycle and not surface.get("fit_budget_exceeded") else 0.0
        return float(round(0.6 * q + 0.2 * (1.0 if pit_valid else 0.0) + 0.2 * s, 4))

    def scorecard_for_trace(self, trace: dict[str, Any], surface: dict[str, Any]) -> dict[str, Any]:
        budgets = self.budgets
        weights = self.research_cfg["rubric"]["weights"]
        val = surface.get("exchange_validation", {})
        dims = {
            "quality": 1.0 if val.get("status") in ("pass", "own_iv_validated") else (0.65 if val.get("status") == "source_unavailable" else (0.8 if val.get("status") == "own_iv_reprice_only_delta_ref_unavailable" else 0.25)),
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
      with self._commit_lock:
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
        new_state["registry_options"] = self.registry_options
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
      with self._commit_lock:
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

    def review_baseline(self, reviewer: str, approve: bool, notes: str = "", reviewer_type: str | None = None) -> dict[str, Any]:
        bdir = self.artifacts_dir / "baseline"
        latest = load_json(bdir / "latest_baseline.json")
        if not latest or not latest.get("ok"):
            raise RuntimeError("Cannot review baseline: no successful SC baseline recorded")
        sc = latest.get("scorecard") or {}
        rtype = reviewer_type or ("automated" if ("automated" in reviewer.lower() or reviewer.lower().startswith("ci ")) else "human")
        decision = {"review_status": "approved" if approve else "rejected", "reviewer": reviewer, "reviewer_type": rtype,
                    "reviewed_at": iso_now(), "baseline_run_id": latest["run_id"],
                    "scorecard_passed_at_review": bool(sc.get("passed")), "notes": notes[:1000],
                    "human_signoff": False}
        # Baseline release cannot be approved with failed PIT or speed budget gates.
        if approve and not sc.get("passed"):
            raise RuntimeError(f"Baseline release checklist failed: {sc}")
        atomic_write_json(bdir / "baseline_review_decision.json", decision)
        if rtype == "human":
            atomic_write_json(bdir / "human_review.json", {**decision, "human_signoff": True})
        append_jsonl(bdir / "review_audit.jsonl", decision)
        return decision

    def record_human_review(self, reviewer: str, approve: bool, notes: str = "") -> dict[str, Any]:
        bdir = self.artifacts_dir / "baseline"
        latest = load_json(bdir / "latest_baseline.json", {})
        rec = {"review_status": "approved" if approve else "rejected", "reviewer": reviewer, "reviewer_type": "human",
               "human_signoff": True, "reviewed_at": iso_now(), "baseline_run_id": latest.get("run_id"),
               "notes": notes[:1000]}
        if approve and (not latest or not (latest.get("scorecard") or {}).get("passed")):
            raise RuntimeError("Human release approval blocked: baseline automated scorecard has not passed")
        atomic_write_json(bdir / "human_review.json", rec)
        append_jsonl(bdir / "review_audit.jsonl", rec)
        return rec

    def release_approved_aggregate(self) -> dict[str, Any]:
        bdir = self.artifacts_dir / "baseline"
        latest = load_json(bdir / "latest_baseline.json", {})
        human = load_json(bdir / "human_review.json", {})
        from .guide import verify_guide
        guide_ok = bool(verify_guide().get("ok"))
        human_ok = human.get("review_status") == "approved" and human.get("reviewer_type") == "human" and bool(human.get("human_signoff"))
        score_ok = bool((latest.get("scorecard") or {}).get("passed"))
        approved = bool(human_ok and score_ok and guide_ok)
        return {"release_approved_aggregate": approved,
                "block_reason": None if approved else "HUMAN_REVIEW_REQUIRED_OR_GATE_NOT_PASSED",
                "automated_baseline_passed": score_ok, "human_review_present_and_approved": human_ok,
                "guide_drift_gate_passed": guide_ok, "pending_human_label_flags_visible": True}

    def assert_expansion_allowed(self) -> dict[str, Any]:
        dec = load_json(self.artifacts_dir / "baseline/baseline_review_decision.json", {})
        if dec.get("review_status") != "approved":
            raise RuntimeError("Expansion discipline blocked: SC minimum baseline must be recorded and approved first")
        return dec

    def run_watchlist(self, products: list[str] | None = None, mode: str = "auto", as_of: datetime | None = None,
                      enforce_baseline_gate: bool = True) -> dict[str, Any]:
        if enforce_baseline_gate:
            self.assert_expansion_allowed()
        requested = [p.upper() for p in (products or self.effective_watchlist())]
        plist = [p for p in requested if p in self.products]
        skipped = [p for p in requested if p not in self.products]
        t0 = time.perf_counter()
        # Orchestration threads on the driver submit heavy CPU/IO partitions to one shared process-worker pool.
        if len(plist) > 1:
            workers = max(1, min(int(self.budgets.get("orchestration_threads", 4)), len(plist)))
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="product-orch") as tpool:
                results = list(tpool.map(lambda p: self.run_product(p, as_of=as_of, mode=mode), plist))
        elif plist:
            results = [self.run_product(plist[0], as_of=as_of, mode=mode)]
        else:
            results = []
        attempted = list(results)
        for p in skipped:
            results.append({"product": p, "ok": False, "run_id": None, "reason_code": "PRODUCT_LIFECYCLE_NOT_CONFIGURED"})
        with self._commit_lock:
            desks = {k: v["desk_state"] for k, v in self.state["products"].items() if v.get("desk_state")}
            self.desk.apply_peer_z(desks)
            for k, d in desks.items():
                if k in self.state["products"]:
                    self.state["products"][k]["desk_state"] = d
                    self.state["products"][k]["candidates"] = d.get("candidates", [])
            self.state["candidates"] = [c for v in self.state["products"].values() for c in v.get("desk_state", {}).get("candidates", [])]
            self.state["seq"] = int(self.state.get("seq", 0)) + 1
            self.state["updated_at"] = iso_now()
            atomic_write_json(self.state_file, self.state)
        full_s = time.perf_counter() - t0
        full_cycle = {"products": plist, "skipped_products": skipped, "cycle_s": full_s, "budget_s": self.budgets["full_cycle_budget_s"],
                      "passed_budget": full_s <= float(self.budgets["full_cycle_budget_s"]),
                      "failed_products": [r["product"] for r in attempted if not r["ok"]],
                      "finished_at": iso_now()}
        atomic_write_json(self.state_dir / "last_full_cycle.json", full_cycle)
        return {"full_cycle": full_cycle, "results": results}

    def ticker_request(self, ticker: str, action: str = "add", as_of: datetime | None = None, source: str = "user_command") -> dict[str, Any]:
        as_of = as_of or datetime.now(TZ_SHANGHAI)
        if action == "select":
            # Dropdown selection always persists watchlist_user.confirmed with source and date.
            action = "select"
        res = self.validator.submit(action, ticker, as_of, source=source)
        if action == "remove":
            return {**res, "note": "Updated watchlist_user.confirmed"} if res.get("changed") else res
        if action == "validate":
            return res
        if not res.get("approved"):
            return res
        prod = res["product"]
        if prod not in self.products or not res.get("calibration_approved"):
            # Watchlist selection is saved; calibration still fails closed with explicit lifecycle reason.
            rc = res.get("reason_code") if res.get("reason_code") != "OK" else "PRODUCT_LIFECYCLE_NOT_CONFIGURED"
            return {**res, "selected": True, "calibration_ok": False,
                    "reason_code": rc if rc != "OK" else "PRODUCT_LIFECYCLE_NOT_CONFIGURED",
                    "status": "selected_calibration_blocked",
                    "message": f"Selection saved in watchlist_user.confirmed; calibration fails closed ({rc})"}
        cfg = self.products[prod]
        aw = self.calendar.active_window(as_of, cfg)
        nxt = None
        if not aw["open"]:
            # Save the next-session refresh, then calibrate the last completed session immediately:
            # TqSdk serves end-of-day chains after the close, so the panel fills without waiting for the open.
            nxt = to_iso(self.calendar.next_session_open(as_of, cfg))
            q = load_json(self.state_dir / "ad_hoc_queue.json", [])
            item = {"product": prod, "requested_ticker": ticker, "requested_at": to_iso(as_of), "next_session_open": nxt, "status": "queued"}
            if not any(x["product"] == prod and x["status"] == "queued" for x in q):
                q.append(item)
                atomic_write_json(self.state_dir / "ad_hoc_queue.json", q)
        result = self.run_product(prod, as_of=as_of, mode=("live" if aw["open"] else "auto"), commit=True, ad_hoc=True)
        out = {**res, "status": "completed" if result["ok"] else "failed", "run_id": result["run_id"],
               "fit_ms": result.get("state", {}).get("surface_state", {}).get("total_fit_and_grid_ms")}
        if not result["ok"]:
            out["message"] = str((result.get("trace") or {}).get("failure_detail") or result.get("error") or "Calibration failed")[:240]
        if nxt:
            out["next_session_open"] = nxt
            if result["ok"]:
                out["message"] = "Calibrated from the last completed session; next-session refresh queued"
            else:
                detail = str((result.get("trace") or {}).get("failure_detail") or result.get("error") or "Calibration failed")[:180]
                out["message"] = f"Calibration failed: {detail}; next-session refresh queued"
        return out

    def set_vol_model(self, product: str, model: str) -> dict[str, Any]:
        """Choose the slice calibration model for one product and recalibrate from the last TqSdk snapshot."""
        product = str(product or "").upper()
        choice = str(model or "AUTO").upper()
        allowed = list(CalibrationEngine.MODELS)
        if choice not in allowed:
            return {"ok": False, "product": product, "model": choice, "error": f"unknown model; allowed {allowed}", "allowed": allowed}
        if product not in self.products:
            return {"ok": False, "product": product, "model": choice, "error": f"unknown product {product!r}"}
        self.vol_models[product] = choice
        try:
            atomic_write_json(self.vol_models_file, self.vol_models)
        except Exception:
            pass
        with self._lock_for(product):
            snap = self._last_snapshots.get(product)
            prior = copy.deepcopy(self.state["products"].get(product))
            if snap is not None and prior is not None:
                try:
                    surface = self.calibration.run(product, snap, prior.get("as_of") or to_iso(datetime.now(TZ_SHANGHAI)),
                                                   prior_state=None, budgets=self.budgets, model_choice=choice)
                    with self._commit_lock:
                        new_state = copy.deepcopy(self.state)
                        new_state["products"][product]["surface_state"] = clean_json(surface)
                        new_state["seq"] = int(new_state.get("seq", 0)) + 1
                        new_state["updated_at"] = iso_now()
                        atomic_write_json(self.state_file, new_state)
                        self.state = new_state
                    return {"ok": True, "product": product, "model": choice, "status": "recalibrated", "message": f"Vol model {choice} applied to {product}"}
                except Exception as exc:  # noqa: BLE001
                    return {"ok": False, "product": product, "model": choice, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
        res = self._run_product_impl(product, None, "auto", True, True)
        return {"ok": bool(res.get("ok")), "product": product, "model": choice, "run_id": res.get("run_id"),
                "status": "completed" if res.get("ok") else "failed",
                "message": str((res.get("trace") or {}).get("failure_detail") or res.get("error") or "")[:200]}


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


SKEW_NOTE = ("Skew is computed from the fitted surface. The chart plots each expiry's 10% wing skew: implied volatility at "
             "a strike 10% above the forward minus implied volatility at a strike 10% below the forward, in vol points. "
             "RR 25D is the 30-day 25-delta risk reversal: implied volatility of the 25-delta call minus the 25-delta put, "
             "with the two option strikes chosen where Black forward delta equals plus and minus 0.25.")


def _scalar_skew(v: Any) -> Any:
    if isinstance(v, (list, tuple)):
        return v[0] if v else None
    return v


def build_view_state(full_state: dict[str, Any], panel_specs: dict[str, Any]) -> dict[str, Any]:
    """Slim desktop-facing projection: precomputed polylines/cells and formatted rows only."""
    products_view = {}
    for p, st in sorted(full_state.get("products", {}).items()):
        s = st.get("surface_state") or {}
        sp = st.get("spread_state") or {}
        g = st.get("greeks_state") or {}
        hz = st.get("hedge_state") or {}
        ds = st.get("desk_state") or {}
        h = st.get("health") or {}
        slices_by_exp = {sl["expiry"]: sl for sl in s.get("slices", [])}
        vol_rows = []
        for x in s.get("model_badges", []):
            sl = slices_by_exp.get(x["expiry"], {})
            vol_rows.append([x["expiry"], fmt(x["tenor_days"], 0), fmt(sl.get("atm_iv", 0) * 100, 2),
                             fmt(_scalar_skew(sl.get("skew_10pct_vol_points"))), str(sl.get("n_strikes", "")),
                             x["model"]])
        badges = " ".join(f"{x['model']} Slice{i+1}" for i, x in enumerate(s.get("model_badges", []))) or "No slices"
        seam = s.get("seam_location")
        seam_txt = f"{fmt(seam.get('tenor_days'), 0)} days" if isinstance(seam, dict) else "No SVI seam"
        oz = ds.get("own_z", {})
        vrp_rows = [[fmt(ds.get("iv_30"), 4), fmt(ds.get("iv_60"), 4), fmt(ds.get("iv_90"), 4), fmt(ds.get("rv_30"), 4),
                     fmt(ds.get("vrp_30"), 3)]]
        skew_rows = [[fmt(ds.get("rr25"), 2), fmt(oz.get("rr25"), 2), fmt(ds.get("term_slope"), 2), ds.get("term_label") or ""]]
        spread_rows = [[x["near"], x["far"], fmt(x["spread"]), fmt(x["delta_d"]), fmt(x.get("z_ref")), "Yes" if x.get("stretch") else "No",
                        x.get("curve_shape", ""), x.get("price_basis", "")] for x in sp.get("pairs", [])]
        hedge_rows = [[str(c) for c in r] for r in (hz.get("summary_rows") or [])]
        hedge_daily = [[str(c) for c in r] for r in (hz.get("daily_rows") or [])]
        hedge_chart = hz.get("chart") or {}
        hedge_context = ""
        if hz.get("ok"):
            hedge_context = (f"Short and long ATM {'call'} hedged on TqSdk daily closes {hz.get('entry_date')} to {hz.get('expiry_date')}, "
                             f"{hz.get('horizon_days')} sessions, strike {fmt(hz.get('strike'))}, IV {fmt((hz.get('implied_vol') or 0) * 100, 1)}%, "
                             f"realised vol {fmt((hz.get('realised_vol') or 0) * 100, 1)}%")
        cand_rows = [[x.get("preset", "").replace("_", " "), x.get("product", ""), fmt(x.get("score_z")),
                      x.get("rich_wing", ""), x.get("expression", "")[:60], x.get("state", "")] for x in ds.get("candidates", [])]
        age_min = 0.0
        try:
            age_min = max(0.0, (parse_ts(iso_now()) - parse_ts(st["as_of"])).total_seconds() / 60.0)
        except Exception:
            pass
        products_view[p] = {
            "vol": {"rows": vol_rows, "badges": badges[:80], "seam": seam_txt, "model_rule": "Auto: SABR near, SVI far",
                    "model_choice": s.get("model_choice", "AUTO"), "models": list(CalibrationEngine.MODELS),
                    "vrp_rows": vrp_rows, "vrp_headers": ["ATM 30D", "ATM 60D", "ATM 90D", "RV 30D", "VRP 30D"],
                    "chart": s.get("chart", {}), "stale_badge": ("Frozen" if h.get("limit_locked") else "Stale" if age_min > 60 else "Current")},
            "skew": {"rows": skew_rows, "note": SKEW_NOTE, "chart": {
                "term_points": [{"expiry": sl["expiry"], "tenor_days": sl["tenor_days"],
                                 "skew_vol_pts": sl.get("skew_10pct_vol_points"), "atm_iv": sl.get("atm_iv"),
                                 "model": sl.get("model")} for sl in s.get("slices", [])],
                "term_label": sp.get("term_label") or ""}},
            "spread": {"rows": spread_rows, "term": sp.get("term_label") or "", "roll": ("Roll signal" if sp.get("roll", {}).get("roll_signal") else "No roll")},
            "greeks": {"rows": hedge_rows, "daily_rows": hedge_daily, "chart": hedge_chart, "context": hedge_context,
                       "ok": bool(hz.get("ok")), "engine": hz.get("engine"), "engine_badge": hz.get("engine_badge"),
                       "error": hz.get("error"), "ladder": g.get("expiry_ladder", [])},
            "candidates": {"rows": cand_rows},
            "meta": {"as_of": st.get("as_of"), "run_id": st.get("run_id"), "score": st.get("score"), "mode": "Free"},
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
    health_rows = [[p, (st.get("health") or {}).get("source", "")[:24],
                    (st.get("health") or {}).get("data_vintage") or (st.get("health") or {}).get("last_run", "")[:16]]
                   for p, st in sorted(full_state.get("products", {}).items())]
    reg_opts = full_state.get("registry_options") or []
    release_info = full_state.get("release_review") or {"release_approved_aggregate": False, "block_reason": "HUMAN_REVIEW_REQUIRED"}
    basis = full_state.get("basis") or {}
    basis_meta = {"headers": basis.get("headers") or list(BASIS_HEADERS), "updated_at": basis.get("updated_at"),
                  "source": basis.get("source", "openctp"), "error": basis.get("error"), "count": basis.get("count", 0)}
    return clean_json({"schema_version": SCHEMA_VERSION, "seq": int(full_state.get("seq", 0)),
                       "updated_at": full_state.get("updated_at"), "products": products_view,
                       "registry_options": reg_opts, "release_review": release_info,
                       "health_rows": health_rows, "candidate_index": global_candidates,
                       "basis_rows": basis.get("rows") or [], "basis_meta": basis_meta,
                       "alerts": full_state.get("alerts", [])[:30], "versions": full_state.get("versions", {}),
                       "engine_status": "Connected" if products_view else "Awaiting TqSdk run"})
