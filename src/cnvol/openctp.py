from __future__ import annotations

import math
import re
import threading
import time
from datetime import date, datetime
from typing import Any
from urllib.parse import urlencode

from .http_client import BrowserHttpSession
from .util import TZ_SHANGHAI, iso_now

DICT_BASE_URL = "http://dict.openctp.cn"
TENCENT_INDEX_URL = "https://qt.gtimg.cn/q=sh000016,sh000300,sh000905,sh000852"
INDEX_PRODUCT_MAP = {"sh000016": "IH", "sh000300": "IF", "sh000905": "IC", "sh000852": "IM"}
CFFEX_INDEX_PRODUCTS = frozenset(INDEX_PRODUCT_MAP.values())
BASIS_HEADERS = [
    "Exchange", "Variety", "Contract", "Name", "Price", "Basis", "Annual Pct", "Volume",
    "Open Interest", "Expiry", "Days", "Update Time", "Update Date", "Trading Day",
]
# OpenCTP Data Center limits: <= 3 requests per second, <= 5 per minute concurrent, <= 15 total per minute.
RATE_MAX_PER_SECOND = 3
RATE_MAX_PER_MINUTE = 14
MAX_PRICE = 1e300


def _num(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, str):
        value = value.strip()
        if value in ("", "-"):
            return None
    try:
        f = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(f) or abs(f) >= MAX_PRICE:
        return None
    return f


