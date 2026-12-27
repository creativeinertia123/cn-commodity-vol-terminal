#!/usr/bin/env python3
"""Ensure private GitHub repository exists via REST with browser UA on first attempt."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from github_release_rest import BROWSER_UA, GhRest, ensure_repo  # noqa: E402


def main() -> int:
    slug = sys.argv[1]
    owner, name = slug.split("/", 1)
    token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    gh = GhRest(token)
    # Browser UA applied in GhRest.call headers on first request.
    r = ensure_repo(gh, owner, name, private=True)
    print(json.dumps({"full_name": r.get("full_name"), "private": r.get("private"), "created_or_existing": True}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
