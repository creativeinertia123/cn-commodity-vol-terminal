from __future__ import annotations

import sys
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

import pytest
from cnvol.calendar import MarketCalendar
from cnvol.pricing import lr_price_grid
from cnvol.smile import sabr_iv
from cnvol.util import TZ_SHANGHAI, load_json, to_iso
from datetime import datetime, timedelta


@pytest.fixture(scope="session")
def products_cfg():
    return load_json(ROOT / "config/products.json")["products"]


@pytest.fixture(scope="session")
def budgets():
    b = dict(load_json(ROOT / "config/budgets.json"))
    b["tree_steps"] = 201
    b["restart_cap"] = 2
    return b


@pytest.fixture()
def synthetic_sc_snapshot(products_cfg):
    cal = MarketCalendar()
    as_of = datetime(2026, 6, 1, 23, 15, tzinfo=TZ_SHANGHAI)
    cfg = products_cfg["SC"]
    specs = [("SC2606", "2026-06-19", 7), ("SC2607", "2026-07-01", 7), ("SC2610", "2026-09-01", 12), ("SC2612", "2026-12-01", 12)]
    rows = []
    for series, exp, n_strikes in specs:
        T, _ = cal.time_to_expiry(__import__("datetime").date.fromisoformat(exp), as_of, cfg)
        F = 570.0
        K = np.linspace(F * 0.8, F * 1.2, n_strikes)
        iv = sabr_iv(F, K, T, 0.30 * F ** 0.5, 0.5, -0.2, 0.6)
        symbols = [f"{series}{'C' if k >= F else 'P'}{int(k)}" for k in K]
        calls = [k >= F for k in K]
        prices = lr_price_grid(np.full(len(K), F), K, T, 0.02, iv[:, None], np.array(calls), True, 201)[:, 0]
        for i, k in enumerate(K):
            rows.append({"symbol": symbols[i], "product": "SC", "series": series.lower(), "series_key": series,
                         "underlying": "SC" + series[2:], "exchange": "INE", "expiry": exp, "T": T,
                         "strike": float(k), "option_type": "C" if calls[i] else "P", "price": float(prices[i]),
                         "price_basis": "settle", "volume": 100.0, "open_interest": 500.0, "style": "american",
                         "underlying_price": F, "limit_locked": False})
    return {"product": "SC", "as_of": to_iso(as_of), "rows": rows, "source_meta": {"source": "synthetic_test", "price_basis": "settle", "published_at": to_iso(as_of)},
            "rejects": []}
