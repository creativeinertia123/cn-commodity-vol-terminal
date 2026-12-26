from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from .calendar import MarketCalendar
from .util import ROOT, atomic_write_json, load_json, to_iso

DOMESTIC_EXCHANGES = {"INE", "SHFE", "DCE", "CZCE", "GFEX"}
EXCHANGE_SUFFIX = {".SHFE": "SHFE", ".SHF": "SHFE", ".INE": "INE", ".DCE": "DCE", ".CZC": "CZCE",
                   ".CZCE": "CZCE", ".GFEX": "GFEX"}
KNOWN_FOREIGN = {"CL", "BZ", "HO", "RB", "NG", "ES", "NQ", "YM", "RTY", "GC", "SI", "HG", "ZS", "ZW", "ZC",
                 "ZC", "ZL", "ZM", "USO", "SPY", "QQQ", "XAU", "XAG", "UKO", "WTI", "BRENT", "LME", "MGC"}
# Common domestic product prefixes used to reject foreign codes before master lookup.
DOMESTIC_PREFIX_EXCH: dict[str, str] = {}
for exch, codes in {
    "INE": "SC LU NR BC",
    "SHFE": "CU AL ZN PB NI SN AU AG RB RU BU FU SP SS AO BR AD HC OP",
    "DCE": "M Y A B P C CS JD LH I J JM L V PP EG EB PG LG RR FB BB",
    "CZCE": "TA MA SR CF RM OI PF SA UR FG ZC PK SH PX SF SM AP CJ CY PL PR",
    "GFEX": "SI LC PS PT PD",
}.items():
    for c in codes.split():
        DOMESTIC_PREFIX_EXCH.setdefault(c, exch)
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
    """Point-in-time product and contract master built from effective-dated rules and explicit overrides."""

    def __init__(self, products_cfg: dict[str, dict[str, Any]], calendar: MarketCalendar | None = None,
                 override_file: str | Path | None = None) -> None:
        self.products = products_cfg
        self.calendar = calendar or MarketCalendar()
        self.override_file = Path(override_file) if override_file else ROOT / "state/contract_master_overrides.json"
        self.overrides = load_json(self.override_file, {}) if self.override_file.exists() else {}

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
                ex_from_suffix = ex
                s = s[: -len(suffix)]
                break
        ex_prefix = None
        m_ex = re.match(r"^(SHFE|INE|DCE|CZCE|GFEX)[.:]", s)
        if m_ex:
            ex_prefix = m_ex.group(1)
            s = s[m_ex.end():]
        # Underlying option symbols use exchange convention hyphens or concatenation.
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
        if bare_upper in KNOWN_FOREIGN and prod not in self.products and DOMESTIC_PREFIX_EXCH.get(prod) is None:
            return ValidationResult(False, None, None, "FOREIGN_PRODUCT", f"{bare_upper} is a known non-China product")
        cfg = self.products.get(prod)
        exch = cfg["exch"] if cfg else DOMESTIC_PREFIX_EXCH.get(prod)
        hint = parsed.get("exchange_hint")
        if hint and exch and hint != exch:
            return ValidationResult(False, prod, hint, "EXCHANGE_MISMATCH", f"{prod} belongs to {exch}, not {hint}")
        if exch not in DOMESTIC_EXCHANGES or prod in KNOWN_FOREIGN and prod not in self.products and prod not in DOMESTIC_PREFIX_EXCH:
            return ValidationResult(False, prod or None, exch, "FOREIGN_PRODUCT", f"Product {raw!r} is outside China domestic exchanges")
        if not prod or not re.fullmatch(r"[A-Z]{1,3}", prod):
            return ValidationResult(False, None, exch, "UNRESOLVABLE_CODE", f"Cannot parse ticker {raw!r}")
        if exch not in DOMESTIC_EXCHANGES:
            return ValidationResult(False, prod, exch, "UNKNOWN_DOMESTIC_PRODUCT", f"Product {prod} is not in the point-in-time domestic master")
        if parsed["month_raw"]:
            if cfg is None:
                return ValidationResult(False, prod, exch, "PRODUCT_RULE_NOT_VERIFIED", f"{prod} lifecycle rule is not in verified master")
            exp, meta = self.expiry_for_series(prod, parsed["month_raw"], as_of)
            if exp is None:
                return ValidationResult(False, prod, exch, "EXPIRY_UNVERIFIED", meta.get("reason", "Expiry rule not verified"))
            expiry_date = date.fromisoformat(exp)
            if expiry_date <= local_date:
                return ValidationResult(False, prod, exch, "CONTRACT_EXPIRED", f"Contract expiry {exp} is not after {local_date}", exp)
            verified = "verified" if cfg and cfg.get("ltd_rule") else "unverified"
            return ValidationResult(True, prod, exch, "OK", "Domestic contract resolved through point-in-time master", exp, verified)
        if cfg is None:
            # A bare domestic product is valid only if its master rule exists, otherwise it is unresolvable for calibration.
            return ValidationResult(False, prod, exch, "PRODUCT_RULE_NOT_VERIFIED",
                                    f"{prod} is domestic but lacks a verified point-in-time lifecycle rule; cannot calibrate T safely")
        return ValidationResult(True, prod, exch, "OK", "Domestic product resolved through point-in-time master")

    def expiry_for_series(self, product: str, month_raw: str, as_of: datetime) -> tuple[str | None, dict[str, Any]]:
        prod = ALIASES.get(product.upper(), product.upper())
        cfg = self.products.get(prod)
        if not cfg:
            return None, {"reason": "Product absent from verified lifecycle master"}
        exch = cfg["exch"]
        key = f"{prod}{month_raw}".upper()
        ov = self.overrides.get(key) or self.overrides.get(f"{key}C")
        if ov and date.fromisoformat(ov["effective_from"]) <= as_of.date():
            return ov["expiry"], {"derived": False, "explicit_master_override": True, "citation": ov["citation"]}
        expiry, meta = self.calendar.expiry_from_rule(cfg["ltd_rule"], month_raw, exch, as_of.date())
        # Future rules whose historical boundary is incomplete: never apply silently to historical replays.
        if not cfg.get("rule_history_complete", True) and as_of.date().year < 2024:
            return None, {"reason": "Rule history before 2024 incomplete for this product; supply point-in-time master date", **meta}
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
            exp, meta = self.expiry_for_series(prod, p["month_raw"], as_of)
            if exp is None:
                return None
        expiry_date = date.fromisoformat(exp)
        return {"symbol": option_symbol.upper(), "product": prod, "exchange": exch, "expiry": exp,
                "style": style or (cfg["style"] if cfg else "american"),
                "ltd_rule_meta": meta if not explicit_expiry else {"explicit_master": True}}


