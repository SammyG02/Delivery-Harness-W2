"""Lessons from a friend's real Halden run (16 Dec): discovery, order shapes, shipping the best build, change speed."""
import asyncio

from harness.factory import discovery


class FakeWorld:
    def __init__(self, replies):
        self.replies, self.asked = replies, []

    async def call(self, tool, args):
        assert tool == "ask_person"
        self.asked.append((args["persona_id"], args["question"]))
        return {"persona_id": args["persona_id"], "reply": self.replies.get(args["question"], "No more to add.")}


PEOPLE = [{"id": "rosa", "display_name": "Rosa", "suggested_questions": ["Which tickets should come to your team?",
                                                                           "What errors should we expect?"]},
          {"id": "sam", "display_name": "Sam", "suggested_questions": ["What needs approval?"]}]


def _discover(monkeypatch, tmp_path, replies, planned):
    monkeypatch.setattr(discovery.records, "ROOT", tmp_path, raising=False)
    calls = {"n": 0}

    async def plan(prompt, product_id):
        calls["n"] += 1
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
    w = FakeWorld(replies)
    asyncio.run(discovery.discover(w, "p", "o", "Build it", "Shop", {"personas": PEOPLE}, [], ""))
    return w.asked


def test_suggested_questions_are_asked_first(monkeypatch, tmp_path):
    asked = _discover(monkeypatch, tmp_path, {}, [{"questions": [{"persona_id": "sam", "question": "Fees?"}]}])
    assert asked[:3] == [("rosa", "Which tickets should come to your team?"), ("rosa", "What errors should we expect?"),
                         ("sam", "What needs approval?")]
    assert ("sam", "Fees?") in asked


def test_an_offered_topic_is_followed_up_once(monkeypatch, tmp_path):
    replies = {"What needs approval?": "Over $250. Ask me about fees or repeat refunds."}
    asked = _discover(monkeypatch, tmp_path, replies, [{"questions": [{"persona_id": "rosa", "question": "Hours?"}]},
                                                        {"questions": [{"persona_id": "rosa", "question": "Tone?"}]}])
    follow = [q for p, q in asked if q.startswith("What is the exact rule on")]
    assert follow == ["What is the exact rule on fees?", "What is the exact rule on repeat refunds?"]
    assert asked.index(("sam", follow[0])) < asked.index(("rosa", "Hours?"))


def test_no_question_is_asked_twice(monkeypatch, tmp_path):
    asked = _discover(monkeypatch, tmp_path, {}, [{"questions": [{"persona_id": "sam", "question": "What needs approval?"}]}])
    assert len(asked) == len(set(asked))


# ---- order shapes: the live world sends {"order": {"lines": {"L1": {...}}}}
def test_order_lines_reads_live_and_list_shapes():
    from harness.apphost import order_line, order_lines, order_record
    live = {"order": {"order_id": "HT-1", "lines": {"L1": {"paid": 18000}, "L2": {"paid": 500, "line_id": "L2"}}}}
    lst = {"order_id": "HT-1", "lines": [{"line_id": "1", "paid": 18000}, {"paid": 500}]}
    assert [x["line_id"] for x in order_lines(live)] == ["L1", "L2"]
    assert [x["line_id"] for x in order_lines(lst)] == ["1", "2"]
    assert order_record({"data": live})["order_id"] == "HT-1"
    assert order_line(live, "L1")["paid"] == 18000 and order_line(lst, "L1")["paid"] == 18000
    assert order_line(live, "L9") is None and order_lines({"error": "order_unknown"}) == []


# ---- the world's inner wrapper: {status, replayed, response, tool}
def test_response_wrapper_is_opened_and_errors_raise():
    from harness.world import unwrap_response
    ok = {"status": "ok", "replayed": False, "tool": "payments_get", "response": {"paid": 1000}}
    assert unwrap_response(ok) == ({"paid": 1000}, None)
    err = {"status": "error", "replayed": False, "tool": "orders_get", "response": {"error": "order_unknown"}}
    assert unwrap_response(err) == (None, "order_unknown")
    plain = {"status": "open", "ticket_id": "T-1"}   # a record that has a status field is left alone
    assert unwrap_response(plain) == (plain, None)


