from __future__ import annotations

from datetime import datetime, time
from pathlib import Path
from typing import Any

from .util import ROOT, TZ_SHANGHAI, append_jsonl, atomic_write_json, iso_now, load_json, to_iso


class SchedulerEngine:
    """Market-hours-aware 30-minute scheduler with per-product session windows and idempotency keys."""

    version = "1.0.0"

    def __init__(self, service, cadence_seconds: int = 1800) -> None:
        self.service = service
        self.cadence_seconds = cadence_seconds
        self.key_file = self.service.state_dir / "scheduler_keys.json"
        self.keys = load_json(self.key_file, {"last_bucket": {}, "settle_date": None}) if self.key_file.exists() else {"last_bucket": {}, "settle_date": None}

    def due_products(self, now: datetime, force: bool = False) -> list[dict[str, Any]]:
        local = now.astimezone(TZ_SHANGHAI)
        due = []
        for p in self.service.effective_watchlist():
            # Dropdown selections for unverified lifecycles stay saved in watchlist_user.confirmed
            # but are never scheduled until a verified product lifecycle exists in products.json.
            if p not in self.service.products:
                continue
            cfg = self.service.products[p]
            win = self.service.calendar.active_window(local, cfg)
            # 23:15 settlement refresh when exchange official EOD is expected published.
            settle_due = (local.time() >= time(23, 15) and local.time() < time(23, 50)
                          and self.calendar.is_trading_day(local.date(), cfg["exch"])
                          and self.keys.get("settle_date") != local.date().isoformat() and p in self.service.products and cfg["exch"] != "DCE")
            if not win["open"] and not settle_due:
                continue
            # 30-minute bucket anchored to wall-clock half hours, idempotent per trading day.
            minute_bucket = (local.minute // 30) * 30
            bucket = f"{local.date().isoformat()}T{local.hour:02d}{minute_bucket:02d}"
            last_bucket = self.keys["last_bucket"].get(p)
            if not force and last_bucket == bucket:
                continue
            due.append({"product": p, "bucket": bucket, "reason": "settle_refresh" if settle_due else "session_window", "market_closed_day_only": False})
        return due

    def mark_done(self, item: dict[str, Any], now: datetime) -> None:
        local = now.astimezone(TZ_SHANGHAI)
        self.keys["last_bucket"][item["product"]] = item["bucket"]
        if item["reason"] == "settle_refresh":
            self.keys["settle_date"] = local.date().isoformat()
        atomic_write_json(self.key_file, self.keys)

    def run_due(self, now: datetime | None = None, force: bool = False) -> list[dict[str, Any]]:
        now = now or datetime.now(TZ_SHANGHAI)
        due = self.due_products(now, force=force)
        if not due:
            return []
        out: list[dict[str, Any]] = []

        def _run_one(item: dict[str, Any]) -> dict[str, Any]:
            try:
                r = self.service.run_product(item["product"], as_of=now, mode=("live" if item["reason"] == "session_window" else "eod"))
            except Exception as exc:  # noqa: BLE001
                append_jsonl(self.service.state_dir / "scheduler_errors.jsonl",
                             {"at": iso_now(), "product": item["product"], "error": f"{type(exc).__name__}: {str(exc)[:240]}"})
                return None
            self.mark_done(item, now)
            return {"product": item["product"], "ok": r.get("ok", False), "run_id": r.get("run_id")}

        workers = max(1, min(int(getattr(self.service, "orchestration_threads", 4) or 4), len(due)))
        if workers > 1:
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="sched-due") as tpool:
                out = list(tpool.map(_run_one, due))
        else:
            out = [_run_one(it) for it in due]
        return [x for x in out if x is not None]

    def process_ad_hoc_queue(self, now: datetime | None = None) -> list[dict[str, Any]]:
        now = now or datetime.now(TZ_SHANGHAI)
        q = load_json(self.service.state_dir / "ad_hoc_queue.json", [])
        changed = False
        done = []
        for item in q:
            if item.get("status") != "queued":
                continue
            from .util import parse_ts
            prod = item.get("product")
            cfg = self.service.products.get(prod)
            if cfg is None:
                item["status"] = "blocked"
                item["reason_code"] = "PRODUCT_LIFECYCLE_NOT_CONFIGURED"
                item["completed_at"] = to_iso(now)
                changed = True
                done.append(item)
                continue
            if now >= parse_ts(item["next_session_open"]):
                if self.service.calendar.active_window(now, cfg)["open"]:
                    try:
                        r = self.service.run_product(prod, as_of=now, mode="live", ad_hoc=True)
                    except Exception as exc:
                        item["status"] = "failed"
                        item["error"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                        item["completed_at"] = to_iso(now)
                        changed = True
                        done.append(item)
                        continue
                    item["status"] = "completed" if r["ok"] else "failed"
                    item["completed_at"] = to_iso(now)
                    item["run_id"] = r["run_id"]
                    changed = True
                    done.append(item)
        if changed:
            atomic_write_json(self.service.state_dir / "ad_hoc_queue.json", q)
        return done
