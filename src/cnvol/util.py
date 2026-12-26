from __future__ import annotations

import hashlib
import json
import math
import os
import platform
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import numpy as np

TZ_SHANGHAI = ZoneInfo("Asia/Shanghai")
ROOT = Path(__file__).resolve().parents[2]


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def iso_now() -> str:
    return utc_now().isoformat()


def to_iso(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=TZ_SHANGHAI)
    return value.isoformat()


def parse_ts(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        dt = value
    else:
        dt = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=TZ_SHANGHAI)
    return dt


def utc_instant(value: str | datetime) -> datetime:
    return parse_ts(value).astimezone(timezone.utc)


def is_before_or_equal(a: str | datetime, b: str | datetime) -> bool:
    return utc_instant(a) <= utc_instant(b)


def is_strictly_before(a: str | datetime, b: str | datetime) -> bool:
    return utc_instant(a) < utc_instant(b)


def clean_json(value: Any) -> Any:
    """Convert NumPy/NaN values into strict JSON-compatible objects."""
    if isinstance(value, dict):
        return {str(k): clean_json(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [clean_json(v) for v in value]
    if isinstance(value, np.ndarray):
        return clean_json(value.tolist())
    if isinstance(value, (np.integer,)):
        return int(value)
    if isinstance(value, (np.floating, float)):
        f = float(value)
        return f if math.isfinite(f) else None
    if isinstance(value, (np.bool_,)):
        return bool(value)
    if isinstance(value, datetime):
        return to_iso(value)
    if isinstance(value, Path):
        return str(value)
    return value


def dumps(value: Any) -> str:
    return json.dumps(clean_json(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_json(value: Any) -> str:
    return sha256_bytes(dumps(value).encode("utf-8"))


def load_json(path: str | Path, default: Any = None) -> Any:
    p = Path(path)
    if not p.exists():
        if default is not None:
            return default
        raise FileNotFoundError(str(p))
    return json.loads(p.read_text(encoding="utf-8"))


def atomic_write_json(path: str | Path, value: Any) -> Path:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=p.name + ".", suffix=".tmp", dir=str(p.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(clean_json(value), ensure_ascii=False, indent=2))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, p)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    return p


def append_jsonl(path: str | Path, row: dict[str, Any]) -> None:
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with p.open("a", encoding="utf-8") as fh:
        fh.write(dumps(row) + "\n")


def immutable_json(path: str | Path, value: Any) -> Path:
    p = Path(path)
    if p.exists():
        existing = sha256_bytes(p.read_bytes())
        incoming = sha256_bytes(json.dumps(clean_json(value), ensure_ascii=False, indent=2).encode("utf-8"))
        if existing != incoming:
            raise FileExistsError(f"Refusing to overwrite immutable artifact: {p}")
        return p
    atomic_write_json(p, value)
    return p


def code_digest() -> str:
    src = ROOT / "src" / "cnvol"
    h = hashlib.sha256()
    for p in sorted(src.glob("*.py")):
        h.update(p.name.encode())
        h.update(p.read_bytes())
    return h.hexdigest()


def config_digest() -> str:
    h = hashlib.sha256()
    for p in sorted((ROOT / "config").glob("*.json")):
        h.update(p.name.encode())
        h.update(p.read_bytes())
    return h.hexdigest()


def runtime_fingerprint() -> dict[str, str]:
    return {"python": platform.python_version(), "system": platform.system(), "machine": platform.machine()}


def deep_diff(old: Any, new: Any, base: list[Any] | None = None) -> list[dict[str, Any]]:
    """JSON Pointer-style delta for changed panels only."""
    base = list(base or [])
    if isinstance(old, dict) and isinstance(new, dict):
        ops: list[dict[str, Any]] = []
        for k in sorted(set(old) - set(new)):
            ops.append({"op": "remove", "path": base + [k]})
        for k in new:
            if k not in old:
                ops.append({"op": "add", "path": base + [k], "value": clean_json(new[k])})
            else:
                ops.extend(deep_diff(old[k], new[k], base + [k]))
        return ops
    if old != new:
        return [{"op": "replace", "path": base, "value": clean_json(new)}]
    return []


class Timer:
    def __init__(self) -> None:
        self.t0 = time.perf_counter()

    def ms(self) -> float:
        return (time.perf_counter() - self.t0) * 1000.0