# ---- shipping the best build: only when every failure is a missed action with no wrong money
SCHEMAS = {"helpdesk_reply": {"properties": {"ticket_id": {}, "text": {}, "idempotency_key": {}}},
           "payments_refund_line": {"properties": {"order_id": {}, "line_id": {}, "amount": {},
                                                    "idempotency_key": {}}}}
CHECK = {"id": "C1", "rules": ["R1"], "money": True,
         "steps": [{"delivery": {"kind": "ticket.created", "payload": {"ticket_id": "T-1"}},
                    "expect": {"effects": [{"tool": "helpdesk_reply", "args": {"ticket_id": "T-1"}}]}}]}


def _run(handle):
    from harness.factory.checkrun import run_check
    return asyncio.run(run_check(handle, CHECK, SCHEMAS, {"guards": {"money_tools": ["payments_refund_line"]}}))


def test_a_missed_action_is_not_wrong_money():
    async def handle(ctx):
        return ctx.result("deferred", "asked the customer")
    r = _run(handle)
    assert not r["ok"] and r["wrong_money"] is False


def test_an_unexpected_refund_is_wrong_money():
    async def handle(ctx):
        await ctx.call("payments_refund_line", {"order_id": "HT-1", "line_id": "L1", "amount": 1000}, key="r:T-1")
        return ctx.result("handled", "refunded")
    r = _run(handle)
    assert not r["ok"] and r["wrong_money"] is True


def _rounds(tmp_path, monkeypatch, gates, smoke_ok=True):
    from types import SimpleNamespace
    from harness.factory import gate
    from harness.factory import orders as o
    it = iter(gates)

    def prepare(pid, mold, tools, samples, issues, feedback, prev_app, *a):
        n = len(list(tmp_path.glob("w*")))
        wd = tmp_path / f"w{n}"
        (wd / "app").mkdir(parents=True)
        return f"b{n}", wd

    async def build(*a, **k):
        return SimpleNamespace(finished=True, steps=1, tests_passed=True, files={})

    async def smoke_run(*a, **k):
        return {"ok": smoke_ok, "results": []}
    monkeypatch.setattr(o.config, "DATA", tmp_path / "data")
    monkeypatch.setattr(o.builder, "prepare", prepare)
    monkeypatch.setattr(o.builder, "build", build)
    monkeypatch.setattr(o.smoke, "run", smoke_run)
    monkeypatch.setattr(o.store, "get_product", lambda pid: {"data": {"world_url": "u", "factory_token": "t"}})
    monkeypatch.setattr(gate, "run", lambda *a, **k: (lambda g: SimpleNamespace(
        released=False, passed=g[0], total=41, money_failed=["C1"], feedback="f", ship_best_ok=g[1]))(next(it)))
    return asyncio.run(o._build_and_gate({"order_id": "o1"}, "p1", {}, [], [], None, "sha", "repo",
                                         repeat_money=1, rounds=len(gates)))


def test_the_best_safe_build_ships_when_none_passes(tmp_path, monkeypatch):
    staging, info = _rounds(tmp_path, monkeypatch, [(30, False), (40, True)])
    assert staging is not None and staging.name == "b1" and info["shipped_best"]


def test_an_unsafe_best_build_never_ships(tmp_path, monkeypatch):
    staging, _ = _rounds(tmp_path, monkeypatch, [(40, False)])
    assert staging is None


def test_a_safe_build_that_crashes_on_practice_does_not_ship(tmp_path, monkeypatch):
    staging, _ = _rounds(tmp_path, monkeypatch, [(40, True)], smoke_ok=False)
    assert staging is None



