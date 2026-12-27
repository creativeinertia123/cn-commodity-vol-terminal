from __future__ import annotations

import importlib
import inspect
from typing import Any

# Legacy AkShare surface is retained solely as a diagnostic resolver for legacy callers.
# Live engine data never imports or calls AkShare; TqSdk is the sole vendor.

ALIAS_MAP: dict[str, dict[str, Any]] = {
    "option_current_em": {
        "tq_replacement": "TqApi.get_quote_list + TqApi.query_options",
        "note": "Removed from AkShare 1.20.97; replaced natively by TqSdk option chain quotes",
    },
    "futures_zh_spot": {
        "tq_replacement": "TqApi.get_quote_list",
        "note": "Removed from AkShare 1.20.97; replaced by TqSdk exchange quotes",
    },
    "option_hist_dce": {
        "tq_replacement": "TqApi.query_symbol_settlement + TqApi.get_quote_list",
        "note": "Bypasses DCE HTTP 412 and date/trade_date signature drift; DCE settlement via TqSdk",
    },
    "option_hist_gfex": {
        "tq_replacement": "TqApi.query_symbol_settlement (missing IV handled by our LR iv_ours)",
        "note": "Avoids strict parser failure when impliedVolatility is omitted",
    },
    "futures_zh_daily_sina": {
        "tq_replacement": "TqApi.get_kline_serial(duration_seconds=86400)",
        "note": "K-line pulls come from TqSdk process-worker partitions",
    },
    "futures_daily": {
        "tq_replacement": "TqApi.query_symbol_settlement",
        "note": "Official exchange settlement via TqSdk",
    },
    "option_margin": {
        "tq_replacement": None,
        "note": "Margin reference stays disabled; TLS verification is never disabled",
    },
}


def resolve(name: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    entry = ALIAS_MAP.get(name)
    return {
        "diagnostic_only": True,
        "live_vendor": "TqSdk",
        "requested_legacy_name": name,
        "known_alias": entry is not None,
        "tq_replacement": entry["tq_replacement"] if entry else "TqApi.query_quotes / get_quote",
        "note": entry["note"] if entry else "Unknown legacy name; inspect TqSdk native API",
        "legacy_params_received": sorted((params or {}).keys()),
    }


def legacy_signature(name: str) -> dict[str, Any]:
    """Explicit diagnostic probe only; never called by live SourceRouter."""
    ak = importlib.import_module("akshare")
    fn = getattr(ak, name, None)
    return {
        "diagnostic_only": True,
        "name": name,
        "present": callable(fn),
        "signature": str(inspect.signature(fn)) if callable(fn) else None,
    }
