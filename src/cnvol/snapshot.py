from __future__ import annotations

import hashlib
import json
from datetime import date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from .calendar import MarketCalendar, series_yyyymm
from .sources import SourceRouter
from .util import ROOT, TZ_SHANGHAI, clean_json, dumps, iso_now, sha256_bytes, sha256_json, to_iso


def write_immutable_parquet(df: pd.DataFrame, directory: Path, prefix: str, metadata: dict[str, Any]) -> tuple[Path, str]:
    directory.mkdir(parents=True, exist_ok=True)
    clean = clean_json(df.to_dict("records"))
    content_hash = sha256_json({"metadata": metadata, "rows": clean})
    fname = f"{prefix}_{content_hash[:16]}.parquet"
    path = directory / fname
    if not path.exists():
        table = pa.Table.from_pandas(df, preserve_index=False)
        existing_meta = table.schema.metadata or {}
        merged = {**existing_meta, b"cnvol_metadata": json.dumps(clean_json(metadata), ensure_ascii=False).encode("utf-8")}
        pq.write_table(table.replace_schema_metadata(merged), path)
    meta_path = path.with_suffix(".meta.json")
    if not meta_path.exists():
        from .util import atomic_write_json
        atomic_write_json(meta_path, {**clean_json(metadata), "content_hash": content_hash, "file": path.name})
    return path, content_hash


