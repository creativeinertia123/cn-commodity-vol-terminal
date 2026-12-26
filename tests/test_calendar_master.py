from datetime import date, datetime
import json

import pytest

from cnvol.calendar import MarketCalendar
from cnvol.master import ContractMaster, TickerValidator
from cnvol.research import ContractViolation, EvidenceLedger, validate_task
from cnvol.util import ROOT, TZ_SHANGHAI


def test_night_session_attribution_and_holiday_eve():
    cal = MarketCalendar()
    cfg = {"exch": "SHFE", "session_window": {"day": [["09:00", "10:15"], ["10:30", "11:30"], ["13:30", "15:00"]], "night_start": "21:00", "night_end": "02:30", "annual_sessions": 243}}
    fri_night = datetime(2026, 12, 25, 21, 30, tzinfo=TZ_SHANGHAI)  # Friday night belongs Monday 28 Dec
    w = cal.active_window(fri_night, cfg)
    assert w["open"] and w["trading_day"] == "2026-12-28"
    sat_early = datetime(2026, 12, 26, 1, 0, tzinfo=TZ_SHANGHAI)
    w2 = cal.active_window(sat_early, cfg)
    assert w2["open"] and w2["session"] == "night_cont" and w2["trading_day"] == "2026-12-28"
    # CNY holiday-eve 2026-02-13 night suspended while day session normal.
    hol_cfg = dict(cfg)
    eve = datetime(2026, 2, 13, 21, 30, tzinfo=TZ_SHANGHAI)
    assert not cal.active_window(eve, hol_cfg)["open"]
    day_eve = datetime(2026, 2, 13, 10, 0, tzinfo=TZ_SHANGHAI)
    assert cal.active_window(day_eve, hol_cfg)["open"]


def test_czce_effective_contract_rule_history(products_cfg):
    cal = MarketCalendar()
    # MA2301 (<2401) uses prior 3rd-trading-day rule; MA2401 and above use 15th-cutoff rule.
    e_old, m_old = cal.expiry_from_rule(products_cfg["MA"]["ltd_rule"], "2301", "CZCE", date(2022, 11, 1))
    e_new, m_new = cal.expiry_from_rule(products_cfg["MA"]["ltd_rule"], "2401", "CZCE", date(2023, 11, 1))
    prior_days_old = cal.trading_days_between(date(2022, 12, 1), date(2022, 12, 31), "CZCE")
    prior_days_new = [d for d in cal.trading_days_between(date(2023, 12, 1), date(2023, 12, 15), "CZCE")]
    assert e_old == prior_days_old[2] and m_old["rule_kind"] == "nth_trading_day_prior_month"
    assert e_new == prior_days_new[-3] and m_new["rule_kind"] == "before_calendar_day_last_n"


def test_domestic_validation_rejects_foreign_and_unverified(products_cfg):
    master = ContractMaster(products_cfg)
    now = datetime(2026, 6, 1, 10, 0, tzinfo=TZ_SHANGHAI)
    for bad in ("CL", "CL2607", "ES2606", "XAUUSD", "SHFE.M2705C2700", "M2705C2700.X"):
        r = master.validate(bad, now)
        assert not r.approved, bad
    r = master.validate("m2705-C-2700", now)
    assert r.approved and r.product == "M" and r.expiry
    # Domestic prefix in master but without verified lifecycle config fails closed, never assumed.
    r2 = master.validate("I2605", now)
    assert not r2.approved and r2.reason_code in ("PRODUCT_RULE_NOT_VERIFIED", "UNRESOLVABLE_CODE")


def test_reversible_user_watchlist_and_audit(tmp_path, products_cfg):
    cfgdir = tmp_path / "config"
    cfgdir.mkdir()
    (cfgdir / "watchlist.json").write_text(json.dumps({"fixed_defaults": ["SC"], "user_store": "state/user.json", "audit_store": "state/audit.jsonl"}))
    v = TickerValidator(ContractMaster(products_cfg), root=tmp_path)
    now = datetime(2026, 6, 1, 10, 0, tzinfo=TZ_SHANGHAI)
    add = v.submit("add", "M2705C2700", now)
    assert add["approved"] and add["changed"] and "M" in v.effective_watchlist()
    rem = v.submit("remove", "M", now)
    assert rem["approved"] and "M" not in v.effective_watchlist()
    fix = v.submit("remove", "SC", now)
    assert not fix["approved"] and fix["reason_code"] == "FIXED_WATCHLIST_PROTECTED"
    assert len((tmp_path / "state/audit.jsonl").read_text().splitlines()) == 3


def test_research_contract_and_pit_ledger():
    with pytest.raises(ContractViolation):
        validate_task({"decision": "tell me about vol", "as_of": "2026-06-01T10:00:00+08:00", "universe": ["SC"], "evidence_rule": "x", "score_threshold": 0.8})
    ledger = EvidenceLedger("2026-06-01T10:00:00+08:00", "asof_only")
    assert ledger.add("ok", "timestamped_market_data", "2026-06-01T09:00:00+08:00", "ref", "h", "chain")
    assert not ledger.add("future", "timestamped_market_data", "2026-06-01T11:00:00+08:00", "ref", "h", "label", future_injection_test=True)
    assert "future" not in ledger.items and ledger.leakage_events
