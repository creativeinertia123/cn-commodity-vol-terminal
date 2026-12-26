#!/usr/bin/env python3
"""Materialise read-only reference checkouts for ex-post cross-check tests."""
from __future__ import annotations
import json, shutil, subprocess, sys, tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "vendor/reference/.checkouts"


def main() -> int:
    manifest = json.loads((ROOT / "vendor/reference/manifest.json").read_text())
    DEST.mkdir(parents=True, exist_ok=True)
    for repo in manifest["repositories"]:
        target = DEST / repo["name"]
        if (target / repo["entry"]).exists():
            continue
        last_err = None
        for attempt in range(3):
            tmp = Path(tempfile.mkdtemp(prefix="refclone_"))
            try:
                subprocess.run(["git", "clone", "--depth", "1", repo["url"], str(tmp)], check=True)
                head = subprocess.check_output(["git", "-C", str(tmp), "rev-parse", "HEAD"], text=True).strip()
                if head != repo["commit"]:
                    subprocess.run(["git", "-C", str(tmp), "fetch", "--depth", "1", "origin", repo["commit"]], check=True)
                    subprocess.run(["git", "-C", str(tmp), "checkout", repo["commit"]], check=True)
                shutil.rmtree(tmp / ".git", ignore_errors=True)
                if target.exists():
                    shutil.rmtree(target)
                shutil.copytree(tmp, target, ignore=shutil.ignore_patterns(".git"))
                shutil.rmtree(tmp, ignore_errors=True)
                break
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                shutil.rmtree(tmp, ignore_errors=True)
        else:
            raise RuntimeError(f"Failed to fetch reference {repo['name']}: {last_err}")
    print(f"Reference checkouts ready in {DEST}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
