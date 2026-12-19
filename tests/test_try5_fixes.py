"""19 Dec, after Larkspur try 4 (57): three fixes.
1. 60 team chat calls failed with channel_unknown: the agent invented channel names. It is told the channels the
   client's people named.
2. Consistency 5 of 12: a re-sent copy that arrived while the original was still being worked got "deferred" while the
   original ended handled. A re-sent copy now waits for the original's result (within its own deadline).
3. Discovery 5 of 7: the planner is told to ask each written rule's owner about what is not written down."""
import asyncio
import uuid

from harness import traffic
from harness.core import store
from harness.factory import discovery
from test_bug_sweep import app  # noqa: F401 (app is a fixture)


def test_the_agent_is_told_the_channels_the_people_named(app, monkeypatch):
    monkeypatch.setattr(app, "MOLD", {"client": "L", "rules": [{"id": "R7", "text": "Refunds over 20 need Aoife's approval in #accounts."},
                                                                  {"id": "R9", "text": "Office orders go to #office-orders first."}]})
    p = app.system_prompt("2026-03-10T10:00:00Z")
    assert "accounts" in p and "office-orders" in p and "channel" in p.lower()
    assert app.known_channels() == ["accounts", "office-orders"]


def _product():
    pid = f"t5-{uuid.uuid4().hex[:8]}"
    store.upsert_product(pid, "c", "run-t", "repo", {"delivery_deadline_s": 60})
    store.put_version(pid, "1.0.0", port=1, app_dir="/x", commit_sha="s")
    store.set_live(pid, "1.0.0")
    return pid


def test_a_resent_copy_waits_for_the_original_still_being_worked(monkeypatch):
    pid = _product()
    calls = []

    async def post(port, body):
        calls.append(body["request_id"])
        await asyncio.sleep(1.6)   # longer than the 1 s minimum wait for the first copy
        return {"status": "handled", "summary": "refunded"}
    monkeypatch.setattr(traffic, "_post", post)
    budgets = iter([0.2, 5.0])
    monkeypatch.setattr(traffic, "answer_budget", lambda pid, rid: next(budgets))
    p = {"ticket_id": "LK-7"}

    async def both():
        a = await traffic.deliver(pid, "LK-7", "ticket.created", "", p)
        b = await traffic.deliver(pid, "again-LK-7", "ticket.created", "", dict(p))
        return a, b
    a, b = asyncio.run(both())
    assert a["status"] == "deferred" and b["status"] == "handled" and calls == ["LK-7"]


def test_the_interview_asks_owners_about_unwritten_exceptions():
    assert "not written down" in discovery.UNWRITTEN
    assert "not written down" in discovery.NUDGE
