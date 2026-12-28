from __future__ import annotations

import math
import os
import re
import time
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Any

import numpy as np
import pandas as pd

from .calendar import MarketCalendar
from .http_client import BROWSER_UA
from .pricing import black76_price, invert_tree_iv
from .util import ROOT, TZ_SHANGHAI, iso_now, parse_ts, to_iso

TQ_DOC_CITATION = "https://doc.shinnytech.com/tqsdk/latest/reference/tqsdk.api.html"
COMMODITY_EXCHANGES = ("SHFE", "INE", "DCE", "CZCE", "GFEX")
REGISTRY_EXCHANGES = ("SHFE", "INE", "DCE", "CZCE", "GFEX", "CFFEX")


from contextlib import contextmanager
import tempfile
from pathlib import Path as _Path



@contextmanager
def tq_deadline(api: Any, seconds: float):
    """Clamp TqSdk internal wait_update deadlines to a short local budget on the owning thread."""
    orig_wait = api.wait_update
    deadline_ts = time.time() + float(seconds)

    def bounded_wait(*args, **kwargs):
        now = time.time()
        if now >= deadline_ts:
            raise TimeoutError(f"TqSdk call exceeded local {seconds:.1f}s deadline")
        dl = kwargs.get("deadline")
        kwargs["deadline"] = min(float(dl), deadline_ts) if dl is not None else deadline_ts
        return orig_wait(*args, **kwargs)

    api.wait_update = bounded_wait
    try:
        yield
    finally:
        api.wait_update = orig_wait


_WORKER_API_CACHE: dict[str, Any] = {}


def _close_worker_api() -> None:
    api = _WORKER_API_CACHE.pop("api", None)
    if api is not None:
        try:
            loop = getattr(api, "_loop", None)
            if loop is None or not loop.is_closed():
                api.close()
        except Exception:
            pass


import atexit as _atexit
_atexit.register(_close_worker_api)


@contextmanager
def worker_api_session():
    """Process-local persistent TqApi session reused across tasks on one pool worker.

    A ProcessPoolExecutor worker handles one task at a time on its main thread, so
    reuse never shares a live TqApi across threads or processes. Sessions close
    cleanly via atexit on worker process exit.
    """
    from tqsdk import TqApi, TqSim
    api = _WORKER_API_CACHE.get("api")
    loop = getattr(api, "_loop", None) if api is not None else None
    if api is None or loop is None or loop.is_closed():
        _close_worker_api()
        api = TqApi(TqSim(), auth=tq_auth(), disable_print=True)
        _WORKER_API_CACHE["api"] = api
        _WORKER_API_CACHE["pid"] = os.getpid()
    try:
        yield api
    except TimeoutError:
        # Local tq_deadline timeout leaves TqSdk loop intact on owning thread.
        raise
    except Exception as exc:
        low = type(exc).__name__.lower()
        if "closed" in low or "broken" in low or "connection" in low:
            _close_worker_api()
        raise


class TqCredentialsMissing(RuntimeError):
    pass


def scrub_secret(text: str) -> str:
    s = str(text)
    for key in ("TQ_AUTH_PASSWORD",):
        val = os.environ.get(key)
        if val:
            s = s.replace(val, "***")
    return s


def tq_auth():
    from tqsdk import TqAuth
    u = os.environ.get("TQ_AUTH_USER", "").strip()
    p = os.environ.get("TQ_AUTH_PASSWORD", "")
    if not u or not p:
        raise TqCredentialsMissing("Set TQ_AUTH_USER and TQ_AUTH_PASSWORD environment variables for TqSdk market data")
    return TqAuth(u, p)


def _num(v: Any) -> float | None:
    try:
        f = float(v)
        return f if math.isfinite(f) else None
    except Exception:
        return None


def _positive(v: Any) -> float | None:
    f = _num(v)
    return f if f is not None and f > 0 else None


def tq_pid(product: str, exch: str) -> str:
    return product.upper() if exch == "CZCE" else product.lower()


def exchange_local(symbol: str) -> tuple[str, str]:
    if "." in symbol:
        ex, loc = symbol.split(".", 1)
        return ex.upper(), loc
    return "", symbol


def parse_tq_option(instrument_id: str, as_of_date: date, info: dict[str, Any] | None = None) -> dict[str, Any] | None:
    ex, loc = exchange_local(instrument_id)
    m = re.match(r"^([A-Za-z]+)(\d{3,4})((?:-?MS)?)[-_]?([CP])[-_]?(\d+(?:\.\d+)?)$", loc, re.I)
    if not m:
        return None
    prod_raw, mon_raw, ms_raw, cp_raw, ks = m.groups()
    prod = prod_raw.upper()
    yyyymm = MarketCalendar._contract_month_yyyymm(mon_raw, as_of_date)
    is_ms = bool(ms_raw)
    side = cp_raw.upper()
    try:
        k = float(ks)
    except Exception:
        if info and info.get("strike_price") is not None:
            k = float(info["strike_price"])
        else:
            return None
    if info and info.get("option_class"):
        side = "C" if str(info["option_class"]).upper().startswith("C") else "P"
    if info and info.get("strike_price") is not None and _positive(info["strike_price"]):
        k = float(info["strike_price"])
    underlying_tq = str((info or {}).get("underlying_symbol") or f"{ex}.{prod_raw}{mon_raw}")
    u_ex, u_loc = exchange_local(underlying_tq)
    um = re.search(r"(\d{3,4})$", u_loc)
    u_yyyymm = MarketCalendar._contract_month_yyyymm(um.group(1), as_of_date) if um else yyyymm
    series_key = f"{prod}{yyyymm[2:]}" + ("MS" if is_ms else "")
    expiry_iso = None
    exp_ts = _num((info or {}).get("expire_datetime"))
    if exp_ts and exp_ts > 0:
        expiry_iso = datetime.fromtimestamp(exp_ts, tz=timezone.utc).astimezone(TZ_SHANGHAI).date().isoformat()
    return {
        "tq_symbol": instrument_id, "product": prod, "exch": ex or "", "month_raw": mon_raw,
        "yyyymm": yyyymm, "series_key": series_key, "series": series_key.lower(), "is_ms": is_ms,
        "option_type": side, "strike": k, "underlying": f"{prod}{u_yyyymm[2:]}",
        "underlying_tq_symbol": underlying_tq, "expiry": expiry_iso,
    }


def quote_exchange_ts_iso(q: Any) -> str | None:
    dt_str = getattr(q, "datetime", None)
    if not dt_str:
        return None
    try:
        dt = datetime.fromisoformat(str(dt_str)[:26])
        return dt.replace(tzinfo=TZ_SHANGHAI).isoformat()
    except Exception:
        return None


def session_window_from_trading_time(tt: dict[str, Any] | None, fallback: dict[str, Any] | None = None) -> dict[str, Any]:
    base = dict(fallback or {})
    base.setdefault("day", [["09:00", "10:15"], ["10:30", "11:30"], ["13:30", "15:00"]])
    base.setdefault("annual_sessions", 243)
    if isinstance(tt, dict):
        day = tt.get("day") or []
        if day:
            base["day"] = [[str(a)[:5], str(b)[:5]] for a, b in day]
        night = tt.get("night") or []
        if night:
            ns, ne = str(night[0][0])[:5], str(night[0][1])[:5]
            eh = int(ne.split(":")[0])
            if eh >= 24:
                ne = f"{eh - 24:02d}:{ne.split(':')[1]}"
            base["night_start"] = ns
            base["night_end"] = ne
        else:
            base["night_start"] = None
            base["night_end"] = None
        base["session_source"] = "tqsdk_quote.trading_time"
    return base


def latest_settlement_trade_date(as_of: datetime, is_trading_day) -> date:
    local = as_of.astimezone(TZ_SHANGHAI)
    d = local.date()
    # Exchange daily settlement is published around 18:30-19:00 Beijing time.
    if local.time() < dtime(19, 0):
        d -= timedelta(days=1)
    while not is_trading_day(d):
        d -= timedelta(days=1)
    return d


_SETTLEMENT_CHUNK = 20


def _settlement_map(api: Any, symbols: list[str], td: date, timeout_s: float = 10.0) -> tuple[dict[str, float], list[str]]:
    """Official settlement lookup; the TqSdk settlement endpoint rejects batches above ~40 symbols."""
    out: dict[str, float] = {}
    errors: list[str] = []
    std = sorted(set(s for s in symbols if not _is_ms_option(s)))
    compact = td.strftime("%Y%m%d")
    for i in range(0, len(std), _SETTLEMENT_CHUNK):
        chunk = std[i:i + _SETTLEMENT_CHUNK]
        try:
            with tq_deadline(api, min(float(timeout_s), 8.0)):
                df = api.query_symbol_settlement(chunk, days=1, start_dt=td)
            for r in df.to_dict("records"):
                if str(r.get("datetime")) == compact:
                    sv = _positive(r.get("settlement"))
                    if sv is not None:
                        out[str(r["symbol"])] = sv
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {scrub_secret(str(exc))[:120]}")
    return out, errors