def _parse_date(value: Any) -> date | None:
    if not value:
        return None
    s = str(value).strip()
    if "T" in s:
        s = s.split("T", 1)[0]
    for fmt in ("%Y-%m-%d", "%Y%m%d"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _contract_price(item: dict[str, Any]) -> float | None:
    # Same priority as the OpenCTP Basis page: last, previous close, previous settlement.
    for field in ("LastPrice", "PreClosePrice", "PreSettlementPrice"):
        v = _num(item.get(field))
        if v is not None and v > 0:
            return v
    return None


def _trim(v: float | None, nd: int = 4) -> str:
    if v is None or not math.isfinite(v):
        return "—"
    s = f"{v:.{nd}f}".rstrip("0").rstrip(".")
    return "0" if s in ("-0", "") else s


def _int_str(v: float | None) -> str:
    if v is None:
        return "—"
    return str(int(round(v)))


def _days_to_expiry(expire: date | None, base: date) -> int | None:
    if expire is None:
        return None
    return max(1, int(math.ceil((expire - base).days)))


def _nearest_by_product(items: list[dict[str, Any]], info_by_id: dict[str, dict[str, Any]]) -> dict[str, dict[str, Any]]:
    groups: dict[str, list[tuple[str, str, dict[str, Any]]]] = {}
    for it in items:
        info = info_by_id.get(str(it.get("InstrumentID", "")))
        if not info or str(info.get("ProductClass", "1")) != "1":
            continue
        prod = str(info.get("ProductID") or it.get("ProductID") or "")
        groups.setdefault(prod, []).append((str(info.get("ExpireDate") or "9999-12-31"), str(it.get("InstrumentID", "")), it))
    out: dict[str, dict[str, Any]] = {}
    for prod, lst in groups.items():
        lst.sort(key=lambda x: (x[0], x[1]))
        price = _contract_price(lst[0][2])
        if price is not None:
            out[prod] = {"price": price, "instrument_id": lst[0][1], "expire": lst[0][0]}
    return out


def build_basis_rows(prices: list[dict[str, Any]], instruments: list[dict[str, Any]],
                     index_prices: dict[str, float] | None = None, today: date | None = None) -> list[list[str]]:
    """Flat basis table sorted by exchange, variety and expiry (one group per exchange/variety pair)."""
    today = today or datetime.now(TZ_SHANGHAI).date()
    index_prices = index_prices or {}
    info_by_id = {str(i.get("InstrumentID", "")): i for i in instruments if i.get("InstrumentID")}
    valid = [p for p in prices
             if str(p.get("InstrumentID", "")) in info_by_id
             and str(info_by_id[str(p["InstrumentID"])].get("ProductClass", "1")) == "1"]
    nearest = _nearest_by_product(valid, info_by_id)
    keyed: list[tuple[tuple[str, str, str, str], list[str]]] = []
    for it in valid:
        iid = str(it.get("InstrumentID", ""))
        info = info_by_id[iid]
        prod = str(info.get("ProductID") or it.get("ProductID") or "")
        exch = str(it.get("ExchangeID") or info.get("ExchangeID") or "")
        expire_s = str(info.get("ExpireDate") or "")
        expire = _parse_date(expire_s)
        cur_price = _contract_price(it)
        near_price: float | None = None
        is_self = False
        if prod in CFFEX_INDEX_PRODUCTS and index_prices.get(prod):
            near_price = float(index_prices[prod])
        else:
            near = nearest.get(prod)
            near_price = near["price"] if near else None
            is_self = bool(near and near["instrument_id"] == iid)
        basis: float | None = None
        annual: float | None = None
        if near_price is not None and near_price > 0 and cur_price is not None:
            if is_self:
                basis = 0.0
                annual = 0.0
            else:
                base_day = _parse_date(it.get("TradingDay")) or today
                days = _days_to_expiry(expire, base_day)
                if days:
                    basis = cur_price - near_price
                    annual = (basis / near_price) * (365.0 / days) * 100.0
        rem_days = max(0, (expire - today).days) if expire is not None else None
        row = [
            exch,
            prod,
            iid,
            str(it.get("InstrumentName") or info.get("InstrumentName") or ""),
            _trim(cur_price),
            _trim(basis, 4),
            _trim(annual, 1),
            _int_str(_num(it.get("Volume"))),
            _int_str(_num(it.get("OpenInterest"))),
            expire_s or "—",
            str(rem_days) if rem_days is not None else "—",
            str(it.get("UpdateTime") or "-"),
            str(it.get("UpdateDate") or "-"),
            str(it.get("TradingDay") or "-"),
        ]
        keyed.append(((exch, prod, expire_s or "9999-12-31", iid), row))
    keyed.sort(key=lambda x: x[0])
    return [r for _, r in keyed]


class OpenCtpClient:
    """Rate-limited OpenCTP Data Center client (no registration, browser User-Agent on every call)."""

    def __init__(self, timeout_s: float = 15.0) -> None:
        self.session = BrowserHttpSession(timeout_s=timeout_s)
        self._lock = threading.Lock()
        self._recent: list[float] = []
        self.calls: list[dict[str, Any]] = []

    def _throttle(self) -> None:
        while True:
            wait = 0.0
            with self._lock:
                now = time.monotonic()
                self._recent = [t for t in self._recent if now - t < 60.0]
                in_second = [t for t in self._recent if now - t < 1.0]
                if len(self._recent) >= RATE_MAX_PER_MINUTE:
                    wait = 60.0 - (now - self._recent[0]) + 0.05
                elif len(in_second) >= RATE_MAX_PER_SECOND:
                    wait = 1.0 - (now - in_second[0]) + 0.05
                else:
                    self._recent.append(now)
                    return
            time.sleep(max(0.05, wait))

    def _get_json(self, path: str, params: dict[str, str]) -> dict[str, Any]:
        self._throttle()
        url = f"{DICT_BASE_URL}{path}?{urlencode(params)}"
        t0 = time.perf_counter()
        resp = self.session.request("GET", url, retries=2)
        resp.raise_for_status()
        body = resp.json()
        with self._lock:
            self.calls.append({"path": path, "status": resp.status_code,
                               "duration_ms": round((time.perf_counter() - t0) * 1000.0, 1)})
            self.calls = self.calls[-40:]
        if int(body.get("rsp_code", 1)) != 0:
            raise RuntimeError(f"openctp {path} rsp_code={body.get('rsp_code')} {body.get('rsp_message')}")
        return body

    def prices(self, types: str = "futures") -> list[dict[str, Any]]:
        return list(self._get_json("/prices", {"types": types}).get("data") or [])

    def instruments(self, types: str = "futures") -> list[dict[str, Any]]:
        return list(self._get_json("/instruments", {"types": types}).get("data") or [])

    def index_prices(self) -> dict[str, float]:
        self._throttle()
        resp = self.session.request("GET", TENCENT_INDEX_URL, retries=1)
        resp.raise_for_status()
        text = resp.content.decode("gbk", errors="ignore")
        out: dict[str, float] = {}
        for code, prod in INDEX_PRODUCT_MAP.items():
            m = re.search(rf'v_{code}="([^"]*)"', text)
            if not m:
                continue
            fields = m.group(1).split("~")
            if len(fields) > 3:
                v = _num(fields[3])
                if v is not None and v > 0:
                    out[prod] = v
        return out


def build_basis_table(client: OpenCtpClient | None = None, today: date | None = None) -> dict[str, Any]:
    client = client or OpenCtpClient()
    updated_at = iso_now()
    try:
        prices = client.prices("futures")
        instruments = client.instruments("futures")
        try:
            index_prices = client.index_prices()
        except Exception:
            index_prices = {}
        rows = build_basis_rows(prices, instruments, index_prices, today=today)
        return {"headers": list(BASIS_HEADERS), "rows": rows, "updated_at": updated_at,
                "source": "openctp", "error": None, "count": len(rows)}
    except Exception as exc:  # noqa: BLE001
        return {"headers": list(BASIS_HEADERS), "rows": [], "updated_at": updated_at,
                "source": "openctp", "error": f"{type(exc).__name__}: {str(exc)[:240]}", "count": 0}
