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


def _examiner(monkeypatch, tmp_path):
    from harness.core import config
    from harness.factory import examiner
    monkeypatch.setattr(config, "DATA", tmp_path)
    monkeypatch.setattr(examiner, "CHECKS_FORGE", examiner.LocalForge(tmp_path / "checks"))
    return examiner


def test_a_changed_rule_whose_new_check_was_rejected_is_asked_again(monkeypatch, tmp_path):
    """The rule's older checks (from before the change) counted as covering it, so the retry pass skipped it."""
    import asyncio
    import json
    from types import SimpleNamespace

    from harness.models import llm
    examiner = _examiner(monkeypatch, tmp_path)
    calls = []

    async def chat(messages, purpose, **k):
        calls.append(1)
        bad = {"id": "C-R1-new", "rules": ["R1"], "steps": [{"delivery": {}, "expect": {"status": ["solved"]}}]}
        return SimpleNamespace(text=json.dumps({"checks": [bad]}))
    monkeypatch.setattr(llm, "chat", chat)
    old = {"id": "C-R1-old", "rules": ["R1"], "steps": [{"delivery": {"virtual_now": "2026-12-14T10:00:00Z"},
                                                          "expect": {"delivery_status": ["handled"]}}]}
    mold = {"mold_version": 2, "rules": [{"id": "R1", "text": "refunds above $150 need approval"}]}
    asyncio.run(examiner.write_checks("p", "repo", mold, "change", [], {}, focus_rules=["R1"], existing=[old]))
    assert len(calls) == 2                                    # the first pass and the retry


def test_coverage_counts_only_checks_the_gate_runs(monkeypatch, tmp_path):
    examiner = _examiner(monkeypatch, tmp_path)
    checks = [{"id": "C1", "rules": ["R1"], "set_aside": ["bad shape"]},
              {"id": "C2", "rules": ["R2"], "superseded_by": "chg-1"},
              {"id": "C3", "rules": ["R3"], "practice": True},
              {"id": "C4", "rules": ["R4"]}]
    mold = {"mold_version": 1, "rules": [{"id": f"R{i}"} for i in range(1, 5)]}
    examiner.save("repo", checks, mold)
    cov = (tmp_path / "checks" / "repo-checks" / "COVERAGE.md").read_text()
    assert "- R1: 0 checks" in cov and "- R2: 0 checks" in cov and "- R3: 0 checks" in cov and "- R4: 1 checks" in cov
    assert "['R1', 'R2', 'R3']" in cov


def test_a_second_line_keyed_by_its_id_is_not_an_unknown_field():
    from harness.factory.explorer import shape_problems
    sample = {"order_id": "HO-1", "lines": {"L1": {"sku": "TENT", "price": 172}}}
    fixture = {"order_id": "HO-2", "lines": {"L1": {"sku": "MAT", "price": 40}, "L2": {"sku": "TENT", "price": 172}}}
    assert shape_problems(fixture, sample) == []
    wrong = {"order_id": "HO-2", "lines": {"L2": {"sku": "TENT", "colour": "red"}}}
    assert any("colour" in p for p in shape_problems(wrong, sample))      # inside a line, names still count
    assert shape_problems({"order_id": "x", "refund": 1}, sample)            # a made-up field is still caught