# ---- Halden attempt 1: near-repeats, combined offers, stale people
def test_offered_topics_become_one_short_question_each():
    from harness.factory.discovery import OFFER, _topics
    a = "Ask me about approvals, limits, fees or repeat refunds and I'll give you the exact rule."
    assert _topics(OFFER.search(a).group(1)) == ["approvals", "limits", "fees", "repeat refunds"]


def test_a_reworded_question_to_the_same_person_is_dropped():
    from types import SimpleNamespace
    conv = SimpleNamespace(log=[{"persona_id": "rosa", "question": "Does 'more than 3 returns in 90 days' mean 4 "
                                 "or more returns, and are the 90 days calendar days?", "answer": "x"}])
    again = {"persona_id": "rosa", "question": "Does 'more than 3 returns in 90 days' mean 4 or more returns, and "
             "is the 90-day window counted from delivery?"}
    other = {"persona_id": "ivy", "question": again["question"]}   # another person may be asked (cross-check)
    assert discovery.accept([again, other], conv, {"rosa", "ivy"}, 5, 9) == [other]


def test_a_stale_person_is_asked_only_about_what_they_offered():
    from types import SimpleNamespace
    canned = "Ask me about approvals, limits, fees or repeat refunds and I'll give you the exact rule."
    conv = SimpleNamespace(log=[{"persona_id": "tomas", "question": "q one here please", "answer": canned},
                                {"persona_id": "tomas", "question": "q two over there", "answer": canned}])
    qs = [{"persona_id": "tomas", "question": "Who verifies missing parts in incomplete returns?"},
          {"persona_id": "tomas", "question": "What is the exact rule on fees?"}]
    assert [q["question"] for q in discovery.accept(qs, conv, {"tomas"}, 5, 9)] == ["What is the exact rule on fees?"]


# ---- Halden attempt 1 debrief
def test_a_filler_answer_that_names_topics_is_followed_up():
    from harness.factory.discovery import HINT, _topics
    a = "At 09:00: Customers ask about gifts and late returns most at this time of year."
    assert _topics(HINT.search(a).group(1)) == ["gifts", "late returns"]


def test_a_second_payment_on_the_same_line_is_refused(monkeypatch):
    from harness.runtime import agent_app
    monkeypatch.setattr(agent_app, "GUARDS", {"money_tools": ["payments_refund", "payments_credit"]})
    first = [{"tool": "payments_credit", "args": {"order_id": "HO-117", "line_id": "L1", "customer": "c",
                                                  "amount": 3700, "reason": "base credit for the mug"}}]
    bonus = {"order_id": "HO-117", "line_id": "L1", "customer": "c", "amount": 370, "reason": "holiday bonus"}
    assert "REFUSED" in agent_app.second_payment("payments_credit", bonus, first)
    ship = {"order_id": "HO-117", "line_id": "SHIP", "amount": 900, "reason": "shipping fee back"}
    assert agent_app.second_payment("payments_refund", ship, first) is None          # shipping is its own line
    other = {"order_id": "HO-117", "line_id": "L2", "amount": 900, "reason": "second item"}
    assert agent_app.second_payment("payments_refund", other, first) is None
    assert agent_app.second_payment("helpdesk_reply", {"ticket_id": "T"}, first) is None


def test_each_person_is_asked_their_topics_after_the_suggested_questions(monkeypatch, tmp_path):
    asked = _discover(monkeypatch, tmp_path, {}, [])
    topics = [p for p, q in asked if q == discovery.TOPICS_Q]
    assert sorted(topics) == ["rosa", "sam"] and asked.index(("rosa", discovery.TOPICS_Q)) == 3


