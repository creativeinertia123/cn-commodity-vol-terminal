from __future__ import annotations

import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from .calendar import MarketCalendar, series_yyyymm
from .pricing import invert_tree_iv
from .sources import SourceRouter
from .util import ROOT, TZ_SHANGHAI, atomic_write_json, clean_json, iso_now, parse_ts, sha256_json, to_iso


def write_immutable_parquet(df: pd.DataFrame, directory: Path, prefix: str, metadata: dict[str, Any]) -> tuple[Path, str]:
    directory.mkdir(parents=True, exist_ok=True)
    clean = clean_json(df.to_dict("records")) if len(df) else []
    content_hash = sha256_json({"metadata": metadata, "rows": clean})
    fname = f"{prefix}_{content_hash[:16]}.parquet"
    path = directory / fname
    if not path.exists():
        table = pa.Table.from_pandas(df if len(df) else pd.DataFrame({"_empty": []}), preserve_index=False)
        existing_meta = table.schema.metadata or {}
        merged = {**existing_meta, b"cnvol_metadata": json.dumps(clean_json(metadata), ensure_ascii=False).encode("utf-8")}
        pq.write_table(table.replace_schema_metadata(merged), path)
    meta_path = path.with_suffix(".meta.json")
    if not meta_path.exists():
        atomic_write_json(meta_path, {**clean_json(metadata), "content_hash": content_hash, "file": path.name})
    return path, content_hash