def worker_warm_session(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Open (or reuse) this worker process's single TqApi session; TqSdk login costs 15-22 s once per process."""
    t0 = time.perf_counter()
    try:
        with worker_api_session():
            return {"ok": True, "worker_pid": os.getpid(), "elapsed_ms": (time.perf_counter() - t0) * 1000.0}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "worker_pid": os.getpid(), "error": f"{type(exc).__name__}: {scrub_secret(str(exc))[:160]}",
                "elapsed_ms": (time.perf_counter() - t0) * 1000.0}


def _quote_record(q: Any) -> dict[str, Any]:
    return {"symbol": str(q.instrument_id), "last": _num(getattr(q, "last_price", None)),
            "bid": _num(getattr(q, "bid_price1", None)), "ask": _num(getattr(q, "ask_price1", None)),
            "volume": _num(getattr(q, "volume", None)), "open_interest": _num(getattr(q, "open_interest", None)),
            "pre_settlement": _num(getattr(q, "pre_settlement", None)),
            "upper_limit": _num(getattr(q, "upper_limit", None)), "lower_limit": _num(getattr(q, "lower_limit", None)),
            "settlement": _num(getattr(q, "settlement", None)),
            "implied_volatility": _num(getattr(q, "implied_volatility", None)),
            "datetime": getattr(q, "datetime", None)}


def worker_chain_discovery(payload: dict[str, Any]) -> dict[str, Any]:
    """Phase 1 worker task: futures list, futures quotes/meta/settlement and session window."""
    t0 = time.perf_counter()
    product = str(payload["product"]).upper()
    exch = str(payload["exch"]).upper()
    as_of_date = parse_ts(payload["as_of_iso"]).astimezone(TZ_SHANGHAI).date()
    td = date.fromisoformat(payload["trade_date"])
    timings: dict[str, float] = {}
    try:
        with worker_api_session() as api:
            t1 = time.perf_counter()
            pid = tq_pid(product, exch)
            with tq_deadline(api, 25.0):
                futs = list(api.query_quotes(ins_class="FUTURE", exchange_id=exch, product_id=pid, expired=False))
            if not futs:
                alt = pid.upper() if pid.islower() else pid.lower()
                with tq_deadline(api, 25.0):
                    futs = list(api.query_quotes(ins_class="FUTURE", exchange_id=exch, product_id=alt, expired=False))
            futs = sorted(set(futs), key=lambda s: _series_sort_key(s, as_of_date))
            if not futs:
                raise RuntimeError(f"TqSdk returned no active futures for {product} on {exch}")
            timings["futures_query_ms"] = (time.perf_counter() - t1) * 1000.0

            t1 = time.perf_counter()
            with tq_deadline(api, 30.0):
                fq_list = api.get_quote_list(futs)
            dl = time.time() + min(4.0, float(payload.get("quote_timeout_s", 15.0)))
            while time.time() < dl and any(not q.datetime for q in fq_list):
                api.wait_update(deadline=time.time() + 1.0)
            with tq_deadline(api, 25.0):
                fmeta_df = api.query_symbol_info(futs)
            fut_meta = [{"instrument_id": str(r["instrument_id"]), "expire_datetime": _num(r.get("expire_datetime")),
                         "volume_multiple": _num(r.get("volume_multiple"))}
                        for r in (fmeta_df.to_dict("records") if len(fmeta_df) else [])]
            timings["futures_quote_ms"] = (time.perf_counter() - t1) * 1000.0

            t1 = time.perf_counter()
            fut_settle, fut_settle_errors = _settlement_map(api, futs, td, timeout_s=10.0)
            timings["futures_settlement_ms"] = (time.perf_counter() - t1) * 1000.0
            tq_tt = None
            try:
                tq_tt = getattr(fq_list[0], "trading_time", None) if fq_list else None
            except Exception:
                tq_tt = None
            if not isinstance(tq_tt, dict):
                tq_tt = None
            return {"ok": True, "product": product, "futs": futs, "fut_quotes": [_quote_record(q) for q in fq_list],
                    "fut_meta": fut_meta, "fut_settle": fut_settle, "fut_settle_errors": fut_settle_errors,
                    "trading_time": tq_tt, "worker_timings_ms": timings,
                    "worker_ms": (time.perf_counter() - t0) * 1000.0, "worker_pid": os.getpid()}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "product": product, "error": f"{type(exc).__name__}: {scrub_secret(str(exc))[:300]}",
                "worker_timings_ms": timings, "worker_ms": (time.perf_counter() - t0) * 1000.0, "worker_pid": os.getpid()}


def worker_chain_options_for_futures(payload: dict[str, Any]) -> dict[str, Any]:
    """Phase 2 worker task: list active option symbols for a partition of futures."""
    t0 = time.perf_counter()
    out: list[str] = []
    errors = 0
    with worker_api_session() as api:
        for f in payload.get("futs", []):
            try:
                with tq_deadline(api, 25.0):
                    out.extend(api.query_options(f, expired=False) or [])
            except Exception:
                errors += 1
                continue
    out = [o for o in dict.fromkeys(out) if not _is_ms_option(o)]
    return {"ok": True, "option_syms": out, "errors": errors,
            "worker_ms": (time.perf_counter() - t0) * 1000.0, "worker_pid": os.getpid()}


def worker_chain_quotes(payload: dict[str, Any]) -> dict[str, Any]:
    """Phase 3 worker task: subscribe a chunk of option quotes and return raw quote records."""
    t0 = time.perf_counter()
    syms = list(payload.get("symbols") or [])
    use_intraday = bool(payload.get("use_intraday", False))
    q_timeout = float(payload.get("quote_timeout_s", 15.0))
    with worker_api_session() as api:
        with tq_deadline(api, 45.0):
            oq_list = list(api.get_quote_list(syms))
        budget = q_timeout if use_intraday else min(3.0, q_timeout)
        dl = time.time() + budget
        target_have = int(len(oq_list) * 0.85)
        while time.time() < dl and sum(1 for q in oq_list if q.datetime) < target_have:
            api.wait_update(deadline=time.time() + 1.0)
        recs = [_quote_record(q) for q in oq_list]
    return {"ok": True, "quotes": recs, "worker_ms": (time.perf_counter() - t0) * 1000.0, "worker_pid": os.getpid()}


def worker_chain_symbol_info(payload: dict[str, Any]) -> dict[str, Any]:
    """Phase 3 worker task: contract metadata (expiry, strike, class, underlying, multiplier) for a chunk."""
    t0 = time.perf_counter()
    syms = list(payload.get("symbols") or [])
    with worker_api_session() as api:
        with tq_deadline(api, 40.0):
            df = api.query_symbol_info(syms)
        recs = [{"instrument_id": str(r["instrument_id"]), "option_class": r.get("option_class"),
                 "strike_price": _num(r.get("strike_price")), "underlying_symbol": r.get("underlying_symbol"),
                 "expire_datetime": _num(r.get("expire_datetime")), "volume_multiple": _num(r.get("volume_multiple"))}
                for r in df.to_dict("records")]
    return {"ok": True, "meta": recs, "worker_ms": (time.perf_counter() - t0) * 1000.0, "worker_pid": os.getpid()}


def worker_chain_settlement(payload: dict[str, Any]) -> dict[str, Any]:
    """Phase 3 worker task: official settlement for a symbol chunk."""
    t0 = time.perf_counter()
    syms = list(payload.get("symbols") or [])
    td = date.fromisoformat(payload["trade_date"])
    with worker_api_session() as api:
        settle, errors = _settlement_map(api, syms, td, timeout_s=float(payload.get("timeout_s", 10.0)))
    return {"ok": True, "settle": settle, "errors": errors, "worker_ms": (time.perf_counter() - t0) * 1000.0,
            "worker_pid": os.getpid()}


def worker_chain_greeks(payload: dict[str, Any]) -> dict[str, Any]:
    """Phase 3 worker task: TqSdk reference deltas for a sample chunk."""
    t0 = time.perf_counter()
    syms = list(payload.get("symbols") or [])
    deltas: dict[str, float] = {}
    errors: list[str] = []
    with worker_api_session() as api:
        try:
            with tq_deadline(api, 30.0):
                gdf = api.query_option_greeks(syms, r=0.02)
            for r in gdf.to_dict("records"):
                dv = _num(r.get("delta"))
                if dv is not None:
                    deltas[str(r["instrument_id"])] = dv
        except Exception as exc:  # noqa: BLE001
            errors.append(f"tq_greeks_ref: {type(exc).__name__}: {scrub_secret(str(exc))[:100]}")
    return {"ok": True, "deltas": deltas, "errors": errors, "worker_ms": (time.perf_counter() - t0) * 1000.0,
            "worker_pid": os.getpid()}


