#!/usr/bin/env python3
"""Print GitHub repo visibility (private=true/false) via REST with browser UA."""
from __future__ import annotations

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from github_release_rest import GhRest  # noqa: E402

slug = sys.argv[1]
token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
if not token:
    print("true")
    raise SystemExit(0)
try:
    code, r = GhRest(token).call("GET", f"https://api.github.com/repos/{slug}", allow_404=True)
    print("true" if (code == 404 or not r) else str(bool(r.get("private"))).lower())
except Exception:
    print("true")
