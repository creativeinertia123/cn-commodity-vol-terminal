from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any

import numpy as np
from scipy.special import ndtr

from .smile import BlendedSurface
from .sources import SourceRouter
from .util import ROOT, append_jsonl, atomic_write_json, clean_json, load_json, to_iso


def _z(values: list[float], x: float | None, min_n: int = 20) -> float | None:
    arr = np.asarray([v for v in values if v is not None and np.isfinite(v)], dtype=float)
    if x is None or len(arr) < min_n:
        return None
    sd = float(np.std(arr, ddof=1)) if len(arr) > 1 else 0.0
    if sd < 1e-12:
        return 0.0
    return float((x - np.mean(arr)) / sd)


def realised_vol(closes: list[float], window_sessions: int, annual: float) -> float | None:
    arr = np.asarray([c for c in closes if c and c > 0], dtype=float)
    if len(arr) < window_sessions + 1:
        return None
    rets = np.diff(np.log(arr[-(window_sessions + 1):]))
    return float(np.std(rets, ddof=1) * np.sqrt(annual))


def risk_reversal_25(surface: BlendedSurface, T: float) -> float | None:
    F = surface.forward_at(T)
    Ks = F * np.exp(np.linspace(-0.8, 0.8, 321))
    ivs = np.asarray(surface.iv(T, Ks))
    # Black forward delta approximation for selecting 25-delta points on our fitted smile.
    sq = np.sqrt(np.maximum(T, 1e-8)) * ivs
    d1 = (np.log(F / Ks) + 0.5 * ivs * ivs * T) / np.maximum(sq, 1e-8)
    d_call = ndtr(d1)
    d_put = d_call - 1.0
    i_c = int(np.argmin(np.abs(d_call - 0.25)))
    i_p = int(np.argmin(np.abs(d_put + 0.25)))
    return float((ivs[i_c] - ivs[i_p]) * 100.0)  # vol points


