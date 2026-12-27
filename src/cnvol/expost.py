from __future__ import annotations

import ast
import os
import json
import math
import sys
import time
import uuid
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
from scipy.special import ndtr

from . import ENGINE_VERSION, HARNESS_VERSION, MODEL_VERSION, PROMPT_VERSION
from .calibration import CalibrationEngine
from .parallel_pool import DriverWorkerPool
from .greeks import GreeksEngine, price_leg
from .pricing import black76_price, invert_tree_iv, lr_price_grid, lr_price_scalar
from .research import EvidenceLedger, validate_task
from .smile import BlendedSurface, ShiftedSurface
from .util import (ROOT, TZ_SHANGHAI, append_jsonl, atomic_write_json, clean_json, config_digest,
                   immutable_json, iso_now, load_json, parse_ts, sha256_json, to_iso)

CHECKOUT = ROOT / "vendor/reference/.checkouts"


class _SkipFrozenSeed(Exception):
    pass


def _load_module_from(path: Path, name: str):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def _save_immutable_artifact(kind: str, payload: dict[str, Any], base_dir: Path) -> dict[str, Any]:
    d = base_dir / kind
    d.mkdir(parents=True, exist_ok=True)
    digest = sha256_json(payload)[:20]
    p = d / f"{kind}_{digest}.json"
    immutable_json(p, payload)
    return {"kind": kind, "path": str(p), "sha256": sha256_json(payload), "run_id": payload.get("run_id")}


def _frozen_seed_summary(base_dir: Path) -> dict[str, Any] | None:
    frozen_p = base_dir / "frozen_seed_summary.json"
    if frozen_p.exists():
        d = load_json(frozen_p, {})
        if d.get("case_id"):
            return dict(d, preserved_from_frozen_seed_record=True)
    for cp in sorted((base_dir / "cases").glob("cases_*.json")):
        case = load_json(cp, {})
        if case.get("pattern") != "first_settle_iv_new_listing" or not case.get("case_id"):
            continue
        cid = case["case_id"]
        for rp in sorted((base_dir / "results").glob("results_*.json")):
            res = load_json(rp, {})
            if res.get("case_id") != cid or "final_answer" not in res:
                continue
            metrics = res.get("metrics", {})
            ans = res["final_answer"]
            return {"case_id": cid, "series": case.get("series"), "listing_date": case.get("listing_date"),
                    "as_of": case.get("as_of"), "predicted_iv_pct": ans.get("prediction_iv_pct"),
                    "known_first_settle_iv_pct": case.get("label_iv_pct_frozen"),
                    "abs_error_vol_points": metrics.get("abs_error_vol_points"),
                    "interval_covered": metrics.get("interval_covered"), "score": metrics.get("score"),
                    "passed": res.get("passed"),
                    "human_reviewer_label_status": "pending_human_label",
                    "preserved_from_frozen_seed_record": True}
    return None


