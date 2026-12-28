"""Futures and options chain via exchange official daily files (ported from simonlin1212/a-stock-data Layer 13).

Every request goes through BrowserHttpSession so a real browser User-Agent is always sent.
"""
from __future__ import annotations

import csv
import io
import json
import re
from datetime import date, datetime
from typing import Any
from xml.etree import ElementTree

from .http_client import BrowserHttpSession
from .util import TZ_SHANGHAI, iso_now

FUTURES_EXCHANGES = ("SHFE", "INE", "CZCE", "CFFEX", "GFEX")
_SHFE_HOSTS = {"SHFE": "https://www.shfe.com.cn", "INE": "https://www.ine.cn"}
_CZCE_FILE_URL = "https://www.czce.com.cn/cn/DFSStaticFiles/{kind}/{year}/{ymd}/{name}.txt"
_CZCE_FIRST_DAY = "20150921"
_CFFEX_DAILY_URL = "http://www.cffex.com.cn/fzjy/mrhq/{ym}/{dd}/{ymd}_1.csv"
_CFFEX_DAILY_XML = "http://www.cffex.com.cn/fzjy/mrhq/{ym}/{dd}/index.xml"
_GFEX_DAILY_URL = "http://www.gfex.com.cn/u/interfacesWebTiDayQuotes/loadList"
_INE_FIRST_DAY = {"future/dailydata/kx": "20180326", "option/dailydata/kx": "20210621"}
_CZCE_HEADER_ALIAS = {"品种月份": "合约代码", "品种代码": "合约代码", "空盘量": "持仓量"}
_OPTION_CODE = re.compile(r"^([A-Za-z]+\d{3,4}(?:[A-Z]{2})?)-?([CP])-?(\d+(?:\.\d+)?)$")


class ExchangeHttpError(RuntimeError):
    pass


def _num(value: Any) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ExchangeHttpError(f"布尔值出现在数值字段: {value!r}")
    if isinstance(value, (int, float)):
        return float(value)
    text = str(value).replace(",", "").strip()
    if text in ("", "-", "--", "None", "null"):
        return None
    try:
        return float(text)
    except ValueError as exc:
        raise ExchangeHttpError(f"无法识别的数值 {value!r}") from exc


def _price(value: Any) -> float | None:
    v = _num(value)
    return None if v == 0 else v


def _ymd(day: date) -> str:
    return day.strftime("%Y%m%d")


def _shfe_json(sess: BrowserHttpSession, exchange: str, path: str, ymd: str, key: str,
               allow_missing: bool = False) -> tuple[dict[str, Any] | None, str]:
    url = f"{_SHFE_HOSTS[exchange]}/data/tradedata/{path}{ymd}.dat"
    first = _INE_FIRST_DAY.get(path) if exchange == "INE" else None
    if first and ymd < first:
        return None, url
    resp = sess.request("GET", url, retries=1, headers={"Referer": f"{_SHFE_HOSTS[exchange]}/"})
    if resp.status_code == 404:
        if allow_missing:
            return None, url
        raise ExchangeHttpError(f"{exchange} {ymd} 无数据 (404)")
    try:
        payload = json.loads(resp.content.decode("utf-8"))
    except Exception as exc:
        raise ExchangeHttpError(f"{exchange} {url} 返回的不是 JSON") from exc
    rows = payload.get(key) if isinstance(payload, dict) else None
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise ExchangeHttpError(f"{exchange} {url} 的 {key} 不是对象列表")
    reported = payload.get("report_date")
    if reported is not None and str(reported) != ymd:
        raise ExchangeHttpError(f"{exchange} report_date={reported} != {ymd}")
    return payload, url


def _shfe_ine_ids(sess: BrowserHttpSession, path: str, ymd: str, key: str, field: str) -> set[str]:
    payload, url = _shfe_json(sess, "INE", path, ymd, key, allow_missing=True)
    ids = {str(r.get(field, "")).strip() for r in (payload or {}).get(key, [])}
    if not ids and ymd >= _INE_FIRST_DAY[path]:
        raise ExchangeHttpError(f"上期能源 {ymd} 对照文件缺失 {url}")
    return ids


