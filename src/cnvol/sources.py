from __future__ import annotations

import importlib.util
import inspect
import json
import queue
import re
import threading
from datetime import date, datetime, time, timedelta
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any, Callable

import numpy as np
import pandas as pd
import requests
from bs4 import BeautifulSoup

from .calendar import product_code_from_symbol, series_yyyymm
from .util import ROOT, TZ_SHANGHAI, iso_now, load_json, parse_ts, to_iso

ASTOCK_PATH = ROOT / "vendor/a_stock_data/a_stock_data.py"
SINA_OPT_PAGE = "https://stock.finance.sina.com.cn/futures/view/optionsDP.php/{prod_path}/{exch}"
SINA_OPT_API = "https://stock.finance.sina.com.cn/futures/api/openapi.php/OptionService.getOptionData"
GFEX_DAILY_API = "http://www.gfex.com.cn/u/interfacesWebTiDayQuotes/loadList"


def load_astock():
    spec = importlib.util.spec_from_file_location("cnvol_vendored_a_stock_data", ASTOCK_PATH)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


def call_with_timeout(fn: Callable[[], Any], timeout_s: float = 15.0) -> Any:
    """Daemon thread timeout so hung HTTP calls never block the engine scheduler."""
    q: queue.Queue = queue.Queue(maxsize=1)

    def runner() -> None:
        try:
            q.put((True, fn()))
        except BaseException as exc:  # noqa: BLE001
            q.put((False, exc))

    t = threading.Thread(target=runner, daemon=True)
    t.start()
    try:
        ok, val = q.get(timeout=timeout_s)
    except queue.Empty as exc:
        raise TimeoutError(f"Source call exceeded {timeout_s:.1f}s timeout") from exc
    if ok:
        return val
    raise val


def clean_records(df: pd.DataFrame) -> list[dict[str, Any]]:
    out = df.to_dict("records")
    clean = []
    for r in out:
        nr = {}
        for k, v in r.items():
            if v is None:
                nr[str(k)] = None
            elif isinstance(v, (float, np.floating)) and not np.isfinite(v):
                nr[str(k)] = None
            elif isinstance(v, (np.integer,)):
                nr[str(k)] = int(v)
            else:
                nr[str(k)] = v
        clean.append(nr)
    return clean


def _fnum(v: Any) -> float | None:
    try:
        f = float(str(v).replace(",", "").strip())
        return f if np.isfinite(f) and f != 0.0 else None
    except Exception:
        return None


def product_path_id(product: str, exchange: str) -> str:
    p = product.lower()
    return p if exchange == "CZCE" else f"{p}_o"


def series_sort_key(series: str, as_of: datetime) -> tuple[int, str]:
    yyyymm = series_yyyymm(series, as_of.date())
    suffix = "MS" if series.upper().endswith("MS") or "MS" in series.upper().split(str(as_of.year)[2:])[-1] else ""
    return (int(yyyymm), series)