def select_tq_greeks_sample(option_syms: list[str], cap: int = 400) -> list[str]:
    """Representative ATM-band greek sample per series parsed from option symbol names."""
    by_series: dict[str, dict[str, list[tuple[float, str]]]] = {}
    for sym in option_syms:
        if _is_ms_option(sym):
            continue
        loc = exchange_local(str(sym))[1]
        m = re.match(r"^([A-Za-z]+)(\d{3,4})(?:-?MS)?", loc)
        k_info = _opt_strike_and_side(str(sym))
        if not m or k_info[0] is None or k_info[1] is None:
            continue
        key = f"{m.group(1).upper()}{m.group(2)[-4:]}"
        side = "C" if k_info[1] else "P"
        by_series.setdefault(key, {"C": [], "P": []})[side].append((k_info[0], str(sym)))
    out: list[str] = []
    for key in sorted(by_series):
        side_map = by_series[key]
        all_k = sorted(k for side in ("C", "P") for k, _ in side_map[side])
        if not all_k:
            continue
        centre = all_k[len(all_k) // 2]
        for side in ("C", "P"):
            arr = sorted(side_map[side], key=lambda x: abs(x[0] - centre))
            out.extend(s for _, s in arr[:8])
    return list(dict.fromkeys(out))[:cap]


def assemble_chain_rows(product: str, exch: str, as_of_date: date, td: date, use_intraday: bool,
                        fut_block: dict[str, Any], quote_records: list[dict[str, Any]],
                        meta_records: list[dict[str, Any]], settle_map: dict[str, float],
                        settle_errors: list[str], tq_delta_map: dict[str, float],
                        fallback_cfg: dict[str, Any], timings: dict[str, float],
                        worker_ms: float | None = None) -> dict[str, Any]:
    """Driver-side assembly: the single place raw TqSdk records become chain rows and metadata."""
    fq_by_sym = {str(q["symbol"]): q for q in fut_block.get("fut_quotes", [])}
    fmeta = {str(m["instrument_id"]): m for m in fut_block.get("fut_meta", [])}
    fut_settle_map = fut_block.get("fut_settle") or {}
    ometa = {str(m["instrument_id"]): m for m in meta_records}
    settle_errors_all = list(fut_block.get("fut_settle_errors") or []) + list(settle_errors)

    fut_rows: list[dict[str, Any]] = []
    fut_by_tq: dict[str, dict[str, Any]] = {}
    for tq_sym, fq in fq_by_sym.items():
        loc = exchange_local(tq_sym)[1]
        mm = re.search(r"(\d{3,4})$", loc)
        if not mm:
            continue
        yyyymm = MarketCalendar._contract_month_yyyymm(mm.group(1), as_of_date)
        f_settle = fut_settle_map.get(tq_sym)
        s_flag = f_settle is not None
        f_last = _num(fq.get("last"))
        f_val = f_settle if s_flag else f_last
        fm = fmeta.get(tq_sym) or {}
        row_f = {
            "tq_symbol": tq_sym, "symbol": f"{product}{yyyymm[2:]}", "yyyymm": yyyymm,
            "settle": f_val, "last_price": f_last, "settlement_flag": s_flag,
            "price_basis": "settle" if s_flag else "last_as_settlement",
            "bid": _num(fq.get("bid")), "ask": _num(fq.get("ask")),
            "volume": _num(fq.get("volume")), "open_interest": _num(fq.get("open_interest")),
            "pre_settlement": _num(fq.get("pre_settlement")),
            "expire_datetime": _num(fm.get("expire_datetime")),
            "quote_ts": (fq.get("datetime") or f"{td.isoformat()}T15:00:00+08:00"),
            "volume_multiple": _num(fm.get("volume_multiple")),
        }
        fut_rows.append(row_f)
        fut_by_tq[tq_sym] = row_f

    rows: list[dict[str, Any]] = []
    rejects: list[dict[str, Any]] = []
    n_set_flag = 0
    max_qts: str | None = None
    for qrec in quote_records:
        tq_sym = str(qrec["symbol"])
        md = ometa.get(tq_sym)
        if not md:
            rejects.append({"symbol": tq_sym, "reason_code": "TQ_MASTER_METADATA_MISSING"})
            continue
        p = parse_tq_option(tq_sym, as_of_date, md)
        if p is None:
            rejects.append({"symbol": tq_sym, "reason_code": "TQ_OPTION_CODE_UNPARSED"})
            continue
        if not p["expiry"]:
            rejects.append({"symbol": tq_sym, "reason_code": "TQ_EXPIRY_MISSING"})
            continue
        s_off = settle_map.get(tq_sym)
        q_settle = _positive(qrec.get("settlement"))
        s_val = s_off if s_off is not None else (q_settle if (use_intraday and q_settle is not None) else None)
        s_flag = s_val is not None
        if s_flag:
            n_set_flag += 1
        last = _num(qrec.get("last"))
        bid, ask = _num(qrec.get("bid")), _num(qrec.get("ask"))
        price_used = s_val if s_flag else last
        opt_qts = None
        dt_str = qrec.get("datetime")
        if dt_str:
            try:
                dt = datetime.fromisoformat(str(dt_str)[:26])
                opt_qts = dt.replace(tzinfo=TZ_SHANGHAI).isoformat()
            except Exception:
                opt_qts = None
        if opt_qts and (max_qts is None or opt_qts > max_qts):
            max_qts = opt_qts
        uf = fut_by_tq.get(p["underlying_tq_symbol"])
        u_price = (uf or {}).get("settle")
        u_s_flag = bool((uf or {}).get("settlement_flag"))
        u_qts = (uf or {}).get("quote_ts")
        if u_price is None:
            u_price = _num(qrec.get("underlying_price"))
        upper_lim, lower_lim = _positive(qrec.get("upper_limit")), _positive(qrec.get("lower_limit"))
        rows.append({
            "symbol": tq_sym, "tq_symbol": tq_sym, "series": p["series"], "series_key": p["series_key"],
            "product": product, "option_type": p["option_type"], "strike": p["strike"],
            "underlying": p["underlying"], "underlying_tq_symbol": p["underlying_tq_symbol"],
            "expiry": p["expiry"], "expiry_master_source": "tqsdk_expire_datetime",
            "tq_expire_datetime": _num(md.get("expire_datetime")),
            "settle": price_used, "official_settle": s_off, "settlement_flag": s_flag,
            "price_basis": "settle" if s_flag else "last_as_settlement",
            "bid": bid, "ask": ask, "last": last, "volume": _num(qrec.get("volume")),
            "open_interest": _num(qrec.get("open_interest")), "upper_limit": upper_lim, "lower_limit": lower_lim,
            "pre_settlement": _num(qrec.get("pre_settlement")), "delta": tq_delta_map.get(tq_sym),
            "delta_source": ("tqsdk_query_option_greeks" if tq_sym in tq_delta_map else None),
            "iv_official": _num(qrec.get("implied_volatility")),
            "iv_ours": None,
            "underlying_price": u_price, "underlying_settlement_flag": u_s_flag,
            "underlying_bid": (uf or {}).get("bid"), "underlying_ask": (uf or {}).get("ask"),
            "underlying_quote_ts": u_qts,
            "quote_ts": (f"{td.isoformat()}T15:00:00+08:00" if (s_flag and not use_intraday) else (opt_qts or f"{td.isoformat()}T15:00:00+08:00")),
            "last_exchange_quote_ts": opt_qts, "exchange": exch,
            "source": "tqsdk", "source_url": TQ_DOC_CITATION,
            "volume_multiple": _num(md.get("volume_multiple")),
        })

    session_window = session_window_from_trading_time(fut_block.get("trading_time"), fallback_cfg)
    majority_settle = n_set_flag >= max(1, int(0.5 * len(rows))) if rows else False
    if use_intraday:
        meta_basis = "last_as_settlement"
        pub_at = max_qts or to_iso(parse_ts(f"{as_of_date.isoformat()}T15:00:00+08:00"))
    else:
        meta_basis = "settle" if majority_settle else "last_as_settlement"
        pub_at = f"{td.isoformat()}T19:00:00+08:00" if majority_settle else (max_qts or f"{td.isoformat()}T19:00:00+08:00")

    meta = {
        "source": "tqsdk", "vendor": "TqSdk", "tq_version": _tq_version(),
        "trade_date": td.isoformat(), "price_basis": meta_basis, "published_at": pub_at,
        "captured_at": iso_now(), "source_url": TQ_DOC_CITATION, "exchange": exch,
        "mode": "tqsdk_live" if use_intraday else "tqsdk_eod",
        "session_window": session_window, "session_source": "tqsdk_quote.trading_time",
        "settlement_flag_count": n_set_flag, "option_symbol_count": len(rows),
        "fut_contracts": fut_rows, "settlement_errors": settle_errors_all[:10],
        "note": ("Missing official settlement uses last price as settlement (settlement_flag=False); "
                 "official impliedVolatility absent from TqSdk payload so iv_ours computed by LR inversion"),
    }
    return {"ok": True, "product": product, "rows": rows, "meta": meta, "pre_rejects": rejects,
            "fut_rows": fut_rows, "worker_timings_ms": timings,
            "worker_ms": float(worker_ms if worker_ms is not None else sum(timings.values())),
            "attempts": [{"source": "tqsdk", "ok": True, "settlement_flag_fraction": (n_set_flag / len(rows)) if rows else 0.0}]}


def _tq_version() -> str:
    try:
        import tqsdk
        return tqsdk.__version__
    except Exception:
        return "unknown"


def worker_fetch_chain(payload: dict[str, Any]) -> dict[str, Any]:
    """Single-worker chain fetch kept for direct callers; SourceRouter fans the same phases across the pool."""
    t_start = time.perf_counter()
    product = str(payload["product"]).upper()
    exch = str(payload["exch"]).upper()
    as_of_date = parse_ts(payload["as_of_iso"]).astimezone(TZ_SHANGHAI).date()
    td = date.fromisoformat(payload["trade_date"])
    use_intraday = bool(payload.get("use_intraday", False))
    fallback_cfg = payload.get("session_fallback") or {}
    timings: dict[str, float] = {}
    try:
        t0 = time.perf_counter()
        fut_block = worker_chain_discovery(payload)
        timings["discovery_ms"] = (time.perf_counter() - t0) * 1000.0
        if not fut_block.get("ok"):
            raise RuntimeError(fut_block.get("error") or "TqSdk futures discovery failed")
        t0 = time.perf_counter()
        option_syms = worker_chain_options_for_futures({"futs": fut_block["futs"]})["option_syms"]
        timings["option_discovery_ms"] = (time.perf_counter() - t0) * 1000.0
        t0 = time.perf_counter()
        quote_records = worker_chain_quotes({"symbols": option_syms, "use_intraday": use_intraday,
                                             "quote_timeout_s": payload.get("quote_timeout_s", 15.0)})["quotes"]
        timings["option_quote_ms"] = (time.perf_counter() - t0) * 1000.0
        t0 = time.perf_counter()
        meta_records: list[dict[str, Any]] = []
        for i in range(0, len(option_syms), 1000):
            meta_records.extend(worker_chain_symbol_info({"symbols": option_syms[i:i + 1000]})["meta"])
        timings["option_meta_ms"] = (time.perf_counter() - t0) * 1000.0
        t0 = time.perf_counter()
        settle_map: dict[str, float] = {}
        settle_errors: list[str] = []
        for i in range(0, len(option_syms), _SETTLEMENT_CHUNK):
            r = worker_chain_settlement({"symbols": option_syms[i:i + _SETTLEMENT_CHUNK], "trade_date": td.isoformat()})
            settle_map.update(r.get("settle") or {})
            settle_errors.extend(r.get("errors") or [])
        timings["settlement_query_ms"] = (time.perf_counter() - t0) * 1000.0
        t0 = time.perf_counter()
        tq_delta_map: dict[str, float] = {}
        if payload.get("include_tq_greeks", True):
            sample = select_tq_greeks_sample(option_syms)
            if sample:
                gr = worker_chain_greeks({"symbols": sample})
                tq_delta_map = gr.get("deltas") or {}
                settle_errors.extend(gr.get("errors") or [])
        timings["tq_greeks_ref_ms"] = (time.perf_counter() - t0) * 1000.0
        return assemble_chain_rows(product, exch, as_of_date, td, use_intraday, fut_block, quote_records,
                                   meta_records, settle_map, settle_errors, tq_delta_map, fallback_cfg, timings,
                                   worker_ms=(time.perf_counter() - t_start) * 1000.0)
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "product": product, "error": f"{type(exc).__name__}: {scrub_secret(str(exc))[:300]}",
                "worker_ms": (time.perf_counter() - t_start) * 1000.0,
                "attempts": [{"source": "tqsdk", "ok": False, "reason": f"{type(exc).__name__}: {scrub_secret(str(exc))[:200]}"}]}


