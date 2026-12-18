"""Repeated webhook-ids: a repeated id never causes new work.

Sim Hours retries deliver and submit_order with the same webhook-id and a new timestamp and signature (lead
tutor, 15 Dec: "Don't reject it. Treat it as a duplicate, don't act twice, and return the first result"; the
Factory contract guide says the same). The signature is checked against the new timestamp first, so:
  - same id, first call finished  -> the first call's response is sent again (no new work)
  - same id, first call running   -> wait for it (up to the longest deliver deadline), then send its response
  - same id, different body       -> still a duplicate: the first result, with the new JSON-RPC id
                                     (a signed retry from Sim Hours, e.g. a re-encoded request)
  - first call failed (no answer or not 2xx) -> released, so the retry is processed normally
  - first call was running when the harness crashed -> the retry after the restart runs it
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import sqlite3
import threading
import time
from pathlib import Path

from harness.core import config

WAIT_FOR_RUNNING_S = 300.0   # the longest deliver deadline a scenario may set
_lock = threading.Lock()


class WebhookIds:
    def __init__(self, path: Path | None = None):
        self.path = path or (config.DATA / "webhook_ids.sqlite3")
        self.started = time.time()   # a call still "running" from before this is from a harness that crashed
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._db() as c:
            c.execute("CREATE TABLE IF NOT EXISTS seen (id TEXT PRIMARY KEY, body_sha TEXT, state TEXT, "
                      "status INTEGER, headers TEXT, response BLOB, at REAL)")

    def _db(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30, isolation_level=None)

    def begin(self, webhook_id: str, body: bytes) -> str:
        """'new' (we own it now), 'done', 'running', or 'different_body'."""
        sha = hashlib.sha256(body).hexdigest()
        with _lock, self._db() as c:
            row = c.execute("SELECT body_sha, state, at FROM seen WHERE id=?", (webhook_id,)).fetchone()
            if row is not None and row[1] == "running" and float(row[2] or 0) < self.started:
                c.execute("DELETE FROM seen WHERE id=?", (webhook_id,))   # nobody runs it any more: run it again
                row = None
            if row is None:
                c.execute("INSERT INTO seen VALUES (?,?,?,?,?,?,?)", (webhook_id, sha, "running", None, None, None,
                                                                    time.time()))
                return "new"
            if row[0] != sha:
                return "different_body"
            return "done" if row[1] == "done" else "running"

    def finish(self, webhook_id: str, status: int, headers: list[tuple[bytes, bytes]], body: bytes) -> None:
        hdrs = json.dumps([[k.decode("latin-1"), v.decode("latin-1")] for k, v in headers])
        with _lock, self._db() as c:
            c.execute("UPDATE seen SET state='done', status=?, headers=?, response=? WHERE id=?",
                      (status, hdrs, body, webhook_id))

    def abandon(self, webhook_id: str) -> None:
        """The first call produced no response (it crashed): let a retry run it again."""
        with _lock, self._db() as c:
            c.execute("DELETE FROM seen WHERE id=? AND state='running'", (webhook_id,))

    def stored(self, webhook_id: str) -> tuple[int, list[tuple[bytes, bytes]], bytes] | None:
        with self._db() as c:
            row = c.execute("SELECT status, headers, response FROM seen WHERE id=? AND state='done'",
                            (webhook_id,)).fetchone()
        if not row:
            return None
        return row[0], [(k.encode("latin-1"), v.encode("latin-1")) for k, v in json.loads(row[1])], row[2]

    async def wait_stored(self, webhook_id: str, timeout_s: float = WAIT_FOR_RUNNING_S
                          ) -> tuple[int, list[tuple[bytes, bytes]], bytes] | None:
        end = time.monotonic() + timeout_s
        while time.monotonic() < end:
            got = self.stored(webhook_id)
            if got:
                return got
            with self._db() as c:   # released because the first attempt failed: stop waiting
                if c.execute("SELECT 1 FROM seen WHERE id=?", (webhook_id,)).fetchone() is None:
                    return None
            await asyncio.sleep(0.25)
        return None
