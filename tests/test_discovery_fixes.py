"""18 Dec: discovery, planning and checks. One test per bug; each failed before its fix."""
from harness.factory import discovery


def test_dollars_not_in_cents_is_dollars():
    m = discovery.settle_money({}, "All amounts are in dollars, not in cents.", {})
    assert m["money"]["unit"] == "currency"
    m = discovery.settle_money({}, "Amounts are never in minor units.", {})
    assert m["money"]["unit"] == "currency"
    assert discovery.settle_money({}, "Amounts are in cents.", {})["money"]["unit"] == "cents"
    tools = [{"name": "pay", "description": "Refund an order. Amount in dollars, not in cents."}]
    assert discovery.settle_money({}, "", {}, tools)["money"]["unit"] == "currency"


def test_written_clauses_leave_room_for_follow_up_questions(monkeypatch, tmp_path):
    """Every clause was asked of every person until stated: 8 clauses x 6 people could take 48 of 55 questions."""
    import asyncio

    import test_friend_lessons as fl
    people = [{"id": f"p{i}", "display_name": f"P{i}"} for i in range(6)]
    brief = " ".join(f"R{i} Rule number {chr(65 + i)} applies. Details follow." for i in range(1, 9))
    planned = [{"questions": [{"persona_id": f"p{n % 6}", "question": f"Follow-up {r}-{n}?"} for n in range(5)]}
               for r in range(6)]
    monkeypatch.setattr(discovery, "MAX_QUESTIONS", 55)
    monkeypatch.setattr(discovery.records, "ROOT", tmp_path, raising=False)

    async def plan(prompt, product_id):
        return planned.pop(0) if planned else {"questions": [], "done": True}

    async def mold(*a, **k):
        return {"rules": []}
    monkeypatch.setattr(discovery, "_plan_round_retrying", plan)
    monkeypatch.setattr(discovery, "write_mold", mold)
    monkeypatch.setattr(discovery.Conversation, "__init__", lambda self, w, p, o: (
        setattr(self, "world", w), setattr(self, "product_id", p), setattr(self, "order_id", o),
        setattr(self, "path", str(tmp_path / "c.jsonl")), setattr(self, "log", [])) and None)
    monkeypatch.setattr(discovery.records, "append", lambda *a, **k: None)
    monkeypatch.setattr(discovery.records, "read", lambda *a, **k: [])
    w = fl.FakeWorld({})
    asyncio.run(discovery.discover(w, "p", "o", "Build it", "Shop", {"personas": people}, [], brief))
    clause_qs = [q for _, q in w.asked if q.startswith("What is the exact rule on")]
    follow_ups = [q for _, q in w.asked if q.startswith("Follow-up")]
    assert clause_qs, "clauses are still asked"
    assert len(follow_ups) >= discovery.FOLLOW_UP_RESERVE - 5, (len(clause_qs), len(follow_ups))


def _plan_change_prompt(monkeypatch, mold, reply='{"kind": "params", "params": {}}', finish="stop"):
    import asyncio

    from harness.factory import planner
    seen = []

    async def chat(messages, **k):
        seen.append(messages[-1]["content"])
        return type("R", (), {"text": reply, "finish_reason": finish})()
    monkeypatch.setattr(planner.llm, "chat", chat)
    out = asyncio.run(planner.plan_change("p", mold, "Raise the fee to $10.", "2026-12-16T00:00:00Z"))
    return seen, out


def test_a_second_change_sees_the_whole_policy(monkeypatch):
    import json
    mold = {"rules": [], "policy": {"versions": [
        {"effective_from": None, "params": {"window_days": 30, "approval_limit": 250, "fee": 8}},
        {"effective_from": "2026-12-15T00:00:00Z", "params": {"approval_limit": 150}}]}}
    seen, _ = _plan_change_prompt(monkeypatch, mold)
    line = seen[0].split("\n")[1]
    assert json.loads(line) == {"window_days": 30, "approval_limit": 150, "fee": 8}


def test_a_cut_off_change_plan_is_not_taken_as_complete(monkeypatch):
    import pytest
    with pytest.raises(ValueError, match="cut off"):
        _plan_change_prompt(monkeypatch, {"rules": []}, reply='{"kind": "logic", "params": {"fee": 10}}',
                            finish="length")