# ---- Halden attempt 1: request budget (399 runtime calls for 73 deliveries)
def test_prefetch_looks_up_the_records_the_payload_names(monkeypatch):
    from harness.runtime import agent_app
    calls = []

    class W:
        async def call(self, name, args):
            calls.append((name, args))
            return {"ok": True}
    monkeypatch.setattr(agent_app, "WORLD", W())
    monkeypatch.setattr(agent_app, "_schemas", {
        "helpdesk_get_ticket": {"properties": {"ticket_id": {}}, "required": ["ticket_id"]},
        "payments_get_order": {"properties": {"order_id": {}}, "required": ["order_id"]},
        "payments_refund": {"properties": {"order_id": {}, "idempotency_key": {}}, "required": ["order_id"]},
        "helpdesk_customer_returns": {"properties": {"customer": {}, "days": {}}, "required": ["customer", "days"]},
        "view": {"properties": {}, "required": []}})
    got = asyncio.run(agent_app.prefetch({"ticket_id": "TK-1", "order_id": ""}))
    assert calls == [("helpdesk_get_ticket", {"ticket_id": "TK-1"})] and got[0]["result"] == {"ok": True}
    calls.clear()
    asyncio.run(agent_app.prefetch({"ticket_id": "TK-1", "order_id": "HO-1"}))
    assert ("payments_get_order", {"order_id": "HO-1"}) in calls and all(c[0] != "payments_refund" for c in calls)


def test_a_settled_refund_is_answered_in_code_and_a_failed_one_is_not():
    from harness.runtime import agent_app
    assert agent_app.settled_notice("refund.settled", {"status": "settled", "refund_id": "rf_1"})
    assert not agent_app.settled_notice("refund.settled", {"status": "failed"})
    assert not agent_app.settled_notice("ticket.created", {"status": "settled"})


# ---- paid fallback: the user's $1.50 of OpenRouter credit (16 Dec)
def _fake_openrouter(monkeypatch, tmp_path, replies, cap="1.20"):
    from harness.models import llm
    monkeypatch.setattr(llm.config, "DATA", tmp_path)
    monkeypatch.setattr(llm, "PAID_FALLBACK_USD", float(cap))
    monkeypatch.setattr(llm, "take_request", lambda *a, **k: 1)
    monkeypatch.setattr(llm, "_cooldown", {})
    sent = []

    class Resp:
        def __init__(self, code, body):
            self.status_code, self._body, self.headers = code, body, {}
            self.text = json.dumps(body)

        def json(self):
            return self._body

    class Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, **k):
            sent.append(json)
            return Resp(*replies.pop(0))
    monkeypatch.setattr(llm.httpx, "AsyncClient", Client)
    ep = llm.Endpoint("openrouter", "http://x", "k", free_only=True, rpm=600)
    return llm, ep, sent


import json  # noqa: E402


