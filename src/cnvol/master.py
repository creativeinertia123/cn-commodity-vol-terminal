from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .calendar import MarketCalendar
from .util import ROOT, atomic_write_json, load_json, to_iso

COMMODITY_DOMESTIC_EXCHANGES = {"INE", "SHFE", "DCE", "CZCE", "GFEX"}
DOMESTIC_EXCHANGES = COMMODITY_DOMESTIC_EXCHANGES | {"CFFEX"}
EXCHANGE_SUFFIX = {".SHFE": "SHFE", ".SHF": "SHFE", ".INE": "INE", ".DCE": "DCE", ".CZC": "CZCE",
                   ".CZCE": "CZCE", ".GFEX": "GFEX"}
KNOWN_FOREIGN = {"CL", "BZ", "HO", "NG", "ES", "NQ", "YM", "RTY", "GC", "HG", "ZS", "ZW", "ZL", "ZM",
                 "USO", "SPY", "QQQ", "XAU", "XAG", "UKO", "WTI", "BRENT", "LME", "MGC"}
DOMESTIC_PREFIX_EXCH: dict[str, str] = {}


def _load_registry_maps(root: Path = ROOT) -> dict[str, dict[str, Any]]:
    reg = load_json(root / "config/product_registry.json", {}) or load_json(ROOT / "config/product_registry.json", {})
    out = {}
    for e in reg.get("entries", []):
        out[e["symbol"]] = e
        DOMESTIC_PREFIX_EXCH.setdefault(e["symbol"], e["exchange"])
    return out


for _ex, _codes in {
    "INE": "SC LU NR BC", "SHFE": "CU AL ZN PB NI SN AU AG RB RU BU FU SP SS AO BR AD HC OP",
    "DCE": "M Y A B P C CS JD LH I J JM L V PP EG EB PG LG RR FB BB BZ",
    "CZCE": "TA MA SR CF RM OI PF SA UR FG ZC PK SH PX SF SM AP CJ CY PL PR JR LR PM RI RS WH ZC",
    "GFEX": "SI LC PS PT PD LI",
}.items():
    for _c in _codes.split():
        DOMESTIC_PREFIX_EXCH.setdefault(_c, _ex)

ALIASES = {"ZINC": "ZN", "COPPER": "CU", "CRUDE": "SC", "SOYMEAL": "M", "METHANOL": "MA", "POLYPROPYLENE": "PP"}


@dataclass(frozen=True)
class ValidationResult:
    approved: bool
    product: str | None
    exchange: str | None
    reason_code: str
    detail: str
    expiry: str | None = None
    rule_verification: str = "verified"


