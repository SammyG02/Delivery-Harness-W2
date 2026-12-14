"""Append-only JSONL records: ledger/, conversations/, deliveries/."""
from __future__ import annotations

import json
import threading
from datetime import datetime, timezone
from typing import Any

from harness.core import config

_lock = threading.Lock()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def append(rel_path: str, obj: dict[str, Any]) -> None:
    path = config.RECORDS / rel_path
    path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(obj, ensure_ascii=False, sort_keys=True, default=str)
    with _lock, open(path, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def read(rel_path: str) -> list[dict[str, Any]]:
    path = config.RECORDS / rel_path
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text(encoding="utf-8").splitlines() if x.strip()]