def _czce_table(text: str, header_prefix: str) -> tuple[list[str], list[dict[str, str]]]:
    lines = [line for line in text.splitlines() if "|" in line]
    header = [_CZCE_HEADER_ALIAS.get(c.strip(), c.strip()) for c in lines[0].split("|")] if lines else []
    if not header or header[0] != header_prefix:
        raise ExchangeHttpError(f"郑商所表头改变: {header[:4]}")
    rows = []
    for line in lines[1:]:
        cells = [c.strip().replace(",", "") for c in line.split("|")]
        if not cells[0] or cells[0].endswith(("小计", "总计", "合计")):
            continue
        rows.append(dict(zip(header, cells)))
    return header, rows


def _czce_text(sess: BrowserHttpSession, kind: str, name: str, ymd: str) -> tuple[str, str]:
    if ymd < _CZCE_FIRST_DAY:
        raise ExchangeHttpError("郑商所数据从 2015-09-21 起接入")
    url = _CZCE_FILE_URL.format(kind=kind, year=ymd[:4], ymd=ymd, name=name)
    resp = sess.request("GET", url, retries=1)
    if resp.status_code == 404:
        raise ExchangeHttpError(f"郑商所 {ymd} 没有 {name}")
    try:
        text = resp.content.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = resp.content.decode("gbk", "replace")
    if f"({ymd[:4]}-{ymd[4:6]}-{ymd[6:]})" not in text[:400]:
        raise ExchangeHttpError(f"郑商所标题日期不是 {ymd}")
    return text, url


def _cffex_table(sess: BrowserHttpSession, ymd: str) -> tuple[list[list[str]], str]:
    url = _CFFEX_DAILY_URL.format(ym=ymd[:6], dd=ymd[6:], ymd=ymd)
    resp = sess.request("GET", url, retries=1)
    if resp.status_code in (302, 404):
        raise ExchangeHttpError(f"中金所 {ymd} 日行情文件不存在")
    text = resp.content.decode("gbk", "replace")
    table = [r for r in csv.reader(io.StringIO(text)) if r]
    if not table or table[0][:3] != ["合约代码", "今开盘", "最高价"]:
        raise ExchangeHttpError("中金所日行情表头改变")
    xml_url = _CFFEX_DAILY_XML.format(ym=ymd[:6], dd=ymd[6:])
    xresp = sess.request("GET", xml_url, retries=1)
    if xresp.status_code in (302, 404):
        raise ExchangeHttpError(f"中金所 {ymd} 有 CSV 却没有 index.xml")
    try:
        nodes = ElementTree.fromstring(xresp.content).findall("dailydata")
    except ElementTree.ParseError as exc:
        raise ExchangeHttpError(f"中金所 index.xml 解析失败: {exc}") from exc
    days = {(n.findtext("tradingday") or "").strip() for n in nodes}
    if days and days != {ymd}:
        raise ExchangeHttpError(f"中金所 index.xml 交易日 {sorted(days)} != {ymd}")
    return table, url


def _gfex_rows(sess: BrowserHttpSession, ymd: str, trade_type: int) -> tuple[list[dict[str, Any]], str]:
    resp = sess.request("POST", _GFEX_DAILY_URL, retries=1,
                        headers={"Referer": "http://www.gfex.com.cn/gfex/rihq/hqsj_tjsj.shtml"},
                        data={"trade_date": ymd, "trade_type": trade_type})
    try:
        payload = json.loads(resp.content.decode("utf-8"))
    except Exception as exc:
        raise ExchangeHttpError("广期所返回不是 JSON") from exc
    if not isinstance(payload, dict) or str(payload.get("code")) != "0":
        raise ExchangeHttpError(f"广期所返回错误: {str(payload)[:160]}")
    param = payload.get("param") or {}
    if param.get("trade_date") not in ([ymd], ymd) or param.get("trade_type") not in ([str(trade_type)], str(trade_type)):
        raise ExchangeHttpError("广期所回显请求参数不符")
    data = payload.get("data") or []
    rows = [r for r in data if not str(r.get("variety", "")).endswith(("小计", "总计"))]
    if not rows:
        raise ExchangeHttpError(f"广期所 {ymd} 无行情")
    return rows, resp.url


