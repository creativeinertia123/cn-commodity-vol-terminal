#!/usr/bin/env python3
"""Assemble a self-starting Windows x64 desktop + local Python engine bundle.

Cross-assembly from Linux is supported (NuGet CPython tools + uv Windows wheels).
The produced Windows binaries must be launched on Windows for native execution checks.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import zipfile
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def copy_tree_clean(src: Path, dst: Path, ignore_names=()) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo", *ignore_names))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--python-nupkg", type=Path, help="Official python 3.11.9 NuGet package")
    ap.add_argument("--cross-site-packages", type=Path, help="Directory of Windows cp311 wheels unpacked by uv")
    ap.add_argument("--runtime-dir", type=Path, help="Existing assembled Windows runtime directory")
    ap.add_argument("--terminal-dir", type=Path, required=True, help="dotnet publish directory containing CommodityVolTerminal.exe")
    ap.add_argument("--work-dir", type=Path, default=Path("/tmp/cnvol_bundle_work"))
    ap.add_argument("--zip-out", type=Path, required=True)
    args = ap.parse_args()

    work = args.work_dir
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    bundle = work / "CommodityVolTerminal_Windows"
    (bundle / "runtime").mkdir(parents=True)
    (bundle / "app").mkdir(parents=True)

    if args.runtime_dir:
        copy_tree_clean(args.runtime_dir, bundle / "runtime")
    else:
        import zipfile as zf
        assert args.python_nupkg and args.cross_site_packages
        with zf.ZipFile(args.python_nupkg) as z:
            for info in z.infolist():
                if info.filename.startswith("tools/") and not info.is_dir():
                    rel = Path(info.filename).relative_to("tools")
                    target = bundle / "runtime" / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(z.read(info))
        # Remove bundled pip payload from end-user runtime (dependencies already installed).
        shutil.rmtree(bundle / "runtime/Lib/site-packages/pip", ignore_errors=True)
        for p in args.cross_site_packages.iterdir():
            dst = bundle / "runtime/Lib/site-packages" / p.name
            if p.is_dir():
                if dst.exists():
                    shutil.rmtree(dst)
                shutil.copytree(p, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            else:
                shutil.copy2(p, dst)

    # Ensure bundle app src is always on sys.path even when launched without PYTHONPATH.
    sitecustomize = bundle / "runtime/Lib/site-packages/sitecustomize.py"
    sitecustomize.write_text(
        "from pathlib import Path\n"
        "import sys\n"
        "_p = str(Path(__file__).resolve().parents[3] / 'app' / 'src')\n"
        "if _p not in sys.path:\n    sys.path.insert(0, _p)\n",
        encoding="utf-8")

    app = bundle / "app"
    for d in ("config", "calendars", "schemas", "seed"):
        copy_tree_clean(ROOT / d, app / d)
    copy_tree_clean(ROOT / "src/cnvol", app / "src/cnvol")
    (app / "vendor/a_stock_data").mkdir(parents=True)
    for name in ("a_stock_data.py", "LICENSE"):
        shutil.copy2(ROOT / "vendor/a_stock_data" / name, app / "vendor/a_stock_data" / name)
    (app / "artifacts").mkdir(parents=True)
    shutil.copy2(ROOT / "artifacts/guide.json", app / "artifacts/guide.json")
    (app / "artifacts/baseline").mkdir(parents=True)
    for name in ("latest_baseline.json", "baseline_review_decision.json"):
        src_b = ROOT / "artifacts/baseline" / name
        if src_b.exists():
            shutil.copy2(src_b, app / "artifacts/baseline" / name)
    (app / "state").mkdir(parents=True)
    shutil.copy2(ROOT / "seed/engine_state.json", app / "state/engine_state.json")

    for name in ("CommodityVolTerminal.exe", "appsettings.json", "guide.json", "guide.txt", "initial_state.json"):
        shutil.copy2(args.terminal_dir / name, bundle / name)

    (bundle / "START_WINDOWS.cmd").write_bytes(b"@echo off\r\nstart \"\" \"%~dp0CommodityVolTerminal.exe\"\r\n")
    readme = """COMMODITY VOL TERMINAL  WINDOWS X64  LIVE WEBSOCKET BUNDLE

