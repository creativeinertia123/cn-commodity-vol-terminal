from __future__ import annotations

import math
import re
import threading
import time
from datetime import date, datetime, time as dtime
from typing import Any

import numpy as np
import pandas as pd

from .calendar import MarketCalendar, series_yyyymm
from .http_client import BrowserHttpSession
from .parallel_pool import DriverWorkerPool, call_with_timeout
from .tqdata import (COMMODITY_EXCHANGES, REGISTRY_EXCHANGES, TQ_DOC_CITATION,
                     http_sina_last_price_fallback, latest_settlement_trade_date,
                     tq_pid, merge_desk_seed_partitions, worker_desk_history_seed, worker_desk_seed_partition, worker_fetch_chain,
                     worker_kline_partition, worker_tq_calendar)
from .util import ROOT, TZ_SHANGHAI, iso_now, load_json, to_iso


def clean_records(df: pd.DataFrame) -> list[dict[str, Any]]:
    out = df.to_dict("records")
    clean = []
    for r in out:
        nr = {}
        for k, v in r.items():
            if v is None or (isinstance(v, (float, np.floating)) and not np.isfinite(v)):
                nr[str(k)] = None
            elif isinstance(v, np.integer):
                nr[str(k)] = int(v)
            else:
                nr[str(k)] = v
        clean.append(nr)
    return clean


def canonical_to_tq_futures(symbol: str, products_cfg: dict[str, dict[str, Any]]) -> tuple[str, str]:
    s = str(symbol).upper().strip()
    if "." in symbol and not symbol.startswith("KQ."):
        loc = symbol.split(".", 1)[1]
        ex = symbol.split(".", 1)[0].upper()
        m = re.match(r"([A-Za-z]+)(\d{3,4})", loc)
        if not m:
            raise ValueError(f"Cannot parse TqSdk futures symbol {symbol}")
        return symbol, m.group(1).upper()
    if s.startswith("KQ.M@"):
        m = re.search(r"@([A-Z]+)\.([A-Za-z]+)$", symbol, re.I)
        if m:
            ex, prod = m.group(1).upper(), m.group(2).upper()
            return f"KQ.m@{ex}.{prod.lower()}", prod
    m = re.match(r"^([A-Z]{1,3})(\d{4}|0)$", s)
    if not m:
        raise ValueError(f"Cannot map canonical futures symbol {symbol}")
    prod, code = m.group(1), m.group(2)
    exch = products_cfg[prod]["exch"] if prod in products_cfg else _registry_exch(prod)
    if exch is None:
        raise ValueError(f"Exchange unknown for futures symbol {symbol}")
    if code == "0":
        pid_c = prod.upper() if exch == "CZCE" else prod.lower()
        return f"KQ.m@{exch}.{pid_c}", prod
    yyyymm = f"20{code}"
    if exch == "CZCE":
        mon_part = code[1] + code[2:]  # 2027-02 -> '7' + '02' -> '702'
        return f"{exch}.{prod}{mon_part}", prod
    return f"{exch}.{tq_pid(prod, exch)}{code}", prod


def _registry_exch(product: str) -> str | None:
    reg = load_json(ROOT / "config/product_registry.json", {})
    for e in reg.get("entries", []):
        if e.get("symbol") == product:
            return e.get("exchange")
    return None