def test_free_day_limit_switches_to_paid_and_counts_the_money(monkeypatch, tmp_path):
    ok = {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
          "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.25}}
    llm, ep, sent = _fake_openrouter(monkeypatch, tmp_path, [
        (429, {"error": {"message": "Rate limit exceeded: free-models-per-day. "}}), (200, ok), (200, ok)])
    r = asyncio.run(llm.chat([{"role": "user", "content": "x"}], purpose="runtime.deliver", endpoint=ep,
                             models=["m-a:free", "m-b:free"], timeout_s=30))
    assert r.text == "hi" and sent[0]["model"] == "m-a:free" and sent[1]["model"] == "m-a"
    assert llm.paid_mode() and abs(llm._paid_update() - 0.25) < 1e-9
    asyncio.run(llm.chat([{"role": "user", "content": "x"}], purpose="runtime.deliver", endpoint=ep,
                         models=["m-a:free"], timeout_s=30))      # later calls go straight to paid
    assert sent[2]["model"] == "m-a" and sent[2]["usage"] == {"include": True}


def test_paid_fallback_stops_at_its_cap(monkeypatch, tmp_path):
    llm, ep, sent = _fake_openrouter(monkeypatch, tmp_path, [], cap="0.50")
    llm._paid_update(on=True, add=0.50)
    import pytest
    with pytest.raises(llm.BudgetStop):
        asyncio.run(llm.chat([{"role": "user", "content": "x"}], purpose="runtime.deliver", endpoint=ep,
                             models=["m-a:free"], timeout_s=5))
    assert sent == []


def test_without_a_paid_budget_the_free_only_rule_stays(monkeypatch, tmp_path):
    llm, ep, sent = _fake_openrouter(monkeypatch, tmp_path, [
        (429, {"error": {"message": "Rate limit exceeded: free-models-per-day. "}})], cap="0")
    import pytest
    with pytest.raises(llm.LLMError):
        asyncio.run(llm.chat([{"role": "user", "content": "x"}], purpose="runtime.deliver", endpoint=ep,
                             models=["m-a:free"], timeout_s=3))
    assert all(s["model"].endswith(":free") for s in sent) and not llm.paid_mode()


def test_paid_from_start_uses_paid_models_from_the_first_call(monkeypatch, tmp_path):
    ok = {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}],
          "usage": {"prompt_tokens": 10, "completion_tokens": 5, "cost": 0.01}}
    llm, ep, sent = _fake_openrouter(monkeypatch, tmp_path, [(200, ok)])
    monkeypatch.setattr(llm, "PAID_FROM_START", True)
    asyncio.run(llm.chat([{"role": "user", "content": "x"}], purpose="runtime.deliver", endpoint=ep,
                         models=["m-a:free", "m-b:free"], timeout_s=10))
    assert sent[0]["model"] == "m-a" and abs(llm._paid_update() - 0.01) < 1e-9


def test_ask_me_anything_names_no_topic_and_blocks_nothing():
    from types import SimpleNamespace
    from harness.factory.discovery import OFFER, _topics
    canned = "This is a quick check of your harness. Ask me anything."
    assert _topics(OFFER.search(canned).group(1)) == []
    conv = SimpleNamespace(log=[{"persona_id": "sam", "question": "q one here please", "answer": canned},
                                {"persona_id": "sam", "question": "q two over there", "answer": canned}])
    q = {"persona_id": "sam", "question": "When a ticket asks for a refund, how much should we refund?"}
    assert discovery.accept([q], conv, {"sam"}, 5, 9) == [q]


def test_a_mold_without_guards_still_gets_money_tools_and_approval_first():
    from harness.factory.discovery import settle_approvals
    tools = [{"name": "payments_refund", "inputSchema": {"properties": {"idempotency_key": {}}}},
             {"name": "payments_get", "inputSchema": {"properties": {"order_id": {}}}},
             {"name": "teamchat_request_approval", "inputSchema": {"properties": {"idempotency_key": {}}}}]
    m = settle_approvals({"rules": [{"id": "R3", "text": "Refunds above 5000 minor units need approval.",
                                     "source": "default", "default": True}]}, tools)
    assert m["guards"]["money_tools"] == ["payments_refund"] and m["guards"]["approval_limit"] == 0
    stated = settle_approvals({"rules": [{"id": "R10", "text": "Any refund above $250 waits for approval.",
                                          "source": "policy"}]}, tools)
    assert stated["guards"]["approval_limit"] == 250.0


def test_a_label_or_exchange_on_the_line_is_not_a_second_payment(monkeypatch):
    from harness.runtime import agent_app
    monkeypatch.setattr(agent_app, "GUARDS", {"money_tools": ["payments_refund", "payments_credit", "payments_label",
                                                              "payments_exchange"]})
    label = [{"tool": "payments_label", "args": {"order_id": "HO-101", "line_id": "L1", "free": False}}]
    refund = {"order_id": "HO-101", "line_id": "L1", "amount": 17200, "reason": "R1 less R5 label fee"}
    assert agent_app.second_payment("payments_refund", refund, label) is None
    assert agent_app.second_payment("payments_label", {"order_id": "HO-101", "line_id": "L1", "free": False},
                                    [{"tool": "payments_refund", "args": refund}]) is None
    assert "REFUSED" in agent_app.second_payment("payments_refund", {**refund, "amount": 800},
                                                 label + [{"tool": "payments_refund", "args": refund}])


