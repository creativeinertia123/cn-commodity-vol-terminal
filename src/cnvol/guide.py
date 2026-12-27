from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

from .util import ROOT, atomic_write_json, clean_json, dumps, load_json


def compute_spec_hash(spec: dict[str, Any]) -> str:
    d = {k: v for k, v in spec.items() if k != "content_sha256"}
    return hashlib.sha256(dumps(d).encode("utf-8")).hexdigest()


def label_ok(label: str) -> bool:
    return bool(label) and len(label.split()) <= 3 and all(ch.isalnum() or ch == " " for ch in label)


def build_guide(spec: dict[str, Any]) -> dict[str, Any]:
    return {
        "guide_version": "1.1.0",
        "panel_spec_hash": spec["content_sha256"],
        "title": "Desk Guide",
        "guide_text": spec.get("guide_text", []),
        "workflow": spec.get("workflow", []),
        "panels": spec["panels"],
        "day_one": spec["day_one"],
        "first_week": spec["first_week"],
        "glossary": spec["glossary"],
        "escalation_policy": spec["escalation_policy"],
    }


def _flat_guide_text(guide: dict[str, Any]) -> str:
    """Trader guide paragraphs when present, otherwise level-1 prose lines only."""
    guide_text = guide.get("guide_text") or []
    if guide_text:
        return "\n\n".join(str(p).strip() for p in guide_text if str(p).strip()) + "\n"
    lines: list[str] = []

    def add_list(items: list[Any]) -> None:
        for x in items or []:
            t = str(x).strip().lstrip("-*0123456789. ").strip()
            if t:
                lines.append(t)

    add_list(guide.get("workflow", []))
    add_list(guide.get("day_one", []))
    add_list(guide.get("first_week", []))
    glossary = guide.get("glossary") or {}
    for k, v in list(glossary.items())[:80]:
        lines.append(f"{k}: {str(v).strip()}")
    add_list(guide.get("escalation_policy", []))
    return "\n\n".join(lines) + "\n"


def sync_guide() -> tuple[Path, Path]:
    p = ROOT / "config/panel_specs.json"
    spec = load_json(p)
    actual = compute_spec_hash(spec)
    if spec.get("content_sha256") != actual:
        spec["content_sha256"] = actual
        atomic_write_json(p, spec)
    bad = []
    glossary = spec["glossary"]
    for panel in spec["panels"]:
        if not label_ok(panel["title"]):
            bad.append(panel["title"])
        for lab in panel["labels"]:
            if not label_ok(lab):
                bad.append(lab)
            if lab not in glossary:
                raise RuntimeError(f"Guide glossary missing label {lab!r}")
    if bad:
        raise RuntimeError(f"Non-Guide labels violate three-word punctuation rule: {bad}")
    guide = build_guide(spec)
    guide["guide_content_hash"] = hashlib.sha256(dumps(guide).encode("utf-8")).hexdigest()
    p1 = ROOT / "artifacts/guide.json"
    p2 = ROOT / "desktop/CnVolTerminal/guide.json"
    atomic_write_json(p1, guide)
    atomic_write_json(p2, guide)
    txt = _flat_guide_text(guide)
    for tp in (ROOT / "artifacts/guide.txt", ROOT / "desktop/CnVolTerminal/guide.txt"):
        tmp = tp.with_suffix(".txt.tmp")
        tmp.write_text(txt, encoding="utf-8")
        tmp.replace(tp)
    return p1, p2


def verify_guide() -> dict[str, Any]:
    spec = load_json(ROOT / "config/panel_specs.json")
    guide = load_json(ROOT / "desktop/CnVolTerminal/guide.json", {})
    expected = compute_spec_hash(spec)
    drift = []
    if spec.get("content_sha256") != expected:
        drift.append("panel_specs content_sha256 mismatch")
    if guide.get("panel_spec_hash") != expected:
        drift.append("desktop guide panel_spec_hash stale")
    for panel in spec["panels"]:
        for lab in panel["labels"]:
            if lab not in guide.get("glossary", {}):
                drift.append(f"missing glossary {lab}")
        if not label_ok(panel["title"]):
            drift.append(f"bad title {panel['title']}")
    gtxt_path = ROOT / "desktop/CnVolTerminal/guide.txt"
    gtxt = gtxt_path.read_text(encoding="utf-8") if gtxt_path.exists() else ""
    if not gtxt or "##" in gtxt or "[^" in gtxt or "footnote" in gtxt.lower():
        drift.append("guide.txt missing or contains headings/footnotes")
    return {"ok": not drift, "drift": drift, "expected_hash": expected, "guide_hash": guide.get("panel_spec_hash"),
            "guide_txt_level1_only": bool(gtxt and "##" not in gtxt)}