class DeskEngine:
    """Moontower-style constant-maturity VRP, z-scores, seasonal context and candidate presets."""

    PRESETS = ("long_calendar", "short_vega", "long_gamma", "short_calendar")

    def __init__(self, products_cfg: dict[str, dict[str, Any]], router: SourceRouter | None = None,
                 state_dir: Path | None = None) -> None:
        self.products = products_cfg
        self.router = router
        self.state_dir = state_dir or (ROOT / "state")
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.history_file = self.state_dir / "desk_history.jsonl"
        self.candidate_file = self.state_dir / "candidates.json"
        self._io_lock = __import__('threading').RLock()

    def run(self, product: str, surface_state: dict[str, Any], spread_state: dict[str, Any],
            as_of_iso: str, prior_candidates: list[dict[str, Any]] | None = None,
            tq_history_seed: list[dict[str, Any]] | None = None, tq_seed_meta: dict[str, Any] | None = None) -> dict[str, Any]:
        cfg = self.products[product]
        annual = float(cfg["session_window"].get("annual_sessions", 243))
        surface = BlendedSurface.from_dict(surface_state["surface_grid"])
        from datetime import timedelta
        from .calendar import MarketCalendar
        from .util import parse_ts
        _d0 = parse_ts(as_of_iso).date()
        _mc = MarketCalendar()
        def _t_cal(days: int) -> float:
            return max(len(_mc.trading_days_between(_d0, _d0 + timedelta(days=days), cfg["exch"])) / annual, 1e-6)
        _t30, _t60, _t90 = _t_cal(30), _t_cal(60), _t_cal(90)
        iv30 = float(np.asarray(surface.iv(_t30, surface.forward_at(_t30))))
        iv60 = float(np.asarray(surface.iv(_t60, surface.forward_at(_t60))))
        iv90 = float(np.asarray(surface.iv(_t90, surface.forward_at(_t90))))
        iv_rows = {"30": iv30, "60": iv60, "90": iv90}
        rv = {}
        closes: list[float] = []
        vintage = None
        if self.router is not None:
            try:
                bars = self.router.futures_kline(f"{product.upper()}0", end=as_of_iso[:10])
                # Strictly use completed daily bars available by as_of date; filter future labels.
                bars = [b for b in bars if b["date"] <= as_of_iso[:10]]
                closes = [float(b["settle"] or b["close"]) for b in bars if (b.get("settle") or b.get("close"))]
                vintage = bars[-1]["date"] if bars else None
            except Exception:
                closes = []
        rv_sessions = {"30": max(2, int(round(30 * annual / 365.0))),
                       "60": max(2, int(round(60 * annual / 365.0))),
                       "90": max(2, int(round(90 * annual / 365.0)))}
        rv_vals = {k: realised_vol(closes, n, annual) for k, n in rv_sessions.items()}
        vrp = {k: (iv_rows[k] / rv_vals[k] - 1.0 if rv_vals[k] and rv_vals[k] > 0 else None) for k in iv_rows}
        rr25 = risk_reversal_25(surface, _t30)
        term_slope = (iv90 - iv30) * 100.0

        # Own history strictly prior to evaluation timestamp.
        past = []
        from datetime import timedelta
        from .util import parse_ts
        _asof_dt = parse_ts(as_of_iso)
        if self.history_file.exists():
            with self._io_lock:
                _hist_lines = self.history_file.read_text(encoding="utf-8").splitlines()
            for line in _hist_lines:
                if not line.strip():
                    continue
                import json
                rec = json.loads(line)
                if rec.get("product") == product and rec.get("as_of"):
                    try:
                        rdt = parse_ts(rec["as_of"])
                        if rdt < _asof_dt and rdt >= _asof_dt - timedelta(days=365):
                            past.append(rec)
                    except Exception:
                        continue
        # TqSdk historical own-history seed: every record carries a TqSdk bar timestamp strictly before as_of.
        by_asof: dict[str, dict[str, Any]] = {str(p["as_of"]): p for p in past}
        seed_used = 0
        for rec in (tq_history_seed or []):
            if rec.get("as_of"):
                try:
                    rdt = parse_ts(rec["as_of"])
                    if rdt < _asof_dt and rdt >= _asof_dt - timedelta(days=365):
                        by_asof[str(rec["as_of"])] = rec
                        seed_used += 1
                except Exception:
                    continue
        for rec in surface_state.get("desk_history_override", []):
            if rec.get("as_of"):
                by_asof[str(rec["as_of"])] = rec
        past = list(by_asof.values())
        own = {
            "vrp30": _z([p.get("vrp_30") for p in past], vrp["30"]),
            "iv30": _z([p.get("iv_30") for p in past], iv30),
            "rr25": _z([p.get("rr25") for p in past], rr25),
            "term": _z([p.get("term_slope") for p in past], term_slope),
            "n": len(past),
        }
        # Commodity structural seasonality context: descriptive labels only, no equity priors imported.
        month = int(as_of_iso[5:7])
        seasonal_tags = []
        if product in ("M", "LH"):
            seasonal_tags.append("harvest feeding cycle" if month in (9, 10, 11) else "livestock crop seasonal")
        if product == "SC":
            seasonal_tags.append("heating season" if month in (11, 12, 1, 2) else "crude seasonal window")
        if product in ("TA", "MA", "PP"):
            seasonal_tags.append("report maintenance calendar")

        # Best spread signal z from spread desk past-only pair z-scores.
        z_pairs = [abs(p["z_ref"]) for p in spread_state.get("pairs", []) if p.get("z_ref") is not None]
        spread_z = max(z_pairs) if z_pairs else None
        # Cross-sectional peer z is populated by apply_peer_z after all products run at matched vintage.
        record = {"schema_version": "1.0.0", "product": product, "peer": cfg["peer"], "as_of": as_of_iso,
                  "iv_30": iv30, "iv_60": iv60, "iv_90": iv90, "rv_30": rv_vals["30"], "rv_60": rv_vals["60"], "rv_90": rv_vals["90"],
                  "vrp_30": vrp["30"], "vrp_60": vrp["60"], "vrp_90": vrp["90"], "rr25": rr25, "term_slope": term_slope,
                  "term_label": spread_state.get("term_label"), "own_z": own, "peer_z": {"status": "pending_cross_section"},
                  "rv_window_sessions": rv_sessions, "rv_vintage": vintage, "spread_signal_z": spread_z,
                  "own_history_source": ("tqsdk_history_seed" if seed_used > 0 else ("local_engine_history" if past else "sparse_no_history")),
                  "own_history_seed_rows": seed_used,
                  "own_history_seed_provenance": clean_json(tq_seed_meta or {}),
                  "seasonal_context": seasonal_tags,
                  "commodity_priors_note": "VRP can be negative in backwardation and call skew can dominate in commodity rallies"}
        # Append only completed snapshot evaluation to history after computing past-only own z.
        with self._io_lock:
            with self.history_file.open("a", encoding="utf-8") as fh:
                import json
                fh.write(json.dumps(clean_json({k: record[k] for k in ("product", "as_of", "iv_30", "vrp_30", "rr25", "term_slope")}), ensure_ascii=False) + "\n")
        candidates = self._candidates(record, prior_candidates, as_of_iso)
        record["candidates"] = candidates
        return clean_json(record)

    def apply_peer_z(self, desk_states: dict[str, dict[str, Any]], vintage_lag_days: float = 5.0) -> dict[str, dict[str, Any]]:
        """Cross-sectional peer z at matched evaluation date; rejects peers too far in vintage."""
        groups: dict[str, list[dict[str, Any]]] = {}
        for d in desk_states.values():
            groups.setdefault(d["peer"], []).append(d)
        for product, d in desk_states.items():
            peers = groups[d["peer"]]
            d_new = dict(d)
            for field, key in (("vrp_30", "vrp30"), ("rr25", "rr25"), ("term_slope", "term")):
                from .util import parse_ts
                _d_date = parse_ts(d["as_of"]).date()
                vals = [p[field] for p in peers if p[field] is not None and p.get("as_of") and abs((parse_ts(p["as_of"]) - parse_ts(d["as_of"])).total_seconds()) <= 6 * 3600]
                mean = float(np.mean(vals)) if len(vals) >= 2 else None
                sd = float(np.std(vals, ddof=1)) if len(vals) >= 2 else 0.0
                zv = (float(d[field]) - mean) / sd if (mean is not None and sd > 1e-12 and d[field] is not None) else None
                d.setdefault("peer_z", {})[key] = zv
            d_new["peer_z"]["peer_count"] = len(peers)
            # Re-rank candidates if own z missing and peer z available.
            d_new["candidates"] = self._candidates(d_new, d.get("candidates"), d["as_of"])
            desk_states[product] = clean_json(d_new)
        return desk_states

    def _candidates(self, rec: dict[str, Any], prior_candidates: list[dict[str, Any]] | None,
                    as_of_iso: str) -> list[dict[str, Any]]:
        store = load_json(self.candidate_file, {})
        changed = False
        own = rec.get("own_z") or {}
        peer = rec.get("peer_z") or {}
        vz = own.get("vrp30") if own.get("vrp30") is not None else peer.get("vrp30")
        iz = own.get("iv30") if own.get("iv30") is not None else peer.get("iv30")
        rz = own.get("rr25") if own.get("rr25") is not None else peer.get("rr25")
        tz = own.get("term") if own.get("term") is not None else peer.get("term")
        sz = rec.get("spread_signal_z")
        high_vrp = vz is not None and vz > 0.5
        low_vrp = vz is not None and vz < -0.5
        high_iv = iz is not None and iz > 0.5
        low_iv = iz is not None and iz < -0.5
        steep_term = tz is not None and tz > 0.5
        flat_term = tz is not None and tz < -0.5
        rich_skew = rz is not None and rz > 0.5
        cheap_skew = rz is not None and rz < -0.5
        stretched_spread = sz is not None and abs(sz) >= 1.5
        matches = []
        if high_vrp:
            matches.append("short_vega")
            if low_iv or flat_term:
                matches.append("long_calendar")
        if low_vrp:
            matches.append("long_gamma")
        if high_iv and "short_vega" not in matches:
            matches.append("short_vega")
        if low_iv and "long_gamma" not in matches:
            matches.append("long_gamma")
        if steep_term and "short_calendar" not in matches:
            matches.append("short_calendar")
        if flat_term and "long_calendar" not in matches:
            matches.append("long_calendar")
        if (rich_skew or cheap_skew) and not matches:
            matches.append("short_vega" if rich_skew else "long_gamma")
        if stretched_spread and not matches:
            matches.append("long_calendar" if sz > 0 else "short_calendar")
        active_rows = []
        all_active_names = {x["key"] for x in store.get("active", [])}
        # Normalise or expire previously stored candidates for this product no longer matching.
        for row in store.get("active", []):
            if row["product"] == rec["product"] and row["preset"] not in matches and row["key"] not in {c["key"] for c in active_rows}:
                if row.get("dismissed"):
                    continue
                if abs(row.get("score_z") or 0.0) < 0.5 or row.get("auto_normalise", True):
                    row["status"] = "normalised"
                    row["resolved_at"] = as_of_iso
                    changed = True
        rich_wing = ("Call wing" if (rz is not None and rz > 0.25) else ("Put wing" if (rz is not None and rz < -0.25) else "Term wings"))
        expr_map = {
            "long_calendar": f"Buy longer wing or calendar in {rich_wing}; do not default to ATM if one wing is rich",
            "short_vega": f"Sell overpriced {rich_wing} vega with defined tail review",
            "long_gamma": f"Buy underpriced gamma using rich-wing hedge where applicable",
            "short_calendar": f"Short rich term wing calendar after steepness review",
        }
        for preset in matches:
            signal_zs = [abs(x) for x in (vz, iz, rz, tz, sz) if x is not None]
            score = max(signal_zs) if signal_zs else 0.0
            key = f"{rec['product']}:{preset}"
            existing = next((x for x in store.get("active", []) if x["key"] == key), None)
            if existing and existing.get("status") == "dismissed":
                continue
            entry = {"key": key, "product": rec["product"], "preset": preset, "score_z": score,
                     "rich_wing": rich_wing, "expression": expr_map[preset], "state": "active",
                     "as_of": as_of_iso, "research_only": True, "signals": {"vrp_z": vz, "iv_z": iz, "skew_z": rz, "term_z": tz, "spread_z": sz}}
            active_rows.append(entry)
            if not existing or abs(existing.get("score_z", 0) - score) > 1e-6:
                existing_idx = next((i for i, x in enumerate(store.get("active", [])) if x["key"] == key), None)
                if existing_idx is not None:
                    store["active"][existing_idx] = entry
                else:
                    store.setdefault("active", []).append(entry)
                    append_jsonl(self.state_dir / "candidate_audit.jsonl", {**entry, "audit_event": "candidate_created"})
                changed = True
        store["active"] = [x for x in store.get("active", []) if x.get("status") != "normalised"][-200:]
        if changed or active_rows:
            atomic_write_json(self.candidate_file, clean_json(store))
        return sorted(active_rows, key=lambda x: -x["score_z"])

    def dismiss_candidate(self, key: str, reason: str = "manual dismiss") -> bool:
        store = load_json(self.candidate_file, {"active": []})
        hit = False
        for row in store.get("active", []):
            if row["key"] == key:
                row["status"] = "dismissed"
                row["dismissed"] = True
                row["dismiss_reason"] = reason[:200]
                hit = True
        if hit:
            atomic_write_json(self.candidate_file, store)
            append_jsonl(self.state_dir / "candidate_audit.jsonl", {"key": key, "audit_event": "manual_dismiss", "reason": reason})
        return hit
