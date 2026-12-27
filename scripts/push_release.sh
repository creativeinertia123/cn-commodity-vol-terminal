#!/usr/bin/env bash
# G14/G15 credentialed release script:
# push bundle/repo, create tag, commit SHA-256 manifest in text repo, upload evidence zip
# as GitHub Release asset via REST, and trigger Windows CI.
set -euo pipefail

REPO_SLUG="${1:-}"
TAG="${2:-v1.1.0}"
if [[ -z "$REPO_SLUG" ]]; then
  echo "Usage: GITHUB_TOKEN=... bash scripts/push_release.sh <owner>/<repo> [tag]" >&2
  exit 2
fi
if [[ -z "${GITHUB_TOKEN:-}" && -z "${GH_TOKEN:-}" ]]; then
  echo "Set GITHUB_TOKEN or GH_TOKEN in your environment (never commit tokens)." >&2
  exit 3
fi

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT"
PY="${PYTHON_BIN:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then PY=python; fi
export PYTHONPATH="$ROOT/src${PYTHONPATH:+:$PYTHONPATH}"

"$PY" -m pytest tests -q
"$PY" -m cnvol.cli guide-check
"$PY" scripts/check_licenses.py

# Human release gate: release-approved aggregate stays blocked until human review exists (G14).
RELEASE_STATE=$("$PY" - <<'EOF'
import json, sys
from pathlib import Path
sys.path.insert(0, "src")
from cnvol.util import load_json
bdir = Path("artifacts/baseline")
latest = load_json(bdir / "latest_baseline.json", {})
human = load_json(bdir / "human_review.json", {})
score_ok = bool((latest.get("scorecard") or {}).get("passed"))
human_ok = human.get("review_status") == "approved" and human.get("reviewer_type") == "human" and bool(human.get("human_signoff"))
print("approved" if (score_ok and human_ok) else "blocked")
EOF
)

DRAFT_FLAGS=""
if [[ "$RELEASE_STATE" != "approved" ]]; then
  echo "Release-approved aggregate is BLOCKED pending human review (G14)."
  if [[ "${ALLOW_PRERELEASE_DRAFT:-0}" != "1" ]]; then
    echo "Run: PYTHONPATH=src $PY -m cnvol.cli review-human --reviewer '<name>' --approve"
    echo "Or explicitly create a DRAFT PRERELEASE with ALLOW_PRERELEASE_DRAFT=1."
    exit 4
  fi
  DRAFT_FLAGS="--draft --prerelease"
  echo "ALLOW_PRERELEASE_DRAFT=1 set: release will be uploaded strictly as a GitHub draft prerelease."
fi

# Check target repo visibility for TqSdk redistribution rule before packaging evidence.
IS_PRIVATE=$("$PY" scripts/github_repo_visibility.py "$REPO_SLUG" 2>/dev/null || echo "true")
EVID_ARGS=()
if [[ "$IS_PRIVATE" != "true" ]]; then
  echo "Target repo is PUBLIC or absent-to-be-created-private: omitting raw TqSdk Parquet under TqSdk terms."
  EVID_ARGS+=(--public-repo)
  PUBLIC_FLAG=1
else
  PUBLIC_FLAG=0
fi

mkdir -p dist release
"$PY" scripts/package_evidence.py --out "dist/CnVolEvidence_And_Traces.zip" --manifest-out "release/SHA256_MANIFEST.json" "${EVID_ARGS[@]}"

# Commit sha256 manifest into the text repository BEFORE cutting the final git bundle (G15).
git add "release/SHA256_MANIFEST.json"
if ! git diff --cached --quiet; then
  git -c user.name="${GIT_AUTHOR_NAME:-cnvol-release}" -c user.email="${GIT_AUTHOR_EMAIL:-release@local}" commit -m "Record release SHA-256 manifest for $TAG"
fi
if ! git rev-parse -q --verify "refs/tags/$TAG" >/dev/null; then
  git tag "$TAG"
elif [[ "$(git rev-parse "$TAG")" != "$(git rev-parse main)" ]]; then
  echo "Tag $TAG already exists on another commit; refusing to move tags. Supply a fresh tag argument." >&2
  exit 6
fi

# Bundle now includes the commit carrying SHA256_MANIFEST.json.
git bundle create "dist/CnVolRepository.bundle" main
git bundle verify "dist/CnVolRepository.bundle"

"$PY" - <<'EOF_SHA'
import hashlib
from pathlib import Path
lines = []
for p in sorted(Path("dist").glob("*")):
    if p.is_file() and p.suffix in (".zip", ".bundle"):
        lines.append(f"{hashlib.sha256(p.read_bytes()).hexdigest()}  {p.as_posix()}")
Path("dist/SHA256SUMS.txt").write_text("\n".join(lines) + "\n", encoding="utf-8")
EOF_SHA

export GITHUB_TOKEN="${GITHUB_TOKEN:-$GH_TOKEN}"
# Create private repo first if it does not exist, then push with per-command auth header (token not saved in git config).
"$PY" scripts/ensure_github_repo.py "$REPO_SLUG"
git -c http.extraHeader="Authorization: Bearer $GITHUB_TOKEN" push "https://github.com/$REPO_SLUG.git" "main:main"
git -c http.extraHeader="Authorization: Bearer $GITHUB_TOKEN" push "https://github.com/$REPO_SLUG.git" "refs/tags/$TAG:refs/tags/$TAG"

# Verify remote matches local via normal git fetch of remote ref into temp ref.
git -c http.extraHeader="Authorization: Bearer $GITHUB_TOKEN" fetch "https://github.com/$REPO_SLUG.git" main:refs/remotes/github-verify/main
LOCAL_SHA="$(git rev-parse main)"
REMOTE_SHA="$(git rev-parse refs/remotes/github-verify/main)"
if [[ "$LOCAL_SHA" != "$REMOTE_SHA" ]]; then
  echo "Remote main ($REMOTE_SHA) does not match local main ($LOCAL_SHA)" >&2
  exit 5
fi
echo "Verified remote main matches local commit $LOCAL_SHA"

ASSETS=("dist/CnVolRepository.bundle" "dist/SHA256SUMS.txt")
[[ -f "CommodityVolTerminal_Windows_x64_Terminal.zip" ]] && ASSETS+=("CommodityVolTerminal_Windows_x64_Terminal.zip")
[[ -f "CommodityVolEngine_Windows_x64_Runtime.zip" ]] && ASSETS+=("CommodityVolEngine_Windows_x64_Runtime.zip")
[[ -f "dist/CommodityVolTerminal_Windows_x64_Terminal.zip" ]] && ASSETS+=("dist/CommodityVolTerminal_Windows_x64_Terminal.zip")
[[ -f "dist/CommodityVolEngine_Windows_x64_Runtime.zip" ]] && ASSETS+=("dist/CommodityVolEngine_Windows_x64_Runtime.zip")

"$PY" scripts/github_release_rest.py "$REPO_SLUG" --tag "$TAG" --evidence "dist/CnVolEvidence_And_Traces.zip" --manifest "release/SHA256_MANIFEST.json" ${DRAFT_FLAGS} --assets "${ASSETS[@]}"