1. Unzip into a user writable folder (avoid Program Files).
2. Double click CommodityVolTerminal.exe (or START_WINDOWS.cmd).
   The terminal loads its last local state immediately, starts the bundled
   Python 3.11 engine if no local engine is listening, and connects over
   ws://127.0.0.1:8765. Only loopback is used by default.
3. No separate Python installation is required. Runtime is pinned to Python
   3.11.9, pricelib 1.1.1, NumPy 1.26.4 and PyArrow 17.0.0.

COMMANDS IN TOP LINE (Enter)
  SURF SC       Open Vol Surface for SC
  VRP           Open VRP Panel
  SKEW          Open Skew Term
  SPRD          Open Spread Desk
  GREEKS        Open Greeks
  STR           Open Structures
  CAND          Open Candidates
  HLTH          Open Data Health
  GUIDE         Open Desk Guide
  ADD CU        Validate and add domestic ticker (queued to next session when closed)
  DEL <ticker>  Remove from user watchlist (fixed watchlist protected)
  RUN SC        Run one budgeted product cycle asynchronously
  RUN           Run the effective watchlist sequentially
  Ctrl K        Focus command line
  F1 to F9      Switch panels without mouse
  Ctrl C        Copy active table in Bloomberg tab separated range paste format
  Ctrl S        Export active table to CSV

SETTINGS
  appsettings.json has the single colourConvention flag: Bloomberg (green up
  red down) or Chinese (red up green down). Restart terminal after editing.
  engineUrl may point to a remote desk engine WebSocket if desired; autoStartEngine
  can be false when connecting to a separately managed engine.

INITIAL DATA VINTAGE
  Bundled initial_state.json is a real exchange and Sina capture snapshot with
  explicit model badges and health status. DCE products show amber indicative
  chains and source_unavailable exchange settlement validation where DCE
  returns HTTP 412. This is deliberate degradation, not settlement data.

VERIFICATION NOTE
  Source unit tests, WebSocket integration tests, C# protocol tests, Linux Python
  engine tests and Windows PE cross-build were executed on Linux. Windows native
  binaries were cross-assembled and not executed under Wine in the Linux builder.
"""
    (bundle / "WINDOWS_README.txt").write_text(readme, encoding="utf-8")

    exe = bundle / "CommodityVolTerminal.exe"
    pyexe = bundle / "runtime/python.exe"
    manifest = {
        "built_at_utc": datetime.now(timezone.utc).isoformat(),
        "python_version": "3.11.9",
        "pricelib_pin": "1.1.1",
        "numpy_pin": "1.26.4",
        "pyarrow_pin": "17.0.0",
        "terminal_exe_sha256": sha256(exe),
        "python_exe_sha256": sha256(pyexe),
        "windows_pyd_count": len(list((bundle / "runtime").rglob("*.pyd"))),
        "linux_so_count": len(list((bundle / "runtime").rglob("*.so"))),
        "windows_native_execution_tested": False,
        "windows_native_execution_note": "Cross-assembled on Linux without Wine; PE headers and wheel architectures verified",
    }
    (bundle / "BUILD_MANIFEST.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    args.zip_out.parent.mkdir(parents=True, exist_ok=True)
    if args.zip_out.exists():
        args.zip_out.unlink()
    with zipfile.ZipFile(args.zip_out, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
        for p in sorted(bundle.rglob("*")):
            if p.is_file():
                arc = str(Path(bundle.name) / p.relative_to(bundle))
                z.write(p, arc)
    print(json.dumps({"bundle_dir": str(bundle), "zip": str(args.zip_out), "zip_mb": round(args.zip_out.stat().st_size / 1e6, 1), **manifest}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