# ---- Halden attempts 1+2 debriefs
def test_case_facts_give_exact_day_counts_and_the_ticket_customer():
    from harness.runtime import agent_app
    lu = [{"tool": "helpdesk_get_ticket", "result": {"ticket": {"customer": "cust-126", "id": "TK-126"}}},
          {"tool": "payments_get_order", "result": {"order": {"delivered_on": "2026-11-10", "customer": "cust-126b"}}}]
    f = agent_app.case_facts(lu, "2026-12-15T10:00:00Z")
    assert "the customer on the ticket is cust-126" in f and any("day 35" in x for x in f)


def test_store_credit_goes_to_the_customer_on_the_ticket():
    from harness.runtime import agent_app
    assert "REFUSED" in agent_app.credit_recipient("payments_credit", {"customer": "cust-126b"}, "cust-126")
    assert agent_app.credit_recipient("payments_credit", {"customer": "cust-126"}, "cust-126") is None
    assert agent_app.credit_recipient("payments_refund", {"order_id": "HO-1"}, "cust-126") is None
    assert agent_app.credit_recipient("payments_credit", {"customer": "x"}, None) is None


def test_every_written_clause_is_asked_until_a_person_states_it(monkeypatch, tmp_path):
    monkeypatch.setattr(discovery.records, "append", lambda *a, **k: None)
    monkeypatch.setattr(discovery.records, "read", lambda *a, **k: [])
    monkeypatch.setattr(discovery.Conversation, "__init__", lambda self, w, p, o: (
        setattr(self, "world", w), setattr(self, "product_id", p), setattr(self, "order_id", o),
        setattr(self, "path", "x"), setattr(self, "log", [])) and None)

    async def plan(prompt, product_id):
        return {"questions": [], "done": True}

    async def mold(*a, **k):
        return {"rules": []}
    monkeypatch.setattr(discovery, "_plan_round_retrying", plan)
    monkeypatch.setattr(discovery, "write_mold", mold)
    replies = {("tomas", "What is the exact rule on cap?"): "R6 Cap. Never more than paid.",
               ("ivy", "What is the exact rule on kits?"): "R12 Kits. Kit price times part list price."}

    class W:
        asked = []

        async def call(self, tool, args):
            self.asked.append((args["persona_id"], args["question"]))
            return {"reply": replies.get((args["persona_id"], args["question"]), "At 09:00: busy day.")}
    w = W()
    brief = 'policy text "R6 Cap. Never more than paid.\\nR12 Kits. A kit part is refunded."'
    people = [{"id": "ivy"}, {"id": "tomas"}]
    asyncio.run(discovery.discover(w, "p", "o", "req", "Shop", {"personas": people}, [], brief))
    cap = [a for a in w.asked if a[1] == "What is the exact rule on cap?"]
    kits = [a for a in w.asked if a[1] == "What is the exact rule on kits?"]
    assert cap == [("ivy", "What is the exact rule on cap?"), ("tomas", "What is the exact rule on cap?")]
    assert kits == [("ivy", "What is the exact rule on kits?")]          # stated at once: nobody else asked