def futures_daily(sess: BrowserHttpSession, day: date, exchange: str, product: str | None = None) -> tuple[list[dict[str, Any]], str]:
    """Official futures daily quotes (SHFE/INE/CZCE/CFFEX/GFEX). DCE is not published here."""
    exchange = exchange.upper()
    if exchange not in FUTURES_EXCHANGES:
        raise ExchangeHttpError(f"{exchange} 官方期货日行情未接入")
    ymd = _ymd(day)
    rows: list[dict[str, Any]] = []
    if exchange in ("SHFE", "INE"):
        payload, url = _shfe_json(sess, exchange, "future/dailydata/kx", ymd, "o_curinstrument")
        skip = _shfe_ine_ids(sess, "future/dailydata/kx", ymd, "o_curinstrument", "PRODUCTID") if (exchange == "SHFE" and product is None) else set()
        for r in (payload or {}).get("o_curinstrument", []):
            month = str(r.get("DELIVERYMONTH", "")).strip()
            pid = str(r.get("PRODUCTID", "")).strip()
            if not pid.endswith("_f") or not month.isdigit() or pid in skip:
                continue
            rows.append({"symbol": pid[:-2] + month, "open": _price(r.get("OPENPRICE")),
                         "high": _price(r.get("HIGHESTPRICE")), "low": _price(r.get("LOWESTPRICE")),
                         "close": _price(r.get("CLOSEPRICE")), "settle": _price(r.get("SETTLEMENTPRICE")),
                         "volume": _num(r.get("VOLUME")), "open_interest": _num(r.get("OPENINTEREST"))})
    elif exchange == "CZCE":
        text, url = _czce_text(sess, "Future", "FutureDataDaily", ymd)
        _, table = _czce_table(text, "合约代码")
        for r in table:
            rows.append({"symbol": r.get("合约代码", ""), "open": _price(r.get("今开盘")),
                         "high": _price(r.get("最高价")), "low": _price(r.get("最低价")),
                         "close": _price(r.get("今收盘")), "settle": _price(r.get("今结算")),
                         "volume": _num(r.get("成交量(手)")), "open_interest": _num(r.get("持仓量"))})
    elif exchange == "CFFEX":
        table, url = _cffex_table(sess, ymd)
        header = [c.strip() for c in table[0]]
        for rec in table[1:]:
            code = (rec[0] if rec else "").strip()
            if not code or code in ("小计", "合计", "总计") or "-C-" in code or "-P-" in code:
                continue
            r = dict(zip(header, rec))
            rows.append({"symbol": code, "open": _price(r.get("今开盘")), "high": _price(r.get("最高价")),
                         "low": _price(r.get("最低价")), "close": _price(r.get("今收盘")),
                         "settle": _price(r.get("今结算")), "volume": _num(r.get("成交量")),
                         "open_interest": _num(r.get("持仓量"))})
    else:
        data, url = _gfex_rows(sess, ymd, 0)
        for r in data:
            rows.append({"symbol": str(r.get("varietyOrder", "")) + str(r.get("delivMonth", "")),
                         "open": _price(r.get("open")), "high": _price(r.get("high")), "low": _price(r.get("low")),
                         "close": _price(r.get("close")), "settle": _price(r.get("clearPrice")),
                         "volume": _num(r.get("volumn")), "open_interest": _num(r.get("openInterest"))})
    if not rows:
        raise ExchangeHttpError(f"{exchange} {ymd} 期货合约解析为 0")
    return rows, url