def _is_ms_option(symbol: str) -> bool:
    """Combined (spread) option contracts, SHFE/INE '-MS-' and CZCE 'MSC/MSP' forms."""
    up = str(symbol).upper()
    return "-MS-" in up or bool(re.search(r"\d{3,4}MS[-_]?[CP]", up))


def _series_sort_key(tq_sym: str, as_of_date: date) -> tuple[int, str]:
    loc = exchange_local(tq_sym)[1]
    mm = re.search(r"(\d{3,4})$", loc)
    return (int(MarketCalendar._contract_month_yyyymm(mm.group(1), as_of_date)) if mm else 999999, loc)


def worker_kline_partition(payload: dict[str, Any]) -> dict[str, Any]:
    """Process-worker task: pull a partition of daily klines from TqSdk."""
    from tqsdk import TqApi, TqSim
    t0 = time.perf_counter()
    items = payload.get("items", [])
    out: dict[str, list[dict[str, Any]]] = {}
    errors: list[dict[str, Any]] = []
    with worker_api_session() as api:
        for item in items:
            key = str(item["key"])
            tq_sym = str(item["tq_symbol"])
            n = int(item.get("data_length", 121))
            max_date = item.get("max_date")
            exclude_last = bool(item.get("exclude_last_bar", False))
            item_deadline = float(item.get("deadline_s", 30.0))
            try:
                with tq_deadline(api, item_deadline):
                    df = api.get_kline_serial(tq_sym, int(item.get("duration_seconds", 86400)), data_length=n)
                recs = df.to_dict("records")
                if exclude_last and len(recs) > 1:
                    recs = recs[:-1]
                rows = []
                for r in recs:
                    dts = _num(r.get("datetime"))
                    close = _num(r.get("close"))
                    if dts is None or dts <= 0 or close is None:
                        continue
                    bdate = datetime.fromtimestamp(dts / 1e9, tz=timezone.utc).astimezone(TZ_SHANGHAI).date().isoformat()
                    if max_date and bdate > max_date:
                        continue
                    rows.append({
                        "date": bdate, "symbol": key, "tq_symbol": tq_sym, "datetime_ns": int(dts),
                        "open": _num(r.get("open")), "high": _num(r.get("high")), "low": _num(r.get("low")),
                        "close": close, "settle": close, "settlement_flag": False, "price_basis": "last_as_settlement",
                        "volume": _num(r.get("volume")), "open_interest": _num(r.get("close_oi")),
                        "open_oi": _num(r.get("open_oi")), "source": "tqsdk_kline",
                    })
                out[key] = rows
            except Exception as exc:  # noqa: BLE001
                errors.append({"key": key, "error": f"{type(exc).__name__}: {scrub_secret(str(exc))[:120]}"})
                out.setdefault(key, [])
    return {"partition_index": int(payload.get("partition_index", 0)), "bars": out, "errors": errors,
            "elapsed_ms": (time.perf_counter() - t0) * 1000.0}