class SnapshotEngine:
    """TqSdk snapshot clean, settlement flag rules, IV inversion and immutable Parquet evidence."""

    version = "1.1.0"

    def __init__(self, products_cfg: dict[str, dict[str, Any]], master, router: SourceRouter | None = None,
                 artifacts_dir: Path | None = None, calendar: MarketCalendar | None = None,
                 budgets: dict[str, Any] | None = None) -> None:
        self.products = products_cfg
        self.master = master
        self.router = router or SourceRouter(products_cfg)
        self.artifacts_dir = artifacts_dir or (ROOT / "artifacts")
        self.calendar = calendar or MarketCalendar()
        self.budgets = budgets or {}

    def run(self, product: str, as_of: datetime, mode: str = "eod") -> dict[str, Any]:
        cfg = self.products[product]
        raw_rows, meta, source_attempts = self.router.fetch_chain(product, as_of, mode)
        for r in raw_rows:
            r.setdefault("product", product)
            r.setdefault("exchange", cfg["exch"])
            r.setdefault("capture_timestamp", meta.get("captured_at", iso_now()))
        raw_df = pd.DataFrame(raw_rows)
        raw_meta = {"schema_version": "1.1.0", "product": product, "as_of": to_iso(as_of),
                    "captured_at": iso_now(), "source_meta": {k: v for k, v in meta.items() if k != "fut_contracts"},
                    "source_attempts": source_attempts, "raw_row_count": len(raw_df), "vendor": meta.get("vendor", "TqSdk")}
        raw_path, raw_hash = write_immutable_parquet(raw_df, self.artifacts_dir / "raw", f"{product}_{as_of.date()}", raw_meta)

        # Register TqSdk exchange master expiry dates into point-in-time master overrides (in memory).
        for series_m, exp_iso in (meta.get("tq_master_expiry_by_series_month") or {}).items():
            ym = series_m[len(product):] if series_m.startswith(product) else series_m
            self.master.set_tq_master_expiry(product, ym, exp_iso)

        fut_by_canon = {f["symbol"]: f for f in (meta.get("fut_contracts") or [])}
        grouped: dict[tuple[str, str | None], list[dict[str, Any]]] = {}
        for r in raw_rows:
            skey = str(r.get("series_key") or "").upper()
            exp_r = r.get("expiry")
            if not skey and r.get("underlying"):
                skey = str(r["underlying"]).upper()
            grouped.setdefault((skey, exp_r), []).append(r)

        cleaned: list[dict[str, Any]] = []
        rejects: list[dict[str, Any]] = list(meta.get("pre_rejects") or [])
        inv_summary: dict[str, int] = {}
        r_rate = float(self.budgets.get("risk_free_rate", 0.02))

        for (skey, exp_field), rows in sorted(grouped.items(), key=lambda kv: str(kv[0][0])):
            sample = rows[0]
            yyyymm = series_yyyymm(sample.get("underlying") or skey, as_of.date(), cfg["exch"])
            if exp_field:
                exp_iso = str(exp_field)[:10]
                exp_meta = {"derived": False, "explicit_master_override": True,
                            "rule_source": sample.get("expiry_master_source", "tqsdk_expire_datetime"),
                            "tq_expire_datetime": sample.get("tq_expire_datetime")}
            else:
                exp_iso, exp_meta = self.master.expiry_for_series(product, yyyymm, as_of)
            if exp_iso is None:
                for r in rows:
                    rejects.append({"symbol": r.get("symbol"), "reason_code": "EXPIRY_UNVERIFIED"})
                continue
            T, tmeta = self.calendar.time_to_expiry(date.fromisoformat(exp_iso), as_of, cfg)
            if T <= 0:
                for r in rows:
                    rejects.append({"symbol": r.get("symbol"), "reason_code": "EXPIRED_SERIES"})
                continue

            # Underlying price from TqSdk futures row (settlement if flagged, else last price as settlement).
            u_candidates = [_num(r.get("underlying_price")) for r in rows if _num(r.get("underlying_price"))]
            F = float(np.median(u_candidates)) if u_candidates else None
            uf = fut_by_canon.get(f"{product}{yyyymm[2:]}") or {}
            u_ts = uf.get("quote_ts") if uf else rows[0].get("underlying_quote_ts")
            u_basis = "tqsdk_underlying_settlement" if (uf.get("settlement_flag") or sample.get("underlying_settlement_flag")) else "tqsdk_underlying_last_as_settlement"
            if F is None or F <= 0:
                for r in rows:
                    rejects.append({"symbol": r.get("symbol"), "reason_code": "UNDERLYING_MISSING"})
                continue
            limit_locked = bool(meta.get("limit_locked", False))
            ssettle_ts = f"{meta['trade_date']}T15:00:00+08:00"
            for r in rows:
                sym = str(r["symbol"]).upper()
                side = str(r.get("option_type") or "").upper()
                strike = _num(r.get("strike"))
                if side not in ("C", "P") or strike is None or strike <= 0:
                    rejects.append({"symbol": sym, "reason_code": "BAD_CONTRACT_FIELDS"})
                    continue
                bid, ask, last = _num(r.get("bid")), _num(r.get("ask")), _num(r.get("last"))
                s_flag = bool(r.get("settlement_flag")) and _num(r.get("settle")) is not None
                if bid is not None and ask is not None and (bid <= 0 or ask <= 0 or ask < bid):
                    # Crossed book is rejected for non-settlement rows; settlement rows retain official settle but note flag.
                    if not s_flag:
                        rejects.append({"symbol": sym, "reason_code": "CROSSED_OR_NONPOSITIVE_QUOTE", "bid": bid, "ask": ask})
                        continue
                if s_flag and meta.get("mode") != "tqsdk_live":
                    price, basis_row, opt_ts = float(r["settle"]), "settle", ssettle_ts
                    u_qts_eff = ssettle_ts
                else:
                    # P3 rule: no settlement flag -> last price stands as settlement price.
                    if last is None or last <= 0:
                        rejects.append({"symbol": sym, "reason_code": "EMPTY_LAST_PRICE"})
                        continue
                    price, basis_row, opt_ts = float(last), "last_as_settlement", (r.get("quote_ts") or ssettle_ts)
                    u_qts_eff = u_ts
                    # Timestamp guard rejects underlying quotes arriving after option receipt time.
                    try:
                        if u_qts_eff and opt_qts_after(opt_ts, u_qts_eff):
                            rejects.append({"symbol": sym, "reason_code": "UNDERLYING_AFTER_OPTION_RECEIPT"})
                            continue
                    except Exception:
                        pass
                cp = 1.0 if side == "C" else -1.0
                floor = max(cp * (F - strike), 0.0)
                if price < floor - max(1e-6, 1e-5 * F):
                    rejects.append({"symbol": sym, "reason_code": "BELOW_IMMEDIATE_EXERCISE_FLOOR", "price": price, "floor": floor})
                    continue
                vol = _num(r.get("volume"))
                cleaned.append({
                    "symbol": sym, "tq_symbol": r.get("tq_symbol"), "product": product,
                    "series": str(r.get("series") or skey.lower()), "series_key": skey,
                    "underlying": f"{product.upper()}{yyyymm[2:]}", "underlying_tq_symbol": r.get("underlying_tq_symbol"),
                    "exchange": cfg["exch"], "expiry": exp_iso, "T": float(T),
                    "strike": float(strike), "option_type": side, "bid": bid, "ask": ask, "last": last,
                    "settle": float(price), "price": float(price), "price_basis": basis_row, "settlement_flag": bool(s_flag),
                    "volume": vol, "open_interest": _num(r.get("open_interest")),
                    "upper_limit": _num(r.get("upper_limit")), "lower_limit": _num(r.get("lower_limit")),
                    "delta_exchange": _num(r.get("delta")), "delta_source": r.get("delta_source"),
                    "iv_official": _num(r.get("iv_official")), "iv_ours": None,
                    "series_iv_pct": None, "style": cfg["style"],
                    "underlying_price": float(F), "underlying_basis": u_basis,
                    "underlying_ts": (u_qts_eff if basis_row != "settle" else ssettle_ts),
                    "last_exchange_quote_ts": r.get("last_exchange_quote_ts"),
                    "quote_ts": opt_ts, "source": meta["source"], "source_url": r.get("source_url") or meta.get("source_url"),
                    "published_at": meta.get("published_at"), "limit_locked": limit_locked,
                    "rule_meta": json.dumps(clean_json(exp_meta)),
                })

            # Vectorised LR IV inversion for iv_ours on this expiry group, stored alongside iv_official (null when absent).
            crows = [c for c in cleaned if c["series_key"] == skey and c["expiry"] == exp_iso]
            if crows:
                Fg = float(np.median([c["underlying_price"] for c in crows]))
                Tg = float(np.median([c["T"] for c in crows]))
                Kg = np.array([c["strike"] for c in crows], dtype=float)
                Pg = np.array([c["price"] for c in crows], dtype=float)
                Cg = np.array([c["option_type"] == "C" for c in crows], dtype=bool)
                try:
                    iv_arr, _, summary = invert_tree_iv(Pg, Fg, Kg, Tg, r_rate, Cg, crows[0]["style"], self.budgets)
                    for k, v in (summary or {}).items():
                        if str(k).startswith("n_") and isinstance(v, (int, float)):
                            inv_summary[k] = inv_summary.get(k, 0) + int(v)
                    for c, ivv in zip(crows, iv_arr):
                        c["iv_ours"] = float(ivv) if np.isfinite(ivv) and 0.005 < ivv < 3.0 else None
                except Exception:
                    for c in crows:
                        c["iv_ours"] = None

        clean_df = pd.DataFrame(cleaned)
        clean_path, clean_hash = write_immutable_parquet(
            clean_df, self.artifacts_dir / "cleaned", f"{product}_{as_of.date()}",
            {"raw_hash": raw_hash, "rejects": len(rejects), "clean_count": len(clean_df), "as_of": to_iso(as_of),
             "product": product, "vendor": meta.get("vendor", "TqSdk")})
        n_sflag = sum(1 for c in cleaned if c["settlement_flag"])
        frac_sflag = n_sflag / max(len(cleaned), 1)
        health = "green" if len(cleaned) >= 10 and frac_sflag >= 0.5 and not attempts_failed(source_attempts) else ("amber" if len(cleaned) >= 10 else "red")
        health_note = None
        if frac_sflag < 1.0 and len(cleaned) >= 10:
            health_note = f"{1.0 - frac_sflag:.1%} of cleaned rows lack settlement flag and use last price as settlement"
        if health == "red":
            health_note = health_note or "Insufficient clean TqSdk option rows"
        return {"schema_version": "1.1.0", "product": product, "as_of": to_iso(as_of), "rows": cleaned,
                "rejects": rejects, "source_meta": meta, "source_attempts": source_attempts,
                "raw_path": str(raw_path), "raw_sha256": raw_hash, "cleaned_path": str(clean_path),
                "cleaned_sha256": clean_hash, "health": health, "health_note": health_note,
                "settlement_flag_fraction": frac_sflag, "iv_inversion_summary": inv_summary,
                "row_count_raw": len(raw_rows), "row_count_clean": len(cleaned)}


def opt_qts_after(opt_ts: str, u_ts: str) -> bool:
    return parse_ts(u_ts) > parse_ts(opt_ts)


def _num(v: Any) -> float | None:
    try:
        f = float(v)
        return f if np.isfinite(f) else None
    except Exception:
        return None


def attempts_failed(attempts: list[dict[str, Any]]) -> bool:
    return any(a.get("ok") is False for a in attempts)
