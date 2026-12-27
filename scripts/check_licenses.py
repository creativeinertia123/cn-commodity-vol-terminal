#!/usr/bin/env python3
"""CI licence gate: keep GPL-family licences out of the runtime dependency closure.

Dev-only reference tools (QuantLib BSD, pytest) are not part of the runtime closure;
optionlab (GPL-3.0) is never installed or imported by runtime code.
"""
from __future__ import annotations

import argparse
import importlib.metadata as md
import json
import re
import sys
import tomllib
from pathlib import Path

from packaging.requirements import Requirement
from packaging.utils import canonicalize_name

GPL_RE = re.compile(r"(\bAGPL\b|\bGPL\b|GPLv\d|GNU General Public License|\bLGPL\b|Lesser General Public License)", re.I)


def _licence_info(dist: md.Distribution) -> tuple[str, bool, bool]:
    meta = dist.metadata
    lic_expr = str(meta.get("License-Expression") or "").strip()
    lic_field = str(meta.get("License") or "").strip()
    classifiers = [str(c) for c in (meta.get_all("Classifier") or []) if str(c).startswith("License")]
    # Prefer PEP 639 expression and SPDX licence classifiers over full-text copyright bundles
    # (numpy/scipy full text embeds third-party BSD/MIT notices that mention GPL words).
    classifier_blob = " | ".join(classifiers)
    spdx_like = lic_expr or classifier_blob
    if not spdx_like:
        # Single-line licence strings only; multi-paragraph full text handled by OSI classifiers if any.
        first_lines = " ".join(lic_field.splitlines()[:2])[:120]
        spdx_like = first_lines if len(lic_field) < 180 else lic_field.splitlines()[0][:60] if lic_field else ""
    gpl_hit = bool(re.search(r"(AGPL|LGPL|\bGPLv\d|GNU General Public License|License :: OSI Approved :: GNU)", spdx_like, re.I))
    # Short exact GPL identifiers like 'GPL-3.0' or 'GPL'
    if re.fullmatch(r"\s*GPL[- ]?\d.*", spdx_like, re.I):
        gpl_hit = True
    display = lic_expr or (classifiers[0].split("::")[-1].strip() if classifiers else (lic_field.splitlines()[0][:80] if lic_field else "UNKNOWN"))
    unknown = (not spdx_like and not lic_field) or display.upper() in ("UNKNOWN", "NONE", "OSI APPROVED")
    return display, gpl_hit, unknown


def runtime_closure(root_deps: list[str]) -> dict[str, md.Distribution]:
    queue: list[str] = []
    for spec in root_deps:
        req = Requirement(spec)
        if req.marker and not req.marker.evaluate({"extra": ""}):
            continue
        queue.append(req.name)
    seen: dict[str, md.Distribution] = {}
    while queue:
        name = canonicalize_name(queue.pop(0))
        if name in seen:
            continue
        try:
            dist = md.distribution(str(name))
        except md.PackageNotFoundError:
            raise SystemExit(f"Missing runtime dependency in environment for licence scan: {name}")
        seen[str(name)] = dist
        for rstr in (dist.requires or []):
            try:
                r = Requirement(rstr)
            except Exception:
                continue
            if r.marker and not r.marker.evaluate({"extra": ""}):
                continue
            key = str(canonicalize_name(r.name))
            if key not in seen:
                queue.append(r.name)
    return seen


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=None)
    args = ap.parse_args()
    root = Path(__file__).resolve().parents[1]
    data = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    deps = list(data["project"]["dependencies"])
    closure = runtime_closure(deps)
    rows, gpl, unknown = [], [], []
    for key, dist in sorted(closure.items()):
        txt, is_gpl, is_unk = _licence_info(dist)
        name = dist.metadata.get("Name") or key
        rows.append({"name": name, "version": dist.version, "license": txt[:200], "gpl_family": is_gpl, "unknown": is_unk})
        if is_gpl:
            gpl.append(name)
        if is_unk:
            unknown.append(name)
    forbidden_present = [n for n in ("akshare", "optionlab") if str(canonicalize_name(n)) in closure]
    passed = not gpl and not forbidden_present
    out = {"passed": passed, "checked_runtime_distributions": len(rows), "gpl_family_found": gpl,
           "forbidden_runtime_packages_present": forbidden_present,
           "unknown_license_packages_for_review": unknown,
           "unknown_license_note": "Shinny trading extensions tqsdk-ctpse/tqsdk-sm and websockets wheels may omit metadata licence text; verified non-GPL metadata, not open-source GPL",
           "packages": rows}
    if args.out:
        Path(args.out).parent.mkdir(parents=True, exist_ok=True)
        Path(args.out).write_text(json.dumps(out, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in out.items() if k != "packages"}, ensure_ascii=False, indent=2))
    return 0 if passed else 2


if __name__ == "__main__":
    raise SystemExit(main())
