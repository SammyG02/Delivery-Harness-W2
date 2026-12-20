"""Two OpenRouter keys: the old one for free calls, a second one (OPENROUTER_PAID_API_KEY, 10 Academy's $3/week key)
for paid calls. No real model is called: OpenRouter is a stand-in server on this machine."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from harness.models import llm

OK = {"choices": [{"message": {"role": "assistant", "content": "hi"}, "finish_reason": "stop"}],
      "usage": {"prompt_tokens": 10, "completion_tokens": 2, "cost": 0.0001}}
DAY_LIMIT = {"error": {"message": "Rate limit exceeded: free-models-per-day"}}


@pytest.fixture
def router(monkeypatch, tmp_path):
    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["content-length"])))
            H.seen.append((self.headers["Authorization"], body["model"]))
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
    monkeypatch.setenv("HARNESS_MODEL_PROFILE", "free")
    monkeypatch.setenv("OPENROUTER_PAID_API_KEY", "paid-key")
    monkeypatch.setattr(llm.config, "DATA", tmp_path)
    monkeypatch.setattr(llm, "PAID_FALLBACK_USD", 2.8)
    monkeypatch.setattr(llm, "PAID_FROM_START", False)
    monkeypatch.setattr(llm, "take_request", lambda *a, **k: 1)
    monkeypatch.setattr(llm, "_cooldown", {})
    monkeypatch.setattr(llm, "_gates", {})
    H.endpoint = llm.Endpoint("openrouter", f"http://127.0.0.1:{srv.server_port}", "old-key", free_only=True, rpm=600)
    yield H
    srv.shutdown()


def ask(router):
    return asyncio.run(llm.chat([{"role": "user", "content": "go"}], purpose="runtime.deliver",
                                models=["m/x:free"], timeout_s=20, endpoint=router.endpoint))


def test_free_calls_use_the_old_key(router):
    router.replies += [(200, OK)]
    ask(router)
    assert router.seen == [("Bearer old-key", "m/x:free")]


def test_paid_calls_use_the_paid_key(router, monkeypatch):
    monkeypatch.setattr(llm, "PAID_FROM_START", True)
    router.replies += [(200, OK)]
    ask(router)
    assert router.seen == [("Bearer paid-key", "m/x")]


def test_after_the_free_day_limit_the_switch_uses_the_paid_key(router):
    router.replies += [(429, DAY_LIMIT), (200, OK)]
    ask(router)
    assert router.seen == [("Bearer old-key", "m/x:free"), ("Bearer paid-key", "m/x")]


def test_without_a_paid_key_paid_calls_keep_the_old_key(router, monkeypatch):
    monkeypatch.delenv("OPENROUTER_PAID_API_KEY")
    monkeypatch.setattr(llm, "PAID_FROM_START", True)
    router.replies += [(200, OK)]
    ask(router)
    assert router.seen == [("Bearer old-key", "m/x")]


def test_when_the_paid_key_runs_out_the_old_key_takes_over(router, monkeypatch):
    """19 Dec: 10 Academy's $3 key cannot be topped up; the user's own (old) key can. A 402 on the paid key moves
    paid calls to the old key instead of stopping every model call."""
    monkeypatch.setattr(llm, "PAID_FROM_START", True)
    monkeypatch.setattr(llm, "_paid_key_spent", False)
    router.replies += [(402, {"error": {"message": "Insufficient credits"}}), (200, OK), (200, OK)]
    ask(router)
    ask(router)
    assert [a for a, _ in router.seen] == ["Bearer paid-key", "Bearer old-key", "Bearer old-key"]


def test_when_both_keys_are_out_it_stops(router, monkeypatch):
    monkeypatch.setattr(llm, "PAID_FROM_START", True)
    monkeypatch.setattr(llm, "_paid_key_spent", False)
    router.replies += [(402, {"error": {}}), (402, {"error": {}})]
    with pytest.raises(llm.BudgetStop):
        ask(router)
    assert len(router.seen) == 2


def test_a_403_key_limit_on_the_paid_key_also_moves_to_the_old_key(router, monkeypatch):
    """Larkspur try 6: the $3 key answered 403 "Key limit exceeded (weekly)", not 402; 1,224 calls failed."""
    monkeypatch.setattr(llm, "PAID_FROM_START", True)
    monkeypatch.setattr(llm, "_paid_key_spent", False)
    router.replies += [(403, {"error": {"message": "Key limit exceeded (weekly limit)"}}), (200, OK)]
    ask(router)
    assert [a for a, _ in router.seen] == ["Bearer paid-key", "Bearer old-key"]


def test_the_switch_is_shared_with_every_process(router, monkeypatch):
    """Each ticket app is its own process: one that starts after the switch must start on the old key."""
    monkeypatch.setattr(llm, "PAID_FROM_START", True)
    monkeypatch.setattr(llm, "_paid_key_spent", False)
    llm._mark_paid_key_spent()                         # another process switched
    monkeypatch.setattr(llm, "_paid_key_spent", False)  # this process has not seen it in memory
    router.replies += [(200, OK)]
    ask(router)
    assert router.seen == [("Bearer old-key", "m/x")]


def test_a_403_that_is_not_a_key_limit_does_not_switch(router, monkeypatch):
    monkeypatch.setattr(llm, "PAID_FROM_START", True)
    monkeypatch.setattr(llm, "_paid_key_spent", False)
    assert not llm._key_limit(403, '{"error": {"message": "model is not allowed in your region"}}')
    assert llm._key_limit(403, '{"error":{"message":"Key limit exceeded (weekly limit)"}}')
    assert llm._key_limit(402, "")