class TickerValidator:
    def __init__(self, master: ContractMaster, config_dir: Path | None = None, root: Path | None = None) -> None:
        self.master = master
        self.root = root or ROOT
        self.cfg = load_json(self.root / "config/watchlist.json")
        self.user_file = self.root / self.cfg["user_store"]
        self.audit_file = self.root / self.cfg["audit_store"]

    def _user_entries(self) -> list[str]:
        return list(load_json(self.user_file, {"products": []}).get("products", []))

    def effective_watchlist(self) -> list[str]:
        fixed = list(self.cfg["fixed_defaults"])
        return fixed + [p for p in self._user_entries() if p not in fixed]

    def _audit(self, event: dict[str, Any]) -> None:
        from .util import append_jsonl
        append_jsonl(self.audit_file, {**event, "logged_at": to_iso(datetime.now().astimezone())})

    def submit(self, action: str, ticker: str, as_of: datetime) -> dict[str, Any]:
        res = self.master.validate(ticker, as_of)
        payload = {"approved": res.approved, "product": res.product, "exchange": res.exchange,
                   "reason_code": res.reason_code, "detail": res.detail, "expiry": res.expiry,
                   "rule_verification": res.rule_verification, "action": action, "input": ticker}
        entries = self._user_entries()
        fixed = set(self.cfg["fixed_defaults"])
        if action == "add" and res.approved and res.product:
            if res.product in fixed:
                payload["changed"] = False
                payload["detail"] += "; already in fixed watchlist"
            elif res.product not in entries:
                entries.append(res.product)
                atomic_write_json(self.user_file, {"products": entries, "updated_at": to_iso(as_of)})
                payload["changed"] = True
            else:
                payload["changed"] = False
        elif action == "remove":
            if res.product in fixed:
                payload["approved"] = False
                payload["changed"] = False
                payload["reason_code"] = "FIXED_WATCHLIST_PROTECTED"
                payload["detail"] = "Fixed watchlist products cannot be removed by user ticker removal"
            elif res.product in entries:
                entries.remove(res.product)
                atomic_write_json(self.user_file, {"products": entries, "updated_at": to_iso(as_of)})
                payload["changed"] = True
            else:
                payload["approved"] = False
                payload["changed"] = False
                payload["reason_code"] = "NOT_IN_USER_WATCHLIST"
        elif action not in ("add", "remove", "validate"):
            payload["approved"] = False
            payload["reason_code"] = "UNKNOWN_ACTION"
        self._audit(payload)
        return payload
