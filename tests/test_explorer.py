import asyncio

from harness.factory import explorer
from harness.factory.examiner import fixture_shape_problems
from harness.models import llm


def tool(name, props=None, required=None):
    return {"name": name, "description": "", "inputSchema": {"type": "object", "properties": props or {},
                                                             "required": required or []}}


def test_read_only_rule_never_allows_world_or_changing_tools():
    assert explorer.is_read_only(tool("payments_get_order", {"order_number": {}}))
    assert explorer.is_read_only(tool("helpdesk_customer_returns", {"customer_email": {}, "days": {}}))
    # the world's own tools change things but take no idempotency key: never called by the explorer
    for name in ("ask_person", "mark_build_complete", "report_change_live", "practice_reset", "view"):
        assert not explorer.is_read_only(tool(name))
    # any client tool that takes an idempotency key changes something (brief line 95)
    assert not explorer.is_read_only(tool("payments_refund", {"amount": {}, "idempotency_key": {}}))
    # safety net on names even without a key
    assert not explorer.is_read_only(tool("teamchat_post", {"text": {}}))
    assert not explorer.is_read_only(tool("orders_cancel", {"id": {}}))


def test_shape_problems_flags_unknown_fields_only():
    real = {"order_number": "A", "delivered_on": "2026-12-01", "lines": [{"line_id": "1", "price_paid": 10}]}
    assert explorer.shape_problems({"order_number": "B", "lines": [{"line_id": "2"}]}, real) == []  # missing is ok
    probs = explorer.shape_problems({"order_id": "B", "delivered_on": "x",
                                     "lines": [{"line_id": "2", "price": 5}]}, real)
    assert any("order_id" in p for p in probs) and any("lines[]" in p and "price" in p for p in probs)


def test_fixture_shape_check_uses_real_samples():
    samples = {"payments_get_order": {"order_number": "A", "delivered_on": "2026-12-01"}}
    good = {"fixtures": {"payments_get_order": [{"when": {}, "returns": {"order_number": "X"}}]}}
    bad = {"fixtures": {"payments_get_order": [{"returns": {"order_id": "X", "delivery_date": "y"}}]}}
    unsampled = {"fixtures": {"helpdesk_get_ticket": [{"returns": {"anything": 1}}]}}
    assert fixture_shape_problems(good, samples) == []
    assert fixture_shape_problems(bad, samples)
    assert fixture_shape_problems(unsampled, samples) == []      # no sample: no judgement


class FakeWorld:
    def __init__(self):
        self.calls = []

    async def list_resources(self):
        return [{"uri": "scenario://brief", "name": "brief"}]

    async def read_resource(self, uri):
        return "Deliveries: ticket.created carries ticket_id."

    async def call(self, name, args, retries=4):
        self.calls.append(name)
        if name == "helpdesk_list_tickets":
            return {"tickets": [{"ticket_id": "T-1"}]}
        raise AssertionError(f"unexpected call {name}")


def test_explorer_reads_brief_and_samples_only_safe_tools(monkeypatch, tmp_path):
    async def no_model(*a, **k):
        raise llm.LLMError("offline test")
    monkeypatch.setattr(llm, "chat", no_model)
    w = FakeWorld()
    tools = [tool("helpdesk_list_tickets"), tool("practice_reset"), tool("mark_build_complete"),
             tool("payments_refund", {"idempotency_key": {}}), tool("payments_get_order", {"order_number": {}},
                                                                    ["order_number"])]
    brief = asyncio.run(explorer.read_brief(w, "p", {"people": []}, tools))
    assert "ticket.created" in brief
    samples = asyncio.run(explorer.sample(w, "p", tools, brief, {}, ""))
    assert samples == {"helpdesk_list_tickets": {"tickets": [{"ticket_id": "T-1"}]}}
    assert w.calls == ["helpdesk_list_tickets"]     # never practice_reset, mark_build_complete or refund


def test_change_supersedes_checks_dated_at_or_after_it():
    from harness.factory.examiner import supersede
    checks = [{"id": "before", "steps": [{"delivery": {"virtual_now": "2026-12-14T09:00:00Z"}}]},
              {"id": "after", "steps": [{"delivery": {"virtual_now": "2026-12-20T09:00:00Z"}}]},
              {"id": "flow", "steps": [{"delivery": {"virtual_now": "2026-12-14T09:00:00Z"}},
                                       {"delivery": {"virtual_now": "2026-12-14T15:00:00Z"}}]}]
    out, n = supersede(checks, "2026-12-14T14:00:00Z", "chg-1")
    assert n == 2 and [c["id"] for c in out if c.get("superseded_by")] == ["after", "flow"]


def test_kill_switch_file_stops_model_calls(tmp_path, monkeypatch):
    from harness.core import config
    monkeypatch.setattr(config, "DATA", tmp_path)
    (tmp_path / "KILL").write_text("stop")
    try:
        asyncio.run(llm.chat([{"role": "user", "content": "x"}], purpose="test"))
        raise AssertionError("kill switch did not stop the call")
    except llm.BudgetStop:
        pass


def test_data_shapes_real_samples_win_examples_fill_gaps():
    from harness.factory.examiner import data_shapes
    base = {"payments_get_order": [{"returns": {"order_number": "EX", "lines": []}}],
            "helpdesk_customer_returns": [{"returns": {"returns": []}}]}
    samples = {"payments_get_order": {"order_number": "REAL-1", "delivered_on": "2026-12-01"}}
    shapes = data_shapes(samples, base)
    assert shapes["payments_get_order"] == samples["payments_get_order"]          # real sample wins
    assert shapes["helpdesk_customer_returns"] == {"returns": []}                 # example fills the gap
    assert data_shapes({}, {}) == {}


def test_explorer_logs_proposals_and_skips_unsafe_ones(monkeypatch, tmp_path):
    import json as _json
    from types import SimpleNamespace
    from harness.core import config, records

    monkeypatch.setattr(config, "RECORDS", tmp_path)
    proposals = iter([{"calls": [{"tool": "mark_build_complete", "args": {}},
                                 {"tool": "payments_get_order", "args": {"order_number": "A-1"}},
                                 "junk"]}, {"calls": []}])

    async def fake_chat(*a, **k):
        return SimpleNamespace(text=_json.dumps(next(proposals)))
    monkeypatch.setattr(llm, "chat", fake_chat)

    class W:
        calls = []

        async def call(self, name, args, retries=4):
            self.calls.append(name)
            return {"order_number": "A-1"}
    w = W()
    tools = [tool("payments_get_order", {"order_number": {}}, ["order_number"]), tool("mark_build_complete")]
    samples = asyncio.run(explorer.sample(w, "p", tools, "", {}, ""))
    assert w.calls == ["payments_get_order"] and samples == {"payments_get_order": {"order_number": "A-1"}}
    log = records.read("conversations/p/explorer.jsonl")
    events = [e["event"] for e in log]
    assert "proposed" in events
    assert any(e["event"] == "skipped" and e["tool"] == "mark_build_complete" for e in log)
    assert any(e["event"] == "skipped" and e["why"] == "malformed proposal" for e in log)