def options_daily(sess: BrowserHttpSession, day: date, exchange: str, product: str | None = None) -> tuple[list[dict[str, Any]], str]:
    """Official commodity / index option daily quotes (SHFE/INE/CZCE/CFFEX/GFEX)."""
    exchange = exchange.upper()
    if exchange not in FUTURES_EXCHANGES:
        raise ExchangeHttpError(f"{exchange} 官方期权日行情未接入")
    ymd = _ymd(day)
    rows: list[dict[str, Any]] = []
    if exchange in ("SHFE", "INE"):
        payload, url = _shfe_json(sess, exchange, "option/dailydata/kx", ymd, "o_curinstrument")
        skip = _shfe_ine_ids(sess, "option/dailydata/kx", ymd, "o_curinstrument", "PRODUCTID") if (exchange == "SHFE" and product is None) else set()
        sigma: dict[str, float] = {}
        for r in (payload or {}).get("o_cursigma", []) or []:
            sid = str(r.get("INSTRUMENTID", "")).strip()
            if sid in ("小计", "合计", "总计", ""):
                continue
            sigma[sid] = _num(r.get("SIGMA"))
        for r in (payload or {}).get("o_curinstrument", []):
            code = str(r.get("INSTRUMENTID", "")).strip()
            kind = {"1": "C", "2": "P"}.get(str(r.get("OPTIONSTYPE")))
            if kind is None or str(r.get("PRODUCTID", "")).strip() in skip:
                continue
            series = str(r.get("UNDERLYINGINSTRID", "")).strip()
            iv = sigma.get(series)
            rows.append({"symbol": code, "series": series, "option_type": kind,
                         "strike": _num(r.get("STRIKEPRICE")), "close": _price(r.get("CLOSEPRICE")),
                         "settle": _price(r.get("SETTLEMENTPRICE")), "volume": _num(r.get("VOLUME")),
                         "open_interest": _num(r.get("OPENINTEREST")), "delta": _num(r.get("DELTA")),
                         "iv_pct": None, "series_iv_pct": round(iv * 100.0, 4) if iv is not None else None})
    elif exchange == "CZCE":
        text, url = _czce_text(sess, "Option", "OptionDataDaily", ymd)
        if "无交易记录" in text:
            raise ExchangeHttpError(f"郑商所 {ymd} 无期权交易记录")
        _, table = _czce_table(text, "合约代码")
        for r in table:
            parsed = _OPTION_CODE.match(r.get("合约代码", ""))
            if not parsed:
                continue
            rows.append({"symbol": r["合约代码"], "series": parsed.group(1), "option_type": parsed.group(2),
                         "strike": _num(parsed.group(3)), "close": _price(r.get("今收盘")),
                         "settle": _price(r.get("今结算")), "volume": _num(r.get("成交量(手)")),
                         "open_interest": _num(r.get("持仓量")), "delta": _num(r.get("DELTA")),
                         "iv_pct": _num(r.get("隐含波动率")), "series_iv_pct": None})
    elif exchange == "CFFEX":
        table, url = _cffex_table(sess, ymd)
        header = [c.strip() for c in table[0]]
        for rec in table[1:]:
            code = (rec[0] if rec else "").strip()
            if "-C-" not in code and "-P-" not in code:
                continue
            parsed = _OPTION_CODE.match(code)
            if not parsed:
                continue
            r = dict(zip(header, rec))
            rows.append({"symbol": code, "series": parsed.group(1), "option_type": parsed.group(2),
                         "strike": _num(parsed.group(3)), "close": _price(r.get("今收盘")),
                         "settle": _price(r.get("今结算")), "volume": _num(r.get("成交量")),
                         "open_interest": _num(r.get("持仓量")), "delta": None,
                         "iv_pct": None, "series_iv_pct": None})
    else:
        data, url = _gfex_rows(sess, ymd, 1)
        for r in data:
            parsed = _OPTION_CODE.match(str(r.get("delivMonth", "")))
            if not parsed:
                continue
            rows.append({"symbol": r["delivMonth"], "series": parsed.group(1), "option_type": parsed.group(2),
                         "strike": _num(parsed.group(3)), "close": _price(r.get("close")),
                         "settle": _price(r.get("clearPrice")), "volume": _num(r.get("volumn")),
                         "open_interest": _num(r.get("openInterest")), "delta": _num(r.get("delta")),
                         "iv_pct": _num(r.get("impliedVolatility")), "series_iv_pct": None})
    if not rows:
        raise ExchangeHttpError(f"{exchange} {ymd} 期权合约解析为 0")
    return rows, url


def _fut_lookup_key(symbol: str, as_of_date: date) -> str:
    from .calendar import MarketCalendar
    m = re.match(r"^([A-Za-z]+)(\d{3,4})$", str(symbol).strip())
    if not m:
        return str(symbol).upper()
    yyyymm = MarketCalendar._contract_month_yyyymm(m.group(2), as_of_date)
    return f"{m.group(1).upper()}{yyyymm[2:]}"


