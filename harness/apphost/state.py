"""Small key-value store shared by all versions of one product (approvals, effects, case memory)."""
from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any


class State:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._c = sqlite3.connect(path, check_same_thread=False, isolation_level=None, timeout=30)
        self._c.execute("PRAGMA journal_mode=WAL")
        self._c.execute("CREATE TABLE IF NOT EXISTS kv (k TEXT PRIMARY KEY, v TEXT)")
        self._lock = threading.Lock()

    def get(self, key: str, default: Any = None) -> Any:
        with self._lock:
            row = self._c.execute("SELECT v FROM kv WHERE k=?", (key,)).fetchone()
        return json.loads(row[0]) if row else default

    def put(self, key: str, value: Any) -> None:
        with self._lock:
            self._c.execute("INSERT OR REPLACE INTO kv VALUES (?,?)", (key, json.dumps(value, default=str)))

    def put_if_absent(self, key: str, value: Any) -> bool:
        with self._lock:
            cur = self._c.execute("INSERT OR IGNORE INTO kv VALUES (?,?)", (key, json.dumps(value, default=str)))
            return cur.rowcount == 1

    def prefix(self, prefix: str) -> list[tuple[str, Any]]:
        with self._lock:
            rows = self._c.execute("SELECT k, v FROM kv WHERE k LIKE ? ORDER BY k", (prefix + "%",)).fetchall()
        return [(k, json.loads(v)) for k, v in rows]
