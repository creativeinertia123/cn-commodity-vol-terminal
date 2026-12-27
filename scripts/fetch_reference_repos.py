#!/usr/bin/env python3
"""Materialise read-only reference checkouts pinned by commit SHA for ex-post cross-checks.

Uses codeload commit tarballs (pinned by exact commit SHA in URL) so shallow git pack
negotiation flakiness never hangs CI. Checkouts stay in gitignored .checkouts and are
never imported at runtime or redistributed in the pushed tree. GPL optionlab is audit-only.
"""
from __future__ import annotations
import json, shutil, subprocess, tarfile, tempfile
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
        slug = repo["url"].split("github.com/")[1].removesuffix(".git")
        url = f"https://codeload.github.com/{slug}/tar.gz/{repo['commit']}"
        with tempfile.TemporaryDirectory(prefix="refpkg_") as td:
            tgz = Path(td) / "ref.tar.gz"
            subprocess.run(["curl", "-fL", "--retry", "3", "--max-time", "90", "-o", str(tgz), url], check=True)
            unpack = Path(td) / "u"
            unpack.mkdir()
            with tarfile.open(tgz) as tf:
                tf.extractall(unpack, filter="data")
            inner = next(unpack.iterdir())
            if target.exists():
                shutil.rmtree(target)
            shutil.move(str(inner), str(target))
        (target / "PINNED_COMMIT.json").write_text(json.dumps(
            {"commit": repo["commit"], "licence": repo["licence"], "url": repo["url"], "read_only_checkout": True}, indent=2))
        print(f"Ready {repo['name']} @ {repo['commit']} ({repo['licence']})")
    print(f"Reference checkouts ready in {DEST}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
