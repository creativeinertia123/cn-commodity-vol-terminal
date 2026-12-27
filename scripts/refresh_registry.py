#!/usr/bin/env python3
"""Refresh full Chinese futures registry and trading calendar from TqSdk in parallel process workers."""
from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from cnvol.calendar import MarketCalendar
from cnvol.parallel_pool import DriverWorkerPool
from cnvol.tqdata import COMMODITY_EXCHANGES, REGISTRY_EXCHANGES, TQ_DOC_CITATION, worker_registry_exchange, worker_tq_calendar
from cnvol.util import atomic_write_json, iso_now, load_json, to_iso


def build_registry(products_cfg: dict, exchange_results: list, today_iso: str) -> dict:
    by_exch: dict[str, list] = {}
    for res in exchange_results:
        if isinstance(res, Exception):
            continue
        by_exch[res["exchange"]] = res["products"]
    entries = []
    for exch in REGISTRY_EXCHANGES:
        for p in by_exch.get(exch, []):
            code = p["symbol"]
            verified = code in products_cfg
            asset_class = "commodity" if exch in COMMODITY_EXCHANGES else "financial"
            entry = {
                "symbol": code, "exchange": exch, "tq_product_id": p["tq_product_id"],
                "asset_class": asset_class, "verification_state": "verified" if verified else "unverified",
                "verifier": ("official_exchange_rule_review" if verified else "tqsdk_instrument_registry_presence_only"),
                "date": today_iso,
                "citation": (products_cfg[code].get("ltd_citation") if verified else TQ_DOC_CITATION),
                "tqsdk_instrument_citation": TQ_DOC_CITATION,
                "instrument_name_sample": p.get("instrument_name_sample"),
                "price_tick": p.get("price_tick"), "volume_multiple": p.get("volume_multiple"),
                "ltd_rule": products_cfg[code]["ltd_rule"] if verified else None,
                "ltd_rule_source": products_cfg[code].get("ltd_citation") if verified else None,
                "oi_thresholds_lots": products_cfg[code].get("listing_oi_threshold") if verified else None,
                "session_window": products_cfg[code]["session_window"] if verified else None,
                "tq_session_window_hint": {"day": p.get("trading_time_day"), "night": p.get("trading_time_night")},
                "rule_source": "official_verified_rule" if verified else "unverified_null_threshold",
                "pre_2024_ltd_rule": ({
                    "kind": "nth_trading_day_prior_month", "n": 10, "rule_source": "memory_backfill",
                    "verification_state": "unverified_memory_backfill",
                    "note": "Backfilled from memory under rule_source memory_backfill; never asserted for current unverified calibration",
                } if exch == "DCE" else None),
                "calibration_fail_closed_reason": None if verified else ("FINANCIAL_FUTURES_OUTSIDE_COMMODITY_SCOPE" if asset_class == "financial" else "PRODUCT_RULE_NOT_VERIFIED"),
            }
            entries.append(entry)
    return {
        "schema_version": "1.0.0", "source": "TqSdk query_quotes(ins_class='FUTURE', expired=False) and query_symbol_info",
        "citation": TQ_DOC_CITATION, "generated_at": iso_now(), "date": today_iso,
        "product_count": len(entries), "commodity_product_count": sum(1 for e in entries if e["asset_class"] == "commodity"),
        "verified_product_count": sum(1 for e in entries if e["verification_state"] == "verified"),
        "entries": entries,
    }


def refresh(products_cfg: dict | None = None, max_workers: int = 6) -> tuple[dict, dict]:
    from tqsdk import TqApi, TqAuth, TqSim  # noqa: F401 ensures env checked by workers
    from cnvol.tqdata import tq_auth
    _ = tq_auth()
    products_cfg = products_cfg or load_json(ROOT / "config/products.json")["products"]
    today = datetime.now().astimezone().date()
    start_d, end_d = date(2022, 1, 1), date(today.year + 1, 12, 31)
    payloads_cal = {"start_date": start_d.isoformat(), "end_date": end_d.isoformat()}
    with DriverWorkerPool(max_workers=max_workers, name="registry") as pool:
        cal_res = pool.map(worker_tq_calendar, [payloads_cal], timeout_s=60.0, return_exceptions=False)[0]
        exch_res = pool.map(worker_registry_exchange, [{"exchange": ex} for ex in REGISTRY_EXCHANGES], timeout_s=60.0, return_exceptions=False)
    reg = build_registry(products_cfg, exch_res, today.isoformat())
    atomic_write_json(ROOT / "config/product_registry.json", reg)
    cal_payload = {"source": cal_res["source"], "fetched_at": cal_res["fetched_at"], "start_date": cal_res["start_date"],
                   "end_date": cal_res["end_date"], "rows": cal_res["rows"]}
    p = ROOT / "cache/tq_trading_calendar.json"
    atomic_write_json(p, cal_payload)
    return reg, cal_payload


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--max-workers", type=int, default=6)
    args = ap.parse_args()
    reg, cal = refresh(max_workers=args.max_workers)
    print(json.dumps({"product_count": reg["product_count"], "verified": reg["verified_product_count"],
                      "commodity": reg["commodity_product_count"], "calendar_rows": len(cal["rows"])}, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