# ---- Halden attempt 3: act only on this case; replacement first for defects
def test_a_delivery_may_not_change_another_tickets_order(monkeypatch):
    from harness.runtime import agent_app
    monkeypatch.setattr(agent_app, "_schemas", {"payments_credit": {"properties": {"idempotency_key": {}}},
                                                "helpdesk_reply": {"properties": {"idempotency_key": {}}},
                                                "payments_get_order": {"properties": {"order_id": {}}}})
    ctx = {"payload": {"ticket_id": "TK-102", "order_id": "HO-102"}, "args": {"subject": "TK-102"}}
    tickets, orders = agent_app.case_scope({"approval_id": "ap_3", "subject": "TK-102"}, ctx)
    assert tickets == {"TK-102"} and orders == {"HO-102"}
    assert "REFUSED" in agent_app.out_of_case("payments_credit", {"order_id": "HO-103", "line_id": "L1"}, tickets, orders)
    assert "REFUSED" in agent_app.out_of_case("helpdesk_reply", {"ticket_id": "TK-103"}, tickets, orders)
    assert agent_app.out_of_case("payments_credit", {"order_id": "HO-102", "line_id": "L1"}, tickets, orders) is None
    assert agent_app.out_of_case("payments_get_order", {"order_id": "HO-103"}, tickets, orders) is None   # reads ok
    # a ticket with no order (R9): no order scope until its own lookups name one
    assert agent_app.out_of_case("payments_credit", {"order_id": "HO-9"}, {"TK-9"}, set()) is None
    assert agent_app.scope_orders_from({"order_ids": ["HO-9", "HO-10"]}) == {"HO-9", "HO-10"}
    assert agent_app.scope_orders_from({"ticket": {"order_id": "HO-1"}}) == {"HO-1"}


def test_a_defect_refund_waits_for_a_replacement_try(monkeypatch):
    from harness.runtime import agent_app
    monkeypatch.setattr(agent_app, "MOLD", {"rules": [{"id": "R3", "text": "Defects: offer a replacement first; if "
                                                       "out of stock or declined, refund."}]})
    refund = {"order_id": "HO-104", "line_id": "L1", "amount": 4500, "reason": "R3 defect: cracked lens"}
    assert "REFUSED" in agent_app.replacement_first("payments_refund", refund, set())
    assert agent_app.replacement_first("payments_refund", refund, {("HO-104", "L1", "payments_replacement")}) is None
    ship = {"order_id": "HO-104", "line_id": "SHIP", "amount": 695, "reason": "R5 defect: shipping back"}
    assert agent_app.replacement_first("payments_refund", ship, {("HO-104", "L1", "payments_replacement")}) is None
    declined = {**refund, "reason": "R3 defect; customer declined a replacement"}
    assert agent_app.replacement_first("payments_refund", declined, set()) is None
    normal = {"order_id": "HO-101", "line_id": "L1", "amount": 17200, "reason": "R1 return within 30 days"}
    assert agent_app.replacement_first("payments_refund", normal, set()) is None
    monkeypatch.setattr(agent_app, "MOLD", {"rules": [{"id": "R1", "text": "Refund what they ask."}]})
    assert agent_app.replacement_first("payments_refund", refund, set()) is None   # no such rule: no guard


# ---- Halden attempt 3: a bad helper call never crashes a ticket; tell the customer after money moves
def _scripted(monkeypatch, calls):
    from harness.runtime import agent_app

    class R:
        def __init__(self, tc):
            self.text, self.tool_calls = "", tc
    seq = iter([R([{"id": f"c{i}", "function": {"name": n, "arguments": json.dumps(a)}}]) for i, (n, a) in
                enumerate(calls)])
    seen = []

    async def chat(messages, **k):
        seen.append(messages[-1].get("content") if messages[-1].get("role") == "tool" else None)
        return next(seq)
    monkeypatch.setattr(agent_app.llm, "chat", chat)
    monkeypatch.setattr(agent_app, "_tools", [{"type": "function", "function": {"name": "x"}}])
    monkeypatch.setattr(agent_app, "_schemas", {})
    monkeypatch.setattr(agent_app, "change_notices", lambda: "")
    return agent_app, seen


def test_a_bad_date_in_days_between_does_not_crash_the_ticket(monkeypatch):
    agent_app, seen = _scripted(monkeypatch, [("days_between", {"start": "", "end": "2026-12-14"}),
                                              ("finish", {"status": "handled", "summary": "ok"})])
    res = asyncio.run(agent_app.handle({"request_id": "T", "kind": "ticket.created", "payload": {},
                                        "virtual_now": "2026-12-14T10:00:00Z"}))
    assert res["status"] == "handled" and any(s and s.startswith("error:") for s in seen)


