#!/usr/bin/env python3
"""Assemble Windows x64 desktop + TqSdk Python engine bundle (cross-assembly supported)."""
from __future__ import annotations

import argparse
import hashlib
import json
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


def copy_tree_clean(src: Path, dst: Path) -> None:
    if dst.exists():
        shutil.rmtree(dst)
    shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "*.pyo"))


def merge_site_packages(src_site: Path, dst_site: Path) -> None:
    dst_site.mkdir(parents=True, exist_ok=True)
    for item in src_site.iterdir():
        if item.name.lower() == "pip" or item.name.lower().startswith("pip-") or item.name == "__pycache__":
            continue
        dst = dst_site / item.name
        if item.is_dir():
            if dst.exists():
                shutil.rmtree(dst)
            shutil.copytree(item, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
        else:
            shutil.copy2(item, dst)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--python-nupkg", type=Path, help="Official CPython 3.11.9 NuGet package")
    ap.add_argument("--cross-site-packages", type=Path, help="Directory of Windows cp311 wheels")
    ap.add_argument("--runtime-dir", type=Path, help="Existing Windows runtime tools directory (merged with cross wheels if given)")
    ap.add_argument("--terminal-dir", type=Path, required=True, help="dotnet publish directory containing CommodityVolTerminal.exe")
    ap.add_argument("--work-dir", type=Path, default=Path("/tmp/cnvol_bundle_work"))
    ap.add_argument("--zip-out", type=Path, default=None)
    ap.add_argument("--skip-zip", action="store_true")
    args = ap.parse_args()

    work = args.work_dir
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    bundle = work / "CommodityVolTerminal_Windows"
    (bundle / "runtime").mkdir(parents=True)

    if args.runtime_dir:
        copy_tree_clean(args.runtime_dir, bundle / "runtime")
        if args.cross_site_packages:
            merge_site_packages(args.cross_site_packages, bundle / "runtime/Lib/site-packages")
    else:
        assert args.python_nupkg and args.cross_site_packages, "Provide --python-nupkg and --cross-site-packages or --runtime-dir"
        with zipfile.ZipFile(args.python_nupkg) as z:
            for info in z.infolist():
                if info.filename.startswith("tools/") and not info.is_dir():
                    rel = Path(info.filename).relative_to("tools")
                    target = bundle / "runtime" / rel
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(z.read(info))
        shutil.rmtree(bundle / "runtime/Lib/site-packages/pip", ignore_errors=True)
        merge_site_packages(args.cross_site_packages, bundle / "runtime/Lib/site-packages")

    rt_site = bundle / "runtime/Lib/site-packages"
    for pip_dir in rt_site.glob("pip*"):
        if pip_dir.is_dir():
            shutil.rmtree(pip_dir, ignore_errors=True)
    assert (rt_site / "tqsdk/__init__.py").exists(), "TqSdk must be installed in bundled Windows runtime"
    assert not (rt_site / "akshare").exists(), "AkShare must NOT be bundled; TqSdk is the sole market-data vendor"

    (rt_site / "sitecustomize.py").write_text(
        "from pathlib import Path\nimport sys\n_p = str(Path(__file__).resolve().parents[3] / 'app' / 'src')\nif _p not in sys.path:\n    sys.path.insert(0, _p)\n",
        encoding="utf-8")

    app = bundle / "app"
    for d in ("config", "schemas"):
        copy_tree_clean(ROOT / d, app / d)
    copy_tree_clean(ROOT / "src/cnvol", app / "src/cnvol")
    (app / "cache").mkdir(parents=True, exist_ok=True)
    tq_cal = ROOT / "cache/tq_trading_calendar.json"
    if tq_cal.exists():
        shutil.copy2(tq_cal, app / "cache/tq_trading_calendar.json")
    (app / "artifacts/baseline").mkdir(parents=True, exist_ok=True)
    shutil.copy2(ROOT / "artifacts/guide.json", app / "artifacts/guide.json")
    for name in ("latest_baseline.json", "baseline_review_decision.json", "human_review.json"):
        src_b = ROOT / "artifacts/baseline" / name
        if src_b.exists():
            shutil.copy2(src_b, app / "artifacts/baseline" / name)
    # Fresh state directory: engine state is created from TqSdk runs, never from a dumped seed file.
    (app / "state").mkdir(parents=True, exist_ok=True)

    for name in ("CommodityVolTerminal.exe", "appsettings.json", "guide.json", "guide.txt", "initial_state.json"):
        shutil.copy2(args.terminal_dir / name, bundle / name)
    icon_src = ROOT / "desktop/CnVolTerminal/rb_icon.ico"
    if icon_src.exists():
        shutil.copy2(icon_src, bundle / "rb_icon.ico")

    (bundle / "START_WINDOWS.cmd").write_bytes(b"@echo off\r\nstart \"\" \"%~dp0CommodityVolTerminal.exe\"\r\n")
    readme = """COMMODITY VOL TERMINAL  WINDOWS X64  TQSDK WEBSOCKET BUNDLE

1. Extract the Terminal zip and the Runtime zip into the same user-writable folder.
2. TqSdk is the sole market-data vendor. Set your TqSdk auth in environment variables
   (never edit JSON configs with passwords). Example PowerShell for current user:
     [Environment]::SetEnvironmentVariable('TQ_AUTH_USER', '<your-tq-account>', 'User')
     [Environment]::SetEnvironmentVariable('TQ_AUTH_PASSWORD', '<your-tq-password>', 'User')
   Close and reopen the terminal after setting user environment variables.
3. Double-click CommodityVolTerminal.exe (or START_WINDOWS.cmd). No separate Python or
   .NET install is needed. The GUI renders local client cache immediately (<2 s cold start),
   starts the bundled engine on ws://127.0.0.1:8765 and receives live TqSdk pushes over
   WebSocket (no polling website, no manual market JSON or dumped seed data files).
4. Missing official settlement falls back to last price with settlement_flag=False and
   basis last_as_settlement. Missing official IV uses our Leisen-Reimer iv_ours and is
   validated by repricing and TqSdk delta. Higher-order Greeks remain experimental.
5. The product dropdown lists every Chinese futures ticker from the TqSdk instrument
   registry. Selection writes watchlist_user.confirmed with source and date. Unverified
   lifecycles fail closed on calibration with explicit reason codes.
6. All fonts are Calibri on a warm paper background. Icon is black square with white RB.
   appsettings.json colourConvention stays Bloomberg or Chinese (single flag).
"""
    (bundle / "WINDOWS_README.txt").write_text(readme, encoding="utf-8")

    exe = bundle / "CommodityVolTerminal.exe"
    pyexe = bundle / "runtime/python.exe"
    manifest = {
        "built_at_utc": datetime.now(timezone.utc).isoformat(),
        "python_version": "3.11.9", "tqsdk_version": "3.10.6", "pricelib_pin": "1.1.1",
        "numpy_pin": "1.26.4", "pyarrow_pin": "17.0.0", "websockets_pin": "16.0",
        "akshare_in_runtime": False, "manual_holiday_files_in_bundle": False, "dumped_seed_data_in_bundle": False,
        "icon_background": "#000000", "icon_letters": "RB", "icon_font_family": "Calibri",
        "terminal_exe_sha256": sha256(exe), "python_exe_sha256": sha256(pyexe),
        "windows_pyd_count": len(list((bundle / "runtime").rglob("*.pyd"))),
        "linux_so_count": len(list((bundle / "runtime").rglob("*.so"))),
        "windows_native_execution_tested": False, "windows_native_execution_passed": False,
        "cold_start_passed": None, "paint_p95_ms": None, "paint_budget_passed": None,
        "windows_native_execution_note": "Cross-assembled on Linux; flags flipped to true only by passing native Windows CI smoke",
    }
    (bundle / "BUILD_MANIFEST.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    zip_info = None
    if not args.skip_zip:
        assert args.zip_out is not None
        args.zip_out.parent.mkdir(parents=True, exist_ok=True)
        if args.zip_out.exists():
            args.zip_out.unlink()
        with zipfile.ZipFile(args.zip_out, "w", zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
            for p in sorted(bundle.rglob("*")):
                if p.is_file():
                    z.write(p, str(Path(bundle.name) / p.relative_to(bundle)))
        zip_info = str(args.zip_out)
    print(json.dumps({"bundle_dir": str(bundle), "zip": zip_info, **manifest}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