def worker_kline_multi(payload: dict[str, Any]) -> dict[str, Any]:
    """Process-worker task: pull daily klines for many TqSdk symbols in one get_kline_serial call."""
    t0 = time.perf_counter()
    items = list(payload.get("items") or [])
    out: dict[str, list[dict[str, Any]]] = {}
    errors: list[dict[str, Any]] = []
    groups: dict[tuple[int, int], list[dict[str, Any]]] = {}
    for item in items:
        groups.setdefault((int(item.get("duration_seconds", 86400)), int(item.get("data_length", 121))), []).append(item)
    with worker_api_session() as api:
        for (duration, n), grp in groups.items():
            syms = [str(it["tq_symbol"]) for it in grp]
            try:
                with tq_deadline(api, 35.0):
                    df = api.get_kline_serial(syms, duration, data_length=n)
                recs = df.to_dict("records") if df is not None and len(df) else []
            except Exception as exc:  # noqa: BLE001
                errors.append({"keys": [str(it["key"]) for it in grp], "error": f"{type(exc).__name__}: {scrub_secret(str(exc))[:120]}"})
                for it in grp:
                    out.setdefault(str(it["key"]), [])
                continue
            for idx, it in enumerate(grp):
                key = str(it["key"])
                max_date = it.get("max_date")
                exclude_last = bool(it.get("exclude_last_bar", False))
                suffix = "" if idx == 0 else str(idx)
                rows = []
                source_recs = recs[:-1] if (exclude_last and len(recs) > 1) else recs
                for r in source_recs:
                    dts = _num(r.get("datetime"))
                    close = _num(r.get(f"close{suffix}"))
                    if dts is None or dts <= 0 or close is None:
                        continue
                    bdate = datetime.fromtimestamp(dts / 1e9, tz=timezone.utc).astimezone(TZ_SHANGHAI).date().isoformat()
                    if max_date and bdate > max_date:
                        continue
                    rows.append({
                        "date": bdate, "symbol": key, "tq_symbol": syms[idx], "datetime_ns": int(dts),
                        "open": _num(r.get(f"open{suffix}")), "high": _num(r.get(f"high{suffix}")),
                        "low": _num(r.get(f"low{suffix}")), "close": close, "settle": close,
                        "settlement_flag": False, "price_basis": "last_as_settlement",
                        "volume": _num(r.get(f"volume{suffix}")), "open_interest": _num(r.get(f"close_oi{suffix}")),
                        "open_oi": _num(r.get(f"open_oi{suffix}")), "source": "tqsdk_kline",
                    })
                out[key] = rows
    return {"partition_index": int(payload.get("partition_index", 0)), "bars": out, "errors": errors,
            "elapsed_ms": (time.perf_counter() - t0) * 1000.0, "worker_pid": os.getpid()}


def worker_tq_calendar(payload: dict[str, Any]) -> dict[str, Any]:
    from tqsdk import TqApi, TqSim
    t0 = time.perf_counter()
    start_d = date.fromisoformat(payload["start_date"])
    end_d = date.fromisoformat(payload["end_date"])
    with worker_api_session() as api:
        with tq_deadline(api, 20.0):
            df = api.get_trading_calendar(start_dt=start_d, end_dt=end_d)
        rows = [{"date": r["date"].date().isoformat(), "trading": bool(r["trading"])} for _, r in df.iterrows()]
    return {"source": "tqsdk.get_trading_calendar", "fetched_at": iso_now(),
            "start_date": start_d.isoformat(), "end_date": end_d.isoformat(), "rows": rows,
            "elapsed_ms": (time.perf_counter() - t0) * 1000.0}


def worker_registry_exchange(payload: dict[str, Any]) -> dict[str, Any]:
    from tqsdk import TqApi, TqSim
    t0 = time.perf_counter()
    exch = payload["exchange"]
    with worker_api_session() as api:
        with tq_deadline(api, 10.0):
            futs = list(api.query_quotes(ins_class="FUTURE", exchange_id=exch, expired=False) or [])
        with tq_deadline(api, 10.0):
            info = api.query_symbol_info(futs)
        prods: dict[str, dict[str, Any]] = {}
        for r in info.to_dict("records"):
            pid_raw = str(r.get("product_id") or "").strip()
            if not pid_raw or exch == "KQD":
                continue
            code = pid_raw.upper()
            if code not in prods:
                prods[code] = {"symbol": code, "tq_product_id": pid_raw, "exchange": exch,
                               "instrument_name_sample": r.get("instrument_name"),
                               "price_tick": _num(r.get("price_tick")), "volume_multiple": _num(r.get("volume_multiple")),
                               "trading_time_day": r.get("trading_time_day"), "trading_time_night": r.get("trading_time_night")}
    return {"exchange": exch, "products": [prods[k] for k in sorted(prods)], "contract_count": len(futs),
            "elapsed_ms": (time.perf_counter() - t0) * 1000.0}


def _opt_strike_and_side(sym: str) -> tuple[float | None, bool | None]:
    m = re.search(r"([CP])-?(\d+(?:\.\d+)?)$", str(sym).upper())
    if not m:
        return None, None
    return float(m.group(2)), m.group(1) == "C"


def _worker_select_seed_series(api, product: str, exch: str, max_expired: int = 6, max_active: int = 3) -> list[dict[str, Any]]:
    pid = product.upper() if exch == "CZCE" else product.lower()
    fut_re = re.compile(rf"^{re.escape(exch)}\.[A-Za-z]{{1,4}}\d{{3,4}}$")
    with tq_deadline(api, 10.0):
        active = [x for x in sorted(api.query_quotes(ins_class="FUTURE", exchange_id=exch, product_id=pid, expired=False) or []) if fut_re.match(str(x))]
    with tq_deadline(api, 10.0):
        expired_all = [x for x in sorted(api.query_quotes(ins_class="FUTURE", exchange_id=exch, product_id=pid, expired=True) or [], reverse=True)
                   if fut_re.match(str(x)) and x not in active]
    cands = [{"fut": f, "is_expired": False, "series_key": f.split(".")[1].upper()} for f in active[:max_active]]
    cands += [{"fut": f, "is_expired": True, "series_key": f.split(".")[1].upper()} for f in expired_all[:max_expired]]
    seen, out = set(), []
    for c in cands:
        if c["series_key"] not in seen:
            seen.add(c["series_key"])
            out.append(c)
    return out


def worker_seed_plan(payload: dict[str, Any]) -> dict[str, Any]:
    """One worker task: candidate seed series and main continuous closes shared by every seed partition."""
    t0 = time.perf_counter()
    product = payload["product"]
    exch = payload["exch"]
    max_date = payload["max_date"]
    main_tq = payload.get("main_tq_symbol") or f"KQ.m@{exch}.{product.upper() if exch == 'CZCE' else product.lower()}"
    data_len = int(payload.get("data_length", 100))
    main_closes: list[list[Any]] = []
    errors: list[str] = []
    cands: list[dict[str, Any]] = []
    try:
        with worker_api_session() as api:
            cands = _worker_select_seed_series(api, product, exch)
            df_main = None
            for attempt_m in range(2):
                try:
                    with tq_deadline(api, 30.0):
                        df_main = api.get_kline_serial(main_tq, 86400, data_length=data_len + 30)
                    break
                except Exception as em:  # noqa: BLE001
                    errors.append(f"main_kline_attempt_{attempt_m + 1}: {type(em).__name__}: {scrub_secret(str(em))[:100]}")
            for r0 in (df_main.to_dict("records") if df_main is not None else []):
                dts = _num(r0.get("datetime"))
                c = _num(r0.get("close"))
                if dts is None or c is None or c <= 0:
                    continue
                bdate = datetime.fromtimestamp(dts / 1e9, tz=timezone.utc).astimezone(TZ_SHANGHAI).date()
                if bdate.isoformat() <= max_date:
                    main_closes.append([bdate.isoformat(), float(c)])
            main_closes.sort(key=lambda x: x[0])
    except Exception as exc:  # noqa: BLE001
        errors.append(f"seed_plan: {type(exc).__name__}: {scrub_secret(str(exc))[:120]}")
    return {"ok": bool(cands), "cands": cands, "main_closes": main_closes, "errors": errors,
            "elapsed_ms": (time.perf_counter() - t0) * 1000.0, "worker_pid": os.getpid()}


