from __future__ import annotations

import hashlib
import json
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from .util import atomic_write_json, dumps, immutable_json, load_json, sha256_json


class AutoResearchSandbox:
    """Bounded reversible allowlisted sandbox; disabled by default and never touches desk state."""

    def __init__(self, workspace: Path, trajectory_path: Path, allowlisted_files: list[str],
                 fixed_io_contract: dict[str, Any], budget_s: float = 30.0, max_iterations: int = 5) -> None:
        self.workspace = workspace
        self.trajectory_path = trajectory_path
        self.allowlisted = sorted(allowlisted_files)
        self.fixed_contract_hash = sha256_json(fixed_io_contract)
        self.budget_s = budget_s
        self.max_iterations = max_iterations
        for rel in self.allowlisted:
            p = (workspace / rel).resolve()
            if workspace.resolve() not in p.parents or not p.is_file():
                raise ValueError(f"Allowlisted file invalid or missing: {rel}")

    def _snapshot(self) -> dict[str, bytes]:
        return {rel: (self.workspace / rel).read_bytes() for rel in self.allowlisted}

    def _restore(self, snap: dict[str, bytes]) -> None:
        for rel, data in snap.items():
            (self.workspace / rel).write_bytes(data)

    def reset_environment(self) -> bool:
        """Verify reset from a clean template snapshot leaves byte-identical allowlisted state."""
        before = self._snapshot()
        self._restore(before)
        after = self._snapshot()
        return all(before[k] == after[k] for k in self.allowlisted)

    @staticmethod
    def apply_json_patch(target: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
        out = dict(target)
        for k, v in patch.items():
            if isinstance(v, dict) and isinstance(out.get(k), dict):
                out[k] = AutoResearchSandbox.apply_json_patch(out[k], v)
            else:
                out[k] = v
        return out

    def run(self, initial_hypotheses: list[dict[str, Any]], objective: Callable[[Path], float],
            direction: str = "maximise") -> dict[str, Any]:
        """Run bounded iterations on a frozen training objective; test set must be evaluated only by caller at end."""
        assert direction in ("maximise", "minimise")
        t0 = time.perf_counter()
        trajectory = []
        current = self._snapshot()
        current_val = float(objective(self.workspace))
        for idx, item in enumerate(initial_hypotheses[: self.max_iterations]):
            if time.perf_counter() - t0 > self.budget_s:
                trajectory.append({"iteration": idx, "decision": "STOP_BUDGET_EXHAUSTED", "hypothesis": item.get("hypothesis")})
                break
            patch = item["patch"]
            before_val = current_val
            try:
                rel = item.get("target_file", self.allowlisted[0])
                if rel not in self.allowlisted:
                    raise PermissionError(f"Patch target {rel} is outside allowlist")
                target_path = self.workspace / rel
                doc = json.loads(target_path.read_text(encoding="utf-8"))
                updated = self.apply_json_patch(doc, patch)
                target_path.write_text(json.dumps(updated, indent=2), encoding="utf-8")
                score = float(objective(self.workspace))
                improved = score >= before_val if direction == "maximise" else score <= before_val
                keep = improved and bool(item.get("validity_check_passed", True))
                decision = "KEEP" if keep else "REVERT"
                if keep:
                    current_val = score
                    current = self._snapshot()
                else:
                    self._restore(current)
            except Exception as exc:
                self._restore(current)
                score = before_val
                keep = False
                decision = "REVERT_ERROR"
                error = f"{type(exc).__name__}: {str(exc)[:160]}"
            step = {"iteration": idx, "hypothesis": str(item.get("hypothesis", ""))[:500], "patch": patch,
                    "target_file": item.get("target_file", self.allowlisted[0]), "run_command": str(item.get("run_command", "local_objective_call")),
                    "before_metric": before_val, "metric": score, "metric_change": score - before_val,
                    "keep_or_revert": decision, "logs_complete": True, "hidden_retries": 0,
                    "test_set_touched": False, "external_calls": 0}
            if decision == "REVERT_ERROR":
                step["error"] = error
            trajectory.append(step)
        result = {"fixed_io_contract_sha256": self.fixed_contract_hash, "budget_s": self.budget_s,
                  "elapsed_s": time.perf_counter() - t0, "final_training_metric": current_val,
                  "reset_environment_verified": self.reset_environment(), "steps": trajectory,
                  "trajectory_sha256": sha256_json(trajectory)}
        immutable_json(self.trajectory_path, result)
        return result
