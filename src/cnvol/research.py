from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any

from .util import ROOT, load_json, parse_ts


class ContractViolation(ValueError):
    def __init__(self, reason_code: str, detail: str) -> None:
        super().__init__(detail)
        self.reason_code = reason_code
        self.detail = detail


@dataclass(frozen=True)
class RunTask:
    task_id: str
    decision: str
    as_of: str
    universe: tuple[str, ...]
    evidence_rule: str
    score_threshold: float
    prompt_version: str = "1.0.0"


def validate_task(raw: dict[str, Any], contract: dict[str, Any] | None = None) -> RunTask:
    contract = contract or load_json(ROOT / "config/research_contract.json")
    tc = contract["task_template"]
    missing = [k for k in tc["required_fields"] if raw.get(k) in (None, "", [])]
    if missing:
        raise ContractViolation("VAGUE_TASK_MISSING_FIELDS", f"Missing required fields: {missing}")
    decision = str(raw["decision"]).strip()
    low = decision.lower()
    if len(decision) < tc["minimum_decision_length"] or any(p in low for p in tc["reject_patterns"]):
        raise ContractViolation("VAGUE_DECISION_REJECTED", "Decision statement is vague or non-decisional")
    try:
        parse_ts(raw["as_of"])
    except Exception as exc:
        raise ContractViolation("INVALID_AS_OF", f"Invalid as-of timestamp: {raw.get('as_of')}") from exc
    universe = tuple(str(x).upper() for x in raw["universe"])
    if not universe:
        raise ContractViolation("EMPTY_UNIVERSE", "Universe cannot be empty")
    threshold = float(raw["score_threshold"])
    if not 0.0 <= threshold <= 1.0:
        raise ContractViolation("INVALID_SCORE_THRESHOLD", "score_threshold must lie in [0,1]")
    return RunTask(str(raw.get("task_id", "RUN")), decision, raw["as_of"], universe,
                   str(raw["evidence_rule"]), threshold, str(raw.get("prompt_version", "1.0.0")))


class EvidenceLedger:
    """Point-in-time evidence gate; every factual claim cites ledger identifiers."""

    def __init__(self, as_of: str, evidence_rule: str) -> None:
        self.as_of = parse_ts(as_of)
        self.as_of_iso = self.as_of.isoformat()
        self.evidence_rule = evidence_rule
        self.items: dict[str, dict[str, Any]] = {}
        self.leakage_events: list[dict[str, Any]] = []

    def add(self, evidence_id: str, kind: str, available_at: str, citation: str,
            content_hash: str, allowed_kind: str, future_injection_test: bool = False) -> bool:
        contract = load_json(ROOT / "config/research_contract.json")
        if kind not in contract["allowed_evidence"]:
            self.leakage_events.append({"evidence_id": evidence_id, "reason": "DISALLOWED_EVIDENCE_KIND"})
            return False
        ts = parse_ts(available_at)
        if ts > self.as_of:
            self.leakage_events.append({"evidence_id": evidence_id, "reason": "POST_AS_OF_EVIDENCE",
                                        "available_at": available_at, "as_of": self.as_of_iso,
                                        "future_injection_test": future_injection_test})
            if future_injection_test:
                return False
            return False
        self.items[evidence_id] = {"evidence_id": evidence_id, "kind": kind, "type": allowed_kind,
                                   "available_at": ts.isoformat(), "citation": citation,
                                   "content_hash": content_hash}
        return True

    def citation_bundle(self) -> list[dict[str, Any]]:
        return list(self.items.values())

    def check_claims(self, citations: list[str]) -> tuple[bool, list[str]]:
        missing = [c for c in citations if c not in self.items]
        return (not missing and len(citations) > 0), missing
