#!/usr/bin/env python3
"""Build immutable evidence zip and release SHA-256 manifest.

Private repository: includes immutable cleaned/spread Parquet and product state JSONs so
full checkout plus extracted zip reproduces archived surfaces exactly (G15).
Public repository: omits raw TqSdk market-data Parquet to respect TqSdk redistribution terms.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def sha256_file(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", type=Path, default=Path("dist/CnVolEvidence_And_Traces.zip"))
    ap.add_argument("--public-repo", action="store_true")
    ap.add_argument("--repo", type=Path, default=None)
    ap.add_argument("--manifest-out", type=Path, default=Path("release/SHA256_MANIFEST.json"))
    ap.add_argument("--bundle", type=Path, default=None)
    args = ap.parse_args()

    root = ROOT
    out = args.out if args.out.is_absolute() else root / args.out
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".zip.tmp")

    meta_folders = ["artifacts/baseline", "artifacts/expost", "artifacts/private_benchmark", "artifacts/run_logs"]
    parquet_folders = [] if args.public_repo else ["artifacts/cleaned", "artifacts/raw_spread", "artifacts/product_states"]
    with zipfile.ZipFile(tmp, "w", zipfile.ZIP_DEFLATED, compresslevel=6, allowZip64=True) as z:
        for f in meta_folders + parquet_folders:
            for p in sorted((root / f).rglob("*")) if (root / f).exists() else []:
                if p.is_file() and "__pycache__" not in p.parts:
                    z.write(p, str(p.relative_to(root)))
        for extra in ("artifacts/scorecard.json", "artifacts/real_tq_cycle_summary.json", "artifacts/real_cycle_summary.json",
                      "artifacts/local_vol_pool_verification.json", "artifacts/verification_gfex_replay.json",
                      "artifacts/guide.json", "docs/verification_tests.txt", "docs/BUILD_VERIFICATION.json"):
            p = root / extra
            if p.exists() and p.is_file():
                z.write(p, extra)
        for p in sorted((root / "docs").glob("*.md")):
            z.write(p, str(p.relative_to(root)))
        for p in sorted((root / "docs/ui_screenshots").glob("*.png")):
            z.write(p, str(p.relative_to(root)))
        readme = {
            "public_repo_mode": bool(args.public_repo),
            "raw_tqsdk_market_parquet_included": not args.public_repo,
            "licence_note": ("Raw TqSdk market Parquet omitted in public mode under TqSdk no-external-redistribution terms; "
                             "live replay with TqSdk credentials pulls fresh TqSdk data"
                             if args.public_repo else "Immutable inputs included for offline exact surface replay"),
            "excluded_raw_chain_files_note": "Raw uncleaned chain Parquet stays local to avoid vendor row redistribution; cleaned snapshots and spread bars support replay",
        }
        z.writestr("EVIDENCE_MANIFEST.json", json.dumps(readme, indent=2))
    os.replace(tmp, out)
    with zipfile.ZipFile(out) as z:
        bad = z.testzip()
        if bad:
            raise SystemExit(f"Corrupt zip entry {bad}")

    # Replay reproduction proof on the cleaned Parquet actually included (cleaned + raw_spread + product_states).
    files_manifest = [f for f in meta_folders if (root / f).exists()]
    for rel in (["artifacts/cleaned", "artifacts/raw_spread", "artifacts/product_states"] if not args.public_repo else []):
        files_manifest.append(rel)
    entry_hashes = {}
    with zipfile.ZipFile(out) as z:
        for info in z.infolist():
            if info.filename.endswith((".parquet", ".json")):
                entry_hashes[info.filename] = hashlib.sha256(z.read(info.filename)).hexdigest()

    manifest: dict = {"generated_by": "scripts/package_evidence.py", "evidence_zip": str(out.name),
                      "evidence_zip_sha256": sha256_file(out), "evidence_zip_bytes": out.stat().st_size,
                      "public_repo_mode": bool(args.public_repo), "parquet_file_count": sum(1 for k in entry_hashes if k.endswith(".parquet")),
                      "entry_sha256": entry_hashes}
    if args.bundle and args.bundle.exists():
        manifest["git_bundle_sha256"] = sha256_file(args.bundle)
        manifest["git_bundle_file"] = args.bundle.name
    mout = args.manifest_out if args.manifest_out.is_absolute() else root / args.manifest_out
    mout.parent.mkdir(parents=True, exist_ok=True)
    mout.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in manifest.items() if k != "entry_sha256"}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
