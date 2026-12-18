"""Fees both models forget (build17c, 17 Dec): a check that pays a whole amount must weigh the policy's deductions,
and the review judge is always asked about it, even when the second solution agrees with the check."""
import asyncio
import json
from types import SimpleNamespace

from harness.core import config
from harness.factory import review
from harness.models import llm

MOLD = {"rules": [
    {"id": "R1", "text": "Unused items returned within 30 days get a full refund."},
    {"id": "R5", "text": "When the return is our error the label is free. Otherwise an $8 label fee is deducted once per return."},
    {"id": "R7", "text": "An item returned without parts it was sold with gets a 15% deduction on that item."},
    {"id": "R10", "text": "Any single refund above $250 waits for approval."}]}
ORDER = {"payments_get_order": [{"returns": {"order": {"lines": {
    "L1": {"line_id": "L1", "paid": 10000, "remaining": 10000},
    "SHIP": {"line_id": "SHIP", "paid": 800, "remaining": 800}}}}}]}
TOOLS = [{"name": n, "inputSchema": {"properties": {"idempotency_key": {}, "amount": {}}}}
         for n in ("payments_refund", "teamchat_request_approval")]


def _check(cid, tool, amount, working="R1 applies."):
    return {"id": cid, "rules": ["R1"], "money": True, "working": working, "fixtures": ORDER,
            "steps": [{"delivery": {"kind": "ticket.created"},
                       "expect": {"effects": [{"tool": tool, "args": {"order_id": "O1", "amount": amount}}]}}]}


def test_the_deduction_rules_are_found_by_their_fee_or_percentage():
    assert [d["id"] for d in review.deductions(MOLD)] == ["R5", "R7"]
    assert "R5:" in review.deductions_text(MOLD) and review.deductions_text({"rules": []}) == ""


def test_a_whole_amount_paid_or_asked_for_is_noticed_and_a_reduced_one_is_not():
    assert review.full_payments(_check("C1", "payments_refund", 10000)) == ["step 0: payments_refund amount=10000"]
    assert review.full_payments(_check("C2", "teamchat_request_approval", 10800))   # all lines together
    assert review.full_payments(_check("C3", "payments_refund", 9200)) == []


def test_a_whole_refund_whose_working_ignores_the_fee_is_sent_back():
    probs = review.deduction_problems(_check("C1", "payments_refund", 10000), MOLD)
    assert probs and "R5, R7" in probs[0]
    # the working weighed both (by id or by size): the check stands as written
    ok = _check("C1", "payments_refund", 10000, "Damaged on arrival: our error, no $8 label fee. Complete, so no 15%.")
    assert review.deduction_problems(ok, MOLD) == []
    assert review.deduction_problems(_check("C1", "payments_refund", 9200), MOLD) == []
    assert review.deduction_problems(_check("C1", "payments_refund", 10000), {"rules": MOLD["rules"][:1]}) == []


def test_the_judge_is_asked_about_a_whole_refund_even_when_both_solutions_agree(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA", tmp_path)
    prompts = []

    async def chat(messages, purpose, **k):
        p = messages[-1]["content"]
        prompts.append(p)
        if "Two people" in p:   # the judge: the $8 fee applies, so the check is wrong
            out = {"verdicts": [{"id": "C1", "check_is_right": False, "why": "R5: refund 9200, not 10000"}]}
        else:                   # the second solution makes the same mistake as the check
            out = {"solutions": [{"id": "C1", "steps": [{"calls": [
                {"tool": "payments_refund", "args": {"amount": 10000}}]}]}]}
        return SimpleNamespace(text=json.dumps(out), finish_reason="stop")
    monkeypatch.setattr(llm, "chat", chat)
    checks = [_check("C1", "payments_refund", 10000)]
    out = asyncio.run(review.review(checks, MOLD, TOOLS, "cents", "p", "examine", asyncio.Semaphore(2)))
    assert "9200" in out["C1"][0]
    assert len(prompts) == 2 and "decide whether R5, R7 applies" in prompts[1]
    assert "Deductions in this policy" in prompts[0]


def test_without_deduction_rules_an_agreed_check_is_not_disputed(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA", tmp_path)
    prompts = []

    async def chat(messages, purpose, **k):
        prompts.append(1)
        return SimpleNamespace(text=json.dumps({"solutions": [{"id": "C1", "steps": [{"calls": [
            {"tool": "payments_refund", "args": {"amount": 10000}}]}]}]}), finish_reason="stop")
    monkeypatch.setattr(llm, "chat", chat)
    out = asyncio.run(review.review([_check("C1", "payments_refund", 10000)], {"rules": MOLD["rules"][:1]}, TOOLS,
                                    "cents", "p", "examine", asyncio.Semaphore(2)))
    assert out == {} and len(prompts) == 1
