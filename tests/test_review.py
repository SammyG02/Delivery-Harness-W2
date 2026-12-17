"""The review of hidden checks, fair text matching, and the solved examples."""
import asyncio
import json
from types import SimpleNamespace

from harness.apphost import record
from harness.core import config
from harness.factory import examiner, review
from harness.factory.checkrun import _matches, _num_eq
from harness.models import llm

TOOLS = [{"name": n, "inputSchema": {"properties": {"idempotency_key": {}, "amount": {}}}}
         for n in ("pay_refund", "pay_credit", "set_status", "reply")] + [{"name": "get_ticket", "inputSchema": {}}]


def check(cid, amount, **expect):
    return {"id": cid, "rules": ["R1"], "money": True, "title": f"refund of {amount}", "working": f"w{amount}",
            "steps": [{"delivery": {"kind": "ticket.created"},
                       "expect": {"effects": [{"tool": "pay_refund", "args": {"amount": amount}}], **expect}}]}


def solved(cid, *calls, status="handled"):
    return {"id": cid, "steps": [{"delivery_status": status, "calls": [{"tool": t, "args": a} for t, a in calls]}]}


def test_differences_are_about_actions_never_wording():
    tools = {"pay_refund", "pay_credit", "set_status", "reply"}
    c = check("C1", 17200)
    c["steps"][0]["expect"]["effects"].append({"tool": "reply", "args": {"text": "R1"}})
    same = solved("C1", ("pay_refund", {"amount": 17200, "reason": "x"}), ("reply", {"text": "all done"}))
    assert review.differences(c, same, tools) == []
    assert review.differences(c, solved("C1", ("pay_refund", {"amount": 18000}), ("reply", {})), tools)
    assert review.differences(c, solved("C1", ("pay_credit", {"amount": 17200}), ("reply", {})), tools)
    extra = solved("C1", ("pay_refund", {"amount": 17200}), ("pay_credit", {"amount": 5}), ("reply", {}))
    assert "does not list" in review.differences(c, extra, tools)[0]
    forbid = check("C2", 1, forbid=[{"tool": "pay_credit"}], delivery_status=["handled"])
    assert len(review.differences(forbid, solved("C2", ("pay_refund", {"amount": 1}), ("pay_credit", {}),
                                                 status="deferred"), tools)) == 2   # a credit with no amount is no payment


def _run(monkeypatch, tmp_path, answer):
    monkeypatch.setattr(config, "DATA", tmp_path)
    prompts = []

    async def chat(messages, purpose, **k):
        prompts.append(messages[-1]["content"])
        out = answer(len(prompts))
        if isinstance(out, Exception):
            raise out
        return SimpleNamespace(text=json.dumps(out))
    monkeypatch.setattr(llm, "chat", chat)
    out = asyncio.run(review.review([check("C1", 17200), check("C2", 18000)], {"rules": []}, TOOLS, "cents",
                                    "p", "examine", asyncio.Semaphore(2)))
    return out, prompts


def test_a_check_that_cannot_be_defended_is_dropped(monkeypatch, tmp_path):
    out, prompts = _run(monkeypatch, tmp_path, lambda n: {
        "solutions": [solved("C1", ("pay_refund", {"amount": 17200})), solved("C2", ("pay_refund", {"amount": 17200}))]}
        if n == 1 else {"verdicts": [{"id": "C2", "check_is_right": False, "why": "the $8 fee is missing"}]})
    assert list(out) == ["C2"] and "fee" in out["C2"][0]
    assert "w18000" not in prompts[0] and "refund of" not in prompts[0]   # the solver never sees the answer
    assert '"id": "C1"' not in prompts[1].split("Cases:")[1]              # only the disputed one is judged


def test_a_defended_check_stays_and_a_failed_review_drops_nothing(monkeypatch, tmp_path):
    out, _ = _run(monkeypatch, tmp_path, lambda n: {"solutions": [solved("C2")]} if n == 1 else
                  {"verdicts": [{"id": "C2", "check_is_right": True}]})
    assert out == {}
    out, _ = _run(monkeypatch, tmp_path, lambda n: ValueError("cut off"))
    assert out == {}


def test_amounts_in_text_match_in_any_usual_form():
    assert _num_eq("We refunded $172 to your card.", "$172.00") and _num_eq("Paid $1,250.00 today", "$1250")
    assert not _num_eq("We refunded $172.50 to your card.", "$172.00 ")
    assert not _num_eq("Per R12, the pan is refunded.", "R1") and _num_eq("Under R1, R5 we refund it", "R1")


def test_approval_subject_may_be_the_order_but_not_another_ticket():
    e = {"tool": "ask", "args": {"amount": 1, "subject": "HO-2"}}
    assert _matches(e, {"tool": "ask", "args": {"subject": "TK-2"}})
    e["args"]["subject"] = "TK-9"
    assert not _matches(e, {"tool": "ask", "args": {"subject": "TK-2"}})


def test_record_reads_wrapped_and_bare_records():
    wrapped = {"ticket": {"id": "T1", "text": "hi"}, "replies": 2}
    assert record(wrapped, "ticket") == {"id": "T1", "text": "hi", "replies": 2}
    assert record({"result": wrapped}, "ticket")["id"] == "T1" and record({"id": "T1"}, "ticket")["id"] == "T1"
    assert record(None, "ticket") == {}


def test_solved_examples_are_valid_checks():
    checks = json.loads((config.ROOT / "bench" / "halden_examples.json").read_text())
    tools = {t["name"] for t in json.loads((config.ROOT / "bench" / "halden_tools.json").read_text())}
    assert len(checks) == 10
    for c in checks:
        assert not examiner.format_problems(c) and not examiner.tool_problems(c, tools)


def test_the_judge_never_sees_reply_wording():
    c = check("C1", 17200)
    c["steps"][0]["expect"]["effects"].append({"tool": "reply", "args": {"ticket_id": "T1", "text": "R2"}})
    shown = review._expected(c)
    assert shown[0]["effects"] == [{"tool": "pay_refund", "args": {"amount": 17200}},
                                   {"tool": "reply", "args": {"ticket_id": "T1"}}]
