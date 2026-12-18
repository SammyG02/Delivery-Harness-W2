"""18 Dec: deliveries or changes that could be lost. One test per bug; each failed before its fix."""
from harness import hooks


def test_two_different_updates_on_one_ticket_are_two_events():
    a = hooks.event_id("ticket.updated", {"ticket_id": "TK-1", "message": "It arrived broken"})
    b = hooks.event_id("ticket.updated", {"ticket_id": "TK-1", "message": "Here is a photo"})
    again = hooks.event_id("ticket.updated", {"message": "It arrived broken", "ticket_id": "TK-1"})
    assert a != b and a == again                                 # a retry of the same update is still one event
    assert hooks.event_id("approval.decided", {"approval_id": "ap-7", "decision": "approved"}) == "approval.decided:ap-7"
    assert hooks.event_id("ticket.created", {"ticket_id": "TK-1", "subject": "x"}) == "ticket.created:TK-1"
    assert hooks.event_id("signoff.decided", {"signoff_id": "S-1"}) == "signoff.decided:S-1"


def test_a_big_mold_keeps_its_changes_in_the_prompt(monkeypatch, tmp_path):
    from test_bug_sweep import app as _app_fixture
    app = _app_fixture.__wrapped__(monkeypatch, tmp_path)
    mold = {"rules": [{"id": "R1", "text": "refund within 30 days"}],
            "conversation_log": [{"q": "question " * 40, "a": "answer " * 40} for _ in range(60)],
            "policy": {"versions": [{"effective_from": "2026-12-15", "params": {"approval_limit": 150}}]},
            "changes": [{"order_id": "chg-1", "change_text": "From now on post every refund in #approvals."}]}
    monkeypatch.setattr(app, "MOLD", mold)
    prompt = app.system_prompt("2026-12-16T10:00:00Z")
    assert "post every refund in #approvals" in prompt and "approval_limit: 150" in prompt
    assert "refund within 30 days" in prompt
    assert len(prompt) < 40000                                    # still cut: the interview log gives way first


def test_a_caller_that_goes_away_does_not_cancel_the_work():
    """A relay reconnect ends its loop and cancels what it was awaiting; the delivery itself must go on, or its
    retry waits forever for a result that never comes."""
    import asyncio
    import time

    from harness.core import engine
    done = []

    async def work():
        await asyncio.sleep(0.3)
        done.append(True)

    async def caller():
        t = asyncio.ensure_future(engine.run(work()))
        await asyncio.sleep(0.05)
        t.cancel()                                  # the relay's loop goes away
    asyncio.run(caller())
    time.sleep(0.6)
    assert done == [True]


def test_a_broken_model_reply_tries_the_next_model(monkeypatch, tmp_path):
    import asyncio

    from test_friend_lessons import _fake_openrouter
    ok = {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}], "usage": {}}
    llm, ep, sent = _fake_openrouter(monkeypatch, tmp_path, [(200, None), (200, {"choices": [{}]}), (200, ok)])
    real_post = llm.httpx.AsyncClient.post

    async def post(self, url, json=None, **k):
        r = await real_post(self, url, json=json, **k)
        if r._body is None:                                       # a 200 whose body is not JSON at all
            r.json = lambda: (_ for _ in ()).throw(ValueError("Expecting value"))
        return r
    monkeypatch.setattr(llm.httpx.AsyncClient, "post", post)
    r = asyncio.run(llm.chat([{"role": "user", "content": "x"}], purpose="runtime.deliver", endpoint=ep,
                             models=["m-a:free", "m-b:free", "m-c:free"], timeout_s=30))
    assert r.text == "hi" and [s["model"] for s in sent] == ["m-a:free", "m-b:free", "m-c:free"]
