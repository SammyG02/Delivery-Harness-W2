import asyncio
import uuid

import httpx

from harness import traffic
from harness.core import store


def setup(name):
    pid = f"{name}-{uuid.uuid4().hex[:8]}"   # unique per run: the test database persists between runs
    store.upsert_product(pid, "c", "run-t", "repo", {"delivery_deadline_s": 60})
    store.put_version(pid, "1.0.0", port=1, app_dir="/x", commit_sha="s")
    store.set_live(pid, "1.0.0")
    return pid


def test_failure_is_not_stored_so_a_retry_gets_a_second_chance(monkeypatch):
    pid = setup("tp-1")
    calls = []

    async def post(port, body):
        calls.append(body["request_id"])
        if len(calls) <= 2:                       # first delivery: both attempts fail to connect
            raise httpx.ConnectError("down")
        return {"status": "handled", "summary": "ok"}
    monkeypatch.setattr(traffic, "_post", post)
    first = asyncio.run(traffic.deliver(pid, "r1", "ticket.created", "", {}))
    assert first["status"] == "rejected" and len(calls) == 2      # retried once within the same budget
    again = asyncio.run(traffic.deliver(pid, "r1", "ticket.created", "", {}))   # Sim Hours' retry
    assert again["status"] == "handled"
    third = asyncio.run(traffic.deliver(pid, "r1", "ticket.created", "", {}))   # now stored: same result
    assert third == again and len(calls) == 3


def test_retryable_app_result_is_answered_but_not_stored(monkeypatch):
    pid = setup("tp-2")
    answers = iter([{"status": "rejected", "summary": "world down", "retryable": True},
                    {"status": "handled", "summary": "ok"}])

    async def post(port, body):
        return next(answers)
    monkeypatch.setattr(traffic, "_post", post)
    assert asyncio.run(traffic.deliver(pid, "r1", "ticket.created", "", {}))["status"] == "rejected"
    assert asyncio.run(traffic.deliver(pid, "r1", "ticket.created", "", {}))["status"] == "handled"


def test_success_is_stored_and_repeats_return_it(monkeypatch):
    pid = setup("tp-3")
    n = []

    async def post(port, body):
        n.append(1)
        return {"status": "handled", "summary": "done"}
    monkeypatch.setattr(traffic, "_post", post)
    a = asyncio.run(traffic.deliver(pid, "r1", "ticket.created", "", {}))
    b = asyncio.run(traffic.deliver(pid, "r1", "ticket.created", "", {}))
    assert a == b and len(n) == 1