def run_cross_checks(service) -> dict[str, Any]:
    t0 = time.perf_counter()
    fetch_refs = os.environ.get("CNVOL_FETCH_REFERENCE_REPOS") == "1"
    out: dict[str, Any] = {"as_of": iso_now(), "runtime_import_of_reference_for_desk_greeks": False,
                           "formula_ground_truth": "Haug and QuantLib (reference repos audit-only, never runtime)"}
    # 0) Haug closed form and QuantLib BlackCalculator formula ground truth (mandatory gate).
    try:
        from .ground_truth import check_ground_truth
        out["haug_quantlib_ground_truth"] = check_ground_truth()
    except Exception as exc:  # noqa: BLE001
        out["haug_quantlib_ground_truth"] = {"passed": False, "error": f"{type(exc).__name__}: {str(exc)[:240]}"}

    # 1) Read-only audit-only vendored delta CRR check (only if already materialised; never imported at runtime).
    if (CHECKOUT / "delta/crr_american_option_pricing.py").exists() or fetch_refs:
        try:
            if not (CHECKOUT / "delta/crr_american_option_pricing.py").exists():
                import subprocess
                subprocess.run([sys.executable, str(ROOT / "scripts/fetch_reference_repos.py")], check=True)
            crr_mod = _load_module_from(CHECKOUT / "delta/crr_american_option_pricing.py", "vendored_delta_crr")
            F, T, vol, n = 570.0, 45.0 / 243.0, 0.28, 301
            rows = []
            for K in (520.0, 560.0, 570.0, 600.0, 650.0):
                for is_call in (True, False):
                    for am in (False, True):
                        ref = crr_mod.CRRBinomialOptionPricing(S=F, K=K, T=T, r=0.0, sigma=vol, n=n,
                                                               option_type="call" if is_call else "put", american=am).price()
                        ours = lr_price_scalar(F, K, T, 0.0, vol, is_call, am, n)
                        h = F * 0.01
                        ref_d = (crr_mod.CRRBinomialOptionPricing(S=F + h, K=K, T=T, r=0.0, sigma=vol, n=n, option_type="call" if is_call else "put", american=am).price()
                                 - crr_mod.CRRBinomialOptionPricing(S=F - h, K=K, T=T, r=0.0, sigma=vol, n=n, option_type="call" if is_call else "put", american=am).price()) / (2 * h)
                        ours_d = (lr_price_scalar(F + h, K, T, 0.0, vol, is_call, am, n) - lr_price_scalar(F - h, K, T, 0.0, vol, is_call, am, n)) / (2 * h)
                        rows.append({"strike": K, "call": is_call, "american": am, "price_rel_diff": abs(ref - ours) / max(abs(ref), 1e-9), "delta_abs_diff": abs(ref_d - ours_d)})
            mp = max(r["price_rel_diff"] for r in rows)
            md = max(r["delta_abs_diff"] for r in rows)
            out["delta_repo_crr"] = {"available": True, "audit_only": True, "n_cases": len(rows), "max_price_rel_diff": mp,
                                     "max_delta_abs_diff": md, "tolerance_price_rel": 0.01, "tolerance_delta": 0.02,
                                     "passed": mp < 0.01 and md < 0.02, "rows": rows}
        except Exception as exc:  # noqa: BLE001
            out["delta_repo_crr"] = {"available": False, "passed": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    else:
        out["delta_repo_crr"] = {"available": False, "audit_only": True, "passed": None, "skipped": "checkout not materialised locally"}

    # 2) GPL-isolated optionlab audit-only check (only when already checked out; GPL never enters runtime dependency tree).
    if (CHECKOUT / "optionlab/optionlab/black_scholes.py").exists() or fetch_refs:
        try:
            ol_path = CHECKOUT / "optionlab/optionlab"
            if not ol_path.exists():
                import subprocess
                subprocess.run([sys.executable, str(ROOT / "scripts/fetch_reference_repos.py")], check=True)
                ol_path = CHECKOUT / "optionlab/optionlab"
            ol_parent = str(ol_path.parent)
            sys.path.insert(0, ol_parent)
            try:
                from optionlab import black_scholes as olbs  # type: ignore
                S, T, r, y, vol = 570.0, 0.25, 0.02, 0.02, 0.30
                legs = [(540.0, "call", 2.0), (570.0, "call", -1.0), (590.0, "put", 1.0), (560.0, "put", -2.0)]
                ref_p = ref_d = bs_p = bs_d = 0.0
                leg_rows = []
                for K, typ, qty in legs:
                    d1 = inspect_signature_call(olbs.get_d1, S, K, r, T, vol, y)
                    d2 = d1 - vol * math.sqrt(T)
                    op = float(olbs.get_option_price(typ, S, K, r, T, d1, d2, y))
                    od = float(olbs.get_delta(typ, d1, T, y))
                    b76 = float(black76_price(S, K, T, r, vol, typ == "call"))
                    ref_p += qty * op
                    ref_d += qty * od
                    bs_p += qty * b76
                    bs_d += qty * (math.exp(-r * T) * float(ndtr(d1)) * (1 if typ == "call" else -1) if typ == "call" else math.exp(-r * T) * (float(ndtr(d1)) - 1.0))
                    leg_rows.append({"strike": K, "type": typ, "optionlab_price": op, "black76_price": b76})
            finally:
                if ol_parent in sys.path:
                    sys.path.remove(ol_parent)
                for mod_name in [m for m in list(sys.modules) if m == "optionlab" or m.startswith("optionlab.")]:
                    sys.modules.pop(mod_name, None)
            out["optionlab_leg_aggregation"] = {"available": True, "audit_only": True, "price_abs_diff": abs(ref_p - bs_p),
                                                 "delta_abs_diff": abs(ref_d - bs_d), "tolerance": 1e-6,
                                                 "passed": abs(ref_p - bs_p) < 1e-5 and abs(ref_d - bs_d) < 1e-5,
                                                 "legs": leg_rows, "licence_note": "GPL-3.0 isolated audit only; never installed or imported by runtime"}
        except Exception as exc:  # noqa: BLE001
            out["optionlab_leg_aggregation"] = {"available": False, "audit_only": True, "passed": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}
    else:
        out["optionlab_leg_aggregation"] = {"available": False, "audit_only": True, "passed": None, "skipped": "GPL checkout intentionally not present"}

    # 3) Bumped own surface vs closed-form Black76 derivatives.
    try:
        t_grid = np.array([0.05, 0.5, 1.0])
        k_grid = np.linspace(-0.6, 0.6, 81)
        w_grid = np.array([np.full_like(k_grid, 0.30 ** 2 * t) for t in t_grid])
        surf = BlendedSurface.from_dict({"t_grid": t_grid.tolist(), "k_grid": k_grid.tolist(), "w_grid": w_grid.tolist(),
                                         "F_ref": 570.0, "slice_T": t_grid.tolist(), "slice_F": [570.0] * 3, "seam_tenor_days": None})
        leg = {"strike": 570.0, "T": 0.25, "option_type": "C", "quantity": 1.0, "multiplier": 1.0, "style": "european"}
        ours = GreeksEngine(service.greeks_cfg).leg_greeks(surf, leg, 0.02)
        ref = black76_reference_greeks(570.0, 570.0, 0.25, 0.02, 0.30, True)
        keys = ["delta", "gamma", "vega", "theta"]
        comp = {k: {"ours": ours[k], "ref": ref[k], "abs_diff": abs(ours[k] - ref[k])} for k in keys}
        comp_diag = {k: {"ours": ours[k], "ref": ref[k], "abs_diff": abs(ours[k] - ref[k])} for k in ("vanna", "vomma")}
        out["bumped_surface_vs_black76_closed_form"] = {
            "passed": all(comp[k]["abs_diff"] < 0.005 for k in keys), "comparison": comp,
            "experimental_diagnostic_comparison": comp_diag,
            "experimental_fields_excluded_from_release_gate": ["vanna", "charm", "vomma", "speed", "zoma"]}
    except Exception as exc:  # noqa: BLE001
        out["bumped_surface_vs_black76_closed_form"] = {"passed": False, "error": f"{type(exc).__name__}: {str(exc)[:200]}"}

    out["option_greeks_repo"] = audit_option_greeks_notebook()
    out["overall_core_passed"] = bool(out["haug_quantlib_ground_truth"].get("passed")
                                      and out["bumped_surface_vs_black76_closed_form"].get("passed")
                                      and (out["delta_repo_crr"].get("passed") is not False)
                                      and (out["optionlab_leg_aggregation"].get("passed") is not False))
    out["compute_ms"] = (time.perf_counter() - t0) * 1000.0
    artifact = _save_immutable_artifact("cross_check", out, service.artifacts_dir / "expost")
    out["artifact"] = artifact
    append_jsonl(service.artifacts_dir / "expost/cross_check_log.jsonl", {"at": iso_now(), "artifact": artifact, "core_passed": out["overall_core_passed"]})
    return clean_json(out)


def inspect_signature_call(fn, S, K, r, T, vol, y):
    import inspect
    params = list(inspect.signature(fn).parameters)
    vals = {"s0": S, "s": S, "x": K, "K": K, "r": r, "years_to_maturity": T, "t": T,
            "sigma": vol, "vol": vol, "volatility": vol, "y": y, "q": y}
    args = [vals[p] for p in params]
    d1 = fn(*args)
    return float(d1)


def black76_reference_greeks(F: float, K: float, T: float, r: float, vol: float, call: bool) -> dict[str, float]:
    # High-precision reference derivatives of the closed-form Black76 model (not the desk pricer).
    def p(f=F, t=T, v=vol):
        return float(black76_price(f, K, t, r, v, call))
    h = F * 1e-4
    dv = 1e-5
    dt = 1e-5
    pu, pd = p(f=F + h), p(f=F - h)
    p2u, p2d = p(f=F + 2 * h), p(f=F - 2 * h)
    vu, vd = p(v=vol + dv), p(v=vol - dv)
    delta = (pu - pd) / (2 * h)
    gamma = (-p2u + 16 * pu - 30 * p() + 16 * pd - p2d) / (12 * h * h)
    vega = (vu - vd) / (2 * dv) * 0.01
    theta = (p(t=T - dt) - p(t=T + dt)) / (2 * dt) / 365.0
    vanna = (p(f=F + h, v=vol + dv) - p(f=F + h, v=vol - dv) - p(f=F - h, v=vol + dv) + p(f=F - h, v=vol - dv)) / (4 * h * dv)
    vomma = (p(v=vol + dv) - 2 * p() + p(v=vol - dv)) / (dv * dv)
    return {"delta": delta, "gamma": gamma, "vega": vega, "theta": theta, "vanna": vanna, "vomma": vomma}


def audit_option_greeks_notebook() -> dict[str, Any]:
    nb_path = CHECKOUT / "OptionGreeks/Option_Greeks.ipynb"
    if not nb_path.exists():
        return {"available": False, "note": "Checkout absent; run scripts/fetch_reference_repos.py"}
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    codes = ["".join(c.get("source", [])) for c in nb.get("cells", []) if c.get("cell_type") == "code"]
    whole = "\n".join(codes)
    has_zomma = any(tok in whole.lower() for tok in ("zomma", "zoma"))
    # Extract bse_delta function definition and inspect return values for formula audit.
    ns: dict[str, Any] = {"m": math, "np": np, "norm": __import__("scipy.stats", fromlist=["norm"]).norm}
    from scipy.stats import norm
    ns["norm"] = norm
    for src in codes:
        try:
            tree = ast.parse(src)
        except SyntaxError:
            continue
        for node in tree.body:
            if isinstance(node, ast.FunctionDef) and node.name in ("normal_cdf", "bse_delta"):
                exec(compile(ast.Module(body=[node], type_ignores=[]), str(nb_path), "exec"), ns)
    audit = {"available": True, "functions_extracted": [k for k in ("normal_cdf", "bse_delta") if k in ns],
             "has_zomma_formula": has_zomma,
             "notebook_inline_only_formulas": ["speed", "vomma", "charm", "vanna"],
             "observation": "Formulas are inline loop expressions rather than callable Greek functions; inline vanna/charm expressions differ from standard Black-Scholes derivatives in spot checks, so they are reported as suspect references rather than desk sources",
             "desk_greeks_source": "bumped own fitted surface only"}
    try:
        bse = ns["bse_delta"]
        S, K, r, q, T, sigma = 100.0, 100.0, 0.02, 0.0, 0.5, 0.25
        ret = bse(ex_price=K, int_rate=r, div_yield=q, cur_price=S, time=T, option_type="call", vol=sigma)
        audit["bse_delta_sample_output"] = [float(x) for x in ret]
        d1, d2 = (ret[2], ret[3]) if len(ret) == 4 else (0.0, 0.0)
        # Evaluate literal expressions copied from notebook cells for one point to document formula behaviour.
        N_d1, N_d2 = float(ndtr(d1)), float(ndtr(d2))
        nb_vanna_expr = -(math.exp(-N_d1 ** 2 / N_d2) * N_d2) / (S * (sigma ** 2) * T)
        textbook_vanna = -math.exp(-r * T) * norm_pdf_std(d1) * d2 / sigma  # equity q=0 standard
        audit["sample_spot_check"] = {"notebook_inline_vanna_literal": nb_vanna_expr, "textbook_vanna_reference": textbook_vanna,
                                      "abs_difference": abs(nb_vanna_expr - textbook_vanna),
                                      "verdict": "notebook inline expression not used for desk greeks"}
    except Exception as exc:
        audit["evaluation_error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
    return audit


def norm_pdf_std(x: float) -> float:
    return math.exp(-0.5 * x * x) / math.sqrt(2.0 * math.pi)


def _run_tq_seed_benchmark(service, base_dir: Path) -> dict[str, Any]:
    from .tqdata import worker_tq_seed_facts
    facts_payload = {"product": "SC", "exch": "INE", "product_cfg": service.products["SC"],
                     "trading_rows": [{"date": k, "trading": v} for k, v in (service.calendar.trading_flags or {}).items()]}
    with DriverWorkerPool(max_workers=1, name="seed-facts") as pool:
        facts = pool.map(worker_tq_seed_facts, [facts_payload], timeout_s=90.0, return_exceptions=False)[0]
    task = validate_task({"task_id": f"seed_{facts['series']}_{facts['absent_day']}",
                          "decision": f"Estimate first published settle IV of {facts['series']} before option listing for desk pricing review",
                          "as_of": facts["as_of"], "universe": ["SC"], "evidence_rule": "pre_listing_tqsdk_only_timestamped_evidence",
                          "score_threshold": service.research_cfg["rubric"]["pass_score"], "prompt_version": PROMPT_VERSION}, service.research_cfg)
    label_hash = sha256_json({"label_iv_pct": facts["label_iv_pct"], "label_settle_price": facts["label_settle_price"], "opt": facts["opt_symbol"]})
    ledger = EvidenceLedger(task.as_of, task.evidence_rule)
    pub = facts["pub_timestamp"]
    ledger.add("TQ_PRIOR_SERIES_IV", "timestamped_market_data", pub, "TqSdk query_symbol_settlement prior series", sha256_json(facts["prior_ivs_hash_list"]), "prior_series_iv")
    ledger.add("TQ_UNDERLYING_OI", "timestamped_market_data", facts["kline_last_ts_iso"], "TqSdk get_kline_serial close_oi", sha256_json(facts["fut_oi"]), "underlying_oi")
    ledger.add("TQ_HV20", "timestamped_market_data", facts["kline_last_ts_iso"], "TqSdk get_kline_serial underlying closes", sha256_json(facts["kline_tail_hash_rows"]), "underlying_history")

    def predictor(ev_ids: list[str]) -> dict[str, Any]:
        est = 0.65 * float(facts["prior_series_iv_pct"]) + 0.35 * float(facts["hv20_pct"])
        hw = max(6.0, 0.22 * est)
        ok, _ = ledger.check_claims(ev_ids)
        return {"decision": task.decision, "as_of": task.as_of, "surface_state": None,
                "prediction_iv_pct": float(est), "interval_80pct_iv_pct": [est - hw, est + hw],
                "rationale": "Blend pre-listing prior SC series IV from TqSdk settlements with pre-listing TqSdk underlying HV20",
                "evidence_citations": ev_ids, "uncertainty": {"half_width_vol_points": hw, "n_pre_listing_series": facts["n_prior_series"], "underlying_oi_lots": facts["fut_oi"]},
                "risk_notes": ["First-listing inventory and auction microstructure shift settle IV away from priors", "Interval forecast is not a quote"],
                "score": 1.0 if ok else 0.0}

    future_added = ledger.add("INJECTED_FUTURE_LABEL", "timestamped_market_data", f"{facts['listing_day']}T19:00:00+08:00",
                              "intentional oracle injection test", label_hash, "oracle_label", future_injection_test=True)
    harness_captured = (not future_added) and bool(ledger.leakage_events)
    before_inject_pred = predictor(citations_for(ledger))
    # Rebuild clean ledger without the rejected injection (never inserted into items).
    clean_l = EvidenceLedger(task.as_of, task.evidence_rule)
    clean_l.add("TQ_PRIOR_SERIES_IV", "timestamped_market_data", pub, "TqSdk prior series", sha256_json(facts["prior_ivs_hash_list"]), "prior_series_iv")
    clean_l.add("TQ_UNDERLYING_OI", "timestamped_market_data", facts["kline_last_ts_iso"], "TqSdk OI", sha256_json(facts["fut_oi"]), "underlying_oi")
    clean_l.add("TQ_HV20", "timestamped_market_data", facts["kline_last_ts_iso"], "TqSdk HV20", sha256_json(facts["kline_tail_hash_rows"]), "underlying_history")
    ledger = clean_l
    pred = predictor(citations_for(ledger))
    same_after_removal = abs(pred["prediction_iv_pct"] - before_inject_pred["prediction_iv_pct"]) < 1e-12
    label_iv_pct = float(facts["label_iv_pct"])
    abs_err = abs(pred["prediction_iv_pct"] - label_iv_pct)
    lo, hi = pred["interval_80pct_iv_pct"]
    covered = lo <= label_iv_pct <= hi
    score = round(min(1.0, (1.0 if abs_err <= max(2.0, 0.1 * label_iv_pct) else max(0.0, 1.0 - abs_err / 15.0)) * 0.6 + (0.4 if covered else 0.0)), 4)
    pred["score"] = score if (score >= task.score_threshold and pred["evidence_citations"]) else min(score, task.score_threshold - 0.01)
    passed = pred["score"] >= task.score_threshold and not clean_l.leakage_events
    cid = f"seed_tq_{facts['series'].lower()}_{facts['absent_day'].replace('-', '')}"
    tool_log = facts["tool_log"] + [{"tool": "tqsdk.query_symbol_settlement", "date": facts["listing_day"], "ok": True}]
    case = {"case_id": cid, "pattern": "first_settle_iv_new_listing", "task": task.__dict__, "universe": ["SC"],
            "product": "SC", "series": facts["series"], "listing_date": facts["listing_day"], "as_of": task.as_of,
            "label_commitment_sha256": label_hash, "label_iv_pct_frozen": label_iv_pct, "label_kind": facts["label_kind"],
            "label_separation_rule": "Label stored only in frozen case evaluation block and commitment hash; never passed to predictor or EvidenceLedger",
            "prompt": task.decision, "full_prompt_version": PROMPT_VERSION, "reviewer_labels": []}
    run_rec = {"run_id": "run_" + uuid.uuid4().hex[:12], "case_id": cid, "prompt": task.decision, "tool_calls": tool_log,
               "retrieved_evidence": ledger.citation_bundle(),
               "latency_s": sum(x.get("ms", 0) for x in tool_log) / 1000.0, "cost_currency": 0.0, "tokens": 0,
               "model_version": MODEL_VERSION, "harness_version": HARNESS_VERSION, "prompt_version": PROMPT_VERSION,
               "oracle_injection_test": {"future_added": future_added, "harness_captured_injection": harness_captured,
                                         "output_identical_after_removal": same_after_removal},
               "temporal_leakage": {"deterministic_model_training_cutoff": "not_applicable_no_language_model_memory",
                                    "pre_cutoff_evidence_count": len(ledger.citation_bundle()), "post_cutoff_injected_evidence_accepted": 0},
               "worker_pid": facts.get("worker_pid")}
    res_rec = {"run_id": run_rec["run_id"], "case_id": cid, "final_answer": pred, "reviewer_labels": [],
               "metrics": {"abs_error_vol_points": abs_err, "interval_covered": covered, "pit_valid": not clean_l.leakage_events,
                           "score": pred["score"], "threshold": task.score_threshold},
               "passed": passed, "failure_classes": [] if passed else ["forecast_error_over_threshold"],
               "reviewer_decision": "unreviewed_by_human_seed_generated_from_tqsdk_data"}
    records = []
    for kind, payload in (("cases", case), ("runs", run_rec), ("results", res_rec)):
        records.append(_save_immutable_artifact(kind, payload, base_dir))
    records.append(_save_immutable_artifact("artifacts", {"artifact_id": "art_" + run_rec["run_id"], "run_id": run_rec["run_id"],
                                                         "citations": ledger.citation_bundle(), "label_sha256": label_hash}, base_dir))
    seed_summary = {"case_id": cid, "series": facts["series"], "option_symbol": facts["opt_symbol"], "listing_date": facts["listing_day"],
                    "as_of": task.as_of, "predicted_iv_pct": pred["prediction_iv_pct"], "known_first_settle_iv_pct": label_iv_pct,
                    "abs_error_vol_points": abs_err, "interval_covered": covered, "score": pred["score"], "passed": passed,
                    "harness_captured_future_injection": harness_captured, "same_output_after_removal": same_after_removal,
                    "label_kind": facts["label_kind"], "human_reviewer_label_status": "pending_human_label",
                    "immutable_records": records}
    immutable_json(base_dir / "frozen_seed_summary.json", seed_summary)
    return seed_summary


def run_private_benchmark(service, skip_network_seed: bool = False) -> dict[str, Any]:
    base_dir = ROOT / "artifacts/private_benchmark"
    for sub in ("cases", "runs", "results", "artifacts"):
        (base_dir / sub).mkdir(parents=True, exist_ok=True)
    records = []
    # 1) Mine real engine runs and watchlist/reviewer corrections into frozen Case/Run/Result records.
    log_file = ROOT / "artifacts/run_logs/runs.jsonl"
    real_runs = []
    if log_file.exists():
        for line in log_file.read_text(encoding="utf-8").splitlines()[-8:]:
            if line.strip():
                real_runs.append(json.loads(line))
    for rr in real_runs:
        cid = f"real_{rr['run_id']}"
        case = {"case_id": cid, "source": "real_run_trace", "task": rr["task"], "as_of": rr["as_of"],
                "input_contract_hash": rr.get("config_hash"), "leakage_events_expected_zero": True}
        run_rec = {"run_id": rr["run_id"], "case_id": cid, "trace_artifact": rr.get("artifacts"),
                   "tool_calls": rr.get("tool_calls"), "latency_s": rr.get("latency_s"), "cost_currency": rr.get("cost_currency", 0.0),
                   "tokens": rr.get("tokens", 0), "versions": rr.get("versions"), "failure_class": rr.get("failure_class")}
        res_rec = {"run_id": rr["run_id"], "final_output_summary": rr.get("final_output_summary"), "scorecard": rr.get("scorecard"),
                   "reviewer_label": "approved_baseline" if rr["product"] == "SC" and rr.get("ok") else "recorded_real_run_pending_human_label",
                   "failure_classes": [] if rr.get("ok") else [rr.get("failure_class", "run_failure")]}
        for kind, payload in (("cases", case), ("runs", run_rec), ("results", res_rec)):
            records.extend([_save_immutable_artifact(kind, payload, base_dir)])

    # 2) Seed pattern via TqSdk sole vendor (or frozen preserved record when network skipped).
    if skip_network_seed:
        seed_summary = _frozen_seed_summary(base_dir) or {
            "generated": False, "reason": "Network seed disabled and no frozen seed record found", "honest_gap": True
        }
    else:
        try:
            seed_summary = _run_tq_seed_benchmark(service, base_dir)
        except Exception as exc:  # noqa: BLE001
            seed_summary = _frozen_seed_summary(base_dir) or {
                "generated": False, "reason": f"{type(exc).__name__}: {str(exc)[:240]}", "honest_gap": True
            }
    extra_recs = seed_summary.get("immutable_records") or []
    for rr in extra_recs:
        if rr not in records:
            records.append(rr)

    summary = {"as_of": iso_now(), "immutable_records_written": records, "records_count": len(records), "seed_case": seed_summary,
               "human_review_burden": "Reviewer labels are explicit; generated seed labels are marked pending human review"}
    atomic_write_json(base_dir / "benchmark_summary_latest.json", summary)
    return clean_json(summary)


def citations_for(ledger: EvidenceLedger) -> list[str]:
    return [x["evidence_id"] for x in ledger.citation_bundle()]


def run_stress_suite(service) -> dict[str, Any]:
    results = []
    # Pick current SC surface or baseline surface state.
    st = service.state.get("products", {}).get("SC")
    if st:
        surface = BlendedSurface.from_dict(st["surface_state"]["surface_grid"])
        r = float(st["surface_state"].get("r", 0.02))
    else:
        surface = None
        r = 0.02
    # 1) 2020 crude collapse analogue on reference straddle and put wing.
    if surface is not None:
        T = 45.0 / 243.0
        K = surface.forward_at(T)
        base_p = price_leg(surface, None, K, T, r, True, "american") + price_leg(surface, None, K, T, r, False, "american")
        crash = ShiftedSurface(surface, spot_gap_rel=-0.50, parallel_vol_shift=0.25)
        crash_p = price_leg(crash, None, K, T, r, True, "american") + price_leg(crash, None, K, T, r, False, "american")
        # Put wing risk under equity-like downside jump plus vol spike.
        putK = K * 0.75
        put0 = price_leg(surface, None, putK, T, r, False, "american")
        put1 = price_leg(crash, None, putK, T, r, False, "american")
        results.append({"case": "2020 crude collapse analogue", "spot_shock": -0.50, "vol_shift_points": 25.0,
                        "straddle_pnl": crash_p - base_p, "crash_put_pnl": put1 - put0, "executed": True,
                        "risk_note": "Short put wing stress can exceed initial margin assumptions; frozen limit-locked surfaces would prevent live recalibration"})
    # 2) Expiry-week pinning gamma concentration around strikes.
    if surface is not None:
        T_pin = 2.0 / 243.0
        Ks = [float(surface.forward_at(T_pin)) + d for d in (-20.0, 0.0, 20.0)]
        ge = GreeksEngine(service.greeks_cfg)
        gammas = [ge.leg_greeks(surface, {"strike": k, "T": T_pin, "option_type": "C", "quantity": 1, "multiplier": 1, "style": "american"}, r)["gamma"] for k in Ks]
        results.append({"case": "expiry week pinning", "strikes": Ks, "gammas": gammas, "executed": True,
                        "pinning_ratio_atm_to_wing": gammas[1] / max(gammas[0], 1e-12)})
    # 3) Auto-exercise at settlement converting options to futures positions.
    F_settle = 570.0
    F_next = 585.0
    opt_positions = [{"symbol": "C560", "cp": 1, "K": 560.0, "qty": 3}, {"symbol": "P560", "cp": -1, "K": 560.0, "qty": 2},
                     {"symbol": "C580", "cp": 1, "K": 580.0, "qty": 4}]
    conversions = []
    futures_pos = 0
    option_settle_cash = 0.0
    for p in opt_positions:
        intrinsic = max(0.0, p["cp"] * (F_settle - p["K"]))
        exercised = intrinsic > 0
        fut_delta = p["cp"] * p["qty"] if exercised else 0.0
        # Futures position established at settlement price F_settle after option settlement; subsequent PnL from F_settle to F_next.
        fut_pnl = fut_delta * (F_next - F_settle)
        futures_pos += fut_delta
        option_settle_cash += p["qty"] * intrinsic
        conversions.append({"symbol": p["symbol"], "exercised_at_settlement": exercised, "futures_lots_created": fut_delta,
                            "futures_entry_price": F_settle if exercised else None, "post_exercise_futures_pnl_to_next": fut_pnl})
    results.append({"case": "auto exercise at settlement", "label": "convention demonstration", "settlement_price": F_settle, "conversions": conversions,
                    "remaining_option_positions": 0, "net_futures_position_lots": futures_pos, "executed": True,
                    "governance": "Exercise creates futures legs at settlement price; desk must track margin and hedge delta immediately"})
    # 4) Holiday gap session calendar and price gap.
    t1, meta1 = service.calendar.time_to_expiry(date(2026, 3, 10), datetime(2026, 2, 13, 15, 0, tzinfo=TZ_SHANGHAI), service.products["SC"])
    naive_days = (date(2026, 3, 10) - date(2026, 2, 13)).days
    results.append({"case": "holiday gap", "pre_holiday_date": "2026-02-13", "expiry": "2026-03-10",
                    "session_based_T": t1, "naive_calendar_days": naive_days, "T_meta": meta1,
                    "next_trading_day_after_holiday_eve_2026_02_13": service.calendar.next_trading_day(date(2026, 2, 13), "SC").isoformat(),
                    "night_suppressed_2026_02_13": service.calendar.is_no_night_eve(date(2026, 2, 13), "INE"), "executed": True})
    # 5) Fast-market delayed-feed failure preserves last good surface atomically.
    import tempfile
    with tempfile.TemporaryDirectory() as td:
        from .pipeline import VolTerminalService
        s2 = VolTerminalService(state_dir=Path(td), artifacts_dir=Path(td) / "art")
        if st:
            s2.state["products"]["SC"] = json.loads(json.dumps(st))
            before_surf = json.dumps(st["surface_state"], sort_keys=True)
            s2._commit_failure("SC", s2.state["products"]["SC"], {"run_id": "stress"}, "Simulated delayed feed timeout")
            after = s2.state["products"]["SC"]
            results.append({"case": "fast market delayed feed staleness", "surface_unchanged": json.dumps(after["surface_state"], sort_keys=True) == before_surf,
                            "health_level": after["health"]["level"], "staleness_badge_flag": after["health"].get("stale_from_failed_run"),
                            "passed": json.dumps(after["surface_state"], sort_keys=True) == before_surf and after["health"]["level"] == "red"})
        else:
            results.append({"case": "fast market delayed feed staleness", "passed": False, "reason": "No baseline surface available"})
    passed_all = all(x.get("executed", x.get("passed", False)) for x in results)
    out = {"as_of": iso_now(), "cases": results, "passed_all_scheduled_checks_executed": passed_all}
    artifact = _save_immutable_artifact("stress", out, ROOT / "artifacts/expost")
    out["artifact"] = artifact
    return clean_json(out)


def run_pareto_benchmark() -> dict[str, Any]:
    from .pipeline import VolTerminalService
    svc = VolTerminalService()
    st = svc.state.get("products", {}).get("SC")
    if not st:
        return {"available": False, "reason": "Run SC baseline first"}
    surface = st["surface_state"]
    configs = [
        {"name": "lr201_restarts2", "budgets": {**svc.budgets, "tree_steps": 200, "restart_cap": 2}},
        {"name": "lr301_restarts3", "budgets": {**svc.budgets, "tree_steps": 301, "restart_cap": 3}},
        {"name": "lr201_restarts1", "budgets": {**svc.budgets, "tree_steps": 200, "restart_cap": 1}},
    ]
    # Measure on persisted cleaned snapshot rows from current SC state? Use prior surface timings plus fresh calibration on raw cleaned parquet.
    raw_path = st.get("artifacts") or None
    # Load latest cleaned parquet matching current surface run from run log if available.
    clean_df = None
    raw_meta_path = None
    log_lines = (ROOT / "artifacts/run_logs/runs.jsonl").read_text(encoding="utf-8").splitlines()
    for line in reversed(log_lines):
        rec = json.loads(line)
        if rec.get("product") == "SC" and rec.get("ok"):
            p = Path(rec["artifacts"]["cleaned_parquet"])
            if p.exists():
                clean_df = pd.read_parquet(p)
                meta = load_json(p.with_suffix(".meta.json"), {})
                raw_meta_path = meta
            break
    rows_out = []
    if clean_df is not None:
        snap = {"rows": clean_df.to_dict("records"), "source_meta": {"source": "replay_cleaned_parquet", "price_basis": "settle"}}
        ce = CalibrationEngine(svc.products, svc.budgets)
        for c in configs:
            # Warm-up slice call for JIT then timed run.
            surf = ce.run("SC", snap, st["as_of"], prior_state=None, budgets=c["budgets"])
            t0 = time.perf_counter()
            surf = ce.run("SC", snap, st["as_of"], prior_state=None, budgets=c["budgets"])
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            rmse = float(np.mean([s["rmse_vol"] or 0.0 for s in surf["slices"]]))
            rows_out.append({"config": c["name"], "fit_time_ms": elapsed_ms, "max_slice_rmse_vol": max((s["rmse_vol"] or 0.0) for s in surf["slices"]),
                             "mean_rmse_vol": rmse, "mean_fit_ms_state": surf["total_fit_and_grid_ms"],
                             "cycle_budget_ok": elapsed_ms <= svc.budgets["per_product_cycle_budget_s"] * 1000.0,
                             "fit_budget_ok": not surf["fit_budget_exceeded"], "rejected_roots": surf["inversion_summary"].get("n_rejected", 0)})
    # Non-dominated set on minimize (fit_time_ms, mean_rmse_vol).
    frontier = []
    for i, a in enumerate(rows_out):
        dominated = any(j != i and b["fit_time_ms"] <= a["fit_time_ms"] and b["mean_rmse_vol"] <= a["mean_rmse_vol"]
                        and (b["fit_time_ms"] < a["fit_time_ms"] or b["mean_rmse_vol"] < a["mean_rmse_vol"]) for j, b in enumerate(rows_out))
        if not dominated:
            frontier.append(a["config"])
    best_rmse = min((x["mean_rmse_vol"] for x in rows_out), default=0.0)
    for x in rows_out:
        # Balanced pass: on frontier, hard budgets pass, and quality within 25% or 0.2 vol points of best (not silently worsened).
        near_best_quality = x["mean_rmse_vol"] <= best_rmse * 1.25 + 0.002
        x["on_pareto_frontier"] = x["config"] in frontier
        x["near_best_balanced_pass"] = bool(x["on_pareto_frontier"] and near_best_quality and x["cycle_budget_ok"] and x["fit_budget_ok"])
    out = {"as_of": iso_now(), "configs": rows_out, "pareto_frontier": frontier,
           "scorecard_speed_metrics": {"fit_budget_ms": svc.budgets["fit_budget_ms"], "full_cycle_budget_s": svc.budgets["full_cycle_budget_s"],
                                      "panel_paint_ms": svc.budgets["panel_paint_ms"], "panel_paint_status": "Measured by Windows desktop client telemetry; not measured in Linux engine process"}}
    _save_immutable_artifact("pareto", out, ROOT / "artifacts/expost")
    return clean_json(out)


class _OfflineAstocksStub:
    def __init__(self, curve: list[dict[str, Any]]) -> None:
        self.curve = curve

    def futures_realtime(self, symbols):
        sm = {str(r["contract"]).upper(): r for r in self.curve}
        rows = [{"symbol": s.upper(), "last": sm.get(s.upper(), {}).get("price"), "bid": None, "ask": None,
                 "open_interest": sm.get(s.upper(), {}).get("oi")} for s in symbols]
        return pd.DataFrame(rows)


class _OfflineKlineRouter:
    def __init__(self, bars: list[dict[str, Any]], spread_state: dict[str, Any]) -> None:
        self.by_sym: dict[str, list[dict[str, Any]]] = {}
        for b in bars:
            sym = str(b.get("symbol_leg") or b.get("symbol") or "").upper()
            self.by_sym.setdefault(sym, []).append(b)
        for v in self.by_sym.values():
            v.sort(key=lambda x: x.get("date", ""))
        self._fmap = {str(r["contract"]).upper(): {"symbol": r["contract"], "settle": r["price"], "open_interest": r.get("oi")} for r in spread_state.get("curve", [])}
        self.astock = _OfflineAstocksStub(spread_state.get("curve", []))

    def futures_kline(self, symbol: str, start: str | None = None, end: str | None = None):
        return [b for b in self.by_sym.get(symbol.upper(), []) if (not start or b["date"] >= start) and (not end or b["date"] <= end)]

    def official_futures_map(self, exchange: str, trade_date: date):
        return self._fmap


def replay_from_snapshots(service, target_as_of: datetime) -> dict[str, Any]:
    """Rebuild world state offline at target_as_of from immutable snapshots in chronological order."""
    import tempfile
    from .util import utc_instant, is_before_or_equal
    from .spread import SpreadDeskEngine
    from .structures import StructuresEngine
    from .greeks import GreeksEngine
    from .desk import DeskEngine
    from .calibration import CalibrationEngine

    target_utc = utc_instant(target_as_of)
    target_iso = target_as_of.astimezone(TZ_SHANGHAI).isoformat()
    base = service.artifacts_dir / "product_states"
    grouped: dict[str, list[dict[str, Any]]] = {}
    if base.exists():
        for f in base.glob("*/*.json"):
            rec = load_json(f, None)
            if rec and rec.get("product") and rec.get("as_of") and is_before_or_equal(rec["as_of"], target_utc):
                grouped.setdefault(rec["product"], []).append(rec)
    products_out = {}
    for prod, recs in sorted(grouped.items()):
        recs.sort(key=lambda r: (utc_instant(r["as_of"]), str(r.get("run_id", ""))))
        prior_surface = None
        desk_history: list[dict[str, Any]] = []
        latest_rebuilt = None
        replayed_count = 0
        with tempfile.TemporaryDirectory(prefix="cnvol_replay_") as td:
            tdir = Path(td)
            for idx, rec in enumerate(recs):
                arch = rec.get("snapshots_archive") or {}
                cp = service.artifacts_dir / "cleaned" / arch.get("cleaned_file", "")
                if not cp.exists():
                    continue
                df = pd.read_parquet(cp)
                meta = load_json(cp.with_suffix(".meta.json"), {})
                snap = {"rows": df.to_dict("records"), "source_meta": {"source": "immutable_parquet_replay",
                        "price_basis": rec.get("health", {}).get("price_basis", "settle")}}
                budgets = rec.get("surface_state", {}).get("budgets") or service.budgets
                ce = CalibrationEngine(service.products, budgets)
                surface = ce.run(prod, snap, rec["as_of"], prior_state=prior_surface, budgets=budgets)
                prior_surface = surface
                sp_file = arch.get("spread_history_file") or ""
                sp_candidates = sorted((service.artifacts_dir / "raw_spread").glob(sp_file)) if sp_file else []
                # Fallback basename if archived relative name was recorded from another directory.
                sp_path = (service.artifacts_dir / "raw_spread" / sp_file) if sp_file else None
                if sp_path is None or not sp_path.exists():
                    orig_sp = rec.get("spread_state", {}).get("raw_history_path")
                    sp_path = Path(orig_sp) if orig_sp and Path(orig_sp).exists() else None
                bars = pd.read_parquet(sp_path).to_dict("records") if sp_path and sp_path.exists() else []
                offline_router = _OfflineKlineRouter(bars, rec.get("spread_state", {}))
                spread = SpreadDeskEngine(service.products, service.spreads_cfg).run(prod, parse_ts(rec["as_of"]), snap, offline_router)

                # Seed entry PV store from archived day-zero values so entry P&L is point-in-time, not live-store-dependent.
                entry_seed = {}
                for st_row in rec.get("structures_state", []):
                    if st_row.get("name") and st_row.get("entry_pv") is not None:
                        entry_seed[st_row["name"]] = {"entry_date": st_row.get("entry_date") or rec["as_of"],
                                                     "entry_pv_notional": st_row["entry_pv"], "entry_spot": st_row.get("spot_used"),
                                                     "mode": st_row.get("mode"), "pricelib_version": st_row.get("pricelib_version")}
                atomic_write_json(tdir / f"entries_{idx}.json", entry_seed)
                scfg = dict(service.structures_cfg, entry_store=str(tdir / f"entries_{idx}.json"), switch_log=str(tdir / "switch.jsonl"))
                se = StructuresEngine(scfg, service.budgets, service.products)
                structures = se.run(prod, surface, spread, rec["as_of"], prior_structures=rec.get("structures_state"))

                ge = GreeksEngine(service.greeks_cfg)
                greeks = ge.run(prod, surface, rec.get("positions_used", []), structures, None, r=float(surface.get("r", 0.02)), as_of_iso=rec["as_of"])
                surf_for_desk = dict(surface, desk_history_override=list(desk_history))
                de = DeskEngine(service.products, offline_router, state_dir=tdir / f"desk_{idx}")
                desk = de.run(prod, surf_for_desk, spread, rec["as_of"])
                desk_history.append({"product": prod, "as_of": rec["as_of"], "iv_30": desk["iv_30"], "vrp_30": desk["vrp_30"],
                                     "rr25": desk["rr25"], "term_slope": desk["term_slope"]})
                replayed_count += 1
                latest_rebuilt = dict(rec, surface_state=surface, spread_state=spread, structures_state=structures,
                                      greeks_state=greeks, desk_state=desk, candidates=desk.get("candidates", []))
        if latest_rebuilt is None:
            continue
        archived_last = recs[-1]
        old_atm = [s["atm_iv"] for s in archived_last.get("surface_state", {}).get("slices", [])]
        new_atm = [s["atm_iv"] for s in latest_rebuilt["surface_state"]["slices"]]
        max_atm_diff = max((abs(a - b) for a, b in zip(old_atm, new_atm)), default=None) if len(old_atm) == len(new_atm) and old_atm else None
        latest_rebuilt["replay_metadata"] = {"target_as_of": target_iso, "state_archived_as_of": archived_last["as_of"],
                                             "runs_replayed_chronologically": replayed_count, "network_calls_used": 0,
                                             "max_atm_iv_abs_diff_vs_archive": max_atm_diff,
                                             "surface_rebuilt_from_immutable_parquet_matches_archive": (max_atm_diff is not None and max_atm_diff < 1e-7),
                                             "downstream_components_rebuilt_offline": ["surface_state", "spread_state", "structures_state", "greeks_state", "desk_state"]}
        products_out[prod] = latest_rebuilt
    return clean_json({"schema_version": "1.0.0", "replay_target_as_of": target_iso, "rebuilt_at": iso_now(),
                       "products": products_out, "immutable_source": "artifacts/product_states, immutable cleaned Parquet and immutable raw_spread Parquet"})