class SourceRouter:
    def __init__(self, products_cfg: dict[str, dict[str, Any]], state_dir: Path | None = None,
                 retries: int = 2) -> None:
        self.products = products_cfg
        self.state_dir = state_dir or (ROOT / "state")
        self.retries = retries
        self.astock = load_astock()
        self.http = requests.Session()
        self.http.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/126 Safari/537.36"})
        self.last_calls: list[dict[str, Any]] = []

    def _call(self, source: str, fn: Callable[[], Any], timeout_s: float = 20.0) -> Any:
        attempt = 0
        while True:
            t0 = datetime.now().timestamp()
            try:
                out = call_with_timeout(fn, timeout_s)
                self.last_calls.append({"tool": source, "ok": True, "attempts": attempt + 1, "duration_ms": (datetime.now().timestamp() - t0) * 1000})
                return out
            except Exception as exc:
                attempt += 1
                self.last_calls.append({"tool": source, "ok": False, "attempt": attempt, "error": f"{type(exc).__name__}: {str(exc)[:300]}"})
                if attempt > self.retries or "412" in str(exc) or "DceBlocked" in type(exc).__name__:
                    raise

    @staticmethod
    def latest_completed_trade_date(as_of: datetime, calendar) -> date:
        local = as_of.astimezone(TZ_SHANGHAI)
        d = local.date()
        if local.time() < time(17, 0) or not calendar.is_trading_day(d):
            d = calendar.prev_trading_day(d)
        return d

    def official_options(self, product: str, trade_date: date) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        exch = self.products[product]["exch"]
        ymd = trade_date.strftime("%Y%m%d")
        df = self._call("a_stock_data.options_daily", lambda: self.astock.options_daily(trade_date.isoformat(), exch))
        rows = []
        for r in clean_records(df):
            sym_prod = product_code_from_symbol(str(r["symbol"]))
            if sym_prod != product:
                continue
            r = dict(r)
            r["price_basis"] = "settle"
            r["exchange_iv_pct"] = r.get("iv_pct") if r.get("iv_pct") is not None else r.get("series_iv_pct")
            r["quote_ts"] = f"{trade_date.isoformat()}T15:00:00+08:00"
            r["published_at"] = f"{trade_date.isoformat()}T17:00:00+08:00"
            r["capture_mode"] = "historical_official_replay"
            rows.append(r)
        if not rows:
            raise ValueError(f"No official option rows for {product} on {trade_date}")
        return rows, {"source": "a_stock_data_official", "exchange": exch, "trade_date": trade_date.isoformat(),
                      "source_url": rows[0].get("source_url"), "published_at": rows[0]["published_at"],
                      "captured_at": iso_now(), "price_basis": "settle", "exchange": exch}

    def gfex_official_tolerant(self, product: str, trade_date: date) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        """Direct GFEX official parser tolerating omitted impliedVolatility while preserving settle and delta."""
        exch = "GFEX"
        ymd = trade_date.strftime("%Y%m%d")
        resp = self._call("gfex.direct_daily", lambda: self.http.post(GFEX_DAILY_API, data={"trade_date": ymd, "trade_type": 1},
                           headers={"Referer": "http://www.gfex.com.cn/gfex/rihq/hqsj_tjsj.shtml"}, timeout=20))
        payload = resp.json()
        if str(payload.get("code")) != "0":
            raise RuntimeError(f"GFEX returned code {payload.get('code')}")
        raw = payload.get("data") or []
        rows = []
        for r in raw:
            code = str(r.get("delivMonth") or "")
            if not code or product_code_from_symbol(code) != product:
                continue
            m = re.search(r"[-]?([CP])[-]?", code.split(str(20))[1] if False else code)
            parsed_cp = None
            strike = None
            m2 = re.match(r"^([A-Za-z]+)(\d{3,4})-?(?:MS-)?([CP])-?(\d+(?:\.\d+)?)$", code)
            if not m2:
                continue
            _, _, cp, ks = m2.groups()
            parsed_cp, strike = cp, float(ks)
            rows.append({"date": trade_date.isoformat(), "exchange": exch, "symbol": code,
                         "series": product.lower() + m2.group(2), "option_type": parsed_cp, "strike": strike,
                         "open": _fnum(r.get("open")), "high": _fnum(r.get("high")), "low": _fnum(r.get("low")),
                         "close": _fnum(r.get("close")), "settle": _fnum(r.get("clearPrice")),
                         "pre_settle": _fnum(r.get("lastClear")), "volume": _fnum(r.get("volumn")),
                         "open_interest": _fnum(r.get("openInterest")), "delta": _fnum(r.get("delta")),
                         "exchange_iv_pct": _fnum(r.get("impliedVolatility")), "price_basis": "settle",
                         "quote_ts": f"{trade_date.isoformat()}T15:00:00+08:00",
                         "published_at": f"{trade_date.isoformat()}T17:00:00+08:00",
                         "source": "gfex_direct_official_tolerant", "source_url": GFEX_DAILY_API,
                         "capture_mode": "historical_official_replay"})
        if not rows:
            raise ValueError(f"GFEX tolerant parser found no rows for {product} on {trade_date}")
        return rows, {"source": "gfex_direct_official_tolerant", "exchange": exch, "trade_date": trade_date.isoformat(),
                      "source_url": GFEX_DAILY_API, "published_at": f"{trade_date.isoformat()}T17:00:00+08:00",
                      "captured_at": iso_now(), "price_basis": "settle",
                      "note": "GFEX payload omitted impliedVolatility; exchange IV validation marked source-unavailable"}

    def _discover_sina_series(self, product: str, as_of: datetime) -> list[str]:
        exch = self.products[product]["exch"]
        pid = product_path_id(product, exch)
        url = SINA_OPT_PAGE.format(prod_path=pid, exch=exch.lower())
        resp = self._call("sina.option_series_page", lambda: self.http.get(url, timeout=15))
        soup = BeautifulSoup(resp.text, "lxml")
        node = soup.find(id="option_suffix")
        if not node:
            raise RuntimeError(f"Sina option page has no #option_suffix for {product}: {url}")
        series = [li.get_text(strip=True).lower() for li in node.find_all("li") if li.get_text(strip=True)]
        # Normalise CZCE 3-digit month if present to 4-digit Sina API format.
        out = []
        for s in series:
            m = re.match(r"^([a-z]+)(\d{3,4})(ms)?$", s, re.I)
            if not m:
                continue
            pfx, mon, ms = m.groups()
            yyyymm = series_yyyymm(pfx + mon, as_of.date())
            out.append((int(yyyymm), f"{pfx.lower()}{yyyymm[2:]}" + ("ms" if ms else "")))
        out = sorted(set(out), key=lambda x: x[0])
        return [s for _, s in out if not s.endswith("ms")]

    def _sina_series_chain(self, product: str, series: str) -> tuple[list[dict[str, Any]], str, str]:
        exch = self.products[product]["exch"]
        pid = product_path_id(product, exch)
        params = {"type": "futures", "product": pid, "exchange": exch.lower(), "pinzhong": series}
        resp = self._call("sina.option_chain_json", lambda: self.http.get(SINA_OPT_API, params=params,
                           headers={"Referer": "https://stock.finance.sina.com.cn/"}, timeout=15))
        try:
            date_hdr = parsedate_to_datetime(resp.headers["Date"]).astimezone(TZ_SHANGHAI).isoformat()
        except Exception:
            date_hdr = iso_now()
        body = resp.json()
        data = ((body.get("result") or {}).get("data") or {})
        up = data.get("up") or []
        dn = data.get("down") or []
        by_strike: dict[float, dict[str, Any]] = {}
        for side, arr in (("C", up), ("P", dn)):
            for row in arr:
                if len(row) < 9:
                    continue
                strike = _fnum(row[7])
                sym = str(row[8] or "")
                if strike is None or not sym:
                    continue
                rec = by_strike.setdefault(strike, {"series": series, "strike": strike})
                rec[f"bid_{side}"] = _fnum(row[1])
                rec[f"last_{side}"] = _fnum(row[2])
                rec[f"ask_{side}"] = _fnum(row[3])
                rec[f"oi_{side}"] = _fnum(row[5])
                rec[f"symbol_{side}"] = sym
        rows = []
        for strike, r in sorted(by_strike.items()):
            for side in ("C", "P"):
                sym = r.get(f"symbol_{side}")
                if not sym:
                    continue
                rows.append({"symbol": sym, "series": series, "option_type": side, "strike": strike,
                             "bid": r.get(f"bid_{side}"), "ask": r.get(f"ask_{side}"),
                             "last": r.get(f"last_{side}"), "open_interest": r.get(f"oi_{side}"),
                             "quote_ts": date_hdr, "source": "sina_option_json", "source_url": resp.url})
        return rows, resp.url, date_hdr

    def sina_option_chain(self, product: str, as_of: datetime) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        from concurrent.futures import ThreadPoolExecutor
        series = self._discover_sina_series(product, as_of)
        if not series:
            raise ValueError(f"No Sina option series found for {product}")
        with ThreadPoolExecutor(max_workers=min(6, len(series))) as pool:
            results = list(pool.map(lambda s: self._sina_series_chain(product, s), series))
        raw_rows = [r for res in results for r in res[0]]
        # Batch underlying realtime quotes via vendored Sina futures_realtime.
        fut_symbols = sorted({series_yyyymm(r["series"], as_of.date()) and
                              product.lower() + series_yyyymm(r["series"], as_of.date())[2:] for r in raw_rows})
        fut_syms_upper = [s.upper() for s in fut_symbols]
        try:
            fdf = self._call("a_stock_data.futures_realtime", lambda: self.astock.futures_realtime(fut_syms_upper), timeout_s=15)
            frows = clean_records(fdf)
        except Exception:
            frows = []
        fmap = {str(r["symbol"]).upper(): r for r in frows}
        for r in raw_rows:
            yyyymm = series_yyyymm(r["series"], as_of.date())
            fut_code = f"{product.upper()}{yyyymm[2:]}"
            fr = fmap.get(fut_code) or {}
            bid, ask, last = _fnum(fr.get("bid")), _fnum(fr.get("ask")), _fnum(fr.get("last"))
            F = (bid + ask) / 2.0 if bid and ask and ask >= bid else last
            qts = None
            if fr.get("datetime"):
                try:
                    qts = to_iso(datetime.strptime(str(fr["datetime"]), "%Y-%m-%d %H:%M:%S").replace(tzinfo=TZ_SHANGHAI))
                except Exception:
                    qts = None
            r.update({"underlying": fut_code, "underlying_price": F, "underlying_bid": bid, "underlying_ask": ask,
                      "underlying_quote_ts": qts, "volume": None, "delta": None, "settle": None,
                      "exchange_iv_pct": None, "series_iv_pct": None, "price_basis": "mid"})
        from .calendar import MarketCalendar
        cal_local = MarketCalendar()
        last_eod_td = self.latest_completed_trade_date(as_of, cal_local)
        meta = {"source": "sina_option_json", "trade_date": last_eod_td.isoformat(),
                "source_url": results[0][1], "captured_at": iso_now(), "published_at": max(r[2] for r in results),
                "price_basis": "mid_or_last_indicative", "series_count": len(series)}
        return raw_rows, meta

    def akshare_dce_options(self, product: str, trade_date: date) -> tuple[list[dict[str, Any]], dict[str, Any]]:
        import akshare as ak
        sym_map = {"M": "豆粕期权", "PP": "聚丙烯期权", "LH": "生猪期权"}
        name = sym_map.get(product, product + "期权")
        fn = getattr(ak, "option_hist_dce", None)
        if fn is None:
            raise AttributeError("akshare.option_hist_dce missing")
        sig = inspect.signature(fn)
        kwargs = {"symbol": name}
        if "trade_date" in sig.parameters:
            kwargs["trade_date"] = trade_date.strftime("%Y%m%d")
        elif "date" in sig.parameters:
            kwargs["date"] = trade_date.strftime("%Y%m%d")
        else:
            raise RuntimeError("Unrecognised option_hist_dce signature")
        df = self._call("akshare.option_hist_dce", lambda: fn(**kwargs), timeout_s=20)
        rows = clean_records(df)
        if not rows:
            raise ValueError("option_hist_dce returned empty frame")
        out = []
        cols = list(rows[0].keys())
        # AkShare columns have varied across versions; map by header tokens without silent position guessing.
        def pick(rec, keys):
            for k in rec:
                if any(tok in str(k) for tok in keys):
                    return rec[k]
            return None
        for r in rows:
            code = pick(r, ["合约", "代码"])
            strike = _fnum(pick(r, ["行权价"]))
            if not code or strike is None:
                continue
            m = re.search(r"([CP])$", str(code).upper()) or re.search(r"-([CP])-", str(code).upper())
            if not m:
                continue
            side = m.group(1)
            out.append({"symbol": str(code).upper(), "series": re.match(r"^([A-Za-z]+\d+)", str(code)).group(1),
                        "option_type": side, "strike": strike, "settle": _fnum(pick(r, ["结算价"])),
                        "close": _fnum(pick(r, ["收盘价"])), "volume": _fnum(pick(r, ["成交量"])),
                        "open_interest": _fnum(pick(r, ["持仓量"])), "delta": _fnum(pick(r, ["Delta", "DELTA"])),
                        "exchange_iv_pct": _fnum(pick(r, ["隐含波动率"])), "price_basis": "settle",
                        "quote_ts": f"{trade_date.isoformat()}T15:00:00+08:00",
                        "published_at": f"{trade_date.isoformat()}T17:00:00+08:00",
                        "source": "akshare_option_hist_dce", "source_url": "http://www.dce.com.cn/"})
        if not out:
            raise RuntimeError(f"option_hist_dce schema unrecognised columns: {cols}")
        return out, {"source": "akshare_option_hist_dce", "trade_date": trade_date.isoformat(), "price_basis": "settle",
                     "published_at": f"{trade_date.isoformat()}T17:00:00+08:00", "captured_at": iso_now()}

    def fetch_chain(self, product: str, as_of: datetime, mode: str = "eod") -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
        """Try configured source chain, switch source on failure, record every attempt."""
        cfg = self.products[product]
        exch = cfg["exch"]
        from .calendar import MarketCalendar
        cal = MarketCalendar()
        td = self.latest_completed_trade_date(as_of, cal)
        attempts: list[dict[str, Any]] = []
        self.last_calls = []
        is_live_session = cal.active_window(as_of, cfg)["open"]
        use_intraday = (mode == "live") or (mode == "auto" and is_live_session)
        if use_intraday:
            try:
                rows, meta = self.sina_option_chain(product, as_of)
                meta["mode"] = "intraday_live"
                return rows, meta, [{"source": "sina_option_json", "ok": True}]
            except Exception as exc:
                attempts.append({"source": "sina_option_json", "ok": False, "reason": f"{type(exc).__name__}: {str(exc)[:200]}"})
            # EOD fallback when intraday fails
        else:
            # Primary EOD chain per spec: exchange-official for non-DCE; DCE option_hist_dce with Sina fallback.
            if exch != "DCE":
                try:
                    rows, meta = self.official_options(product, td)
                    meta["mode"] = "eod_official"
                    meta["requested_primary"] = cfg["primary_source"]
                    return rows, meta, [{"source": "a_stock_data_official", "ok": True}]
                except Exception as exc:
                    attempts.append({"source": "a_stock_data_official", "ok": False, "reason": f"{type(exc).__name__}: {str(exc)[:240]}"})
                    if exch == "GFEX":
                        try:
                            rows, meta = self.gfex_official_tolerant(product, td)
                            meta["mode"] = "eod_official_fallback_parser"
                            return rows, meta, attempts + [{"source": "gfex_direct_official_tolerant", "ok": True}]
                        except Exception as exc2:
                            attempts.append({"source": "gfex_direct_official_tolerant", "ok": False, "reason": f"{type(exc2).__name__}: {str(exc2)[:240]}"})
            else:
                try:
                    rows, meta = self.akshare_dce_options(product, td)
                    meta["mode"] = "eod_dce"
                    return rows, meta, attempts + [{"source": "akshare_option_hist_dce", "ok": True}]
                except Exception as exc:
                    attempts.append({"source": "akshare_option_hist_dce", "ok": False,
                                     "reason": f"{type(exc).__name__}: {str(exc)[:240]}",
                                     "note": "option_margin SSL failure and HTTP 412 recorded in gaps ledger"})
            # Last-resort chain switch to Sina, marked indicative and never represented as settlement.
            try:
                rows, meta = self.sina_option_chain(product, as_of)
                meta["mode"] = "degraded_sina_indicative"
                meta["degradation_reason"] = "Primary official/settlement chain failed; using Sina chain"
                return rows, meta, attempts + [{"source": "sina_option_json", "ok": True, "degraded": True}]
            except Exception as exc2:
                attempts.append({"source": "sina_option_json", "ok": False, "reason": f"{type(exc2).__name__}: {str(exc2)[:240]}"})
        raise RuntimeError(f"All configured chain sources failed for {product}: {attempts}")

    def official_futures_map(self, exchange: str, trade_date: date) -> dict[str, dict[str, Any]]:
        if exchange == "DCE":
            return {}
        df = self._call("a_stock_data.futures_daily", lambda: self.astock.futures_daily(trade_date.isoformat(), exchange))
        out = {}
        for r in clean_records(df):
            sym = str(r["symbol"]).upper()
            # Canonical key ignores exchange-specific month digit length.
            m = re.match(r"^([A-Z]+)(\d{3,4})$", sym)
            if m:
                yyyymm = series_yyyymm(sym, trade_date)
                out[f"{m.group(1)}{yyyymm[2:]}"] = r
        return out

    def futures_kline(self, symbol: str, start: str | None = None, end: str | None = None) -> list[dict[str, Any]]:
        cache_dir = self.state_dir / "cache/kline"
        cache_dir.mkdir(parents=True, exist_ok=True)
        cp = cache_dir / f"{symbol.upper()}.json"
        cached = load_json(cp, None) if cp.exists() else None
        today = datetime.now(TZ_SHANGHAI).date().isoformat()
        if cached and cached.get("rows") and cached["rows"][-1].get("date") >= today and cached.get("fetched_day") == today:
            rows = cached["rows"]
        else:
            df = self._call("a_stock_data.futures_kline", lambda: self.astock.futures_kline(symbol, start, end), timeout_s=25)
            rows = clean_records(df)
            from .util import atomic_write_json
            atomic_write_json(cp, {"rows": rows, "fetched_day": today, "source": "sina_kline", "source_url": df.attrs.get("source_url") if hasattr(df, "attrs") else None})
        if start:
            rows = [r for r in rows if r["date"] >= start]
        if end:
            rows = [r for r in rows if r["date"] <= end]
        return rows
