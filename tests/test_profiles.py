"""Free, paid and Claude behind one switch, and the interim's approval and cut-off bugs. No real model is called:
Claude is the official SDK talking to a stand-in server on this machine."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from harness.apphost import change_rules
from harness.factory import planner
from harness.models import claude, llm, routing

TOOLS = [{"type": "function", "function": {"name": "finish", "description": "done",
                                           "parameters": {"type": "object", "properties": {"ok": {"type": "boolean"}}}}}]


@pytest.fixture
def api(monkeypatch, tmp_path):
    """A stand-in Messages API: answers from `api.replies`, keeps every request in `api.seen`."""
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            H.seen.append((self.path, dict(self.headers), body))
            code, out = H.replies.pop(0)
            data = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("content-type", "application/json")
            self.send_header("content-length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, *a):
            pass
    H.seen, H.replies = [], []
    srv = HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    monkeypatch.setenv("HARNESS_MODEL_PROFILE", "claude")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key")
    monkeypatch.setenv("HARNESS_ANTHROPIC_BASE_URL", f"http://127.0.0.1:{srv.server_port}")
    monkeypatch.setattr(llm.config, "DATA", tmp_path)
    monkeypatch.setattr(llm, "PAID_FALLBACK_USD", 1.0)
    monkeypatch.setattr(llm, "take_request", lambda *a, **k: 1)
    monkeypatch.setattr(llm, "_cooldown", {})
    monkeypatch.setattr(llm, "_gates", {})
    yield H
    srv.shutdown()


def message(content, stop="end_turn", **usage):
    return 200, {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5", "content": content,
                 "stop_reason": stop, "stop_sequence": None,
                 "usage": {"input_tokens": 1000, "output_tokens": 200, **usage}}


def ask(messages, **k):
    return asyncio.run(llm.chat(messages, purpose="runtime.deliver", models=["claude-haiku-5-5"], timeout_s=20, **k))


def test_a_claude_tool_turn_goes_out_and_comes_back(api):
    call = {"type": "tool_use", "id": "tu_1", "name": "finish", "input": {"ok": True}}
    thought = {"type": "thinking", "thinking": "", "signature": "sig"}
    api.replies += [message([thought, call], "tool_use"), message([{"type": "text", "text": "x"}, dict(call, id="tu_2")])]
    msgs = [{"role": "system", "content": "You serve."}, {"role": "user", "content": "go"}]
    r = ask(msgs, tools=TOOLS, tool_choice="required")
    assert json.loads(r.tool_calls[0]["function"]["arguments"]) == {"ok": True}
    path, _, body = api.seen[0]
    assert path == "/v1/messages" and body["system"].startswith("You serve.") and "calling" in body["system"]
    assert "temperature" not in body and "tool_choice" not in body and body["tools"][0]["input_schema"]
    # the next turn replays the reply untouched (thinking included) and answers it in one user message
    msgs += [{"role": "assistant", "content": r.text or None, "tool_calls": r.tool_calls},
             {"role": "tool", "tool_call_id": "tu_1", "content": "ok"}, {"role": "user", "content": "more"}]
    ask(msgs, tools=TOOLS, tool_choice="required")
    sent = api.seen[1][2]["messages"]
    assert [m["role"] for m in sent] == ["user", "assistant", "user"] and sent[1]["content"] == [thought, call]
    assert [b["type"] for b in sent[2]["content"]] == ["tool_result", "text"]


def test_claude_money_is_counted_and_stops_at_the_cap(api, monkeypatch):
    api.replies += [message([{"type": "text", "text": "hi"}])]
    r = ask([{"role": "user", "content": "x"}])
    want = (1000 * 0.10 + 200 * 0.50) / 1e6
    assert abs(r.cost_actual - want) < 1e-9 and abs(llm._paid_update() - want) < 1e-9
    monkeypatch.setattr(llm, "PAID_FALLBACK_USD", want)
    with pytest.raises(llm.BudgetStop):
        ask([{"role": "user", "content": "x"}])
    assert len(api.seen) == 1


def test_claude_will_not_start_without_a_cap(api, monkeypatch):
    monkeypatch.setattr(llm, "PAID_FALLBACK_USD", 0.0)
    with pytest.raises(llm.BudgetStop, match="HARNESS_PAID_CAP_USD"):
        ask([{"role": "user", "content": "x"}])
    assert api.seen == []


def test_claude_out_of_credit_stops_and_a_busy_claude_is_retried(api, monkeypatch):
    api.replies += [(529, {"type": "error", "error": {"type": "overloaded_error", "message": "busy"}}),
                    (400, {"type": "error", "error": {"type": "invalid_request_error",
                                                      "message": "Your credit balance is too low"}})]
    with pytest.raises(llm.BudgetStop):
        asyncio.run(llm.chat([{"role": "user", "content": "x"}], purpose="runtime.deliver", timeout_s=20,
                             models=["claude-haiku-5-5", "claude-sonnet-5-5"]))
    assert [b["model"] for _, _, b in api.seen] == ["claude-haiku-5-5", "claude-sonnet-5-5"]


def test_a_reply_cut_off_while_thinking_is_asked_again_with_more_room(api):
    api.replies += [message([], "max_tokens"), message([{"type": "text", "text": "{}"}])]
    assert ask([{"role": "user", "content": "x"}], max_tokens=5000).text == "{}"
    assert [b["max_tokens"] for _, _, b in api.seen] == [5000, 15000]


def test_free_is_the_default_and_never_touches_the_claude_key(monkeypatch):
    from harness import deploy
    monkeypatch.delenv("HARNESS_MODEL_PROFILE", raising=False)
    monkeypatch.setenv("ANTHROPIC_API_KEY", "secret")
    assert llm.profile() == "free" and llm.default_endpoint().name == "openrouter"
    for stage in ("analyse", "plan", "implement", "examine", "reader", "runtime"):
        assert all(m.endswith(":free") for m in routing.route(stage)["models"])
    assert "ANTHROPIC_API_KEY" not in deploy.model_env()
    monkeypatch.setenv("HARNESS_MODEL_PROFILE", "claude")
    monkeypatch.setenv("HARNESS_MODELS_RUNTIME", "nvidia/nemotron-3.5-super-vl:free")   # another profile's list
    assert deploy.model_env()["ANTHROPIC_API_KEY"] == "secret"
    for stage in ("analyse", "plan", "implement", "examine", "reader", "runtime"):
        assert all(claude.is_claude(m) for m in routing.route(stage)["models"])
    monkeypatch.setenv("HARNESS_MODEL_PROFILE", "sonnet")
    with pytest.raises(llm.LLMError):
        llm.profile()


# ---- Halden's $150 limit never reached the money guard in any of four runs (16 Dec)
HOLIDAY = "Store credit for late returns gets a 10% bonus. The approval limit drops to $150. Everything else stays."


def test_a_lower_approval_limit_reaches_the_guard_whatever_the_plan_says():
    mold = {"guards": {"approval_limit": 250}}
    assert change_rules.stated_approval_limit(HOLIDAY) == 150
    assert change_rules.stated_approval_limit("Refunds over $20 now come with a card.") is None
    for plan in ({"params": {}, "new_params": {}}, {"params": {}, "new_params": {"refund_approval_limit": 150}}):
        assert planner.settle_change(mold, plan, HOLIDAY)["params"]["approval_limit"] == 150
    named = {"params": {}, "new_params": {"refund_approval_limit": 90}}
    assert planner.settle_change(mold, named, "Finance wants to see anything big.")["params"]["approval_limit"] == 90
    assert planner.settle_change(mold, {"params": {}}, "Post refunds in #approvals too.")["params"] == {}


def test_the_running_version_obeys_the_new_limit_before_the_switch(monkeypatch, tmp_path):
    monkeypatch.setenv("APP_DIR", str(tmp_path))
    (tmp_path / "mold").mkdir(exist_ok=True)
    (tmp_path / "mold" / "mold.yaml").write_text("{}")
    from harness.runtime import agent_app
    monkeypatch.setattr(agent_app, "MOLD", {})
    monkeypatch.setattr(agent_app, "STATE_DIR", tmp_path)
    monkeypatch.setattr(agent_app, "GUARDS", {"approval_limit": 250, "money_tools": ["payments_credit"]})
    (tmp_path / "change-notices.json").write_text(json.dumps(
        [{"order_id": "c1", "virtual_now": "2026-12-14T20:00:00Z", "text": HOLIDAY}]))
    assert agent_app.approval_limit("2026-12-14T19:00:00Z") == 250
    assert agent_app.approval_limit("2026-12-14T21:30:00Z") == 150


def test_the_real_halden_tickets_pass_through_the_checks():
    """Run apart: the replay loads the live runtime with its own rules."""
    import subprocess
    import sys
    p = subprocess.run([sys.executable, "-m", "tools.replay_halden"], cwd=llm.config.ROOT, capture_output=True, text=True)
    assert p.returncode == 0, p.stdout + p.stderr
    for ticket in ("TK-111 attempt-1", "TK-121 attempt-1", "TK-121 attempt-2", "TK-122 attempt-2"):
        assert ticket in p.stdout
