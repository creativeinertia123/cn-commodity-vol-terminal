from __future__ import annotations

import calendar as pycal
import re
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from .util import ROOT, TZ_SHANGHAI, atomic_write_json, load_json

TQ_CALENDAR_CACHE = "cache/tq_trading_calendar.json"


@dataclass
class MarketCalendar:
    """Trading calendar sourced from TqSdk get_trading_calendar.

    No manual holiday CSV or holiday JSON files are read. Programmatic TqSdk cache
    rows are used offline with provenance; dates outside cache use weekday fallback
    until refreshed. Holiday-eve night suspension is derived from TqSdk non-trading
    gaps longer than a normal weekend (gap > 3 calendar days).
    """

    root: Path = ROOT
    trading_flags: dict[str, bool] | None = None
    holidays: dict[str, set[date]] | None = None
    no_night_dates: set[date] | None = None

    def __post_init__(self) -> None:
        cache_path = self.root / TQ_CALENDAR_CACHE
        self.trading_flags = dict(self.trading_flags or {})
        self.calendar_source = "weekday_fallback_pending_tqsdk"
        self.fetched_at = None
        if not self.trading_flags and cache_path.exists():
            data = load_json(cache_path, {})
            if data.get("source") == "tqsdk.get_trading_calendar" and data.get("rows"):
                self.trading_flags = {str(r["date"]): bool(r["trading"]) for r in data["rows"]}
                self.calendar_source = "tqsdk.get_trading_calendar"
                self.fetched_at = data.get("fetched_at")
        elif self.trading_flags:
            self.calendar_source = "tqsdk.get_trading_calendar_explicit"
        self.holidays = {ex: set() for ex in ("SHFE", "DCE", "CZCE", "INE", "CFFEX", "GFEX")}
        for ds, is_tr in self.trading_flags.items():
            d = date.fromisoformat(ds)
            if not is_tr and d.weekday() < 5:
                for ex in self.holidays:
                    self.holidays[ex].add(d)
        self.no_night_dates = {date.fromisoformat(ds) for ds, tr in self.trading_flags.items()
                               if tr and self._gap_to_next(date.fromisoformat(ds), "SHFE") > 3}

    def apply_tq_rows(self, rows: list[dict[str, Any]], persist: bool = True, fetched_at: str | None = None) -> None:
        self.trading_flags = {str(r["date"]): bool(r["trading"]) for r in rows}
        self.calendar_source = "tqsdk.get_trading_calendar"
        self.fetched_at = fetched_at
        self.__post_init__()
        self.calendar_source = "tqsdk.get_trading_calendar"
        self.fetched_at = fetched_at
        if persist:
            p = self.root / TQ_CALENDAR_CACHE
            p.parent.mkdir(parents=True, exist_ok=True)
            all_dates = sorted(date.fromisoformat(ds) for ds in self.trading_flags)
            payload = {"source": "tqsdk.get_trading_calendar", "fetched_at": fetched_at or __import__("cnvol.util", fromlist=["iso_now"]).iso_now(),
                       "start_date": all_dates[0].isoformat() if all_dates else None,
                       "end_date": all_dates[-1].isoformat() if all_dates else None,
                       "rows": [{"date": ds, "trading": bool(tr)} for ds, tr in sorted(self.trading_flags.items())]}
            atomic_write_json(p, payload)

    def _gap_to_next(self, d: date, exchange: str = "SHFE") -> int:
        cur = d + timedelta(days=1)
        for _ in range(40):
            if self.is_trading_day(cur, exchange):
                return (cur - d).days
            cur += timedelta(days=1)
        return 40

    def is_no_night_eve(self, d: date, exchange: str = "SHFE") -> bool:
        return self.is_trading_day(d, exchange) and self._gap_to_next(d, exchange) > 3

    def is_trading_day(self, d: date, exchange: str = "SHFE") -> bool:
        if d.isoformat() in (self.trading_flags or {}):
            return bool(self.trading_flags[d.isoformat()])
        return d.weekday() < 5

    def next_trading_day(self, d: date, exchange: str = "SHFE", strictly_after: bool = True) -> date:
        cur = d + timedelta(days=1) if strictly_after else d
        while not self.is_trading_day(cur, exchange):
            cur += timedelta(days=1)
        return cur

    def prev_trading_day(self, d: date, exchange: str = "SHFE", strictly_before: bool = True) -> date:
        cur = d - timedelta(days=1) if strictly_before else d
        while not self.is_trading_day(cur, exchange):
            cur -= timedelta(days=1)
        return cur

    def trading_days_between(self, start: date, end: date, exchange: str = "SHFE") -> list[date]:
        if end < start:
            return []
        out, cur = [], start
        while cur <= end:
            if self.is_trading_day(cur, exchange):
                out.append(cur)
            cur += timedelta(days=1)
        return out

    def prior_month_dates(self, yyyymm: str) -> tuple[int, int, list[date]]:
        year, month = int(yyyymm[:4]), int(yyyymm[4:6])
        prev_last = date(year, month, 1) - timedelta(days=1)
        return prev_last.year, prev_last.month, list(range(1, prev_last.day + 1))

    @staticmethod
    def _contract_month_yyyymm(yyyymm_or_yym: str, as_of: date) -> str:
        s = str(yyyymm_or_yym).strip()
        if len(s) == 6 and s.isdigit():
            return s
        if len(s) == 4 and int(s[:2]) < 80:
            return f"{2000 + int(s[:2]):04d}{s[2:]}"
        if len(s) == 3:
            decade = (as_of.year // 10) * 10
            y0 = decade + int(s[0])
            candidates = [date(y0 + off, int(s[1:]), 1) for off in (-10, 0, 10)]
            best = min(candidates, key=lambda d: abs((d.year - as_of.year) * 12 + d.month - as_of.month))
            return f"{best.year:04d}{best.month:02d}"
        if len(s) == 4 and int(s[:2]) >= 80:
            return f"{1900 + int(s[:2]):04d}{s[2:]}"
        raise ValueError(f"Unsupported contract month code {yyyymm_or_yym!r}")

    def expiry_from_rule(self, rule: dict[str, Any], yyyymm_raw: str, exchange: str,
                         as_of: date) -> tuple[date, dict[str, Any]]:
        contract_yyyymm = self._contract_month_yyyymm(yyyymm_raw, as_of)
        rule_used = rule
        min_contract = rule.get("effective_contract_min")
        threshold = f"20{min_contract}" if min_contract and len(min_contract) == 4 else min_contract
        if min_contract and contract_yyyymm < threshold and rule.get("prior_rule"):
            rule_used = rule["prior_rule"]
        year, month = int(contract_yyyymm[:4]), int(contract_yyyymm[4:6])
        py, pm = (year - 1, 12) if month == 1 else (year, month - 1)
        last_day = date(py, pm, pycal.monthrange(py, pm)[1])
        days = self.trading_days_between(date(py, pm, 1), last_day, exchange)
        kind = rule_used["kind"]
        if kind == "last_n_trading_day_prior_month":
            n = int(rule_used["n"])
            if len(days) < n:
                raise ValueError(f"Only {len(days)} prior-month sessions for {contract_yyyymm}, need {n}")
            expiry = days[-n]
        elif kind == "nth_trading_day_prior_month":
            n = int(rule_used["n"])
            if len(days) < n:
                raise ValueError(f"Only {len(days)} prior-month sessions for {contract_yyyymm}, need {n}")
            expiry = days[n - 1]
        elif kind == "before_calendar_day_last_n":
            cutoff_day, n = int(rule_used["calendar_day"]), int(rule_used["n"])
            eligible = [d for d in days if d.day <= cutoff_day]
            if len(eligible) < n:
                raise ValueError(f"Only {len(eligible)} sessions before cutoff for {contract_yyyymm}, need {n}")
            expiry = eligible[-n]
        else:
            raise ValueError(f"Unsupported LTD rule kind {kind!r}")
        return expiry, {"rule_kind": kind, "contract_yyyymm": contract_yyyymm,
                        "derived": True, "explicit_master_override": False}

    def time_to_expiry(self, expiry: date, as_of: datetime, product_cfg: dict[str, Any]) -> tuple[float, dict[str, Any]]:
        local = as_of.astimezone(TZ_SHANGHAI)
        exch = product_cfg["exch"]
        today = local.date()
        close_t = time(15, 0)
        if expiry < today or (expiry == today and local.time() > close_t):
            return 0.0, {"status": "EXPIRED", "sessions_remaining": 0}
        annual = float(product_cfg.get("session_window", {}).get("annual_sessions", 243))
        if expiry == today:
            frac = max(0.0, (datetime.combine(today, close_t, tzinfo=TZ_SHANGHAI) - local).total_seconds() / 21600.0)
            return max(frac, 1e-6) / annual, {"status": "EXPIRY_DAY", "sessions_remaining": max(frac, 1e-6)}
        future_sessions = len(self.trading_days_between(today + timedelta(days=1), expiry, exch))
        day_close = datetime.combine(today, close_t, tzinfo=TZ_SHANGHAI)
        today_frac = 1.0
        if self.is_trading_day(today, exch) and local.time() < close_t:
            day_open = datetime.combine(today, time(9, 0), tzinfo=TZ_SHANGHAI)
            rem_secs = max(0.0, (day_close - local).total_seconds())
            today_frac = min(1.0, rem_secs / max((day_close - day_open).total_seconds(), 1.0)) if local.time() >= time(9, 0) else 1.0
        elif local.time() >= close_t:
            today_frac = 0.0
        sessions = today_frac + future_sessions
        return max(sessions / annual, 1e-6), {"status": "OK", "sessions_remaining": round(sessions, 6)}

    def active_window(self, as_of: datetime, product_cfg: dict[str, Any]) -> dict[str, Any]:
        local = as_of.astimezone(TZ_SHANGHAI)
        exch = product_cfg["exch"]
        sw = product_cfg["session_window"]
        d, t = local.date(), local.time()
        for a, b in sw["day"]:
            ta, tb = time.fromisoformat(a), time.fromisoformat(b)
            if self.is_trading_day(d, exch) and ta <= t <= tb:
                return {"open": True, "session": "day", "trading_day": d.isoformat(), "window_start": a, "window_end": b}
        ns, ne = sw.get("night_start"), sw.get("night_end")
        if ns and ne and self.is_trading_day(d, exch) and not self.is_no_night_eve(d, exch):
            tns, tne = time.fromisoformat(ns), time.fromisoformat(ne)
            if t >= tns:
                td = self.next_trading_day(d, exch, strictly_after=True)
                crosses = (tne.hour * 60 + tne.minute) <= (tns.hour * 60 + tns.minute)
                now_m, end_m = t.hour * 60 + t.minute, tne.hour * 60 + tne.minute
                if (not crosses and now_m <= end_m) or crosses:
                    return {"open": True, "session": "night", "trading_day": td.isoformat(), "window_start": ns, "window_end": ne}
        if ns and ne:
            prev = d - timedelta(days=1)
            tns, tne = time.fromisoformat(ns), time.fromisoformat(ne)
            crosses = (tne.hour * 60 + tne.minute) <= (tns.hour * 60 + tns.minute)
            if crosses and self.is_trading_day(prev, exch) and not self.is_no_night_eve(prev, exch) and t <= tne:
                td = self.next_trading_day(prev, exch, strictly_after=True)
                return {"open": True, "session": "night_cont", "trading_day": td.isoformat(), "window_start": ns, "window_end": ne}
        nxt = self.next_trading_day(d, exch, strictly_after=(not self.is_trading_day(d, exch) or t > time(15, 0)))
        return {"open": False, "session": None, "trading_day": nxt.isoformat()}

    def next_session_open(self, as_of: datetime, product_cfg: dict[str, Any]) -> datetime:
        local = as_of.astimezone(TZ_SHANGHAI)
        exch = product_cfg["exch"]
        sw = product_cfg["session_window"]
        cur = local.date()
        for offset in range(0, 30):
            d = cur + timedelta(days=offset)
            candidates: list[datetime] = []
            if self.is_trading_day(d, exch):
                for a, _ in sw["day"]:
                    candidates.append(datetime.combine(d, time.fromisoformat(a), tzinfo=TZ_SHANGHAI))
                if sw.get("night_start") and not self.is_no_night_eve(d, exch):
                    candidates.append(datetime.combine(d, time.fromisoformat(sw["night_start"]), tzinfo=TZ_SHANGHAI))
            for c in sorted(candidates):
                if c > local:
                    return c
        raise RuntimeError("No session opening found within 30 days")


def product_code_from_symbol(symbol: str) -> str:
    m = re.match(r"^(?:SHFE|INE|DCE|CZCE|GFEX|CFFEX)[.:]?([A-Za-z]+)", symbol, re.I)
    if m:
        return m.group(1).upper()
    m = re.match(r"^([A-Za-z]{1,3})", symbol)
    if not m:
        raise ValueError(f"Cannot extract product code from {symbol!r}")
    return m.group(1).upper()


def series_yyyymm(symbol_or_series: str, as_of: date, exch: str = "SHFE") -> str:
    s = str(symbol_or_series)
    s = s.split(".", 1)[-1]
    m = re.search(r"(\d{3,4})(?:MS|[-CP]|$)", s, re.I) or re.search(r"(\d{3,4})", s)
    if not m:
        raise ValueError(f"Cannot extract series month from {symbol_or_series!r}")
    return MarketCalendar._contract_month_yyyymm(m.group(1), as_of)