class ContractMaster:
    """Point-in-time master combining verified rules with TqSdk exchange expiry overrides."""

    def __init__(self, products_cfg: dict[str, dict[str, Any]], calendar: MarketCalendar | None = None,
                 override_file: str | Path | None = None) -> None:
        self.products = products_cfg
        self.calendar = calendar or MarketCalendar()
        self.override_file = Path(override_file) if override_file else ROOT / "state/contract_master_overrides.json"
        self.overrides = load_json(self.override_file, {}) if self.override_file.exists() else {}
        self.registry = _load_registry_maps(ROOT)
        self.tq_master_dates: dict[str, dict[str, str]] = {}

    def set_tq_master_expiry(self, product: str, month_or_yyyymm: str, expiry_iso: str) -> None:
        prod = ALIASES.get(product.upper(), product.upper())
        digits = "".join(ch for ch in str(month_or_yyyymm) if ch.isdigit())
        yyyymm = self.calendar._contract_month_yyyymm(digits or str(month_or_yyyymm), date.fromisoformat(expiry_iso[:7] + "-01"))
        key = f"{prod}{yyyymm[2:]}"
        self.tq_master_dates.setdefault(prod, {})[key] = expiry_iso

    def add_override(self, symbol: str, product: str, exchange: str, expiry: str, as_of: str,
                     effective_from: str, citation: str, style: str = "american") -> None:
        self.overrides[symbol.upper()] = {"symbol": symbol.upper(), "product": product.upper(), "exchange": exchange.upper(),
                                          "expiry": expiry, "as_of": as_of, "effective_from": effective_from,
                                          "citation": citation, "style": style, "explicit_master": True}
        atomic_write_json(self.override_file, self.overrides)

    @staticmethod
    def parse_symbol(raw: str) -> dict[str, Any]:
        s = raw.strip().upper().replace("_", "")
        ex_from_suffix = None
        for suffix, ex in EXCHANGE_SUFFIX.items():
            if s.endswith(suffix):
                ex_from_suffix, s = ex, s[: -len(suffix)]
                break
        ex_prefix = None
        m_ex = re.match(r"^(SHFE|INE|DCE|CZCE|GFEX|CFFEX)[.:]", s)
        if m_ex:
            ex_prefix, s = m_ex.group(1), s[m_ex.end():]
        m = re.match(r"^([A-Z]{1,3})[-]?(\d{3,4})(?:[-]?(MS)?[-]?([CP])[-]?(\d+(?:\.\d+)?))?$", s)
        if not m:
            m2 = re.match(r"^([A-Z]{1,3})[-]?(\d{3,4})$", s)
            if m2:
                return {"product": m2.group(1), "series_raw": m2.group(1) + m2.group(2),
                        "month_raw": m2.group(2), "kind": "product_or_future",
                        "exchange_hint": ex_prefix or ex_from_suffix}
            return {"product": s, "series_raw": None, "month_raw": None, "kind": "bare", "exchange_hint": ex_prefix or ex_from_suffix}
        prod, mon, ms, cp, strike = m.groups()
        return {"product": prod, "series_raw": prod + mon, "month_raw": mon, "kind": "option" if cp else "future",
                "option_type": cp, "series_option": bool(ms), "strike": float(strike) if strike else None,
                "exchange_hint": ex_prefix or ex_from_suffix}

    def validate(self, raw: str, as_of: datetime) -> ValidationResult:
        local_date = as_of.date()
        parsed = self.parse_symbol(raw)
        prod = ALIASES.get(parsed["product"], parsed["product"])
        bare_upper = raw.strip().upper()
        if bare_upper in KNOWN_FOREIGN and prod not in self.products and prod not in DOMESTIC_PREFIX_EXCH:
            return ValidationResult(False, None, None, "FOREIGN_PRODUCT", f"{bare_upper} is a known non-China product")
        reg_entry = self.registry.get(prod)
        cfg = self.products.get(prod)
        exch = (cfg["exch"] if cfg else (reg_entry["exchange"] if reg_entry else DOMESTIC_PREFIX_EXCH.get(prod)))
        hint = parsed.get("exchange_hint")
        if hint and exch and hint != exch:
            return ValidationResult(False, prod, hint, "EXCHANGE_MISMATCH", f"{prod} belongs to {exch}, not {hint}")
        if exch not in DOMESTIC_EXCHANGES or prod in KNOWN_FOREIGN and prod not in self.products and prod not in DOMESTIC_PREFIX_EXCH:
            return ValidationResult(False, prod or None, exch, "FOREIGN_PRODUCT", f"Product {raw!r} is outside China domestic exchanges")
        if not prod or not re.fullmatch(r"[A-Z]{1,3}", prod):
            return ValidationResult(False, None, exch, "UNRESOLVABLE_CODE", f"Cannot parse ticker {raw!r}")
        if exch == "CFFEX":
            return ValidationResult(False, prod, exch, "FINANCIAL_FUTURES_OUTSIDE_COMMODITY_SCOPE",
                                    f"{prod} is a CFFEX financial futures ticker in the TqSdk registry, outside commodity calibration scope")
        if exch not in DOMESTIC_EXCHANGES:
            return ValidationResult(False, prod, exch, "UNKNOWN_DOMESTIC_PRODUCT", f"Product {prod} not in TqSdk domestic registry")
        if parsed["month_raw"]:
            if cfg is None:
                return ValidationResult(False, prod, exch, "PRODUCT_RULE_NOT_VERIFIED", f"{prod} lifecycle rule is unverified in TqSdk registry")
            exp, meta = self.expiry_for_series(prod, parsed["month_raw"], as_of)
            if exp is None:
                return ValidationResult(False, prod, exch, "EXPIRY_UNVERIFIED", meta.get("reason", "Expiry rule not verified"))
            expiry_date = date.fromisoformat(exp)
            if expiry_date <= local_date:
                return ValidationResult(False, prod, exch, "CONTRACT_EXPIRED", f"Contract expiry {exp} is not after {local_date}", exp)
            return ValidationResult(True, prod, exch, "OK", "Domestic contract resolved through point-in-time master", exp, "verified")
        if cfg is None:
            return ValidationResult(False, prod, exch, "PRODUCT_RULE_NOT_VERIFIED",
                                    f"{prod} is listed in TqSdk domestic registry but its lifecycle rule is unverified; calibration fails closed")
        return ValidationResult(True, prod, exch, "OK", "Domestic product resolved through verified master")

    def expiry_for_series(self, product: str, month_raw: str, as_of: datetime) -> tuple[str | None, dict[str, Any]]:
        prod = ALIASES.get(product.upper(), product.upper())
        cfg = self.products.get(prod)
        if not cfg:
            return None, {"reason": "Product lifecycle rule unverified; calibration fails closed"}
        exch = cfg["exch"]
        key = f"{prod}{self.calendar._contract_month_yyyymm(month_raw, as_of.date())[2:]}"
        ov = self.overrides.get(key) or self.overrides.get(f"{key}C")
        if ov and date.fromisoformat(ov["effective_from"]) <= as_of.date():
            return ov["expiry"], {"derived": False, "explicit_master_override": True, "citation": ov["citation"]}
        tq_exp = (self.tq_master_dates.get(prod) or {}).get(key)
        if tq_exp:
            return tq_exp, {"derived": False, "explicit_master_override": True, "rule_source": "tqsdk_expire_datetime",
                            "citation": "TqSdk query_symbol_info expire_datetime"}
        if (cfg.get("ltd_rule") or {}).get("kind") == "tqsdk_expire_datetime":
            return None, {"reason": "TqSdk expire_datetime not yet loaded for this series", "rule_source": "tqsdk_expire_datetime",
                          "derived": False, "explicit_master_override": False}
        expiry, meta = self.calendar.expiry_from_rule(cfg["ltd_rule"], month_raw, exch, as_of.date())
        if not cfg.get("rule_history_complete", True) and as_of.date().year < 2024:
            return None, {"reason": "Rule history before 2024 incomplete; TqSdk master date required", **meta}
        return expiry.isoformat(), meta

    def contract_record(self, option_symbol: str, as_of: datetime, style: str | None = None,
                        explicit_expiry: str | None = None) -> dict[str, Any] | None:
        p = self.parse_symbol(option_symbol)
        if p["kind"] != "option":
            return None
        prod = p["product"]
        cfg = self.products.get(prod)
        exch = cfg["exch"] if cfg else p["exchange_hint"]
        if explicit_expiry:
            exp = explicit_expiry
        else:
            exp, _ = self.expiry_for_series(prod, p["month_raw"], as_of)
            if exp is None:
                return None
        return {"symbol": option_symbol.upper(), "product": prod, "exchange": exch, "expiry": exp,
                "style": style or (cfg["style"] if cfg else "american"), "ltd_rule_meta": {"explicit_master": True}}


