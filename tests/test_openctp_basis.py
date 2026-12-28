from datetime import date

from cnvol.openctp import BASIS_HEADERS, build_basis_rows, build_basis_table
from cnvol.util import ROOT, load_json


def _instruments():
    return [
        {"InstrumentID": "au2701", "ProductID": "au", "ExchangeID": "SHFE", "ProductClass": "1", "ExpireDate": "2027-01-15"},
        {"InstrumentID": "au2702", "ProductID": "au", "ExchangeID": "SHFE", "ProductClass": "1", "ExpireDate": "2027-02-15"},
        {"InstrumentID": "IF2701", "ProductID": "IF", "ExchangeID": "CFFEX", "ProductClass": "1", "ExpireDate": "2027-01-15"},
        {"InstrumentID": "IF2703", "ProductID": "IF", "ExchangeID": "CFFEX", "ProductClass": "1", "ExpireDate": "2027-03-19"},
        {"InstrumentID": "cu2701", "ProductID": "cu", "ExchangeID": "SHFE", "ProductClass": "1", "ExpireDate": "2027-01-15"},
    ]


def _prices():
    return [
        {"InstrumentID": "au2702", "ProductID": "au", "ExchangeID": "SHFE", "InstrumentName": "au2702",
         "LastPrice": 787.5, "PreClosePrice": 787.0, "PreSettlementPrice": 786.0, "Volume": 50054, "OpenInterest": 153806,
         "UpdateTime": "02:30:00", "UpdateDate": "2026-12-26", "TradingDay": "2026-12-28"},
        {"InstrumentID": "au2701", "ProductID": "au", "ExchangeID": "SHFE", "InstrumentName": "au2701",
         "LastPrice": None, "PreClosePrice": 786.4, "PreSettlementPrice": 786.0, "Volume": 1180, "OpenInterest": 4559,
         "UpdateTime": "02:30:00", "UpdateDate": "2026-12-26", "TradingDay": "2026-12-28"},
        {"InstrumentID": "IF2703", "ProductID": "IF", "ExchangeID": "CFFEX", "InstrumentName": "股指2703",
         "LastPrice": 3836.2, "PreClosePrice": 0.0, "PreSettlementPrice": 3840.0, "Volume": 120, "OpenInterest": 1000,
         "UpdateTime": "", "UpdateDate": "", "TradingDay": "2026-12-28"},
        {"InstrumentID": "IF2701", "ProductID": "IF", "ExchangeID": "CFFEX", "InstrumentName": "股指2701",
         "LastPrice": 3883.4, "PreClosePrice": 0.0, "PreSettlementPrice": 3840.0, "Volume": 10, "OpenInterest": 900,
         "UpdateTime": "", "UpdateDate": "", "TradingDay": "2026-12-28"},
        {"InstrumentID": "cu2701", "ProductID": "cu", "ExchangeID": "SHFE", "InstrumentName": "cu2701",
         "LastPrice": 1.7976931348623157e308, "PreClosePrice": None, "PreSettlementPrice": None, "Volume": 0, "OpenInterest": 0,
         "UpdateTime": "", "UpdateDate": "", "TradingDay": "2026-12-28"},
    ]


def _rows_dict(rows):
    return {r[2]: dict(zip(BASIS_HEADERS, r)) for r in rows}


def test_basis_rows_use_nearest_contract_and_group_by_exchange_variety():
    rows = build_basis_rows(_prices(), _instruments(), index_prices={}, today=date(2026, 12, 28))
    by = _rows_dict(rows)
    assert len(rows) == 5
    keys = [(r[0], r[1], r[9]) for r in rows]
    assert keys == sorted(keys)
    front = by["au2701"]
    assert front["Price"] == "786.4"
    assert front["Basis"] == "0" and front["Annual Pct"] == "0"
    second = by["au2702"]
    assert second["Price"] == "787.5"
    assert second["Basis"] == "1.1"
    assert second["Annual Pct"] == "1"
    assert second["Open Interest"] == "153806"
    assert second["Days"] == "49"


def test_basis_rows_use_index_spot_for_stock_index_futures():
    rows = build_basis_rows(_prices(), _instruments(), index_prices={"IF": 3900.0}, today=date(2026, 12, 28))
    by = _rows_dict(rows)
    front = by["IF2701"]
    assert front["Basis"] == "-16.6"
    assert front["Annual Pct"] == "-8.6"
    far = by["IF2703"]
    assert far["Basis"] == "-63.8"
    assert far["Days"] == "81"


def test_invalid_ctp_sentinel_price_is_treated_as_missing():
    rows = build_basis_rows(_prices(), _instruments(), index_prices={}, today=date(2026, 12, 28))
    by = _rows_dict(rows)
    assert by["cu2701"]["Price"] == "—"
    assert by["cu2701"]["Basis"] == "—"


def test_build_basis_table_reports_errors_without_raising():
    class Broken:
        def prices(self, types="futures"):
            raise RuntimeError("network down")

    res = build_basis_table(Broken())
    assert res["error"] and "network down" in res["error"]
    assert res["rows"] == []
    assert res["headers"] == BASIS_HEADERS


def test_basis_panel_spec_matches_headers_and_glossary():
    spec = load_json(ROOT / "config/panel_specs.json")
    panel = next(p for p in spec["panels"] if p["id"] == "basis")
    assert panel["labels"] == BASIS_HEADERS
    for lab in BASIS_HEADERS:
        assert lab in spec["glossary"]
