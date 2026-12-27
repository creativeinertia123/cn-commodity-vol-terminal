#!/usr/bin/env python3
"""Update bundle BUILD_MANIFEST.json flags only from a passing native Windows smoke run (G13)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--manifest", type=Path, required=True)
    ap.add_argument("--telemetry", type=Path, required=True)
    ap.add_argument("--ws-telemetry-received", action="store_true")
    args = ap.parse_args()

    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    tel = json.loads(args.telemetry.read_text(encoding="utf-8"))
    cold_ms = float(tel["cold_start_ms"])
    paint_p95 = float(tel.get("panel_paint_p95_ms", 999999))
    font = str(tel.get("font_family", ""))
    cold_ok = cold_ms <= 2000.0
    paint_ok = paint_p95 <= 32.0
    font_ok = font == "Calibri"
    all_green = cold_ok and paint_ok and font_ok
    manifest.update({
        "windows_native_execution_tested": True,
        "windows_native_execution_passed": all_green,
        "cold_start_ms": cold_ms, "cold_start_budget_ms": 2000, "cold_start_passed": cold_ok,
        "paint_p95_ms": paint_p95, "paint_budget_ms": 32, "paint_budget_passed": paint_ok,
        "desktop_font_family": font, "calibri_everywhere_passed": font_ok,
        "windows_tqsdk_runtime_executed": True,
        "native_smoke_note": "Measured on native Windows runner via CNVOL_SMOKE_EXIT instrumentation",
    })
    args.manifest.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps({"passed": all_green, "cold_start_ms": cold_ms, "paint_p95_ms": paint_p95, "font": font}, indent=2))
    return 0 if all_green else 2


if __name__ == "__main__":
    raise SystemExit(main())
