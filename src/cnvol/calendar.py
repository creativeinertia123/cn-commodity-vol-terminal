from __future__ import annotations

import calendar as pycal
import csv
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any

from .util import ROOT, TZ_SHANGHAI, load_json

DOLPHIN_MAP = {"SHFE": "SHFE.csv", "DCE": "DCE.csv", "CZCE": "CZCE.csv",
               "INE": "INE.csv", "CFFEX": "CFFEX.csv", "GFEX": "GFEX.csv"}


@dataclass
class MarketCalendar:
    root: Path = ROOT
    holidays: dict[str, set[date]] | None = None
    no_night_dates: set[date] | None = None

    def __post_init__(self) -> None:
        hdir = self.root / "calendars/holidays"
        self.holidays = {}
        for exch, fname in DOLPHIN_MAP.items():
            days: set[date] = set()
            with (hdir / fname).open(encoding="utf-8-sig", newline="") as fh:
                for row in csv.DictReader(fh):
                    val = (row.get("holidayDate") or next(iter(row.values()), "")).strip()
                    if not val:
                        continue
                    parts = val.replace("/", ".").replace("-", ".").split(".")
                    if len(parts) == 3:
                        days.add(date(int(parts[0]), int(parts[1]), int(parts[2])))
            self.holidays[exch] = days
        periods = load_json(self.root / "calendars/holiday_periods.json")
        self.no_night_dates = {date.fromisoformat(x["date"]) for x in periods["no_night_dates"]}

    def is_trading_day(self, d: date, exchange: str = "SHFE") -> bool:
        return d.weekday() < 5 and d not in self.holidays.get(exchange, set())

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
        """Trading sessions in [start, end] under exchange calendar."""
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
            year = 2000 + int(s[:2])
            return f"{year:04d}{s[2:]}"
        if len(s) == 3:
            decade = (as_of.year // 10) * 10
            y0 = decade + int(s[0])
            candidates = [date(y0 + off, int(s[1:]), 1) for off in (-10, 0, 10)]
            best = min(candidates, key=lambda d: abs((d.year - as_of.year) * 12 + d.month - as_of.month))
            return f"{best.year:04d}{best.month:02d}"
        if len(s) == 4 and int(s[:2]) >= 80:
            year = 1900 + int(s[:2])
            return f"{year:04d}{s[2:]}"
        raise ValueError(f"Unsupported contract month code {yyyymm_or_yym!r}")

    def expiry_from_rule(self, rule: dict[str, Any], yyyymm_raw: str, exchange: str,
                         as_of: date) -> tuple[date, dict[str, Any]]:
        contract_yyyymm = self._contract_month_yyyymm(yyyymm_raw, as_of)
        rule_used = rule
        min_contract = rule.get("effective_contract_min")
        # Compare full YYYYMM after normalisation; CZCE config uses YYMM threshold 2401.
        threshold = f"20{min_contract}" if min_contract and len(min_contract) == 4 else min_contract
        if min_contract and contract_yyyymm < threshold and rule.get("prior_rule"):
            rule_used = rule["prior_rule"]
        year, month = int(contract_yyyymm[:4]), int(contract_yyyymm[4:6])
        if month == 1:
            py, pm = year - 1, 12
        else:
            py, pm = year, month - 1
        _, _, _ = self.prior_month_dates(contract_yyyymm)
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
            cutoff_day = int(rule_used["calendar_day"])
            n = int(rule_used["n"])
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
        # Remaining full sessions after today's session plus current session fraction before close.
        if expiry == today:
            frac = max(0.0, (datetime.combine(today, close_t, tzinfo=TZ_SHANGHAI) - local).total_seconds() / (6 * 3600.0))
            sessions = max(frac, 1.0 / 243.0 * 243.0 * 0.0)  # exact calendar intraday fraction on expiry day
            sessions = max(sessions, 1e-6)
            return max(sessions / annual, 1e-6), {"status": "EXPIRY_DAY", "sessions_remaining": sessions}
        future_sessions = len(self.trading_days_between(today + timedelta(days=1), expiry, exch))
        day_close = datetime.combine(today, close_t, tzinfo=TZ_SHANGHAI)
        today_frac = 1.0
        if self.is_trading_day(today, exch) and local.time() < close_t:
            day_open = datetime.combine(today, time(9, 0), tzinfo=TZ_SHANGHAI)
            total_secs = (day_close - day_open).total_seconds()
            rem_secs = max(0.0, (day_close - local).total_seconds())
            today_frac = min(1.0, rem_secs / total_secs) if local.time() >= time(9, 0) else 1.0
        elif local.time() >= close_t:
            today_frac = 0.0
        sessions = today_frac + future_sessions
        return max(sessions / annual, 1e-6), {"status": "OK", "sessions_remaining": round(sessions, 6)}

    def active_window(self, as_of: datetime, product_cfg: dict[str, Any]) -> dict[str, Any]:
        local = as_of.astimezone(TZ_SHANGHAI)
        exch = product_cfg["exch"]
        sw = product_cfg["session_window"]
        d, t = local.date(), local.time()
        # Day session windows.
        for a, b in sw["day"]:
            ta, tb = time.fromisoformat(a), time.fromisoformat(b)
            if self.is_trading_day(d, exch) and ta <= t <= tb:
                return {"open": True, "session": "day", "trading_day": d.isoformat(), "window_start": a, "window_end": b}
        # Evening night session: 21:00 belongs to next trading day if today itself is a trading day and not holiday eve.
        ns, ne = sw.get("night_start"), sw.get("night_end")
        if ns and ne and self.is_trading_day(d, exch) and d not in self.no_night_dates:
            tns = time.fromisoformat(ns)
            tne = time.fromisoformat(ne)
            if t >= tns:
                td = self.next_trading_day(d, exch, strictly_after=True)
                # Cross-midnight windows close after midnight; same-day 23:00 close handled below.
                end_minutes = tne.hour * 60 + tne.minute
                now_minutes = t.hour * 60 + t.minute
                crosses_midnight = end_minutes <= tns.hour * 60 + tns.minute
                if not crosses_midnight and t <= tne:
                    return {"open": True, "session": "night", "trading_day": td.isoformat(), "window_start": ns, "window_end": ne}
                if crosses_midnight:
                    return {"open": True, "session": "night", "trading_day": td.isoformat(), "window_start": ns, "window_end": ne}
        # Post-midnight continuation: previous calendar evening must be a trading day and not holiday eve.
        if ns and ne:
            prev = d - timedelta(days=1)
            tne = time.fromisoformat(ne)
            tns = time.fromisoformat(ns)
            crosses_midnight = (tne.hour * 60 + tne.minute) <= (tns.hour * 60 + tns.minute)
            if crosses_midnight and self.is_trading_day(prev, exch) and prev not in self.no_night_dates and t <= tne:
                td = self.next_trading_day(prev, exch, strictly_after=True)
                return {"open": True, "session": "night_cont", "trading_day": td.isoformat(), "window_start": ns, "window_end": ne}
        return {"open": False, "session": None, "trading_day": self.next_trading_day(d, exch, strictly_after=(d in self.holidays.get(exch, set()) or d.weekday() >= 5 or t > time(15, 0))).isoformat()}

    def next_session_open(self, as_of: datetime, product_cfg: dict[str, Any]) -> datetime:
        local = as_of.astimezone(TZ_SHANGHAI)
        exch = product_cfg["exch"]
        sw = product_cfg["session_window"]
        cur = local.date()
        for offset in range(0, 20):
            d = cur + timedelta(days=offset)
            candidates: list[datetime] = []
            if self.is_trading_day(d, exch):
                for a, _ in sw["day"]:
                    candidates.append(datetime.combine(d, time.fromisoformat(a), tzinfo=TZ_SHANGHAI))
                if sw.get("night_start") and d not in self.no_night_dates:
                    # Evening session belongs to next trading day; it is a session opening at datetime d.
                    candidates.append(datetime.combine(d, time.fromisoformat(sw["night_start"]), tzinfo=TZ_SHANGHAI))
            for c in sorted(candidates):
                if c > local:
                    return c
        raise RuntimeError("No session opening found within 20 days")


def product_code_from_symbol(symbol: str) -> str:
    import re
    m = re.match(r"^(?:SHFE|INE|DCE|CZCE|GFEX)[.:]?([A-Za-z]+)", symbol, re.I)
    if m:
        return m.group(1).upper()
    m = re.match(r"^([A-Za-z]{1,3})", symbol)
    if not m:
        raise ValueError(f"Cannot extract product code from {symbol!r}")
    return m.group(1).upper()


def series_yyyymm(symbol_or_series: str, as_of: date, exch: str = "SHFE") -> str:
    import re
    m = re.match(r"^[A-Za-z]{1,3}[-_]?(\d{3,4})", symbol_or_series)
    if not m:
        raise ValueError(f"Cannot extract series month from {symbol_or_series!r}")
    return MarketCalendar._contract_month_yyyymm(m.group(1), as_of)
