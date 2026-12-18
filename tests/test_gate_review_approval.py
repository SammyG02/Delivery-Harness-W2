"""The review, approval-answer and gate fixes (18 Dec): wrong or impossible checks no longer block every build."""
import asyncio
import json
from types import SimpleNamespace

from harness.apphost import GuardError
from harness.core import config
from harness.factory import checkrun, gate, review
from harness.factory.checkrun import approval_fixture_problems, run_check
from harness.models import llm

# ---------------------------------------------------------------- the review
TOOLS = [{"name": n, "inputSchema": {"properties": {"idempotency_key": {}, "amount": {}}}}
         for n in ("pay_refund", "reply")]


def _check(cid, amount):
    return {"id": cid, "rules": ["R1"], "money": True, "working": "w",
            "steps": [{"delivery": {"kind": "ticket.created"},
                       "expect": {"effects": [{"tool": "pay_refund", "args": {"amount": amount}}]}}]}


def _review(monkeypatch, tmp_path, answer, checks):
    monkeypatch.setattr(config, "DATA", tmp_path)
    prompts = []

    async def chat(messages, purpose, **k):
        prompts.append(messages[-1]["content"])
        out = answer(messages[-1]["content"], len(prompts))
        if isinstance(out, Exception):
            raise out
        if isinstance(out, SimpleNamespace):
            return out
        return SimpleNamespace(text=json.dumps(out), finish_reason="stop")
    monkeypatch.setattr(llm, "chat", chat)
    out = asyncio.run(review.review(checks, {"rules": []}, TOOLS, "cents", "p", "examine", asyncio.Semaphore(2)))
    return out, prompts


def _agree(prompt):
    ids = [c for c in ("C1", "C2", "C3") if f'"id": "{c}"' in prompt]
    return {"solutions": [{"id": i, "steps": [{"calls": [{"tool": "pay_refund", "args": {"amount": 100}}]}]}
                          for i in ids]}


def test_a_failed_batch_is_reviewed_again_one_check_at_a_time(monkeypatch, tmp_path):
    checks = [_check("C1", 100), _check("C2", 100), _check("C3", 100)]
    # the whole batch's reply is broken JSON (both tries); each check alone is answered
    broken = SimpleNamespace(text='{"solutions": [{"id": "C1",', finish_reason="stop")
    out, prompts = _review(monkeypatch, tmp_path, lambda p, n: broken if n <= 2 else _agree(p), checks)
    assert out == {} and not any(c.get("unreviewed") for c in checks)
    assert len(prompts) == 2 + 3


def test_a_check_that_can_never_be_reviewed_is_marked_and_cannot_block_alone(monkeypatch, tmp_path):
    checks = [_check("C1", 100), _check("C2", 100)]
    out, _ = _review(monkeypatch, tmp_path, lambda p, n: ValueError("broken"), checks)
    assert out == {}                                         # nothing is called wrong without a reason
    assert all(c["unreviewed"].startswith("review failed") for c in checks)


def test_a_cut_off_review_is_asked_again(monkeypatch, tmp_path):
    checks = [_check("C1", 100)]
    cut = SimpleNamespace(text='{"solutions": [', finish_reason="length")
    out, prompts = _review(monkeypatch, tmp_path, lambda p, n: cut if n == 1 else _agree(p), checks)
    assert len(prompts) == 2 and not checks[0].get("unreviewed")


def test_a_check_the_second_solution_leaves_out_is_not_taken_as_agreed(monkeypatch, tmp_path):
    checks = [_check("C1", 100), _check("C2", 100)]
    # the batch answer only solves C1; C2 alone is then left out again
    out, prompts = _review(monkeypatch, tmp_path,
                           lambda p, n: {"solutions": [_agree(p)["solutions"][0]]} if '"id": "C1"' in p
                           else {"solutions": []}, checks)
    assert not checks[0].get("unreviewed") and "left this check out" in checks[1]["unreviewed"]
    assert len(prompts) == 2


# ---------------------------------------------------------------- approval answers in checks
CHANGING = {"teamchat_request_approval", "payments_refund", "helpdesk_reply"}


def _approval_check(**fixtures):
    return {"id": "C-A", "fixtures": dict(fixtures), "steps": [
        {"delivery": {"kind": "ticket.created", "payload": {"ticket_id": "T-1"}},
         "expect": {"effects": [{"tool": "teamchat_request_approval", "args": {"amount": 30000}}]}},
        {"delivery": {"kind": "approval.decided", "payload": {"approval_id": "AP-1", "status": "approved"}},
         "expect": {"effects": [{"tool": "payments_refund", "args": {"amount": 30000}}]}}]}