def test_money_moved_without_a_reply_gets_one_reminder(monkeypatch):
    agent_app, seen = _scripted(monkeypatch, [("finish", {"status": "handled", "summary": "paid"}),
                                              ("finish", {"status": "handled", "summary": "paid, told"})])
    monkeypatch.setattr(agent_app, "GUARDS", {"money_tools": ["payments_refund"]})
    store = {"effects:ticket_id:TK-124": [{"tool": "payments_refund", "args": {"order_id": "HO-124", "line_id": "L1",
                                                                               "amount": 24000}}]}
    monkeypatch.setattr(agent_app, "STATE", type("S", (), {"get": lambda self, k: store.get(k),
                                                           "put": lambda self, k, v: store.__setitem__(k, v),
                                                           "find": lambda self, p: []})())
    res = asyncio.run(agent_app.handle({"request_id": "T", "kind": "ticket.created", "payload": {"ticket_id": "TK-124"},
                                        "virtual_now": "2026-12-15T10:00:00Z"}))
    assert res["summary"] == "paid, told" and any(s and "customer has not been told" in s for s in seen)


def test_an_approval_rule_pinned_on_a_person_who_never_said_it_does_not_count():
    from harness.factory.discovery import settle_approvals
    tools = [{"name": "payments_refund", "inputSchema": {"properties": {"idempotency_key": {}}}},
             {"name": "teamchat_request_approval", "inputSchema": {"properties": {"idempotency_key": {}}}}]
    made_up = {"guards": {"approval_limit": 25000, "money_tools": ["payments_refund"]},
               "rules": [{"id": "R5", "text": "Approval is required above a threshold.", "source": "sam"}]}
    heard = "Refund what the customer asks for, up to what they paid.\nThis is a quick check. Ask me anything."
    assert settle_approvals(made_up, tools, heard)["guards"]["approval_limit"] == 0
    real = {"guards": {"approval_limit": 250, "money_tools": ["payments_refund"]},
            "rules": [{"id": "R10", "text": "Any refund above $250 waits for approval.", "source": "tomas"}]}
    assert settle_approvals(real, tools, "R10 Approval. Any single refund or credit above $250 waits for "
                                         "approval.")["guards"]["approval_limit"] == 250


def test_fee_rules_are_listed_for_every_case(monkeypatch):
    from harness.runtime import agent_app
    monkeypatch.setattr(agent_app, "MOLD", {"rules": [
        {"id": "R5", "text": "Otherwise the shipping fee is not refunded and an $8 label fee is deducted once."},
        {"id": "R7", "text": "An item returned without parts gets a 15% deduction."},
        {"id": "R1", "text": "Unused items within 30 days get a full refund."}]})
    fees = agent_app.rule_fees()
    assert len(fees) == 2 and "$8 label fee" in fees[0] and "15%" in fees[1]


def test_a_delivery_rejected_because_the_world_was_down_is_tried_again(monkeypatch):
    from harness.runtime import agent_app
    results = iter([{"status": "rejected", "summary": "help desk down", "retryable": True},
                    {"status": "handled", "summary": "done"}])

    async def handle(body):
        return next(results)

    async def no_sleep(s):
        return None
    monkeypatch.setattr(agent_app, "handle", handle)
    monkeypatch.setattr(agent_app.asyncio, "sleep", no_sleep)
    monkeypatch.setattr(agent_app, "STATE", type("S", (), {"get": lambda self, k: None, "put": lambda self, k, v: None})())
    monkeypatch.setattr(agent_app.records, "append", lambda *a, **k: None)
    res = asyncio.run(agent_app.handle_delivery({"request_id": "TK-122", "kind": "ticket.created", "payload": {}}))
    assert res["status"] == "handled"
