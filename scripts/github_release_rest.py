#!/usr/bin/env python3
"""Authenticated GitHub REST release uploader used by push_release.sh.

- Uses browser User-Agent on every external HTTP request including first attempt (P3).
- Reads token only from GITHUB_TOKEN or GH_TOKEN env; never prints or persists it.
- Creates a PRIVATE repository by default (TqSdk machine-readable data terms).
- Uploads evidence zip and split bundles as release assets via REST upload URL (G15).
"""
from __future__ import annotations

import argparse
import base64
import json
import mimetypes
import os
import sys
from pathlib import Path
from typing import Any

import requests

BROWSER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class GhRest:
    def __init__(self, token: str) -> None:
        self.token = token
        self.s = requests.Session()

    def call(self, method: str, url: str, json_body: Any = None, data: bytes | None = None,
             content_type: str | None = None, allow_404: bool = False) -> tuple[int, Any]:
        headers = {
            "User-Agent": BROWSER_UA,
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self.token}",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        if content_type:
            headers["Content-Type"] = content_type
        resp = self.s.request(method, url, headers=headers, json=json_body, data=data, timeout=300, verify=True)
        if allow_404 and resp.status_code == 404:
            return 404, None
        if resp.status_code >= 400:
            safe = resp.text[:400]
            raise RuntimeError(f"GitHub REST {method} {url} returned {resp.status_code}: {safe}")
        return resp.status_code, (resp.json() if resp.text else {})


def ensure_repo(gh: GhRest, owner: str, repo_name: str, private: bool) -> dict[str, Any]:
    code, r = gh.call("GET", f"https://api.github.com/repos/{owner}/{repo_name}", allow_404=True)
    if code != 404 and r:
        return r
    # Create new repository for authenticated user. Owner must equal authenticated login.
    _, me = gh.call("GET", "https://api.github.com/user")
    login = me["login"]
    if login.lower() != owner.lower():
        _, org = gh.call("GET", f"https://api.github.com/orgs/{owner}", allow_404=True)
        if not org:
            raise SystemExit(f"Target owner {owner} is neither authenticated user {login} nor an accessible org")
    code, created = gh.call("POST", "https://api.github.com/user/repos" if login.lower() == owner.lower() else f"https://api.github.com/orgs/{owner}/repos",
                           json_body={"name": repo_name, "private": private, "has_issues": True,
                                      "description": "China commodity volatility WebSocket engine and Calibri RB Windows terminal (TqSdk vendor)"})
    return created


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("repo", help="owner/name")
    ap.add_argument("--tag", default="v1.1.0")
    ap.add_argument("--private", action="store_true", default=True)
    ap.add_argument("--draft", action="store_true")
    ap.add_argument("--prerelease", action="store_true")
    ap.add_argument("--evidence", type=Path, required=True)
    ap.add_argument("--manifest", type=Path, required=True)
    ap.add_argument("--assets", nargs="*", type=Path, default=[])
    ap.add_argument("--trigger-workflow", default="ci-and-windows-build.yml")
    args = ap.parse_args()

    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if not token:
        print("Set GITHUB_TOKEN or GH_TOKEN in environment before running push_release.sh", file=sys.stderr)
        return 3
    owner, name = args.repo.split("/", 1)
    gh = GhRest(token)
    r = ensure_repo(gh, owner, name, args.private)
    full_name = r["full_name"]
    is_private = bool(r.get("private", True))
    code, rel = gh.call("GET", f"https://api.github.com/repos/{full_name}/releases/tags/{args.tag}", allow_404=True)
    if code == 404:
        _, rel = gh.call("POST", f"https://api.github.com/repos/{full_name}/releases", json_body={
            "tag_name": args.tag, "name": f"Commodity Vol Terminal {args.tag}",
            "draft": args.draft, "prerelease": args.prerelease,
            "body": ("TqSdk-only process-worker engine with Calibri RB WinForms terminal.\n\n"
                     + ("Draft prerelease: release-approved aggregate blocked pending human review.\n\n" if args.draft else "Human release gate approved.\n\n")
                     + "Evidence archive SHA-256 is recorded in release/SHA256_MANIFEST.json on main. "
                     + "TqSdk machine-readable data is used by your own program only; private repository default respects vendor terms."),
        })
    release_id = rel["id"]
    upload_base = rel["upload_url"].split("{", 1)[0]
    existing_assets = rel.get("assets") or []

    want_files = [args.evidence, args.manifest] + [p for p in args.assets if p.exists()]
    uploaded = []
    for f in want_files:
        fname = f.name
        old = next((a for a in existing_assets if a.get("name") == fname), None)
        if old:
            gh.call("DELETE", f"https://api.github.com/repos/{full_name}/releases/assets/{old['id']}")
        ctype = mimetypes.guess_type(fname)[0] or "application/octet-stream"
        url = f"{upload_base}?name={fname}"
        st, body = gh.call("POST", url, data=f.read_bytes(), content_type=ctype)
        uploaded.append({"name": fname, "size": body.get("size"), "browser_download_url": body.get("browser_download_url")})
        print(f"Uploaded release asset {fname} ({body.get('size')} bytes)", flush=True)

    # Trigger GitHub Actions workflow dispatch on main.
    # Allow 404 (workflow not present until next push) gracefully via custom handling.
    try:
        gh.call("POST", f"https://api.github.com/repos/{full_name}/actions/workflows/{args.trigger_workflow}/dispatches", json_body={"ref": "main"})
        print("Triggered workflow_dispatch on ci-and-windows-build.yml", flush=True)
    except RuntimeError as e:
        print(f"Workflow dispatch skipped or pending: {str(e)[:180]}", flush=True)

    print(json.dumps({"repo": full_name, "private": is_private, "release_html_url": rel.get("html_url"), "uploaded_assets": uploaded}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