class TickerValidator:
    def __init__(self, master: ContractMaster, config_dir: Path | None = None, root: Path | None = None) -> None:
        self.master = master
        self.root = root or ROOT
        cfg_path = self.root / "config/watchlist.json"
        if not cfg_path.exists():
            cfg_path = ROOT / "config/watchlist.json"
        self.cfg = load_json(cfg_path)
        self.user_file = self.root / self.cfg.get("user_store", "state/watchlist_user.json")
        self.audit_file = self.root / self.cfg.get("audit_store", "state/watchlist_audit.jsonl")
        self.registry = master.registry if master.registry else _load_registry_maps(self.root)

    def _confirmed_records(self) -> list[dict[str, Any]]:
        data = load_json(self.user_file, {})
        conf = data.get("confirmed")
        if conf is None:
            legacy = data.get("products", [])
            return [{"symbol": s, "source": "legacy_user_store", "date": str(data.get("updated_at", ""))[:10]} for s in legacy]
        return [c if isinstance(c, dict) else {"symbol": str(c), "source": "legacy", "date": ""} for c in conf]

    def _user_entries(self) -> list[str]:
        return [c["symbol"] for c in self._confirmed_records() if c.get("symbol")]

    def effective_watchlist(self) -> list[str]:
        user = self._user_entries()
        # G06: watchlist_user.confirmed supersedes seed when non-empty.
        if user:
            return list(dict.fromkeys(user))
        return list(dict.fromkeys(self.cfg.get("fixed_defaults", [])))

    def _audit(self, event: dict[str, Any]) -> None:
        from .util import append_jsonl
        append_jsonl(self.audit_file, {**event, "logged_at": to_iso(datetime.now().astimezone())})

    def _write_confirmed(self, recs: list[dict[str, Any]], as_of: datetime) -> None:
        atomic_write_json(self.user_file, {"store_name": "watchlist_user", "confirmed": recs, "updated_at": to_iso(as_of)})

    def submit(self, action: str, ticker: str, as_of: datetime, source: str = "user_command") -> dict[str, Any]:
        res = self.master.validate(ticker, as_of)
        prod = res.product
        in_registry = bool(prod and prod in self.registry)
        selectable_unverified = (not res.approved and in_registry and action in ("add", "select")
                                 and res.reason_code in ("PRODUCT_RULE_NOT_VERIFIED", "FINANCIAL_FUTURES_OUTSIDE_COMMODITY_SCOPE"))
        approved_for_watchlist = res.approved or selectable_unverified
        payload = {"approved": approved_for_watchlist, "product": prod, "exchange": res.exchange,
                   "reason_code": res.reason_code, "detail": res.detail, "expiry": res.expiry,
                   "rule_verification": res.rule_verification, "action": action, "input": ticker,
                   "calibration_approved": res.approved, "in_tqsdk_registry": in_registry}
        recs = self._confirmed_records()
        fixed = set(self.cfg.get("fixed_defaults", []))
        changed = False
        if action in ("add", "select") and approved_for_watchlist and prod:
            existing = next((c for c in recs if c.get("symbol") == prod), None)
            if existing:
                payload["changed"] = False
                payload["detail"] = payload["detail"] + "; already in watchlist_user.confirmed"
            else:
                recs.append({"symbol": prod, "source": source, "date": as_of.date().isoformat(), "as_of": to_iso(as_of)})
                self._write_confirmed(recs, as_of)
                payload["changed"] = True
            payload["supersedes_seed"] = True
        elif action == "remove":
            before_n = len(recs)
            if prod in fixed and not any(c.get("symbol") == prod for c in recs):
                payload["approved"] = False
                payload["changed"] = False
                payload["reason_code"] = "FIXED_WATCHLIST_PROTECTED"
                payload["detail"] = "Seed watchlist product cannot be removed; remove a user-confirmed selection instead"
            else:
                recs = [c for c in recs if c.get("symbol") != prod]
                changed = len(recs) != before_n
                if changed:
                    self._write_confirmed(recs, as_of)
                payload["changed"] = changed
                if not changed:
                    payload["approved"] = False
                    payload["reason_code"] = "NOT_IN_USER_WATCHLIST"
        elif action not in ("add", "select", "remove", "validate"):
            payload["approved"] = False
            payload["reason_code"] = "UNKNOWN_ACTION"
        self._audit(payload)
        return payload
