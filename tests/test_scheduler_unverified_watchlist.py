from __future__ import annotations

import json
from datetime import datetime, timedelta

from cnvol.pipeline import VolTerminalService
from cnvol.scheduler import SchedulerEngine
from cnvol.util import TZ_SHANGHAI, atomic_write_json


class _StubCalendar:
    def active_window(self, local, cfg):
        return {"open": True}

    def is_trading_day(self, d, exch):
        return True


class _StubService:
    def __init__(self, state_dir, products):
        self.state_dir = state_dir
        self.products = products
        self.calendar = _StubCalendar()
        self.calls = []

    def effective_watchlist(self):
        return ["RI", "SC"]

    def run_product(self, product, as_of=None, mode="auto", commit=True, ad_hoc=False):
        self.calls.append((product, mode, ad_hoc))
        if product == "BOOM":
            raise RuntimeError("boom")
        return {"ok": True, "run_id": "x"}


def test_scheduler_skips_unverified_watchlist_and_survives_failures(tmp_path):
    svc = _StubService(tmp_path, {"SC": {"exch": "INE"}, "BOOM": {"exch": "INE"}})
    sch = SchedulerEngine(svc)
    now = datetime(2026, 12, 28, 10, 0, tzinfo=TZ_SHANGHAI)
    due = sch.due_products(now)
    assert [d["product"] for d in due] == ["SC"]
    out = sch.run_due(now)
    assert [x["product"] for x in out] == ["SC"] and out[0]["ok"]

    svc.effective_watchlist = lambda: ["BOOM", "SC"]
    out = SchedulerEngine(svc).run_due(now + timedelta(minutes=30))
    assert [x["product"] for x in out] == ["SC"]
    errs = [json.loads(line) for line in (tmp_path / "scheduler_errors.jsonl").read_text(encoding="utf-8").splitlines() if line.strip()]
    assert errs and errs[-1]["product"] == "BOOM"


def test_ad_hoc_queue_marks_unverified_product_blocked(tmp_path):
    svc = _StubService(tmp_path, {"SC": {"exch": "INE"}})
    atomic_write_json(tmp_path / "ad_hoc_queue.json", [
        {"product": "RI", "status": "queued", "next_session_open": "2026-12-28T09:00:00+08:00"},
        {"product": "SC", "status": "queued", "next_session_open": "2026-12-28T09:00:00+08:00"},
    ])
    now = datetime(2026, 12, 28, 10, 0, tzinfo=TZ_SHANGHAI)
    done = SchedulerEngine(svc).process_ad_hoc_queue(now)
    assert {d["product"]: d["status"] for d in done} == {"RI": "blocked", "SC": "completed"}
    assert [c[0] for c in svc.calls] == ["SC"]


def test_tqsdk_lifecycle_covers_all_commodity_products_and_skips_financials(tmp_path, monkeypatch):
    svc = VolTerminalService(state_dir=tmp_path / "state", artifacts_dir=tmp_path / "art")
    try:
        assert "SM" in svc.products and "RI" in svc.products and "IF" not in svc.products
        assert svc.products["SM"]["ltd_rule"]["kind"] == "tqsdk_expire_datetime"
        opts = {o["symbol"]: o for o in svc.registry_options}
        assert opts["SM"]["verification_state"] == "verified" and opts["SM"]["reason_code"] is None
        assert opts["IF"]["reason_code"] == "FINANCIAL_FUTURES_OUTSIDE_COMMODITY_SCOPE"
        monkeypatch.setattr(svc, "effective_watchlist", lambda: ["IF", "SM", "SC"])
        assert svc.runnable_watchlist() == ["SM", "SC"]
        ran = []

        def fake_run(p, as_of=None, mode="auto", commit=True, ad_hoc=False):
            ran.append(p)
            return {"ok": True, "run_id": "r1", "product": p}

        monkeypatch.setattr(svc, "run_product", fake_run)
        res = svc.run_watchlist(enforce_baseline_gate=False)
        assert ran == ["SM", "SC"]
        assert res["full_cycle"]["skipped_products"] == ["IF"]
        assert res["full_cycle"]["failed_products"] == []
        assert any(r["product"] == "IF" and r.get("reason_code") == "PRODUCT_LIFECYCLE_NOT_CONFIGURED" for r in res["results"])
    finally:
        svc.close()