def test_a_missing_approval_answer_is_added_once():
    c = _approval_check()
    assert approval_fixture_problems(c, CHANGING) == []
    assert c["fixtures"]["teamchat_request_approval"] == [{"returns": {"approval_id": "AP-1", "status": "pending"}}]
    assert approval_fixture_problems(c, CHANGING) == [] and len(c["fixtures"]["teamchat_request_approval"]) == 1


def test_an_approval_answer_with_another_id_is_named():
    c = _approval_check(teamchat_request_approval=[{"returns": {"approval_id": "AP-9"}}])
    assert "AP-1" in approval_fixture_problems(c, CHANGING)[0]
    ok = _approval_check(teamchat_request_approval=[{"returns": {"response": {"approval_id": "AP-1"}}}])
    assert approval_fixture_problems(ok, CHANGING) == []


def test_two_approvals_in_one_check_get_their_ids_in_order():
    c = _approval_check()
    c["steps"].append({"delivery": {"kind": "approval.decided", "payload": {"approval_id": "AP-2"}}, "expect": {}})
    approval_fixture_problems(c, CHANGING)
    assert [e["returns"]["approval_id"] for e in c["fixtures"]["teamchat_request_approval"]] == ["AP-1", "AP-2"]
    assert all(e.get("once") for e in c["fixtures"]["teamchat_request_approval"])


SCHEMAS = {"teamchat_request_approval": {"properties": {"amount": {}, "idempotency_key": {}}},
           "payments_refund": {"properties": {"amount": {}, "idempotency_key": {}}},
           "helpdesk_get_ticket": {"properties": {"ticket_id": {}}}}
MOLD = {"guards": {"money_tools": ["payments_refund"], "approval_limit": 250}, "money": {"unit": "cents"}}


async def _approving_app(ctx):
    if ctx.kind == "ticket.created":
        await ctx.request_approval("teamchat_request_approval", {"amount": 30000}, key="T-1", amount=300,
                                   context={"amount": 30000})
        return ctx.result("deferred", "asked")
    d = ctx.approval_decision()
    if d and d["approved"] and d["found"]:
        await ctx.call("payments_refund", {"amount": d["context"]["amount"]}, key="refund:T-1")
        return ctx.result("handled", "refunded")
    return ctx.result("handled", "no approval found")


def test_an_approval_check_without_its_answer_can_now_be_passed():
    c = _approval_check()
    approval_fixture_problems(c, checkrun.change_tools_of(SCHEMAS))
    r = asyncio.run(run_check(_approving_app, c, SCHEMAS, MOLD))
    assert r["ok"], r["problems"]


# ---------------------------------------------------------------- the gate runs the app as the live server does
def _single(expect, fixtures=None):
    return {"id": "C-G", "rules": ["OP4"], "fixtures": fixtures or {},
            "steps": [{"delivery": {"kind": "ticket.created", "payload": {"ticket_id": "T-1"}}, "expect": expect}]}


async def _reads_ticket(ctx):
    await ctx.call("helpdesk_get_ticket", {"ticket_id": ctx.payload["ticket_id"]})
    return ctx.result("handled", "done")


def test_an_error_the_world_gives_is_a_rejected_delivery_not_a_crash():
    c = _single({"delivery_status": ["rejected"]},
                {"helpdesk_get_ticket": [{"when": {"ticket_id": "T-1"}, "error": "not_found"}]})
    assert asyncio.run(run_check(_reads_ticket, c, SCHEMAS, MOLD))["ok"]
    # when the step then fails, the builder hears why the delivery was rejected
    c2 = _single({"delivery_status": ["handled"]}, c["fixtures"])
    r = asyncio.run(run_check(_reads_ticket, c2, SCHEMAS, MOLD))
    assert not r["ok"] and any("world's error" in p for p in r["public"])


def test_a_wrong_call_by_the_app_is_still_a_crash():
    r = asyncio.run(run_check(_reads_ticket, _single({"delivery_status": ["rejected"]}), SCHEMAS, MOLD))
    assert not r["ok"] and "app raised WorldError" in r["problems"][0]   # no fixture: the app asked for nothing real


def test_a_money_guard_stop_is_a_rejected_delivery():
    async def app(ctx):
        raise GuardError("300 is above the approval limit 250")
    assert asyncio.run(run_check(app, _single({"delivery_status": ["rejected"]}), SCHEMAS, MOLD))["ok"]