def fetch_chain(product: str, cfg: dict[str, Any], trade_date: date, as_of_date: date,
                timeout_s: float = 15.0) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Assemble futures + options chain rows in the SnapshotEngine schema from official exchange files."""
    from .tqdata import parse_tq_option

    product = product.upper()
    exch = str(cfg["exch"]).upper()
    sess = BrowserHttpSession(timeout_s=timeout_s)
    # Futures and options daily files are independent: fetch both in parallel on this thread's helpers.
    from concurrent.futures import ThreadPoolExecutor
    with ThreadPoolExecutor(max_workers=2, thread_name_prefix="exchange-http") as ex:
        f_fut = ex.submit(futures_daily, sess, trade_date, exch, product)
        f_opt = ex.submit(options_daily, sess, trade_date, exch, product)
        fut_rows, fut_url = f_fut.result()
        opt_rows, opt_url = f_opt.result()

    fut_by_key: dict[str, dict[str, Any]] = {}
    fut_meta: list[dict[str, Any]] = []
    for r in fut_rows:
        sym = str(r.get("symbol", ""))
        m = re.match(r"^([A-Za-z]+)", sym)
        if not m or m.group(1).upper() != product:
            continue
        key = _fut_lookup_key(sym, as_of_date)
        price = r.get("settle") if r.get("settle") is not None else r.get("close")
        if price is None or price <= 0:
            continue
        fut_by_key[key] = r
        from .sources import canonical_to_tq_futures
        try:
            tq_sym = canonical_to_tq_futures(key, {product: {"exch": exch}})[0]
        except Exception:
            tq_sym = None
        fut_meta.append({"symbol": key, "tq_symbol": tq_sym, "settle": float(price), "last_price": r.get("close"),
                         "settlement_flag": True, "price_basis": "settle",
                         "volume": r.get("volume"), "open_interest": r.get("open_interest")})

    ts = f"{trade_date.isoformat()}T15:00:00+08:00"
    out: list[dict[str, Any]] = []
    for r in opt_rows:
        code = str(r.get("symbol", "")).strip()
        parsed = parse_tq_option(f"{exch}.{code}", as_of_date, None)
        if parsed is None or parsed["product"] != product:
            continue
        settle = r.get("settle") if r.get("settle") is not None else r.get("close")
        if settle is None or settle <= 0 or parsed["strike"] is None:
            continue
        fut = fut_by_key.get(parsed["underlying"])
        if not fut:
            continue
        iv_pct = r.get("iv_pct") if r.get("iv_pct") is not None else r.get("series_iv_pct")
        out.append({
            "symbol": code, "series": parsed["series_key"].lower(), "series_key": parsed["series_key"],
            "product": product, "option_type": parsed["option_type"], "strike": float(parsed["strike"]),
            "underlying": parsed["underlying"], "settle": float(settle), "last": r.get("close"),
            "settlement_flag": True, "price_basis": "settle", "bid": None, "ask": None,
            "volume": r.get("volume"), "open_interest": r.get("open_interest"),
            "delta": r.get("delta"), "delta_source": "exchange_http_options_daily" if r.get("delta") is not None else None,
            "iv_official": iv_pct, "series_iv_pct": r.get("series_iv_pct"),
            "underlying_price": float(fut["settle"]), "underlying_settlement_flag": True,
            "underlying_quote_ts": ts, "quote_ts": ts,
            "exchange": exch, "source": "exchange_http", "source_url": opt_url,
        })
    if not out:
        raise ExchangeHttpError(f"{product} {trade_date} 官方文件解析出 0 条期权链记录")
    meta = {
        "source": "exchange_http", "vendor": f"{exch.lower()}_official_daily", "trade_date": trade_date.isoformat(),
        "price_basis": "settle", "published_at": f"{trade_date.isoformat()}T19:00:00+08:00",
        "captured_at": iso_now(), "source_url": opt_url, "futures_source_url": fut_url, "exchange": exch,
        "mode": "exchange_http_eod", "session_window": cfg.get("session_window"), "limit_locked": False,
        "fut_contracts": fut_meta, "captured_in_tz": str(TZ_SHANGHAI),
    }
    return out, meta
