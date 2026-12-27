#!/usr/bin/env python3
"""Package assembled bundle directory into two standard ZIPs that merge on extraction."""
from __future__ import annotations
import argparse
import zipfile
from pathlib import Path


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle-dir", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, required=True)
    args = ap.parse_args()
    b, out = args.bundle_dir, args.out_dir
    out.mkdir(parents=True, exist_ok=True)
    tzip = out / "CommodityVolTerminal_Windows_x64_Terminal.zip"
    rzip = out / "CommodityVolEngine_Windows_x64_Runtime.zip"
    top_names = ["CommodityVolTerminal.exe", "appsettings.json", "guide.json", "guide.txt", "initial_state.json",
                 "rb_icon.ico", "START_WINDOWS.cmd", "WINDOWS_README.txt", "BUILD_MANIFEST.json"]
    note = b / "EXTRACT_RUNTIME_ZIP_HERE.txt"
    note.write_bytes(b"Extract CommodityVolEngine_Windows_x64_Runtime.zip into this same folder so runtime and app sit beside CommodityVolTerminal.exe. Set TQ_AUTH_USER and TQ_AUTH_PASSWORD environment variables for live TqSdk data.\r\n")
    with zipfile.ZipFile(tzip, "w", zipfile.ZIP_DEFLATED, compresslevel=9, allowZip64=True) as z:
        for n in top_names:
            if (b / n).exists():
                z.write(b / n, n)
        z.write(note, note.name)
    with zipfile.ZipFile(rzip, "w", zipfile.ZIP_DEFLATED, compresslevel=9, allowZip64=True) as z:
        for folder in ("runtime", "app"):
            for p in sorted((b / folder).rglob("*")):
                if p.is_file():
                    z.write(p, str(p.relative_to(b)))
    print(f"{tzip}: {tzip.stat().st_size / 1e6:.2f} MB")
    print(f"{rzip}: {rzip.stat().st_size / 1e6:.2f} MB")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