class SourceRouter:
    """TqSdk-only market-data router executing source and kline pulls in process workers."""

    def __init__(self, products_cfg: dict[str, dict[str, Any]], state_dir=None,
                 retries: int = 2, pool: DriverWorkerPool | None = None,
                 calendar: MarketCalendar | None = None, allow_http_fallback: bool = False,
                 quote_timeout_s: float = 13.0) -> None:
        self.products = products_cfg
        self.state_dir = state_dir or (ROOT / "state")
        self.retries = retries
        self.pool = pool
        self.calendar = calendar or MarketCalendar()
        self.allow_http_fallback = allow_http_fallback
        self.quote_timeout_s = quote_timeout_s
        self.http = BrowserHttpSession(timeout_s=15.0)
        self._local = threading.local()
        self._kline_cache: dict[tuple[str, int], tuple[float, list[dict[str, Any]]]] = {}
        self._kline_lock = threading.RLock()

    @property
    def last_calls(self) -> list[dict[str, Any]]:
        return getattr(self._local, "calls", [])

    @last_calls.setter
    def last_calls(self, value: list[dict[str, Any]]) -> None:
        self._local.calls = list(value)

    @property
    def astock(self):
        raise RuntimeError("TqSdk is the sole market-data vendor; legacy astock accessor disabled")

    def _log_call(self, rec: dict[str, Any]) -> None:
        self._local.calls = self.last_calls + [rec]

    def _run_pool(self, fn, payloads: list[Any], timeout_s: float) -> list[Any]:
        if self.pool is not None:
            return self.pool.map(fn, payloads, timeout_s=timeout_s, return_exceptions=True)
        with DriverWorkerPool(max_workers=min(2, max(1, len(payloads)))) as pool:
            return pool.map(fn, payloads, timeout_s=timeout_s, return_exceptions=True)

    @staticmethod
    def latest_completed_trade_date(as_of: datetime, calendar) -> date:
        return latest_settlement_trade_date(as_of, calendar.is_trading_day)

    def refresh_calendar_from_tq(self) -> dict[str, Any]:
        from datetime import date as _d
        today = datetime.now(TZ_SHANGHAI).date()
        start_d = date(max(2022, today.year - 3), 1, 1)
        end_d = date(today.year + 1, 12, 31)
        payload = {"start_date": start_d.isoformat(), "end_date": end_d.isoformat()}
        res = self._run_pool(worker_tq_calendar, [payload], timeout_s=45.0)[0]
        if isinstance(res, Exception):
            self._log_call({"tool": "tqsdk.get_trading_calendar", "ok": False, "error": type(res).__name__})
            return {"ok": False, "error": str(res)[:200]}
        self.calendar.apply_tq_rows(res["rows"], persist=True, fetched_at=res.get("fetched_at"))
        self._log_call({"tool": "tqsdk.get_trading_calendar", "ok": True, "duration_ms": res.get("elapsed_ms")})
        return {"ok": True, "rows": len(res["rows"]), "source": res["source"]}

    def fetch_chain(self, product: str, as_of: datetime, mode: str = "eod") -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
        product = product.upper()
        cfg = self.products[product]
        td = self.latest_completed_trade_date(as_of, self.calendar)
        aw = self.calendar.active_window(as_of, cfg)
        use_intraday = (mode == "live") or (mode == "auto" and bool(aw.get("open")))
        payload = {
            "product": product, "exch": cfg["exch"], "as_of_iso": to_iso(as_of), "trade_date": td.isoformat(),
            "use_intraday": use_intraday, "quote_timeout_s": self.quote_timeout_s,
            "session_fallback": cfg.get("session_window"), "include_tq_greeks": True,
        }
        t0 = time.perf_counter()
        # Illiquid products can wait the full quote window plus settlement/greek queries inside the worker.
        res = self._run_pool(worker_fetch_chain, [payload], timeout_s=120.0)[0]
        duration_ms = (time.perf_counter() - t0) * 1000.0
        if isinstance(res, Exception):
            res = {"ok": False, "error": f"{type(res).__name__}: {str(res)[:240]}",
                   "attempts": [{"source": "tqsdk", "ok": False, "reason": type(res).__name__}]}
        if not res.get("ok"):
            attempts = list(res.get("attempts") or [{"source": "tqsdk", "ok": False}])
            if self.allow_http_fallback:
                # Optional raw HTTP fallback: browser UA first attempt and last price stands as settlement.
                try:
                    fb_series = payload.get("series_hint", [])
                    fb = http_sina_last_price_fallback(product, cfg["exch"], as_of, fb_series)
                    rows = fb["rows"]
                    if rows:
                        meta = {"source": "sina_last_as_settlement_http_fallback", "trade_date": td.isoformat(),
                                "price_basis": "last_as_settlement", "published_at": to_iso(as_of), "captured_at": iso_now(),
                                "mode": "last_as_settlement_fallback", "source_url": "https://stock.finance.sina.com.cn/",
                                "http_audit": fb["http_audit"]}
                        self._log_call({"tool": "sina.last_as_settlement_http_fallback", "ok": True, "browser_ua_first": True})
                        return rows, meta, attempts + [{"source": "sina_last_as_settlement_http_fallback", "ok": True}]
                except Exception as exc:
                    attempts.append({"source": "sina_last_as_settlement_http_fallback", "ok": False, "reason": type(exc).__name__})
            self._log_call({"tool": "tqsdk.fetch_chain", "product": product, "ok": False, "duration_ms": duration_ms})
            raise RuntimeError(f"TqSdk chain fetch failed for {product}: {res.get('error')} ({attempts})")

        meta = res["meta"]
        rows = res["rows"]
        # Attach exchange-published master expiry map onto snapshot meta for master updates.
        master_dates: dict[str, str] = {}
        for r in rows:
            m = re.match(r"^[A-Z]+(\d{4})", r.get("series_key", ""))
            if m and r.get("expiry"):
                master_dates[f"{product}{m.group(1)}"] = r["expiry"]
        meta["tq_master_expiry_by_series_month"] = master_dates
        # TqSdk session windows update product session config in memory (never manual JSON).
        if meta.get("session_window"):
            sw_old = cfg.get("session_window", {})
            cfg["session_window"] = {**sw_old, **meta["session_window"]}
        self._log_call({"tool": "tqsdk.chain_worker_pool", "product": product, "ok": True,
                        "duration_ms": round(duration_ms, 1), "worker_ms": round(res.get("worker_ms", 0.0), 1),
                        "settlement_flag_count": meta.get("settlement_flag_count"), "option_rows": len(rows),
                        "worker_timings_ms": res.get("worker_timings_ms")})
        return rows, meta, res.get("attempts") or [{"source": "tqsdk", "ok": True}]

    def official_futures_map(self, exchange: str, trade_date: date) -> dict[str, dict[str, Any]]:
        # Kept for interface compatibility with tests/replay; primary underlying prices come from TqSdk chain fut_rows.
        return {}

    def futures_kline(self, symbol: str, start: str | None = None, end: str | None = None) -> list[dict[str, Any]]:
        tq_sym, prod = canonical_to_tq_futures(symbol, self.products)
        key = symbol.upper()
        t0 = time.perf_counter()
        cache_key = (tq_sym, 121)
        with self._kline_lock:
            hit = self._kline_cache.get(cache_key)
        if hit and time.time() - hit[0] < 900:
            rows = hit[1]
        else:
            payload = {"items": [{"key": key, "tq_symbol": tq_sym, "data_length": 121, "max_date": end}]}
            res = self._run_pool(worker_kline_partition, [payload], timeout_s=25.0)[0]
            if isinstance(res, Exception):
                raise RuntimeError(f"TqSdk kline worker failed for {symbol}: {type(res).__name__}: {str(res)[:160]}")
            rows = (res.get("bars") or {}).get(key, [])
            with self._kline_lock:
                self._kline_cache[cache_key] = (time.time(), rows)
        self._log_call({"tool": "tqsdk.get_kline_serial", "symbol": key, "ok": True,
                        "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1), "bars": len(rows)})
        out = list(rows)
        if start:
            out = [r for r in out if r["date"] >= start]
        if end:
            out = [r for r in out if r["date"] <= end]
        return out

    def futures_kline_batch(self, items: list[dict[str, Any]], chunk_size: int = 4) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
        """Partitioned process-worker kline pulls; items carry key, tq_symbol, data_length, max_date."""
        t0 = time.perf_counter()
        if not items:
            return {}, {"partitions": 0, "elapsed_ms": 0.0}
        parts = [items[i:i + max(1, chunk_size)] for i in range(0, len(items), max(1, chunk_size))]
        payloads = [{"items": c, "partition_index": i} for i, c in enumerate(parts)]
        results = self._run_pool(worker_kline_partition, payloads, timeout_s=40.0)
        merged: dict[str, list[dict[str, Any]]] = {}
        errors, worker_ms = [], []
        for r in results:
            if isinstance(r, Exception):
                errors.append(type(r).__name__)
                continue
            merged.update(r.get("bars") or {})
            errors.extend(r.get("errors") or [])
            worker_ms.append(r.get("elapsed_ms", 0.0))
        stats = {"partitions": len(parts), "workers_used": min(len(parts), self.pool.max_workers if self.pool else 2),
                 "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                 "max_worker_elapsed_ms": round(max(worker_ms) if worker_ms else 0.0, 1), "errors": errors[:10]}
        self._log_call({"tool": "tqsdk.kline_partition_pool", "ok": not errors or bool(merged), **stats})
        return merged, stats

    def desk_history_seed(self, payload: dict[str, Any]) -> dict[str, Any]:
        n_parts = int(payload.get("num_partitions", 4))
        payloads = [{**payload, "partition_index": i, "num_partitions": n_parts} for i in range(n_parts)]
        t0 = time.perf_counter()
        parts = self._run_pool(worker_desk_seed_partition, payloads, timeout_s=60.0)
        recs, meta = merge_desk_seed_partitions(parts, payload["product"], float(payload.get("annual", 243.0)), payload["as_of_iso"])
        meta["elapsed_ms"] = (time.perf_counter() - t0) * 1000.0
        self._log_call({"tool": "tqsdk.desk_history_seed_partitioned", "ok": bool(recs), "product": payload.get("product"),
                        "records": len(recs), "partitions_ok": meta.get("partitions_ok"), "duration_ms": round(meta["elapsed_ms"], 1)})
        return {"product": payload["product"], "records": recs, "source": "tqsdk_history_seed", **meta}