# ---------------------------------------------------------------- the reader model's outages
def test_a_failed_reading_is_tried_again_and_a_lasting_outage_is_flagged(monkeypatch, tmp_path):
    monkeypatch.setattr(checkrun, "READER_RETRY_WAIT_S", 0)
    answers = iter([None, {"intent": "refund"}])

    class Ctx:
        async def read(self, text, fields, instructions=""):
            return next(answers)
    cache, flags = checkrun.ReaderCache(None), {}
    c = Ctx()
    cache.wrap(c, flags)
    assert asyncio.run(c.read("t", {})) == {"intent": "refund"} and flags == {} and cache.calls == 2

    class Down:
        async def read(self, text, fields, instructions=""):
            return None
    d = Down()
    cache.wrap(d, flags)
    assert asyncio.run(d.read("other", {})) is None and flags == {"reader_down": True} and cache.failures == 1


def test_a_check_that_failed_only_while_the_reader_was_down_is_not_judged(monkeypatch, tmp_path):
    """Run through checkrun's main: the first pass fails with the reader down, the re-run too; the check is then
    'not judged' (never a release, and nothing for the builder to fix)."""
    monkeypatch.setattr(checkrun, "READER_RETRY_WAIT_S", 0)
    app = tmp_path / "stage"
    (app / "app").mkdir(parents=True)
    (app / "mold").mkdir()
    (app / "mold" / "mold.yaml").write_text("guards: {money_tools: [payments_refund]}\n")
    (app / "app" / "__init__.py").write_text("")
    (app / "app" / "handlers.py").write_text(
        "async def handle(ctx):\n"
        "    r = await ctx.read('my jacket', {'wants_refund': {'type': 'boolean'}})\n"
        "    return ctx.result('handled' if r else 'deferred', 'read' if r else 'model down')\n")
    checks = tmp_path / "checks.json"
    checks.write_text(json.dumps([_single({"delivery_status": ["handled"]})]))
    tools = tmp_path / "tools.json"
    tools.write_text(json.dumps([{"name": n, "inputSchema": s} for n, s in SCHEMAS.items()]))

    async def down(*a, **k):
        raise llm.LLMError("network")
    monkeypatch.setattr(llm, "chat", down)
    monkeypatch.setattr(config, "DATA", tmp_path / "data")
    import sys
    sys.modules.pop("app", None)
    sys.modules.pop("app.handlers", None)
    out = tmp_path / "out.json"
    try:
        asyncio.run(checkrun.main_async(SimpleNamespace(app_dir=str(app), checks=str(checks), tools=str(tools),
                                                        out=str(out), repeat_money=1)))
    finally:
        sys.path.remove(str(app.resolve()))
        sys.modules.pop("app", None)
        sys.modules.pop("app.handlers", None)
    r = json.loads(out.read_text())["results"][0]
    assert r["not_run"] and r["reader_down"] and r["public"] == [] and "not judged" in r["problems"][0]
    text = gate._feedback([r], None)
    assert "reader model was unavailable" in text and "in time" not in text


# ---------------------------------------------------------------- the gate's release rule
def _gate(tmp_path, monkeypatch, results):
    out = tmp_path / "staging" / "gate-v1"
    out.mkdir(parents=True, exist_ok=True)
    (out / "result.json").write_text(json.dumps({"complete": True, "results": results}))

    class Iso:
        mode, output = "docker", ""
    monkeypatch.setattr(gate.isolation, "run", lambda *a, **k: Iso())
    monkeypatch.setattr(config, "DATA", tmp_path / "data")
    (tmp_path / "staging" / "app").mkdir(parents=True, exist_ok=True)
    return gate.run("p", "v1", tmp_path / "staging" / "app", tmp_path / "c.json", tmp_path / "t.json", "sha", 1)


def _res(cid, ok, money=True, **k):
    return {"id": cid, "rules": ["R1"], "money": money, "ok": ok, "problems": [] if ok else ["x"], "public": [], **k}


def test_an_unreviewed_money_check_does_not_block_alone_but_a_reviewed_one_does(tmp_path, monkeypatch):
    passing = [_res(f"C{i}", True, money=False) for i in range(10)]
    g = _gate(tmp_path, monkeypatch, passing + [_res("CU", False, unreviewed=True)])
    assert g.released and g.money_failed == []          # 10 of 11 others pass: 91% >= 90%
    g = _gate(tmp_path, monkeypatch, passing + [_res("CR", False)])
    assert not g.released and g.money_failed == ["CR"]