class SnapshotEngine:
    """Stateless snapshot clean, timestamp synchronisation and immutable persistence."""

    version = "1.0.0"

    def __init__(self, products_cfg: dict[str, dict[str, Any]], master, router: SourceRouter | None = None,
                 artifacts_dir: Path | None = None, calendar: MarketCalendar | None = None) -> None:
        self.products = products_cfg
        self.master = master
        self.router = router or SourceRouter(products_cfg)
        self.artifacts_dir = artifacts_dir or (ROOT / "artifacts")
        self.calendar = calendar or MarketCalendar()

    def run(self, product: str, as_of: datetime, mode: str = "eod") -> dict[str, Any]:
        cfg = self.products[product]
        raw_rows, meta, source_attempts = self.router.fetch_chain(product, as_of, mode)
        price_basis = meta.get("price_basis", "settle")
        # Enrich raw rows with provenance before writing immutable capture.
        for r in raw_rows:
            r.setdefault("product", product)
            r.setdefault("exchange", cfg["exch"])
            r.setdefault("capture_timestamp", meta.get("captured_at", iso_now()))
        raw_df = pd.DataFrame(raw_rows)
        raw_meta = {"schema_version": "1.0.0", "product": product, "as_of": to_iso(as_of),
                    "captured_at": iso_now(), "source_meta": meta, "source_attempts": source_attempts,
                    "raw_row_count": len(raw_df)}
        raw_path, raw_hash = write_immutable_parquet(raw_df, self.artifacts_dir / "raw", f"{product}_{as_of.date()}", raw_meta)

        # Official futures map is used for EOD underlying settlement and official position metadata where available.
        fut_map: dict[str, dict[str, Any]] = {}
        if price_basis == "settle" and cfg["exch"] != "DCE":
            try:
                fut_map = self.router.official_futures_map(cfg["exch"], date.fromisoformat(meta["trade_date"]))
            except Exception:
                fut_map = {}

        # Group by series; for EOD non-DCE fetch official futures underlying settle from fut_map, fallback to Sina mid map.
        sina_fut_cache: dict[str, dict[str, Any]] = {}
        cleaned: list[dict[str, Any]] = []
        rejects: list[dict[str, Any]] = []
        grouped: dict[str, list[dict[str, Any]]] = {}
        for r in raw_rows:
            key = str(r.get("series") or "") + ("|MS" if "MS" in str(r.get("series", "")).upper()[len(r.get("series", "sc")):] else "")
            # Standard series grouping by product letters + digits (MS series kept separate when suffix present).
            import re
            sm = re.match(r"^([A-Za-z]+\d{3,4})(MS)?", str(r.get("series") or r["symbol"]), re.I)
            skey = (sm.group(1).upper() + (sm.group(2).upper() if sm.group(2) else "")) if sm else str(r["series"]).upper()
            grouped.setdefault(skey, []).append(r)

        for skey, rows in sorted(grouped.items()):
            sample = rows[0]
            try:
                yyyymm = series_yyyymm(skey, as_of.date(), cfg["exch"])
            except Exception as exc:
                for r in rows:
                    rejects.append({"symbol": r.get("symbol"), "reason_code": "BAD_SERIES_CODE", "detail": str(exc)[:120]})
                continue
            exp_iso, exp_meta = self.master.expiry_for_series(product, yyyymm, as_of)
            if exp_iso is None:
                for r in rows:
                    rejects.append({"symbol": r.get("symbol"), "reason_code": "EXPIRY_UNVERIFIED", "detail": exp_meta.get("reason", "")})
                continue
            T, tmeta = self.calendar.time_to_expiry(date.fromisoformat(exp_iso), as_of, cfg)
            if T <= 0:
                for r in rows:
                    rejects.append({"symbol": r.get("symbol"), "reason_code": "EXPIRED_SERIES", "detail": exp_iso})
                continue
            # Underlying price timestamp-synchronised with options.
            sina_fut = rows[0].get("underlying_price")
            sina_fut_ts = rows[0].get("underlying_quote_ts")
            f_map_key = product.upper() + yyyymm[2:]
            underlying_row = fut_map.get(f_map_key) or {}
            F = None
            u_basis = None
            u_ts = None
            opt_ts_str = rows[0].get("quote_ts")
            try:
                opt_ts = parse_ts_iso(opt_ts_str)
            except Exception:
                opt_ts = as_of
            if price_basis == "settle":
                # Exchange-published settlement IV uses underlying futures settlement; Sina underlying must not be newer than option cutoff.
                F = _num(underlying_row.get("settle")) or _num(underlying_row.get("close"))
                u_basis = "underlying_settle"
                u_ts = f"{meta['trade_date']}T15:00:00+08:00"
                if F is None and sina_fut is not None:
                    F, u_basis, u_ts = sina_fut, "sina_underlying_fallback_indicative", sina_fut_ts
            else:
                # Synchronise by choosing quote with timestamp <= option quote time.
                F, u_basis, u_ts = sina_fut, "sina_mid_or_last", sina_fut_ts
                if u_ts:
                    try:
                        if parse_ts_iso(u_ts) > opt_ts:
                            u_basis = "underlying_after_option_clock_skew_rejected"
                            F = None
                    except Exception:
                        pass
                if F is None:
                    F = _num(underlying_row.get("settle")) or _num(underlying_row.get("close"))
                    u_basis, u_ts = "prior_underlying_settle_sync_fallback", f"{meta['trade_date']}T15:00:00+08:00"
            if F is None or F <= 0:
                for r in rows:
                    rejects.append({"symbol": r.get("symbol"), "reason_code": "UNDERLYING_MISSING_OR_UNSYNCED"})
                continue
            limit_locked = bool(meta.get("limit_locked", False))
            two_sided = 0
            for r in rows:
                bid, ask = _num(r.get("bid")), _num(r.get("ask"))
                if bid and ask and ask >= bid:
                    two_sided += 1
            if two_sided >= max(4, int(0.2 * len(rows))):
                limit_locked = False

            for r in rows:
                sym = str(r["symbol"]).upper()
                side = str(r.get("option_type") or "").upper()
                if side not in ("C", "P"):
                    import re
                    m = re.search(r"([CP])$", sym) or re.search(r"-([CP])-", sym)
                    side = m.group(1) if m else ""
                strike = _num(r.get("strike"))
                bid, ask, last, settle = [_num(r.get(k)) for k in ("bid", "ask", "last", "settle")]
                if side not in ("C", "P") or strike is None or strike <= 0:
                    rejects.append({"symbol": sym, "reason_code": "BAD_CONTRACT_FIELDS"})
                    continue
                if price_basis == "settle" and settle is not None:
                    mid = settle
                    basis_row = "settle"
                elif bid and ask:
                    if bid <= 0 or ask <= 0 or ask < bid:
                        rejects.append({"symbol": sym, "reason_code": "CROSSED_OR_NONPOSITIVE_QUOTE", "bid": bid, "ask": ask})
                        continue
                    mid = 0.5 * (bid + ask)
                    basis_row = "mid"
                elif last is not None and last > 0:
                    mid = last
                    basis_row = "last_indicative"
                elif settle is not None and settle > 0:
                    mid = settle
                    basis_row = "settle"
                else:
                    rejects.append({"symbol": sym, "reason_code": "EMPTY_QUOTE"})
                    continue
                # Locked stale quote rejection: no two-sided market and zero volume plus unchanged pre-settle where available.
                vol = _num(r.get("volume"))
                if basis_row != "settle" and (not bid or not ask) and vol == 0:
                    rejects.append({"symbol": sym, "reason_code": "LOCKED_OR_STALE_NO_TWO_SIDED_QUOTE", "last": last})
                    continue
                cp = 1.0 if side == "C" else -1.0
                floor = max(cp * (F - strike), 0.0)
                if mid < floor - max(1e-6, 1e-6 * F):
                    rejects.append({"symbol": sym, "reason_code": "BELOW_IMMEDIATE_EXERCISE_FLOOR", "price": mid, "floor": floor})
                    continue
                exp_obj = date.fromisoformat(exp_iso)
                cleaned.append({"symbol": sym, "product": product, "series": str(r.get("series", skey)),
                                "series_key": skey, "underlying": f"{product.upper()}{yyyymm[2:]}",
                                "exchange": cfg["exch"], "expiry": exp_iso, "T": float(T),
                                "strike": float(strike), "option_type": side, "bid": bid, "ask": ask, "last": last,
                                "settle": settle, "price": float(mid), "price_basis": basis_row,
                                "volume": vol, "open_interest": _num(r.get("open_interest")),
                                "delta_exchange": _num(r.get("delta")), "iv_exchange_pct": _num(r.get("exchange_iv_pct")) or _num(r.get("iv_pct")) or _num(r.get("series_iv_pct")),
                                "series_iv_pct": _num(r.get("series_iv_pct")), "style": cfg["style"],
                                "underlying_price": float(F), "underlying_basis": u_basis, "underlying_ts": u_ts,
                                "quote_ts": opt_ts_str, "source": meta["source"], "source_url": r.get("source_url") or meta.get("source_url"),
                                "published_at": meta.get("published_at"), "limit_locked": limit_locked,
                                "rule_meta": json.dumps(clean_json(exp_meta))})
        clean_df = pd.DataFrame(cleaned)
        clean_path, clean_hash = write_immutable_parquet(clean_df, self.artifacts_dir / "cleaned", f"{product}_{as_of.date()}",
                                                           {"raw_hash": raw_hash, "rejects": len(rejects), "clean_count": len(clean_df), "as_of": to_iso(as_of), "product": product})
        health = "green" if len(clean_df) >= 10 and meta.get("price_basis") == "settle" and not attempts_failed(source_attempts) else (
            "amber" if len(clean_df) >= 10 else "red")
        health_note = None
        if meta.get("mode") == "degraded_sina_indicative":
            health = "amber"
            health_note = "Settlement source unavailable; using indicative Sina chain"
        if price_basis != "settle":
            health = "amber" if health != "red" else "red"
        return {"schema_version": "1.0.0", "product": product, "as_of": to_iso(as_of), "rows": cleaned,
                "rejects": rejects, "source_meta": meta, "source_attempts": source_attempts,
                "raw_path": str(raw_path), "raw_sha256": raw_hash, "cleaned_path": str(clean_path),
                "cleaned_sha256": clean_hash, "health": health, "health_note": health_note,
                "row_count_raw": len(raw_rows), "row_count_clean": len(cleaned)}


def parse_ts_iso(s: str | None) -> datetime:
    from .util import parse_ts
    if not s:
        raise ValueError("Missing timestamp")
    return parse_ts(s)


def _num(v: Any) -> float | None:
    try:
        f = float(v)
        return f if np.isfinite(f) else None
    except Exception:
        return None


def attempts_failed(attempts: list[dict[str, Any]]) -> bool:
    return any(a.get("ok") is False for a in attempts)
