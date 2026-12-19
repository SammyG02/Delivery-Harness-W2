"""19 Dec, Larkspur try 3: consistency 0 of 4. Near the end Sim Hours re-sent 4 tickets under new request ids
("again-LK-1"...). The originals had finished as "handled" in the background, but the re-sent copies were worked again
from scratch and answered "deferred" at the deadline: a different decision. A re-sent case (same kind and payload)
must get the earlier final result at once."""
import asyncio
import uuid

from harness import traffic
from harness.core import store


def _product():
    pid = f"rs-{uuid.uuid4().hex[:8]}"
    store.upsert_product(pid, "c", "run-t", "repo", {"delivery_deadline_s": 60})
    store.put_version(pid, "1.0.0", port=1, app_dir="/x", commit_sha="s")
    store.set_live(pid, "1.0.0")
    return pid


def test_a_resent_case_gets_the_earlier_final_result(monkeypatch):
    pid = _product()
    calls = []

    async def post(port, body):
        calls.append(body["request_id"])
        return {"status": "handled", "summary": "refunded 12.50 under R5"}
    monkeypatch.setattr(traffic, "_post", post)
    p = {"ticket_id": "LK-1", "order_id": "LKO-1"}
    a = asyncio.run(traffic.deliver(pid, "LK-1", "ticket.created", "2026-03-10T10:00:00Z", p))
    b = asyncio.run(traffic.deliver(pid, "again-LK-1", "ticket.created", "2026-03-10T10:00:00Z", dict(p)))
    assert calls == ["LK-1"] and a["status"] == b["status"] == "handled" and b["request_id"] == "again-LK-1"


def test_a_case_finished_in_the_background_is_answered_with_that_result(monkeypatch):
    pid = _product()
    calls = []

    async def post(port, body):
        calls.append(body["request_id"])
        return {"status": "handled", "summary": "done"}
    monkeypatch.setattr(traffic, "_post", post)
    p = {"ticket_id": "LK-2"}
    key = traffic._case_key(pid, "ticket.created", p)
    traffic._cases["LK-2"] = key

    class T:
        def exception(self):
            return None

        def result(self):
            return {"status": "handled", "summary": "finished late"}
    traffic._late(pid, "LK-2", "1.0.0", T())
    b = asyncio.run(traffic.deliver(pid, "again-LK-2", "ticket.created", "", dict(p)))
    assert calls == [] and b["status"] == "handled"


def test_a_deferred_answer_is_not_reused_and_jobs_are_not_cases(monkeypatch):
    pid = _product()
    calls = []

    async def post(port, body):
        calls.append(body["request_id"])
        return {"status": "deferred", "summary": "waiting for approval"}
    monkeypatch.setattr(traffic, "_post", post)
    p = {"ticket_id": "LK-3"}
    asyncio.run(traffic.deliver(pid, "LK-3", "ticket.created", "", p))
    asyncio.run(traffic.deliver(pid, "again-LK-3", "ticket.created", "", dict(p)))
    assert calls == ["LK-3", "again-LK-3"]
    assert traffic._case_key(pid, "schedule.daily_summary", {"job": "daily_summary"}) is None