def worker_desk_seed_partition(payload: dict[str, Any]) -> dict[str, Any]:
    """Partition of TqSdk historical option series for own-history seed (process worker, own TqApi session)."""
    from tqsdk import TqApi, TqSim
    from scipy.special import ndtr
    t0 = time.perf_counter()
    product = payload["product"]
    exch = payload["exch"]
    as_of_dt = parse_ts(payload["as_of_iso"])
    as_of_iso = payload["as_of_iso"]
    max_date = payload["max_date"]
    annual = float(payload.get("annual", 243.0))
    n_parts = int(payload.get("num_partitions", 4))
    part_idx = int(payload.get("partition_index", 0))
    data_len = int(payload.get("data_length", 200))
    trading_flags = {x["date"]: bool(x["trading"]) for x in payload.get("trading_rows", [])}

    def tdays(a: date, b: date) -> int:
        if b <= a:
            return 0
        n, cur = 0, a + timedelta(days=1)
        while cur <= b:
            if trading_flags.get(cur.isoformat(), cur.weekday() < 5):
                n += 1
            cur += timedelta(days=1)
        return n

    pid = product.upper() if exch == "CZCE" else product.lower()
    main_tq = payload.get("main_tq_symbol") or f"KQ.m@{exch}.{pid}"
    budgets = {"tree_steps": int(payload.get("tree_steps", 201)), "vol_min": 0.01, "vol_max": 3.0,
               "newton_max_iter": 12, "newton_tol": 1e-6}
    r_rate = 0.02
    obs: list[dict[str, Any]] = []
    main_closes: list[list[Any]] = []
    series_done = 0

    with worker_api_session() as api:
        seed_errors = []
        if payload.get("seed_cands") is not None:
            # Driver-side seed plan already listed candidate series and main closes once for every partition.
            all_cands = list(payload.get("seed_cands") or [])
            main_closes = list(payload.get("seed_main_closes") or [])
        else:
            all_cands = _worker_select_seed_series(api, product, exch)
            df_main = None
            for attempt_m in range(2):
                try:
                    with tq_deadline(api, 30.0):
                        df_main = api.get_kline_serial(main_tq, 86400, data_length=data_len + 30)
                    break
                except Exception as em:
                    seed_errors.append(f"main_kline_attempt_{attempt_m + 1}: {type(em).__name__}: {scrub_secret(str(em))[:100]}")
            for r0 in (df_main.to_dict("records") if df_main is not None else []):
                dts = _num(r0.get("datetime"))
                c = _num(r0.get("close"))
                if dts is None or c is None or c <= 0:
                    continue
                bdate = datetime.fromtimestamp(dts / 1e9, tz=timezone.utc).astimezone(TZ_SHANGHAI).date()
                if bdate.isoformat() <= max_date:
                    main_closes.append([bdate.isoformat(), float(c)])
            main_closes.sort(key=lambda x: x[0])
        my_cands = all_cands[part_idx::n_parts]

        for c in my_cands:
            fut = c["fut"]
            try:
                with tq_deadline(api, 20.0):
                    opts = list(api.query_options(fut, expired=bool(c["is_expired"])) or [])
                if not opts:
                    with tq_deadline(api, 20.0):
                        opts = list(api.query_options(fut, expired=not bool(c["is_expired"])) or [])
            except Exception as eo:
                seed_errors.append(f"query_options_{fut}: {type(eo).__name__}: {scrub_secret(str(eo))[:100]}")
                continue
            opts = sorted({o for o in opts if not _is_ms_option(o) and _opt_strike_and_side(o)[0] is not None},
                          key=lambda o: (_opt_strike_and_side(o)[0], o))
            if len(opts) < 5:
                continue
            n_pick = min(10, len(opts))
            pick_idx = sorted({int(round(x)) for x in np.linspace(0, len(opts) - 1, n_pick)})
            sel_opts = [opts[i] for i in pick_idx]
            try:
                with tq_deadline(api, 20.0):
                    info_obj = api.query_symbol_info(sel_opts[:1])
                info_list = info_obj.to_dict("records") if hasattr(info_obj, "to_dict") else list(info_obj or [])
                exp_epoch = info_list[0].get("expire_datetime") if info_list else None
                exp_d = datetime.fromtimestamp(float(exp_epoch), tz=TZ_SHANGHAI).date() if exp_epoch else None
            except Exception:
                exp_d = None
            if exp_d is None or exp_d < (as_of_dt.date() - timedelta(days=200)):
                continue
            try:
                with tq_deadline(api, 20.0):
                    df = api.get_kline_serial([fut] + sel_opts, 86400, data_length=data_len)
            except Exception as ek:
                seed_errors.append(f"series_kline_{fut}: {type(ek).__name__}: {scrub_secret(str(ek))[:100]}")
                continue
            meta_opt = [_opt_strike_and_side(s0) for s0 in sel_opts]  # [(strike, is_call)] aligned with close{i}, i=1..N
            rows_map: dict[date, tuple[int, float, list[tuple[float, float, bool]]]] = {}
            for r0 in df.to_dict("records"):
                dts = _num(r0.get("datetime"))
                fc = _num(r0.get("close"))
                if dts is None or fc is None or fc <= 0:
                    continue
                bdate = datetime.fromtimestamp(dts / 1e9, tz=timezone.utc).astimezone(TZ_SHANGHAI).date()
                if bdate.isoformat() > max_date or exp_d <= bdate:
                    continue
                b_iso = bdate.isoformat() + "T15:00:00+08:00"
                if parse_ts(b_iso) >= as_of_dt:
                    continue
                vals = []
                for i, (ks, side_c) in enumerate(meta_opt, start=1):
                    cv = _num(r0.get(f"close{i}"))
                    if cv is not None and cv > 0 and ks is not None and 0.65 * fc <= ks <= 1.35 * fc:
                        vals.append((ks, float(cv), bool(side_c)))
                if vals:
                    rows_map[bdate] = (int(dts), float(fc), vals)

            for bdate in sorted(rows_map):
                t_sess = max(tdays(bdate, exp_d), 1) / annual
                target_sess = max(tdays(bdate, bdate + timedelta(days=30)), 1) / annual
                dts, F_u, triples = rows_map[bdate]
                # Separate call and put quotes cleanly per strike: pair near-ATM strike C and P from same series.
                by_k_side: dict[float, dict[bool, float]] = {}
                for k, v, sc in triples:
                    by_k_side.setdefault(k, {})[sc] = v
                Ks, Ps, Cs = [], [], []
                for k in sorted(by_k_side):
                    # For each strike use call price above F_u and put price below F_u to avoid ITM parity noise;
                    # include both sides available so inversion stays well-posed.
                    for side_c, pr in by_k_side[k].items():
                        Ks.append(k); Ps.append(pr); Cs.append(side_c)
                if len(Ks) < 5:
                    continue
                K_arr, P_arr, C_arr = np.array(Ks), np.array(Ps), np.array(Cs)
                try:
                    iv_arr, _, _ = invert_tree_iv(P_arr, F_u, K_arr, t_sess, r_rate, C_arr, "american", budgets)
                except Exception:
                    continue
                ok = np.isfinite(iv_arr) & (iv_arr > 0.01) & (iv_arr < 3.0)
                if int(np.sum(ok)) < 4:
                    continue
                Kv, ivv = K_arr[ok], iv_arr[ok]
                near = np.abs(Kv / F_u - 1.0) <= 0.03
                iv30 = float(np.median(ivv[near])) if int(np.sum(near)) >= 2 else float(np.median(ivv))
                sq = np.sqrt(max(t_sess, 1e-6)) * ivv
                d1 = (np.log(F_u / Kv) + 0.5 * ivv * ivv * t_sess) / np.maximum(sq, 1e-8)
                dc = ndtr(d1)
                dp = dc - 1.0
                ic = float(np.interp(0.25, np.sort(dc), ivv[np.argsort(dc)]))
                ip = float(np.interp(-0.25, np.sort(dp), ivv[np.argsort(dp)]))
                rr25_seed = float((ic - ip) * 100.0)
                obs.append({"tq_bar_date": bdate.isoformat(), "as_of": bdate.isoformat() + "T15:00:00+08:00",
                            "series_used": c["series_key"], "expiry": exp_d.isoformat(), "t_sess": t_sess,
                            "target_diff": abs(t_sess - target_sess), "iv_30": iv30, "rr25": rr25_seed,
                            "n_strikes_iv": int(len(Kv)), "tq_datetime_ns": dts,
                            "F_u": F_u, "price_basis": "tqsdk_daily_close"})
            series_done += 1
    return {"partition_index": part_idx, "obs": obs, "main_closes": main_closes, "series_done": series_done,
            "errors": seed_errors[:8],
            "worker_pid": __import__("os").getpid(), "elapsed_ms": (time.perf_counter() - t0) * 1000.0}


