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
                     worker_seed_plan,
                     worker_kline_partition, worker_kline_multi, worker_tq_calendar,
                     worker_warm_session, worker_chain_discovery, worker_chain_options_for_futures,
                     worker_chain_quotes, worker_chain_symbol_info, worker_chain_settlement, worker_chain_greeks,
                     select_tq_greeks_sample, assemble_chain_rows)
from .util import ROOT, TZ_SHANGHAI, iso_now, load_json, parse_ts, to_iso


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

    def warm_pool(self, timeout_s: float = 75.0) -> dict[str, Any]:
        """Open one TqApi session in every process worker in parallel; TqSdk login costs 15-22 s per process."""
        import os
        if not (os.environ.get("TQ_AUTH_USER") and os.environ.get("TQ_AUTH_PASSWORD")):
            return {"ok": False, "reason": "tq_credentials_missing", "workers_warm": 0}
        t0 = time.perf_counter()
        own_pool = self.pool
        if own_pool is None:
            own_pool = DriverWorkerPool(max_workers=2, name="cnvol-warm")
        try:
            slots = [{"slot": i} for i in range(int(own_pool.max_workers))]
            futures = [own_pool.submit(worker_warm_session, p) for p in slots]
            ok = 0
            errors = []
            deadline = time.perf_counter() + float(timeout_s)
            for f in futures:
                try:
                    r = f.result(timeout=max(0.5, deadline - time.perf_counter()))
                    if isinstance(r, dict) and r.get("ok"):
                        ok += 1
                    else:
                        errors.append(str((r or {}).get("error", "failed"))[:120])
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{type(exc).__name__}: {str(exc)[:120]}")
            res = {"ok": ok > 0, "workers_warm": ok, "workers_requested": len(slots),
                   "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1), "errors": errors[:4]}
            self._log_call({"tool": "tqsdk.worker_session_warmup", **res})
            return res
        finally:
            if self.pool is None:
                own_pool.close()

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
        # Race TqSdk chain fetch against official exchange daily files (futures + options) on daemon threads.
        # The first valid response wins; the slower source is left to finish in the background.
        import queue as _queue
        from . import exchange_http as _exhttp
        q: _queue.Queue = _queue.Queue()
        as_of_date = parse_ts(payload["as_of_iso"]).astimezone(TZ_SHANGHAI).date()
        # The losing TqSdk branch is abandoned; this flag stops it from submitting more pool work.
        tq_cancel = threading.Event()

        def _run_tq() -> None:
            t = time.perf_counter()
            try:
                r = self._fetch_chain_phases(payload, cancel=tq_cancel)
                q.put(("tqsdk", r, (time.perf_counter() - t) * 1000.0, None))
            except Exception as exc:  # noqa: BLE001
                q.put(("tqsdk", None, (time.perf_counter() - t) * 1000.0, f"{type(exc).__name__}: {str(exc)[:200]}"))

        def _run_http() -> None:
            t = time.perf_counter()
            try:
                if use_intraday:
                    raise _exhttp.ExchangeHttpError("intraday_session_exchange_daily_unavailable")
                rows, meta = _exhttp.fetch_chain(product, cfg, td, as_of_date)
                res = {"ok": True, "rows": rows, "meta": meta, "worker_ms": (time.perf_counter() - t) * 1000.0}
                q.put(("exchange_http", res, (time.perf_counter() - t) * 1000.0, None))
            except Exception as exc:  # noqa: BLE001
                q.put(("exchange_http", None, (time.perf_counter() - t) * 1000.0, f"{type(exc).__name__}: {str(exc)[:200]}"))

        threading.Thread(target=_run_tq, name=f"chain-tq-{product}", daemon=True).start()
        threading.Thread(target=_run_http, name=f"chain-http-{product}", daemon=True).start()
        results: dict[str, dict[str, Any]] = {}
        winner: str | None = None
        deadline = time.perf_counter() + 115.0
        while len(results) < 2 and time.perf_counter() < deadline:
            try:
                name, res, ms, err = q.get(timeout=max(0.05, deadline - time.perf_counter()))
            except _queue.Empty:
                break
            results[name] = {"res": res, "ms": ms, "err": err}
            if res and res.get("ok") and res.get("rows"):
                winner = name
                # Stop the losing TqSdk branch so it does not keep the shared worker pool and TqSdk sessions busy
                # while Greeks and spread history still need kline pulls on that pool.
                if winner == "exchange_http":
                    tq_cancel.set()
                break
        duration_ms = (time.perf_counter() - t0) * 1000.0
        race_log = {k: {"ok": bool(v["res"] and v["res"].get("ok")), "elapsed_ms": round(v["ms"], 1),
                        **({"error": v["err"]} if v.get("err") else {})}
                    for k, v in results.items()}
        race_meta = {"winner": winner, "sources": race_log}
        if winner is None:
            errors = "; ".join(f"{k}: {v.get('err') or 'timeout'}" for k, v in results.items()) or "timeout"
            self._log_call({"tool": "chain_race", "product": product, "ok": False, "error": errors[:240],
                            "duration_ms": round(duration_ms, 1)})
            raise RuntimeError(f"Chain fetch failed for {product}: {errors}")
        res = results[winner]["res"]
        attempts = [{"source": winner, "ok": True, "elapsed_ms": round(results[winner]["ms"], 1), "role": "race_winner"}]
        for other, v in results.items():
            if other == winner:
                continue
            attempts.append({"source": other, "ok": None, "role": "race_loser",
                             "elapsed_ms": round(v["ms"], 1), "reason": v.get("err") or "slower"})
        meta = res["meta"]
        rows = res["rows"]
        meta["race"] = race_meta
        if winner == "tqsdk":
            master_dates: dict[str, str] = {}
            for r in rows:
                m = re.match(r"^[A-Z]+(\d{4})", r.get("series_key", ""))
                if m and r.get("expiry"):
                    master_dates[f"{product}{m.group(1)}"] = r["expiry"]
            meta["tq_master_expiry_by_series_month"] = master_dates
            if meta.get("session_window"):
                sw_old = cfg.get("session_window", {})
                cfg["session_window"] = {**sw_old, **meta["session_window"]}
            self._log_call({"tool": "tqsdk.chain_worker_pool", "product": product, "ok": True,
                            "duration_ms": round(duration_ms, 1), "worker_ms": round(res.get("worker_ms", 0.0), 1),
                            "settlement_flag_count": meta.get("settlement_flag_count"), "option_rows": len(rows),
                            "race_winner": "tqsdk", "worker_timings_ms": res.get("worker_timings_ms")})
        else:
            self._log_call({"tool": "exchange_http.chain", "product": product, "ok": True,
                            "duration_ms": round(duration_ms, 1), "exchange": cfg.get("exch"),
                            "option_rows": len(rows), "futures_rows": len(meta.get("fut_contracts") or []),
                            "browser_ua_first_attempt": True, "race_winner": "exchange_http"})
        return rows, meta, attempts

    def _fetch_chain_phases(self, payload: dict[str, Any], cancel: threading.Event | None = None) -> dict[str, Any]:
        """Partitioned Spark-like map over TqSdk: discovery, option discovery, then quote/meta/settlement/greeks chunks."""
        t_start = time.perf_counter()
        product = str(payload["product"]).upper()
        exch = str(payload["exch"]).upper()
        as_of_date = parse_ts(payload["as_of_iso"]).astimezone(TZ_SHANGHAI).date()
        td = date.fromisoformat(payload["trade_date"])
        use_intraday = bool(payload.get("use_intraday", False))
        fallback_cfg = payload.get("session_fallback") or {}
        timings: dict[str, float] = {}
        own_pool = None
        pool = self.pool
        if pool is None:
            own_pool = DriverWorkerPool(max_workers=2, name="cnvol-chain")
            pool = own_pool
        cancelled = lambda: bool(cancel is not None and cancel.is_set())  # noqa: E731
        try:
            t0 = time.perf_counter()
            try:
                fut_block = pool.submit(worker_chain_discovery, payload).result(timeout=60.0)
            except Exception as exc:  # noqa: BLE001
                return {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:240]}", "worker_timings_ms": timings,
                        "attempts": [{"source": "tqsdk", "ok": False, "reason": type(exc).__name__}]}
            timings["discovery_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
            if cancelled():
                return {"ok": False, "error": "cancelled_after_exchange_http_win", "worker_timings_ms": timings,
                        "attempts": [{"source": "tqsdk", "ok": False, "reason": "cancelled"}]}
            if not isinstance(fut_block, dict) or not fut_block.get("ok"):
                err = (fut_block or {}).get("error") if isinstance(fut_block, dict) else str(fut_block)
                return {"ok": False, "error": str(err)[:300], "worker_timings_ms": timings,
                        "attempts": [{"source": "tqsdk", "ok": False, "reason": str(err)[:160]}]}
            futs = list(fut_block.get("futs") or [])
            n_workers = max(1, int(getattr(pool, "max_workers", 2)))
            t0 = time.perf_counter()
            part_n = max(1, min(len(futs), n_workers))
            step = max(1, (len(futs) + part_n - 1) // part_n)
            f_parts = [{"futs": futs[i:i + step]} for i in range(0, len(futs), step)]
            option_syms: list[str] = []
            for r in pool.map(worker_chain_options_for_futures, f_parts, timeout_s=40.0):
                if isinstance(r, dict):
                    option_syms.extend(r.get("option_syms") or [])
            option_syms = list(dict.fromkeys(option_syms))
            timings["option_discovery_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
            if cancelled():
                return {"ok": False, "error": "cancelled_after_exchange_http_win", "worker_timings_ms": timings,
                        "attempts": [{"source": "tqsdk", "ok": False, "reason": "cancelled"}]}

            t0 = time.perf_counter()
            tasks: list[tuple[str, Any]] = []
            sample = select_tq_greeks_sample(option_syms) if payload.get("include_tq_greeks", True) else []
            for i in range(0, len(option_syms), 200):
                if cancelled():
                    break
                tasks.append(("q", pool.submit(worker_chain_quotes, {
                    "symbols": option_syms[i:i + 200], "use_intraday": use_intraday,
                    "quote_timeout_s": payload.get("quote_timeout_s", 15.0)})))
            for i in range(0, len(option_syms), 1000):
                if cancelled():
                    break
                tasks.append(("m", pool.submit(worker_chain_symbol_info, {"symbols": option_syms[i:i + 1000]})))
            for i in range(0, len(option_syms), 20):
                if cancelled():
                    break
                tasks.append(("s", pool.submit(worker_chain_settlement, {
                    "symbols": option_syms[i:i + 20], "trade_date": payload["trade_date"]})))
            for i in range(0, len(sample), 100):
                if cancelled():
                    break
                tasks.append(("g", pool.submit(worker_chain_greeks, {"symbols": sample[i:i + 100]})))
            quote_records: list[dict[str, Any]] = []
            meta_records: list[dict[str, Any]] = []
            settle_map: dict[str, float] = {}
            settle_errors: list[str] = []
            tq_delta: dict[str, float] = {}
            deadline = time.perf_counter() + 90.0
            for idx, (kind, fut) in enumerate(tasks):
                r = None
                while True:
                    if cancelled():
                        break
                    try:
                        r = fut.result(timeout=min(1.0, max(0.05, deadline - time.perf_counter())))
                        break
                    except TimeoutError:
                        if not fut.done():
                            if time.perf_counter() >= deadline:
                                if len(settle_errors) < 12:
                                    settle_errors.append(f"fanout_{kind}: TimeoutError")
                                break
                            continue
                        if len(settle_errors) < 12:
                            settle_errors.append(f"fanout_{kind}: TimeoutError")
                        break
                    except Exception as exc:  # noqa: BLE001
                        if len(settle_errors) < 12:
                            settle_errors.append(f"fanout_{kind}: {type(exc).__name__}")
                        break
                if cancelled():
                    # Drop queued fan-out work so the shared pool stays free for the stages still to run.
                    for _, pending in tasks[idx:]:
                        pending.cancel()
                    break
                if not isinstance(r, dict):
                    continue
                if kind == "q":
                    quote_records.extend(r.get("quotes") or [])
                elif kind == "m":
                    meta_records.extend(r.get("meta") or [])
                elif kind == "s":
                    settle_map.update(r.get("settle") or {})
                    settle_errors.extend(r.get("errors") or [])
                elif kind == "g":
                    tq_delta.update(r.get("deltas") or {})
                    settle_errors.extend(r.get("errors") or [])
            timings["option_fanout_ms"] = round((time.perf_counter() - t0) * 1000.0, 1)
            timings["fanout_tasks"] = float(len(tasks))
            res = assemble_chain_rows(product, exch, as_of_date, td, use_intraday, fut_block, quote_records,
                                      meta_records, settle_map, settle_errors, tq_delta, fallback_cfg, timings,
                                      worker_ms=(time.perf_counter() - t_start) * 1000.0)
            res["worker_pids"] = sorted({int(p) for p in [fut_block.get("worker_pid")] if p})
            return res
        finally:
            if own_pool is not None:
                own_pool.close()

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
            rows = []
            # Two attempts: a TqSdk session left busy by an abandoned chain race can miss the first short deadline.
            for attempt in range(2):
                payload = {"items": [{"key": key, "tq_symbol": tq_sym, "data_length": 121, "max_date": end,
                                      "deadline_s": 30.0}]}
                res = self._run_pool(worker_kline_partition, [payload], timeout_s=40.0)[0]
                if isinstance(res, Exception):
                    raise RuntimeError(f"TqSdk kline worker failed for {symbol}: {type(res).__name__}: {str(res)[:160]}")
                rows = (res.get("bars") or {}).get(key, [])
                self._log_call({"tool": "tqsdk.get_kline_serial", "symbol": key, "ok": True, "attempt": attempt + 1,
                                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1), "bars": len(rows)})
                if rows:
                    break
            # An empty pull is never cached: a busy TqSdk session must not poison later stages and runs.
            if rows:
                with self._kline_lock:
                    self._kline_cache[cache_key] = (time.time(), rows)
        out = list(rows)
        if start:
            out = [r for r in out if r["date"] >= start]
        if end:
            out = [r for r in out if r["date"] <= end]
        return out

    def futures_kline_batch(self, items: list[dict[str, Any]], chunk_size: int = 4) -> tuple[dict[str, list[dict[str, Any]]], dict[str, Any]]:
        """Partitioned process-worker kline pulls; each task batches several symbols into one get_kline_serial call."""
        t0 = time.perf_counter()
        if not items:
            return {}, {"partitions": 0, "elapsed_ms": 0.0}
        parts = [items[i:i + max(1, chunk_size)] for i in range(0, len(items), max(1, chunk_size))]
        payloads = [{"items": c, "partition_index": i} for i, c in enumerate(parts)]
        results = self._run_pool(worker_kline_multi, payloads, timeout_s=90.0)
        merged: dict[str, list[dict[str, Any]]] = {}
        errors, worker_ms, pids = [], [], []
        for r in results:
            if isinstance(r, Exception):
                errors.append(type(r).__name__)
                continue
            merged.update(r.get("bars") or {})
            errors.extend(r.get("errors") or [])
            worker_ms.append(r.get("elapsed_ms", 0.0))
            if r.get("worker_pid"):
                pids.append(r.get("worker_pid"))
        for it in items:
            merged.setdefault(str(it["key"]), [])
        stats = {"partitions": len(parts), "workers_used": len(set(pids)) or min(len(parts), self.pool.max_workers if self.pool else 2),
                 "worker_pids": sorted(set(pids)),
                 "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
                 "max_worker_elapsed_ms": round(max(worker_ms) if worker_ms else 0.0, 1), "errors": errors[:10]}
        self._log_call({"tool": "tqsdk.kline_partition_pool", "ok": not errors or bool(merged), **stats})
        return merged, stats

    def desk_history_seed(self, payload: dict[str, Any]) -> dict[str, Any]:
        n_parts = int(payload.get("num_partitions", 4))
        t0 = time.perf_counter()
        plan = self._run_pool(worker_seed_plan, [payload], timeout_s=75.0)[0]
        plan = plan if isinstance(plan, dict) else {}
        cands = plan.get("cands") or []
        main_closes = plan.get("main_closes") or []
        if cands:
            n_parts = max(1, min(n_parts, len(cands)))
        payloads = [{**payload, "partition_index": i, "num_partitions": n_parts,
                     "seed_cands": cands, "seed_main_closes": main_closes} for i in range(n_parts)]
        parts = self._run_pool(worker_desk_seed_partition, payloads, timeout_s=110.0)
        recs, meta = merge_desk_seed_partitions(parts, payload["product"], float(payload.get("annual", 243.0)), payload["as_of_iso"])
        meta["elapsed_ms"] = (time.perf_counter() - t0) * 1000.0
        self._log_call({"tool": "tqsdk.desk_history_seed_partitioned", "ok": bool(recs), "product": payload.get("product"),
                        "records": len(recs), "partitions_ok": meta.get("partitions_ok"), "duration_ms": round(meta["elapsed_ms"], 1)})
        return {"product": payload["product"], "records": recs, "source": "tqsdk_history_seed", **meta}