def merge_desk_seed_partitions(parts: list[dict[str, Any]], product: str, annual: float, as_of_iso: str) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Driver-side merge of partitioned seed worker outputs into one record per past TqSdk trading day."""
    as_of_dt = parse_ts(as_of_iso)
    main_closes: list[list[Any]] = []
    for p in parts:
        if not isinstance(p, dict) or p.get("error"):
            continue
        if len(p.get("main_closes") or []) > len(main_closes):
            main_closes = p["main_closes"]
    main_map = {d: c for d, c in main_closes}
    main_dates = sorted(main_map.keys())
    rv_window = max(2, int(round(30.0 * annual / 365.0)))
    best_by_date: dict[str, dict[str, Any]] = {}
    pids = set()
    n_parts_ok = 0
    part_errors: list[str] = []
    for p in parts:
        if isinstance(p, Exception):
            part_errors.append(f"{type(p).__name__}: {scrub_secret(str(p))[:140]}")
            continue
        if not isinstance(p, dict) or "obs" not in p:
            if isinstance(p, dict) and p.get("error"):
                part_errors.append(str(p["error"])[:140])
            continue
        for we in (p.get("errors") or [])[:3]:
            part_errors.append(str(we)[:140])
        n_parts_ok += 1
        pids.add(p.get("worker_pid"))
        for o in p.get("obs") or []:
            b_iso = o["as_of"]
            if parse_ts(b_iso) >= as_of_dt:
                continue
            cur = best_by_date.get(o["tq_bar_date"])
            if cur is None or (o["target_diff"], o["series_used"]) < (cur["target_diff"], cur["series_used"]):
                best_by_date[o["tq_bar_date"]] = o
    out_records = []
    for bdate in sorted(best_by_date):
        o = best_by_date[bdate]
        closes = [main_map[d] for d in main_dates if d <= bdate]
        closes = closes[-(rv_window + 1):]
        if len(closes) < rv_window // 2 + 2:
            continue
        rets = np.diff(np.log(np.asarray(closes, dtype=float)))
        rv30 = float(np.std(rets, ddof=1) * math.sqrt(annual)) if len(rets) > 1 else None
        vrp30 = (o["iv_30"] / rv30 - 1.0) if rv30 and rv30 > 0 else None
        out_records.append({
            "product": product, "as_of": o["as_of"], "iv_30": o["iv_30"], "vrp_30": vrp30, "rr25": o["rr25"],
            "term_slope": None, "tq_bar_date": bdate, "tq_datetime_ns": o["tq_datetime_ns"],
            "series_used": o["series_used"], "n_strikes_iv": o["n_strikes_iv"],
            "iv_basis": "iv_ours_lr_on_tqsdk_option_close_vs_series_future_close", "rv_basis": "tqsdk_main_continuous_close",
            "source": "tqsdk_history_seed",
        })
    meta = {"source": "tqsdk_history_seed", "partitions_ok": n_parts_ok, "worker_pids": sorted(p for p in pids if p is not None),
            "earliest_tq_date": out_records[0]["tq_bar_date"] if out_records else None,
            "latest_tq_date": out_records[-1]["tq_bar_date"] if out_records else None,
            "series_observations_merged": len(best_by_date), "partition_errors": part_errors[:10]}
    return out_records, meta


def worker_desk_history_seed(payload: dict[str, Any]) -> dict[str, Any]:
    """Single-partition convenience wrapper kept for direct callers and tests."""
    payload = dict(payload)
    payload["partition_index"] = 0
    payload["num_partitions"] = 1
    res = worker_desk_seed_partition(payload)
    recs, meta = merge_desk_seed_partitions([res], payload["product"], float(payload.get("annual", 243.0)), payload["as_of_iso"])
    return {**meta, "product": payload["product"], "records": recs, "worker_pid": res.get("worker_pid"),
            "elapsed_ms": res.get("elapsed_ms")}


def http_sina_last_price_fallback(product: str, exch: str, as_of: datetime, series_list: list[str]) -> dict[str, Any]:
    """Optional raw HTTP fallback with browser UA first attempt; Sina last price as settlement."""
    from .http_client import BrowserHttpSession
    http = BrowserHttpSession(timeout_s=15.0)
    pid = product.lower() if exch != "CZCE" else product.lower()
    rows: list[dict[str, Any]] = []
    for series in series_list:
        url = "https://stock.finance.sina.com.cn/futures/api/openapi.php/OptionService.getOptionData"
        resp = http.get(url, params={"type": "futures", "product": pid if exch != "CZCE" else pid, "exchange": exch.lower(), "pinzhong": series},
                        headers={"Referer": "https://stock.finance.sina.com.cn/"}, retries=2)
        body = resp.json()
        data = ((body.get("result") or {}).get("data") or {})
        for side_key, side in (("up", "C"), ("down", "P")):
            for r in data.get(side_key) or []:
                if len(r) < 9:
                    continue
                last = _positive(r[2])
                k = _num(r[7])
                sym = str(r[8] or "")
                if last is None or k is None:
                    continue
                rows.append({"symbol": sym, "series": series.upper(), "option_type": side, "strike": k,
                             "settle": last, "last": last, "settlement_flag": False, "price_basis": "last_as_settlement",
                             "quote_ts": to_iso(as_of), "source": "sina_last_as_settlement_http_fallback",
                             "browser_ua": BROWSER_UA})
    return {"rows": rows, "http_audit": http.audit}


def worker_tq_seed_facts(payload: dict[str, Any]) -> dict[str, Any]:
    """Fetch a real newly listed option series boundary and pre-listing evidence from TqSdk."""
    from tqsdk import TqApi, TqSim
    from .util import TZ_SHANGHAI as _TZ
    product = str(payload.get("product", "SC")).upper()
    exch = str(payload.get("exch", "INE")).upper()
    cfg = payload["product_cfg"]
    cal_flags = {r["date"]: bool(r["trading"]) for r in payload["trading_rows"]}
    trading_flags_obj = type("TQCal", (), {"is_trading_day": lambda self, d, ex=exch: cal_flags.get(d.isoformat(), d.weekday() < 5)})()

    def td_between(a: date, b: date) -> list[date]:
        out, cur = [], a
        while cur <= b:
            if cal_flags.get(cur.isoformat(), cur.weekday() < 5):
                out.append(cur)
            cur += timedelta(days=1)
        return out

    tool_log: list[dict[str, Any]] = []
    with worker_api_session() as api:
        with tq_deadline(api, 10.0):
            futs = list(api.query_quotes(ins_class="FUTURE", exchange_id=exch, product_id=tq_pid(product, exch), expired=False) or [])
        opt_map: dict[str, list[str]] = {}
        for f in futs:
            for o in (api.query_options(f, expired=False) or []):
                if "-MS-" in o.upper():
                    continue
                loc = exchange_local(o)[1]
                m = re.match(r"^[A-Za-z]+(\d{3,4})", loc)
                if not m:
                    continue
                ym = MarketCalendar._contract_month_yyyymm(m.group(1), datetime.now(TZ_SHANGHAI).date())
                skey = f"{product}{ym[2:]}"
                opt_map.setdefault(skey, []).append(o)
        today = datetime.now(TZ_SHANGHAI).date()
        # Find a liquid standard series whose earliest option kline bar lies 25..220 trading sessions ago.
        best = None
        candidates_series = sorted(opt_map.keys())
        for skey in candidates_series[:30]:
            syms = sorted(opt_map[skey])
            pick_idx = sorted({int(round(x)) for x in np.linspace(0, len(syms) - 1, min(5, len(syms)))})
            sample_syms = [syms[i] for i in pick_idx]
            first_dates = []
            last_recs = None
            for s0 in sample_syms:
                with tq_deadline(api, 8.0):
                    df = api.get_kline_serial(s0, 86400, data_length=400)
                recs = [r for r in df.to_dict("records") if _num(r.get("datetime")) and _num(r.get("close"))]
                if recs:
                    first_dates.append(datetime.fromtimestamp(recs[0]["datetime"] / 1e9, tz=timezone.utc).astimezone(TZ_SHANGHAI).date())
                    last_recs = recs
            if not first_dates or len(first_dates) < 3:
                continue
            first_d = min(first_dates)
            sess_since = len(td_between(first_d, today))
            tool_log.append({"tool": "tqsdk.get_kline_serial_series_listing_sample", "series_key": skey,
                             "sampled_symbols": len(sample_syms), "earliest_first_bar": first_d.isoformat(), "sessions_since": sess_since})
            if 25 <= sess_since <= 220:
                # Select true near-ATM contract on listing_day using TqSdk official settlements of the series.
                non_ms_syms = [x for x in syms if "-MS-" not in x.upper()]
                settle_day = {}
                for i in range(0, len(non_ms_syms), 200):
                    with tq_deadline(api, 10.0):
                        sdf0 = api.query_symbol_settlement(non_ms_syms[i:i + 200], days=1, start_dt=first_d)
                    for r0 in sdf0.to_dict("records"):
                        if str(r0["datetime"]) == first_d.strftime("%Y%m%d") and _positive(r0.get("settlement")):
                            settle_day[str(r0["symbol"])] = float(r0["settlement"])
                u_tq0 = None
                with tq_deadline(api, 8.0):
                    inf0 = api.query_symbol_info([sample_syms[0]])
                u_tq0 = str(inf0.to_dict("records")[0].get("underlying_symbol"))
                with tq_deadline(api, 10.0):
                    fset0 = api.query_symbol_settlement([u_tq0], days=1, start_dt=first_d)
                fvals = {str(r0["symbol"]): _num(r0["settlement"]) for r0 in fset0.to_dict("records") if str(r0["datetime"]) == first_d.strftime("%Y%m%d")}
                F_list0 = fvals.get(u_tq0)
                if not F_list0:
                    continue
                strikes_with_settle = []
                for osym in non_ms_syms:
                    if osym not in settle_day:
                        continue
                    st_k = _opt_strike_and_side(osym)[0]
                    if st_k is not None and osym.endswith("C" + str(int(st_k))) is False and "-C-" not in osym and "C" not in osym.split(str(int(st_k)))[-1]:
                        continue
                    strikes_with_settle.append((abs(st_k - F_list0), osym, st_k))
                # Only CALL side for a clean single-direction ATM label (or both and pick nearest).
                call_near = [x for x in strikes_with_settle if _opt_strike_and_side(x[1])[1] is True]
                use_list = call_near if call_near else strikes_with_settle
                if not use_list:
                    continue
                use_list.sort(key=lambda x: x[0])
                cand_sym = use_list[0][1]
                # Representative contract settle map for downstream label computation:
                best = (skey, cand_sym, first_d, syms, last_recs or [], cand_sym)
                break
        if best is None:
            raise RuntimeError("No recently listed option series found in TqSdk kline history within 25-220 sessions")
        skey, cand_sym, listing_day, series_syms, first_klines, label_cand = best
        # Query exact listing-day settlement for chosen ATM contract and its underlying future.
        with tq_deadline(api, 10.0):
            info_df = api.query_symbol_info([cand_sym])
        md = info_df.to_dict("records")[0]
        exp_iso = datetime.fromtimestamp(_num(md["expire_datetime"]), tz=timezone.utc).astimezone(TZ_SHANGHAI).date().isoformat()
        u_tq = str(md["underlying_symbol"])
        with tq_deadline(api, 10.0):
            s_day = api.query_symbol_settlement([cand_sym, u_tq], days=1, start_dt=listing_day)
        srows = {str(r["symbol"]): _num(r["settlement"]) for r in s_day.to_dict("records") if str(r["datetime"]) == listing_day.strftime("%Y%m%d")}
        opt_settle_list = srows.get(cand_sym)
        F_list = srows.get(u_tq)
        if opt_settle_list is None or F_list is None:
            raise RuntimeError("TqSdk listing-day settlement unavailable for seed series")
        asof_listing = datetime.fromisoformat(f"{listing_day.isoformat()}T15:00:00+08:00")
        cal_real = MarketCalendar(root=ROOT)
        cal_real.trading_flags = cal_flags
        cal_real.calendar_source = "tqsdk.get_trading_calendar"
        T_list, _ = cal_real.time_to_expiry(date.fromisoformat(exp_iso), asof_listing, cfg)
        p0 = parse_tq_option(cand_sym, listing_day, md)
        iv_label_arr, _, _ = invert_tree_iv(np.array([opt_settle_list]), F_list, np.array([p0["strike"]]), T_list, 0.02,
                                            np.array([p0["option_type"] == "C"]), cfg["style"], {"tree_steps": 301})
        label_iv_pct = float(iv_label_arr[0] * 100.0)

        # Previous trading day strictly before listing day.
        d_prev = listing_day - timedelta(days=1)
        while not cal_flags.get(d_prev.isoformat(), d_prev.weekday() < 5):
            d_prev -= timedelta(days=1)
        absent_day = d_prev
        as_of_dt = datetime.fromisoformat(f"{absent_day.isoformat()}T19:30:00+08:00")

        # Prior series IVs on absent_day from TqSdk official settlements of nearest-to-ATM contracts of other series.
        prior_ivs = []
        other_syms_sample = []
        for other_skey, osyms in opt_map.items():
            if other_skey == skey:
                continue
            other_syms_sample.extend(osyms[::max(1, len(osyms) // 12)][:12])
        if other_syms_sample:
            with tq_deadline(api, 10.0):
                sdf = api.query_symbol_settlement(other_syms_sample, days=1, start_dt=absent_day)
            st_map = {str(r["symbol"]): _positive(r["settlement"]) for r in sdf.to_dict("records") if str(r["datetime"]) == absent_day.strftime("%Y%m%d")}
            with tq_deadline(api, 10.0):
                inf_all = api.query_symbol_info(other_syms_sample)
            by_oth: dict[str, list[tuple[float, str]]] = {}
            for r in inf_all.to_dict("records"):
                isym = str(r["instrument_id"])
                if isym not in st_map:
                    continue
                loc = exchange_local(isym)[1]
                mm = re.match(r"^[A-Za-z]+(\d{3,4})", loc)
                if mm:
                    ym = MarketCalendar._contract_month_yyyymm(mm.group(1), absent_day)
                    by_oth.setdefault(f"{product}{ym[2:]}", []).append((_num(r.get("strike_price")) or 0.0, isym))
            for oskey, lst in by_oth.items():
                lst.sort(key=lambda x: x[0])

            u_settle_cache: dict[str, float] = {}
            all_u = sorted({str(r0["underlying_symbol"]) for r0 in inf_all.to_dict("records") if r0.get("underlying_symbol")})
            if all_u:
                with tq_deadline(api, 10.0):
                    usdf = api.query_symbol_settlement(all_u, days=1, start_dt=absent_day)
                for r in usdf.to_dict("records"):
                    if str(r["datetime"]) == absent_day.strftime("%Y%m%d") and _positive(r["settlement"]):
                        u_settle_cache[str(r["symbol"])] = float(r["settlement"])
            info_map = {str(r["instrument_id"]): r for r in inf_all.to_dict("records")}
            for oskey, lst in by_oth.items():
                k0, isym0 = lst[0]
                u0 = str(info_map[isym0].get("underlying_symbol"))
                Fu = u_settle_cache.get(u0)
                if not Fu:
                    continue
                # Pick up to 6 strikes around Fu.
                lst_near = sorted(lst, key=lambda x: abs(x[0] - Fu))[:6]
                Ks, Ps, Cs = [], [], []
                for kk, isym in lst_near:
                    loc = exchange_local(isym)[1]
                    # Use option_class from symbol info for exact direction.
                    side_c = str(info_map[isym].get("option_class", "")).upper().startswith("C")
                    sv = st_map.get(isym)
                    if sv:
                        Ks.append(kk); Ps.append(sv); Cs.append(side_c)
                if len(Ks) >= 2:
                    # Expiry of other series from symbol info expire_datetime.
                    r0info = info_map[lst_near[0][1]]
                    e_iso = datetime.fromtimestamp(_num(r0info["expire_datetime"]), tz=timezone.utc).astimezone(TZ_SHANGHAI).date()
                    t_prev, _ = cal_real.time_to_expiry(e_iso, datetime.fromisoformat(f"{absent_day.isoformat()}T15:00:00+08:00"), cfg)
                    ivs, _, _ = invert_tree_iv(np.array(Ps), Fu, np.array(Ks), t_prev, 0.02, np.array(Cs), cfg["style"], {"tree_steps": 201})
                    good = [float(x) for x in ivs if np.isfinite(x) and 0.01 < x < 3.0]
                    if good:
                        prior_ivs.append(float(np.median(good)) * 100.0)
        prior_series_iv = float(np.median(prior_ivs)) if prior_ivs else 30.0

        # Main continuous underlying kline through absent_day (strictly pre-listing bars).
        pid_c = product.upper() if exch == "CZCE" else product.lower()
        main_tq = f"KQ.m@{exch}.{pid_c}"
        with tq_deadline(api, 10.0):
            kdf = api.get_kline_serial(main_tq, 86400, data_length=80)
        kbars = []
        for r in kdf.to_dict("records"):
            dts = _num(r.get("datetime"))
            if not dts:
                continue
            bd = datetime.fromtimestamp(dts / 1e9, tz=timezone.utc).astimezone(TZ_SHANGHAI).date()
            if bd <= absent_day and _num(r.get("close")):
                kbars.append({"date": bd.isoformat(), "datetime_ns": int(dts), "close": _num(r.get("close")), "close_oi": _num(r.get("close_oi"))})
        closes = [b["close"] for b in kbars[-21:]]
        rets = np.diff(np.log(closes)) if len(closes) >= 3 else np.array([0.2 / math.sqrt(243)])
        hv20 = float(np.std(rets, ddof=1) * math.sqrt(243))
        fut_oi = kbars[-1]["close_oi"] if kbars else None
        pub_ts = f"{absent_day.isoformat()}T19:00:00+08:00"
        return {
            "ok": True, "product": product, "exch": exch, "series": skey, "opt_symbol": cand_sym,
            "listing_day": listing_day.isoformat(), "absent_day": absent_day.isoformat(), "as_of": to_iso(as_of_dt),
            "label_iv_pct": label_iv_pct, "label_settle_price": opt_settle_list, "F_listing": F_list, "T_listing": T_list,
            "label_kind": "tqsdk_official_first_settlement_price_converted_to_LR_iv",
            "prior_series_iv_pct": prior_series_iv, "n_prior_series": len(prior_ivs), "hv20_pct": hv20 * 100.0, "fut_oi": fut_oi,
            "pub_timestamp": pub_ts, "kline_last_ts_iso": (datetime.fromisoformat(kbars[-1]["date"] + "T15:00:00+08:00").isoformat() if kbars else pub_ts),
            "kline_tail_hash_rows": kbars[-25:], "prior_ivs_hash_list": prior_ivs, "tool_log": tool_log, "worker_pid": __import__("os").getpid(),
        }
