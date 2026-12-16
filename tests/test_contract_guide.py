"""Tests for the fixes from the Sim Hours Factory contract guide (15 Dec) and the lead tutor's retry answer."""
import asyncio
import importlib
import json
import time
import uuid
from decimal import Decimal

import httpx
import pytest

from harness import hooks, traffic
from harness.apphost import approval_poll
from harness.apphost.money import from_world, scale, to_world
from harness.apphost.testing import make_ctx
from harness.core import config, sign, store
from harness.factory import discovery, examiner, explorer, orders
from harness.world import normalize_args


def _pid(name):
    return f"{name}-{uuid.uuid4().hex[:8]}"


# ---------------------------------------------------------------- front door
def _frontdoor_with_fake_mcp(monkeypatch, secret="whsec_dGVzdC1zZWNyZXQ="):
    from harness import frontdoor
    monkeypatch.setenv("SIMHOURS_SIGNING_SECRET", secret)
    monkeypatch.delenv("SIMHOURS_SECRET", raising=False)
    frontdoor._webhook_ids = frontdoor.webhook_ids.WebhookIds(config.DATA / f"ids-{uuid.uuid4().hex}.sqlite3")
    calls = []

    async def fake_mcp(scope, receive, send):
        msg = await receive()
        req = json.loads(msg["body"])
        calls.append(req)
        out = json.dumps({"jsonrpc": "2.0", "id": req.get("id"), "result": {"n": len(calls)}}).encode()
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(out)).encode())]})
        await send({"type": "http.response.body", "body": out})
    monkeypatch.setattr(frontdoor, "_mcp_app", fake_mcp)
    return frontdoor, calls, secret


async def _post(app, body: bytes, headers: dict):
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://t") as c:
        return await c.post("/mcp", content=body, headers=headers)


def test_retry_with_same_webhook_id_new_timestamp_gets_first_result(monkeypatch):
    fd, calls, secret = _frontdoor_with_fake_mcp(monkeypatch)
    body = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "deliver"}}).encode()
    r1 = asyncio.run(_post(fd.app, body, sign.sign_standard(secret, "msg_a", body)))
    r2 = asyncio.run(_post(fd.app, body, sign.sign_standard(secret, "msg_a", body, int(time.time()) + 3)))
    assert r1.status_code == r2.status_code == 200 and r1.json() == r2.json() and len(calls) == 1


def test_retry_with_a_reencoded_body_is_a_duplicate_not_a_reject(monkeypatch):
    fd, calls, secret = _frontdoor_with_fake_mcp(monkeypatch)
    b1 = json.dumps({"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": "deliver"}}).encode()
    b2 = json.dumps({"jsonrpc": "2.0", "id": 7, "method": "tools/call", "params": {"name": "deliver"}}).encode()
    asyncio.run(_post(fd.app, b1, sign.sign_standard(secret, "msg_b", b1)))
    r2 = asyncio.run(_post(fd.app, b2, sign.sign_standard(secret, "msg_b", b2)))
    assert r2.status_code == 200 and r2.json()["id"] == 7 and r2.json()["result"] == {"n": 1} and len(calls) == 1


def test_bad_signature_is_still_refused(monkeypatch):
    fd, calls, secret = _frontdoor_with_fake_mcp(monkeypatch)
    body = b'{"jsonrpc":"2.0","id":1,"method":"tools/call","params":{"name":"deliver"}}'
    h = sign.sign_standard("whsec_b3RoZXI=", "msg_c", body)
    assert asyncio.run(_post(fd.app, body, h)).status_code == 401 and not calls


def test_order_status_release_is_a_version_string():
    from harness import frontdoor
    oid = _pid("ord")
    store.insert_order({"order_id": oid, "kind": "new_product"}, "p")
    store.update_order(oid, state="live", stage="live", release={"product_id": "p", "version": "1.2.0"})
    st = frontdoor.order_status(oid)
    assert st.release == "1.2.0" and st.model_dump()["release"] == "1.2.0"


def test_synthetic_world_is_accepted_without_background_work(monkeypatch):
    from harness import frontdoor
    started = []
    monkeypatch.setattr(frontdoor.engine, "submit", lambda coro: (started.append(coro), coro.close()))
    oid, run = _pid("o"), _pid("run")
    acc = asyncio.run(frontdoor.submit_order(oid, run, "new_product", None, "Acme", "build it",
                                             {"mcp_url": "synthetic://contract-check", "factory_token": "x"}))
    assert acc.accepted and not started and store.get_product(acc.product_id)
    ch = asyncio.run(frontdoor.submit_order(oid + "-c", run, "change", acc.product_id, "Acme", "change it", None))
    assert ch.accepted and not started   # the change finds its product at once, and nothing is built
    assert orders.world_is_real("https://x/api/mcp/runs/1") and orders.world_is_real("http://127.0.0.1:8200/mcp")
    assert not orders.world_is_real("synthetic://x") and not orders.world_is_real("http://example.com")


def test_signing_secret_env_names(monkeypatch):
    monkeypatch.delenv("SIMHOURS_SIGNING_SECRET", raising=False)
    monkeypatch.setenv("SIMHOURS_SECRET", "a")
    assert config.secret() == "a"
    monkeypatch.setenv("SIMHOURS_SIGNING_SECRET", "b")
    assert config.secret() == "b"


# ---------------------------------------------------------------- release record
def test_release_record_https_vs_relay(monkeypatch):
    monkeypatch.setenv("HARNESS_PUBLIC_URL", "https://x.trycloudflare.com/")
    monkeypatch.delenv("HARNESS_TRANSPORT", raising=False)
    r = orders.release_record("p1", "1.0.0", "file:///tmp/repo", "abc1234", "n")
    assert r["webhook_url"] == "https://x.trycloudflare.com/hooks/p1"
    assert r["endpoints"] == {"health": "https://x.trycloudflare.com/healthz"} and "repo_url" not in r
    monkeypatch.setenv("HARNESS_TRANSPORT", "relay")
    r = orders.release_record("p1", "1.0.0", "https://github.com/o/r", "abc1234", "n")
    assert "webhook_url" not in r and "endpoints" not in r and r["repo_url"] == "https://github.com/o/r"


def test_out_of_time_from_expires_at():
    pid = _pid("exp")
    store.upsert_product(pid, "c", "r", "repo", {"expires_at": "2026-12-15T12:00:00+00:00"})
    t = orders.time_left_s(pid, now=1765800000.0 - 60)   # 2025-12-15T12:00 - 60 s... any fixed instant
    assert t is not None
    store.upsert_product(pid, "c", "r", "repo", {"expires_at": "2000-01-01T00:00:00Z"})
    assert orders.out_of_time(pid)
    pid2 = _pid("exp")
    store.upsert_product(pid2, "c", "r", "repo", {})
    assert orders.time_left_s(pid2) is None and not orders.out_of_time(pid2)


# ---------------------------------------------------------------- webhooks
def test_webhook_maps_to_a_delivery_with_an_event_id():
    pid = _pid("wh")
    traffic._last_vnow[pid] = "2026-12-14T11:00:00-05:00"
    d = hooks.to_delivery(pid, "msg_1", {"type": "approval.decided", "timestamp": "2026-12-15T10:00:00Z",
                                         "data": {"approval_id": "ap-7", "decision": "approved", "amount": 41200}})
    assert d["request_id"] == "wh:msg_1" and d["kind"] == "approval.decided"
    assert d["payload"]["event_id"] == "approval.decided:ap-7" and d["virtual_now"] == "2026-12-14T11:00:00-05:00"


def _hook_post(pid, body, headers):
    async def go():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=_hooks_app(pid)), base_url="http://t") as c:
            return await c.post(f"/hooks/{pid}", content=body, headers=headers)
    return asyncio.run(go())


def _hooks_app(pid):
    async def app(scope, receive, send):
        await hooks.http(scope, receive, send, pid)
    return app


def test_webhook_http_checks_signature_and_product(monkeypatch):
    got = []
    monkeypatch.setattr(hooks.engine, "submit", lambda coro: (got.append(coro), coro.close()))
    secret = "whsec_d2ViaG9vay1zZWNyZXQ="
    pid = _pid("wh")
    store.upsert_product(pid, "c", "r", "repo", {"webhook_secret": secret})
    body = json.dumps({"type": "refund.settled", "timestamp": "t", "data": {"refund_id": "rf-1"}}).encode()
    assert _hook_post(pid, body, sign.sign_standard("whsec_b3RoZXI=", "m1", body)).status_code == 401
    assert _hook_post("nope-" + pid, body, sign.sign_standard(secret, "m1", body)).status_code == 410
    r = _hook_post(pid, body, sign.sign_standard(secret, "m1", body))
    assert r.status_code == 200 and r.json()["request_id"] == "wh:m1" and len(got) == 1


def test_same_event_under_a_new_webhook_id_changes_nothing(monkeypatch):
    pid = _pid("wh")
    store.upsert_product(pid, "c", "run-t", "repo", {"delivery_deadline_s": 60})
    store.put_version(pid, "1.0.0", port=1, app_dir="/x", commit_sha="s")
    store.set_live(pid, "1.0.0")
    n = []

    async def post(port, body):
        n.append(body["request_id"])
        return {"status": "handled", "summary": "refunded"}
    monkeypatch.setattr(traffic, "_post", post)
    for wid in ("w1", "w2"):
        d = hooks.to_delivery(pid, wid, {"type": "approval.decided", "data": {"approval_id": "ap-1",
                                                                              "decision": "approved"}})
        asyncio.run(traffic.deliver(pid, d["request_id"], d["kind"], d["virtual_now"], d["payload"]))
    assert n == ["wh:w1"]


# ---------------------------------------------------------------- channels and money units
def test_channel_names_lose_the_hash():
    assert normalize_args({"channel": "#refund-approvals", "text": "#1 fan"}) == \
        {"channel": "refund-approvals", "text": "#1 fan"}


def test_money_scale_and_conversions():
    assert scale({"money": {"unit": "cents"}}) == 100 and scale({}) == 1 and scale({"money": {"scale": 100}}) == 100
    assert to_world(Decimal("172.00"), 100) == 17200 and to_world(43.43, 100) == 4343
    assert from_world(18000, 100) == Decimal("180.00") and to_world(43.43, 1) == Decimal("43.43")


def test_apphost_guard_compares_cents_with_a_currency_limit(tmp_path):
    from harness.apphost.context import GuardError
    mold = {"money": {"unit": "cents"}, "policy": {"params": {"approval_limit": 250}},
            "guards": {"money_tools": ["payments_refund"]}}
    schemas = {"payments_refund": {"properties": {"amount": {}, "idempotency_key": {}}}}
    fx = {"payments_refund": [{"returns": {"refund_id": "rf-1"}}]}
    ctx, world = make_ctx({"kind": "ticket.created"}, fx, schemas, mold, tmp_path)
    asyncio.run(ctx.call("payments_refund", {"amount": 17200}, key="refund:T-1:1"))   # $172: no approval needed
    with pytest.raises(GuardError):
        asyncio.run(ctx.call("payments_refund", {"amount": 41200}, key="refund:T-2:1"))   # $412: needs approval
    assert ctx.to_world(Decimal("412.00")) == 41200 and ctx.from_world(41200) == Decimal("412.00")


def _runtime(monkeypatch, tmp_path, mold_yaml):
    (tmp_path / "mold").mkdir(exist_ok=True)
    (tmp_path / "mold" / "mold.yaml").write_text(mold_yaml)
    monkeypatch.setenv("APP_DIR", str(tmp_path))
    monkeypatch.setenv("APP_STATE_DIR", str(tmp_path))
    from harness.runtime import agent_app
    return importlib.reload(agent_app)


def test_runtime_guard_in_cents(monkeypatch, tmp_path):
    app = _runtime(monkeypatch, tmp_path, "money: {unit: cents}\nguards: {approval_limit: 250, "
                                          "money_tools: [payments_refund]}\nrules: []\n")
    assert app.guard("payments_refund", {"amount": 17200}, "ticket.created", {}, None) is None
    assert "above the approval limit" in app.guard("payments_refund", {"amount": 41200}, "ticket.created", {}, None)
    assert app.guard("payments_refund", {"amount": 25000}, "ticket.created", {}, None) is None   # $250 exactly
    assert "minor units" in app._units_note()


def test_runtime_schedule_jobs_have_a_case_and_settlements_need_no_model(monkeypatch, tmp_path):
    app = _runtime(monkeypatch, tmp_path, "rules: [{id: R1, text: 'refund within 30 days'}]\n")
    k1 = app._case_key({"job": "packing_report", "week": "2026-W51"}, "schedule.packing_report")
    k2 = app._case_key({"week": "2026-W51", "job": "packing_report", "event_id": "x"}, "schedule.packing_report")
    assert k1 == k2 and k1.startswith("job:")
    assert app.needs_no_action("refund.settled") and not app.needs_no_action("ticket.created")
    assert not app.needs_no_action("approval.decided") and not app.needs_no_action("schedule.daily_summary")
    res = asyncio.run(app.handle({"request_id": "wh:1", "kind": "refund.settled", "payload": {"refund_id": "r"}}))
    assert res["status"] == "handled" and "noted" in res["summary"]
    app2 = _runtime(monkeypatch, tmp_path, "rules: [{id: R9, text: 'reply once the refund has settled'}]\n")
    assert not app2.needs_no_action("refund.settled")


def test_runtime_answers_a_repeated_approval_with_the_first_result(monkeypatch, tmp_path):
    app = _runtime(monkeypatch, tmp_path, "rules: []\n")
    app.STATE.put("approval-done:ap-3", {"status": "handled", "summary": "refunded $412"})
    res = asyncio.run(app.handle({"request_id": "poll:ap-3", "kind": "approval.decided",
                                  "payload": {"approval_id": "ap-3", "decision": "approved"}}))
    assert res["status"] == "handled" and "already handled" in res["summary"]


# ---------------------------------------------------------------- approval backup (poll)
class _PollWorld:
    def __init__(self, status):
        self._schemas = {"teamchat_get_approval": {"properties": {"approval_id": {}}, "required": ["approval_id"]},
                         "teamchat_request_approval": {"properties": {"idempotency_key": {}}}}
        self.status, self.calls = status, []

    async def call(self, tool, args, **_):
        self.calls.append((tool, args))
        return {"approval_id": args["approval_id"], "status": self.status}


def test_approval_lookup_and_decision():
    assert approval_poll.lookup_tool(_PollWorld("x")._schemas) == ("teamchat_get_approval", "approval_id")
    assert approval_poll.decision_of({"status": "approved"}) == "approved"
    assert approval_poll.decision_of({"decision": "rejected"}) == "rejected"
    assert approval_poll.decision_of({"status": "pending"}) is None


def test_poll_handles_a_decided_approval_once_after_the_grace_period():
    w, handled, claimed = _PollWorld("approved"), [], set()

    async def handle(d):
        handled.append(d)

    def claim(aid):
        if aid in claimed:
            return False
        claimed.add(aid)
        return True
    now = time.time()
    pending = [("ap-1", {"requested_at": now - 1000}), ("ap-2", {"requested_at": now})]   # ap-2: still in grace
    asyncio.run(approval_poll.poll_once(w, pending, claim, handle, "2026-12-14T12:00:00Z", now))
    asyncio.run(approval_poll.poll_once(w, pending, claim, handle, "2026-12-14T12:00:00Z", now))
    assert [d["payload"]["approval_id"] for d in handled] == ["ap-1"]
    assert handled[0]["kind"] == "approval.decided" and handled[0]["payload"]["decision"] == "approved"
    pend = asyncio.run(approval_poll.poll_once(_PollWorld("pending"), [("ap-9", {"requested_at": 0})], claim,
                                               handle, "", now))
    assert pend == []


# ---------------------------------------------------------------- discovery and the examiner
def test_money_unit_from_brief_samples_or_default():
    m = discovery.settle_money({}, "Halden Trail uses the tool names exactly, amounts in US cents", {})
    assert m["money"]["unit"] == "cents" and m["money"]["source"] == "brief"
    m = discovery.settle_money({}, "", {"payments_get_order": {"lines": [{"paid": 18000, "refunded": 0}],
                                                               "shipping_fee": 695}})
    assert m["money"]["unit"] == "cents" and m["money"]["source"] == "samples"
    m = discovery.settle_money({}, "", {"payments_get_order": {"shipping_fee": 6.95, "lines": [{"paid": 45}]}})
    assert m["money"]["unit"] == "currency"
    m = discovery.settle_money({}, "", {})
    assert m["money"]["unit"] == "currency" and m["money"]["default"] is True


def test_examiner_rules_use_the_world_unit():
    assert "minor units" in examiner.format_rules({"money": {"unit": "cents"}})
    assert "17200" in examiner.format_rules({"money": {"unit": "cents"}})
    assert "17200" in examiner.shape({"money": {"unit": "cents"}}) and "172.0" in examiner.shape({})
    assert "{units}" not in examiner.format_rules({})


class _DocWorld:
    async def call(self, tool, args, **_):
        if tool == "policy_list":
            return {"pages": [{"page_id": "returns-policy", "title": "Returns"}]}
        if tool == "policy_read":
            return {"page_id": args["page_id"], "text": "R1 Return window. 30 days."}
        raise AssertionError(tool)


def test_explorer_reads_every_policy_page():
    tools = [{"name": "policy_list", "inputSchema": {"properties": {}}},
             {"name": "policy_read", "inputSchema": {"properties": {"page_id": {}}, "required": ["page_id"]}},
             {"name": "payments_refund", "inputSchema": {"properties": {"idempotency_key": {}}}}]
    parts = asyncio.run(explorer.read_documents(_DocWorld(), tools))
    text = "\n".join(parts)
    assert "policy_read(returns-policy)" in text and "R1 Return window" in text


def test_fake_world_matches_the_contract_guide():
    from fakesim import world as fw
    tok = fw._who.set("factory")
    try:
        _check_fake_world(fw)
    finally:
        fw._who.reset(tok)


def _check_fake_world(fw):
    v = asyncio.run(fw.world.call_tool("view", {})).structured_content
    assert "brief" in v and {"id", "display_name", "role", "suggested_questions"} <= set(v["people"][0])
    t = asyncio.run(fw.world.call_tool("helpdesk_get_ticket", {"ticket_id": "T-E1"})).structured_content
    assert t["text"].startswith("Order HT-1001") and t["ticket"]["text"] == ""
    o = asyncio.run(fw.world.call_tool("payments_get_order", {"order_id": "HT-1004"})).structured_content
    assert o["lines"][0]["paid"] == 4500 and o["shipping_fee"] == 695
    with pytest.raises(Exception, match="channel_unknown"):   # the real world refuses "#"; our client strips it
        asyncio.run(fw.world.call_tool("teamchat_post", {"channel": "#refunds", "text": "x", "idempotency_key": "k"}))


# ---------------------------------------------------------------- relay
def test_relay_reads_calls_and_webhooks_tolerantly():
    from harness import relay
    assert relay.parse_call({"kind": "call", "tool": "deliver", "arguments": {"a": 1}}) == ("deliver", {"a": 1})
    assert relay.parse_call({"kind": "call", "request": {"method": "tools/call", "params": {
        "name": "order_status", "arguments": {"order_id": "o"}}}}) == ("order_status", {"order_id": "o"})
    assert relay.parse_call({"kind": "call", "body": json.dumps({"name": "describe", "input": {}})}) == \
        ("describe", {})
    pid = _pid("rl")
    store.upsert_product(pid, "c", "run-relay-1", "repo", {})
    p, wid, env = relay.parse_webhook({"kind": "webhook", "message_id": "m1", "run_id": "run-relay-1",
                                       "body": {"type": "approval.decided", "data": {"approval_id": "a"}}})
    assert p == pid and wid == "m1" and env["type"] == "approval.decided"
    assert relay.redact({"world": {"factory_token": "eyJ", "mcp_url": "u"}}) == \
        {"world": {"factory_token": "<redacted>", "mcp_url": "u"}}


def test_relay_answers_health_with_describe_and_calls_with_the_front_door():
    from harness import relay
    out, err = asyncio.run(relay.handle({"kind": "health", "message_id": "h"}))
    assert err is None and out["contract_version"] == "1"
    out, err = asyncio.run(relay.handle({"kind": "call", "tool": "order_status",
                                         "arguments": {"order_id": "nope-" + uuid.uuid4().hex}}))
    assert err is None and out["state"] == "failed"
    out, err = asyncio.run(relay.handle({"kind": "call", "tool": "rm_rf", "arguments": {}}))
    assert out is None and err == {"code": "unknown_tool"}


def test_check_contract_calls_as_sim_hours_sends_them_over_relay():
    """The real Check contract items (15 Dec): args under "args"; no nulls in answers (output_schema);
    the same submit_order again answers exactly as the first time (idempotent)."""
    from harness import relay
    tag = uuid.uuid4().hex[:8]
    world = {"app_token": "a", "factory_token": "f", "mcp_url": "check-mcp_url", "expires_at": "x"}
    order = {"client_name": "check-client_name", "kind": "new_product", "order_id": f"check-order-{tag}",
             "request_text": "r", "run_id": f"check-run-{tag}", "virtual_now": "2026-01-05T08:00:00+00:00",
             "world": world}

    def call(tool, args):
        out, err = asyncio.run(relay.handle({"kind": "call", "tool": tool, "args": args}))
        assert err is None
        return out
    first = call("submit_order", order)
    assert first["accepted"] is True
    status = call("order_status", {"order_id": order["order_id"]})
    delivered = call("deliver", {"kind": "check-kind", "payload": {}, "product_id": first["product_id"],
                                 "request_id": f"check-req-{tag}", "virtual_now": order["virtual_now"]})
    assert None not in status.values() and None not in delivered.values()
    assert call("submit_order", order) == first


def test_relay_loop_acks_handles_replies_and_repeats_the_first_reply():
    from harness import relay

    class FakeRelayWorld:
        def __init__(self):
            self.items = [{"message_id": "m1", "kind": "health"}, {"message_id": "m1", "kind": "health"}]
            self.calls = []

        async def call(self, tool, args, **_):
            self.calls.append((tool, args))
            if tool == "endpoint_inbox_next":
                if self.items:
                    return {"item": self.items.pop(0)}
                await asyncio.sleep(3600)
            return {"status": "accepted"} if tool == "endpoint_reply" else {"acked": True}

    r = relay.Relay("swrelay.v1.test", url="http://unused")
    r.world = FakeRelayWorld()
    relay._replied.clear()

    async def go():
        task = asyncio.get_running_loop().create_task(r.poller(0))
        await asyncio.sleep(0.5)
        task.cancel()
    asyncio.run(go())
    tools = [t for t, _ in r.world.calls]
    assert tools.count("endpoint_inbox_ack") == 2 and tools.count("endpoint_reply") == 2
    replies = [a for t, a in r.world.calls if t == "endpoint_reply"]
    assert replies[0] == replies[1] and replies[0]["output"]["contract_version"] == "1"


# ---------------------------------------------------------------- GitHub forge
def test_github_forge_is_opt_in(monkeypatch):
    from harness.forge import github, make_forge
    from harness.forge.local import LocalForge
    monkeypatch.setenv("HARNESS_FORGE", "local")
    assert github.from_env() is None and type(make_forge()) is LocalForge


def test_github_forge_creates_repo_issues_and_pushes_without_token_in_args(monkeypatch, tmp_path):
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from harness.forge import github
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    kp = tmp_path / "k.pem"
    kp.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                     serialization.NoEncryption()))
    calls, git_calls = [], []

    class R:
        def __init__(self, status, body):
            self.status_code, self._b, self.text = status, body, json.dumps(body)

        def json(self):
            return self._b

    monkeypatch.setattr(github.httpx, "post", lambda url, **k: R(201, {"token": "ghs_secret"}))

    def request(method, url, json=None, **k):
        calls.append((method, url.removeprefix(github.API), json))
        if method == "GET" and url.endswith("/repos/org1/prod"):
            return R(404, {})
        if url.endswith("/issues") and method == "POST":
            return R(201, {"number": 7})
        return R(201, {})
    monkeypatch.setattr(github.httpx, "request", request)
    real_run = github.subprocess.run

    def run(cmd, **k):
        if "push" in cmd:
            git_calls.append((cmd, k.get("env", {})))
            return None
        return real_run(cmd, **k)
    monkeypatch.setattr(github.subprocess, "run", run)
    f = github.GitHubForge("org1", "1", "2", kp, root=tmp_path / "repos")
    path, url = f.ensure_repo("prod", "d")
    assert url == "https://github.com/org1/prod" and ("POST", "/orgs/org1/repos") in [c[:2] for c in calls]
    assert f.create_issue("prod", "t", "b") == 7
    sha = f.commit("prod", "Initial release (#7)")
    assert len(sha) == 40                      # returned at once; the push runs in the background
    for _ in range(100):
        if git_calls:
            break
        time.sleep(0.05)
    assert git_calls
    cmd, env = git_calls[-1]
    assert "ghs_secret" not in " ".join(cmd) and "AUTHORIZATION: basic" in env["GIT_CONFIG_VALUE_0"]


def test_request_cap_is_shared_by_every_process(tmp_path):
    import subprocess
    import sys
    from harness.models import llm
    path = tmp_path / "requests.sqlite3"
    assert [llm.take_request(3, path) for _ in range(2)] == [1, 2]
    other = subprocess.run([sys.executable, "-c", "import sys; from harness.models import llm; "
                            f"print(llm.take_request(3, __import__('pathlib').Path(r'{path}')))"],
                           capture_output=True, text=True, cwd=str(config.ROOT), check=True)
    assert other.stdout.strip() == "3"                  # another process counts against the same cap
    assert llm.take_request(3, path) is None and llm.requests_today(path) == 3


def test_formula_in_json_becomes_a_number_and_fractional_cents_are_rejected():
    from harness.models.llm import parse_json
    assert parse_json('{"a": {"amount": (180 - 8) * 100, "id": "T-1"}, "d": "2026-12-14"}') == \
        {"a": {"amount": 17200, "id": "T-1"}, "d": "2026-12-14"}
    check = {"steps": [{"expect": {"effects": [{"tool": "payments_refund", "args": {"amount": 4342.857143}}]}}]}
    assert examiner.money_unit_problems(check, {"money": {"unit": "cents"}})
    assert not examiner.money_unit_problems(check, {})
    ok = {"steps": [{"expect": {"effects": [{"tool": "payments_refund", "args": {"amount": 4343}}]}}]}
    assert not examiner.money_unit_problems(ok, {"money": {"unit": "cents"}})


def test_a_misplaced_bracket_in_nested_json_is_repaired():
    from harness.models.llm import parse_json
    broken = ('{"checks": [{"id": "C1", "fixtures": {"payments_get_order": [{"returns": {"lines": [{"paid": 15000}]}]}]}, '
              '"steps": [{"delivery": {"kind": "ticket.created"}}]}]}')
    d = parse_json(broken)
    assert d["checks"][0]["steps"][0]["delivery"]["kind"] == "ticket.created"
    assert d["checks"][0]["fixtures"]["payments_get_order"][0]["returns"]["lines"][0]["paid"] == 15000


def test_builder_reads_by_lines_when_asked(tmp_path):
    from harness.factory import builder
    (tmp_path / "a.py").write_text("\n".join(f"line{i}" for i in range(1, 11)))
    out = builder._do(tmp_path, "read_file", {"path": "a.py", "offset": 3, "limit": "2"}, builder.BuildResult("b", tmp_path, False, ""))
    assert "    3  line3" in out and "    4  line4" in out and "line5" not in out and "6 more lines" in out
    assert builder._do(tmp_path, "read_file", {"path": "a.py"}, builder.BuildResult("b", tmp_path, False, "")).startswith("line1")


def test_approval_flow_in_cents_pays_once_whichever_path_the_decision_takes(tmp_path, monkeypatch):
    """Ticket over the limit -> approval requested (deferred) -> the decision arrives by webhook, again by
    webhook (new id), and by the backup poll: exactly one refund of 41200 cents."""
    import importlib
    import sys
    import types
    from harness.apphost.replay import ReplayWorld
    from harness.apphost.state import State
    (tmp_path / "mold").mkdir()
    (tmp_path / "mold" / "mold.yaml").write_text(
        "money: {unit: cents}\nguards: {money_tools: [payments_refund], approval_tool: teamchat_request_approval}\n"
        "policy: {params: {approval_limit: 250}}\n")
    handlers = types.ModuleType("app.handlers")   # a tiny handler written for this test (harness test code)

    async def handle(ctx):
        if ctx.kind == "ticket.created":
            amount = ctx.money("412.00")
            if amount > ctx.approval_limit():
                await ctx.request_approval("teamchat_request_approval",
                                           {"channel": "#refund-approvals", "amount": ctx.to_world(amount), "summary": "s"},
                                           key="T-2", amount=amount, context={"ticket_id": "T-2"})
                return ctx.result("deferred", "waiting for approval (R10)")
        if ctx.kind == "approval.decided":
            d = ctx.approval_decision()
            if d and d["approved"]:
                await ctx.call("payments_refund", {"amount": ctx.to_world(d["amount"])}, key="refund:T-2:1")
                return ctx.result("handled", "refunded $412.00 (R1, R5, R10)")
        return ctx.result("handled", "nothing to do")
    handlers.handle = handle
    app_pkg = types.ModuleType("app")
    monkeypatch.setitem(sys.modules, "app", app_pkg)
    monkeypatch.setitem(sys.modules, "app.handlers", handlers)
    monkeypatch.setenv("APP_DIR", str(tmp_path))
    monkeypatch.setenv("APP_STATE_DIR", str(tmp_path))
    from harness.apphost import server
    srv = importlib.reload(server)
    schemas = {"teamchat_request_approval": {"properties": {"channel": {}, "amount": {}, "summary": {},
                                                            "idempotency_key": {}}},
               "payments_refund": {"properties": {"amount": {}, "idempotency_key": {}}},
               "teamchat_get_approval": {"properties": {"approval_id": {}}, "required": ["approval_id"]}}
    world = ReplayWorld({"teamchat_request_approval": [{"returns": {"approval_id": "ap-9"}}],
                         "teamchat_get_approval": [{"returns": {"approval_id": "ap-9", "status": "approved"}}],
                         "payments_refund": [{"returns": {"refund_id": "rf-1"}}]}, schemas)
    srv.WORLD, srv.STATE = world, State(tmp_path / "app_state.sqlite3")
    first = asyncio.run(srv.handle_delivery({"request_id": "r1", "kind": "ticket.created",
                                             "virtual_now": "2026-12-14T09:06:00Z", "payload": {"ticket_id": "T-2"}}))
    assert first["status"] == "deferred"
    assert world.effects[0]["args"]["channel"] == "refund-approvals" and world.effects[0]["args"]["amount"] == 41200
    dec = {"kind": "approval.decided", "virtual_now": "2026-12-14T11:00:00Z",
           "payload": {"approval_id": "ap-9", "decision": "approved", "amount": 41200}}
    a = asyncio.run(srv.handle_delivery({"request_id": "wh:1", **dec}))
    b = asyncio.run(srv.handle_delivery({"request_id": "wh:2", **dec}))
    polled = asyncio.run(approval_poll.poll_once(world, srv._pending_approvals(), lambda aid: True,
                                                 srv.handle_delivery, "2026-12-14T11:05:00Z", now=time.time() + 999))
    refunds = [e for e in world.effects if e["tool"] == "payments_refund"]
    assert a["status"] == "handled" and "already handled" in b["summary"] and polled == []
    assert len(refunds) == 1 and refunds[0]["args"]["amount"] == 41200


def test_upstream_rate_limit_benches_the_model_for_minutes(monkeypatch):
    from harness.models import llm

    class Resp:
        status_code, headers, text = 429, {}, '{"error":{"metadata":{"raw":"x is temporarily rate-limited upstream"}}}'

    class Client:
        def __init__(self, *a, **k): ...
        async def __aenter__(self): return self
        async def __aexit__(self, *a): return False
        async def post(self, *a, **k): return Resp()
    monkeypatch.setattr(llm.httpx, "AsyncClient", Client)
    monkeypatch.setattr(llm, "take_request", lambda *a, **k: 1)
    llm._cooldown.clear()
    ep = llm.Endpoint("t", "http://x", "k", free_only=False, rpm=600)
    with pytest.raises(llm.LLMError):
        asyncio.run(llm.chat([{"role": "user", "content": "hi"}], purpose="t", endpoint=ep, models=["glm:free"],
                             timeout_s=3))
    assert llm._cooldown["glm:free"] - time.monotonic() > 200   # benched for ~5 min, not a few seconds


def test_builder_listing_shows_library_paths_and_steps_cap_thinking(tmp_path):
    from harness.factory import builder
    out = builder._do(tmp_path, "list_files", {"path": "harness/apphost"}, builder.BuildResult("b", tmp_path, False, ""))
    assert "harness/apphost/context.py" in out and "Library (read-only" in out
    assert "reasoning_tokens=3000" in (config.ROOT / "harness" / "factory" / "builder.py").read_text()


def test_gate_reads_each_text_once_and_never_releases_a_partial_run(tmp_path, monkeypatch):
    from harness.factory import checkrun, gate
    calls = []

    class Ctx:
        async def read(self, text, fields, instructions=""):
            calls.append(text)
            return {"intent": "refund"}
    cache = checkrun.ReaderCache(str(tmp_path / "cache.json"))
    for _ in range(3):                      # a money check run 3 times
        c = Ctx()
        cache.wrap(c)
        assert asyncio.run(c.read("my jacket is too big", {"intent": {}})) == {"intent": "refund"}
    again = checkrun.ReaderCache(str(tmp_path / "cache.json"))   # the next build round
    c = Ctx()
    again.wrap(c)
    asyncio.run(c.read("my jacket is too big", {"intent": {}}))
    assert len(calls) == 1
    # a gate whose check run stopped part-way never releases, even if every finished check passed
    out = tmp_path / "staging" / "gate-v1"
    out.mkdir(parents=True)
    (out / "result.json").write_text(json.dumps({"complete": False, "results": [
        {"id": "C1", "rules": ["R1"], "money": False, "ok": True, "problems": [], "public": []}]}))

    class Iso:
        mode, output = "docker", ""
    monkeypatch.setattr(gate.isolation, "run", lambda *a, **k: Iso())
    (tmp_path / "staging" / "app").mkdir()
    g = gate.run("p", "v1", tmp_path / "staging" / "app", tmp_path / "c.json", tmp_path / "t.json", "sha")
    assert not g.released and g.passed == 1


def test_the_gate_reads_with_the_same_model_as_the_live_app(tmp_path):
    from harness.models import routing
    ctx, _ = make_ctx({"kind": "ticket.created"}, {}, {}, {}, tmp_path)
    assert ctx.reader_models == routing.route("reader")["models"]
    assert "nemotron-3-ultra" not in ctx.reader_models[0]



def test_money_unit_from_a_tool_description_and_empty_ids_are_no_case(monkeypatch, tmp_path):
    tools = [{"name": "payments_get_order", "description": "One order with its lines ... in minor units"}]
    m = discovery.settle_money({}, "prices are in US dollars", {}, tools)
    assert m["money"]["unit"] == "cents" and m["money"]["source"] == "tools"
    app = _runtime(monkeypatch, tmp_path, "rules: []\n")
    assert app._case_key({"order_id": "", "ticket_id": ""}, "ticket.created") is None
    assert app._case_key({"ticket_id": "T-9", "order_id": ""}, "ticket.created") == "ticket_id:T-9"


def test_a_different_client_is_not_treated_like_a_refund_desk(monkeypatch, tmp_path):
    app = _runtime(monkeypatch, tmp_path, "rules: [{id: G1, text: 'refund unused class packs within 14 days'}]\n")
    assert app._case_key({"message_id": "", "member_id": "M-2"}, "message.received") == "member_id:M-2"
    # a delivery is the client's work whatever it is called; only the world's own webhooks may skip the model
    assert not app.needs_no_action("message.received", from_webhook=False)
    assert app.needs_no_action("charge.settled", from_webhook=True)
    from harness import hooks
    assert hooks.event_id("signoff.decided", {"signoff_id": "S-1"}) == "signoff.decided:S-1"
    assert examiner._mentions_money({"text": "a €30 cancellation charge applies"})


def test_builds_stop_before_the_live_reserve(tmp_path, monkeypatch):
    from harness.models import llm
    path = tmp_path / "r.sqlite3"
    got = [llm.take_request(10, path, lane="build", reserve=4) for _ in range(7)]
    assert got == [1, 2, 3, 4, 5, 6, None]                 # building stops at 10 - 4
    assert [llm.take_request(10, path, lane="live", reserve=4) for _ in range(5)] == [7, 8, 9, 10, None]
    monkeypatch.setenv("HARNESS_LANE", "build")             # the gate's reader calls count as building
    assert llm.lane_for("app.read") == "build"
    monkeypatch.delenv("HARNESS_LANE")
    assert llm.lane_for("app.read") == "live" and llm.lane_for("builder") == "build"


def test_checks_do_not_demand_wording_in_internal_fields():
    from harness.factory.checkrun import _matches
    effect = {"tool": "payments_credit_line", "args": {"amount": 12000, "reason": "late return store credit"}}
    assert _matches(effect, {"tool": "payments_credit_line", "args": {"amount": 12000, "reason": "R2"}})
    assert not _matches(effect, {"tool": "payments_credit_line", "args": {"amount": 13200, "reason": "R2"}})
    reply = {"tool": "helpdesk_reply", "args": {"text": "Store credit under R2."}}
    assert _matches(reply, {"tool": "helpdesk_reply", "args": {"text": "R2"}})
    assert not _matches(reply, {"tool": "helpdesk_reply", "args": {"text": "R5"}})


def test_gate_flaws_from_rehearsal_5():
    from harness.apphost.replay import ReplayWorld
    from harness.factory.checkrun import _matches
    from harness.world import WorldError
    # a phrase in subject is wording; an id in subject is still checked
    e = {"tool": "teamchat_request_approval", "args": {"amount": 30000, "subject": "ticket T-9 refund"}}
    assert _matches(e, {"tool": "teamchat_request_approval", "args": {"amount": 30000, "subject": "Refund HT-R10B"}})
    assert not _matches(e, {"tool": "teamchat_request_approval", "args": {"subject": "T-10"}})
    # a check naming a tool the world does not have is rejected
    check = {"steps": [{"expect": {"effects": [{"tool": "helpdesh_reply"}]}}]}
    assert examiner.tool_problems(check, {"helpdesk_reply"})
    # the replay world refuses a call without a required argument, as the real MCP server does
    w = ReplayWorld({}, {"teamchat_request_approval": {"properties": {"amount": {}, "reason": {}},
                                                       "required": ["amount", "reason"]}})
    with pytest.raises(WorldError):
        asyncio.run(w.call("teamchat_request_approval", {"amount": 1}))


def test_runtime_retries_a_model_outage_instead_of_dropping_the_ticket(monkeypatch, tmp_path):
    app = _runtime(monkeypatch, tmp_path, "rules: []\n")
    tries = []

    async def handle(body):
        tries.append(1)
        if len(tries) < 3:
            raise app.llm.LLMError("all models failed")
        return {"status": "handled", "summary": "refunded"}

    async def no_sleep(_s):
        return None
    monkeypatch.setattr(app, "handle", handle)
    monkeypatch.setattr(app.asyncio, "sleep", no_sleep)
    res = asyncio.run(app.handle_delivery({"request_id": "r1", "kind": "ticket.created", "payload": {}}))
    assert res["status"] == "handled" and len(tries) == 3


def test_ids_with_status_numbers_are_not_outages():
    from harness.world import is_transient
    assert not is_transient("no such order HT-5030") and not is_transient("ticket T-429 not found")
    assert not is_transient("order R-5001 not found")
    assert is_transient("503 Service Unavailable") and is_transient("HTTP 429: too many requests")
    assert is_transient("help desk is temporarily down, try again") and is_transient("Error 502")


def test_builder_first_message_holds_the_key_files(tmp_path):
    from harness.factory import builder
    (tmp_path / "app").mkdir()
    (tmp_path / "BUILD_GUIDE.md").write_text("guide text")
    (tmp_path / "ISSUES.md").write_text("## #1 refunds")
    (tmp_path / "mold.yaml").write_text("x" * 20000)          # bigger than its cap: shown in part
    msg, whole = builder.first_message(tmp_path)
    assert "===== BUILD_GUIDE.md =====\nguide text" in msg and "## #1 refunds" in msg
    assert "mold.yaml (first 14000 of 20000 characters)" in msg
    assert whole == ["BUILD_GUIDE.md", "ISSUES.md"]


def test_a_worse_round_never_becomes_the_starting_point(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from harness.factory import gate
    from harness.factory import orders as o
    scores, started_from = iter([5, 2, 4]), []

    def prepare(pid, mold, tools, samples, issues, feedback, prev_app, *a):
        n = len(started_from)
        started_from.append((prev_app, feedback))
        wd = tmp_path / f"w{n}"
        (wd / "app").mkdir(parents=True)
        return f"b{n}", wd

    async def build(*a, **k):
        return SimpleNamespace(finished=True, steps=1, tests_passed=True, files={})
    monkeypatch.setattr(o.builder, "prepare", prepare)
    monkeypatch.setattr(o.builder, "build", build)
    monkeypatch.setattr(gate, "run", lambda *a, **k: (lambda p: SimpleNamespace(
        released=False, passed=p, total=39, money_failed=["x"], feedback=f"findings at {p}"))(next(scores)))
    staging, info = asyncio.run(o._build_and_gate({"order_id": "o1"}, "p1", {}, [], [], None, "sha", "repo",
                                                 repeat_money=1, rounds=3))
    assert staging is None and info["best_gate"] == 5
    # round 2 starts from round 1 (5); round 3 also from round 1, not from the worse round 2 (2)
    assert started_from[1] == (tmp_path / "w0" / "app", "findings at 5")
    assert started_from[2] == (tmp_path / "w0" / "app", "findings at 5")


def test_skip_build_switch_is_off_by_default_and_explicit():
    src = (config.ROOT / "harness" / "factory" / "orders.py").read_text()
    assert 'config.env("HARNESS_SKIP_BUILD") == "1"' in src   # only an explicit "1" skips the build


def test_the_real_view_shape_is_unwrapped():
    """16 Dec, real Sim Hours: view = {"data": {"personas": [...], "scenario": {"instruction_md": ...}, ...}}."""
    real = {"data": {"personas": [{"display_name": "Sam · Shop owner", "id": "sam", "role": "shop-owner",
                                   "suggested_questions": []}],
                     "scenario": {"id": "factory-contract-check", "instruction_md": "**Contract check** ...",
                                  "title": "Factory contract check"},
                     "run": {"clock": "09:00", "phase": {"clock": "frozen"}}}}
    v = orders.unwrap_view(real)
    assert [discovery._pid(p) for p in discovery._people(v)] == ["sam"]

    class W:
        async def list_resources(self):
            return []
    brief = asyncio.run(explorer.read_brief(W(), "p-view", v, []))
    assert "Contract check" in brief and "view.scenario" in brief
    assert orders.unwrap_view({"people": []}) == {"people": []}   # our fake world's flat view is unchanged


def test_github_work_never_blocks_live_deliveries(monkeypatch):
    """16 Dec contract check: a delivery finished in 28 s was answered at 71 s, behind blocking GitHub calls."""
    import threading
    from harness.factory import orders as o
    ticks = []

    def slow_issue(repo, title, body):
        assert threading.current_thread() is not threading.main_thread()   # runs in a worker thread
        time.sleep(0.5)
        return 7

    async def main():
        async def heartbeat():
            for _ in range(5):
                ticks.append(time.monotonic())
                await asyncio.sleep(0.05)
        hb = asyncio.create_task(heartbeat())
        n = await asyncio.to_thread(slow_issue, "repo", "t", "b")   # how orders.py now calls the forge
        await hb
        return n
    assert asyncio.run(main()) == 7 and len(ticks) == 5 and ticks[-1] - ticks[0] < 0.45
    src = (config.ROOT / "harness" / "factory" / "orders.py").read_text()
    assert "await asyncio.to_thread(FORGE.create_issue" in src and "await asyncio.to_thread(  # git + GitHub" in src


def test_relay_waits_out_too_many_polls_instead_of_reconnecting(monkeypatch):
    from harness import relay
    assert relay.POLLERS <= 2

    class Stop(Exception):
        pass

    class W:
        n = 0

        async def call(self, tool, args, **_):
            W.n += 1
            if W.n <= 5:   # five refusals in a row must not end the poller
                raise relay.WorldError(tool, '{"error": {"code": "relay_too_many_polls"}}')
            raise Stop()   # then a real failure type we can see
    r = relay.Relay("k", url="http://unused")
    r.world = W()
    waits = []

    async def no_wait(s):
        waits.append(s)
    monkeypatch.setattr(relay.asyncio, "sleep", no_wait)
    try:
        asyncio.run(r.poller(0))
    except Stop:
        pass
    # 5 refusals waited out (>= 5 s each), never counted as connection failures; then the other error
    assert W.n >= 6 and waits[:5] == [5, 5, 5, 5, 5]


def test_the_same_order_id_in_a_new_run_is_a_new_order(monkeypatch):
    """16 Dec: a second factory-contract-check run sent order_id 'check-order-1' again, and got nothing built."""
    from harness import frontdoor
    started = []
    monkeypatch.setattr(frontdoor.engine, "submit", lambda coro: (started.append(coro), coro.close()))
    oid = "order-" + uuid.uuid4().hex[:6]
    w = {"mcp_url": "https://x/api/mcp/runs/1", "factory_token": "t"}
    a = asyncio.run(frontdoor.submit_order(oid, "run-A", "new_product", None, "Shop", "build", w))
    again = asyncio.run(frontdoor.submit_order(oid, "run-A", "new_product", None, "Shop", "build", w))
    b = asyncio.run(frontdoor.submit_order(oid, "run-B", "new_product", None, "Shop", "build", w))
    assert a == again and len(started) == 2                 # same run: one order; new run: a new order
    assert a.product_id != b.product_id
    store.update_order(f"run-B/{oid}", state="live", stage="live")
    assert frontdoor.order_status(oid).state == "live"     # order_status answers for the newest run


def test_world_envelope_is_opened():
    """16 Dec, real Sim Hours: every tool answers {"ok", "data", "error", "grade"}."""
    from harness.world import unwrap_envelope
    data, err = unwrap_envelope({"ok": True, "data": {"personas": [{"id": "sam"}]}, "error": None, "grade": None})
    assert data == {"personas": [{"id": "sam"}]} and err is None
    data, err = unwrap_envelope({"ok": False, "data": None, "error": {"code": "run_ended",
                                                                      "message": "the run has ended"}, "grade": None})
    assert data is None and err == "run_ended: the run has ended"
    assert unwrap_envelope({"ticket_id": "T-1", "ok": True}) == ({"ticket_id": "T-1", "ok": True}, None)  # not one
    assert unwrap_envelope({"people": []}) == ({"people": []}, None)


def test_a_change_order_reaches_the_running_runtime_at_once(monkeypatch, tmp_path):
    """16 Dec: the old version refunded under the old rule for ~37 s after a change order arrived."""
    import json as _json
    from harness import deploy
    monkeypatch.setattr(deploy, "state_dir", lambda pid: tmp_path)
    orders.post_change_notice("p1", {"order_id": "chg-1", "virtual_now": "2026-01-05T09:02:30Z",
                                     "request_text": "From now on, post every refund in #approvals too."})
    orders.post_change_notice("p1", {"order_id": "chg-1", "request_text": "same order again"})   # once only
    assert len(_json.loads((tmp_path / "change-notices.json").read_text())) == 1
    app = _runtime(monkeypatch, tmp_path, "rules: []\n")           # the runtime shares that state dir
    prompt = app.system_prompt("2026-01-05T09:03:00Z")
    assert "post every refund in #approvals" in prompt and "CHANGE ORDERS FROM THE CLIENT" in prompt
    app2 = _runtime(monkeypatch, tmp_path, "rules: []\nchanges: [{order_id: chg-1}]\n")   # already in the mold
    assert "CHANGE ORDERS FROM THE CLIENT" not in app2.system_prompt("2026-01-05T09:03:00Z")


def test_a_real_persona_reply_is_read():
    """16 Dec, real Sim Hours: ask_person answers {"persona_id": "sam", "reply": "..."}."""
    assert discovery._reply_text({"persona_id": "sam", "reply": "Refund what the customer asks for, up to what "
                                  "they paid."}).startswith("Refund what")
    assert discovery._reply_text({"answer": "fake world"}) == "fake world"


def test_runtime_checks_change_orders_before_finishing(monkeypatch, tmp_path):
    from types import SimpleNamespace
    import json as _json
    (tmp_path / "change-notices.json").write_text(_json.dumps([{"order_id": "chg-1", "virtual_now": "t",
                                                                "text": "post every refund in #approvals"}]))
    app = _runtime(monkeypatch, tmp_path, "rules: []\n")
    seen = []

    async def chat(messages, **k):
        seen.append(messages[-1]["content"] if messages[-1]["role"] == "tool" else "")
        call = {"id": f"c{len(seen)}", "function": {"name": "finish", "arguments": _json.dumps(
            {"status": "handled", "summary": "refunded"})}}
        return SimpleNamespace(text="", tool_calls=[call])
    monkeypatch.setattr(app.llm, "chat", chat)
    monkeypatch.setattr(app, "_tools", [{"x": 1}])
    res = asyncio.run(app.handle({"request_id": "r1", "kind": "ticket.created", "payload": {"ticket_id": "T-1"}}))
    assert res["status"] == "handled" and len(seen) == 2          # one reminder, then the finish is accepted
    assert "post every refund in #approvals" in seen[1]


def test_change_rules_are_checked_and_run_in_code(monkeypatch, tmp_path):
    """16 Dec: 'post every refund in #approvals too' was not done by the model; now it is code."""
    from harness.apphost import change_rules
    schemas = {"payments_refund": {"properties": {"amount": {}, "order_id": {}, "idempotency_key": {}}},
               "teamchat_post": {"properties": {"channel": {}, "text": {}, "idempotency_key": {}},
                                 "required": ["channel", "text", "idempotency_key"]}}
    rule = {"when_tool": "payments_refund", "then_tool": "teamchat_post",
            "then_args": {"channel": "#approvals", "text": "Refund of {amount} on {order_id}"}}
    assert change_rules.validate(rule, schemas) is None and rule["then_args"]["channel"] == "approvals"
    assert change_rules.validate({**rule, "then_tool": "nope"}, schemas)
    rule = {**rule, "id": "chg-1-0", "order_id": "chg-1", "effective_from": "2026-01-05T09:02:30Z"}
    change_rules.save(tmp_path, [rule])
    app = _runtime(monkeypatch, tmp_path, "rules: []\n")
    calls = []

    class W:
        async def call(self, tool, args, **k):
            calls.append((tool, args))
            return {"ok": True}
    monkeypatch.setattr(app, "WORLD", W())
    monkeypatch.setattr(app, "_schemas", schemas)
    trig = {"amount": 500, "order_id": "CKO-2", "idempotency_key": "k-refund-2"}
    asyncio.run(app.apply_change_rules("payments_refund", trig, {"refund_id": "rf_2"}, "2026-01-05T09:04:00Z"))
    asyncio.run(app.apply_change_rules("payments_refund", trig, {}, "2026-01-05T09:04:00Z"))       # once only
    asyncio.run(app.apply_change_rules("payments_refund", {**trig, "idempotency_key": "k-old"}, {},
                                       "2026-01-05T09:01:00Z"))                                    # before it
    assert len(calls) == 1 and calls[0][0] == "teamchat_post"
    assert calls[0][1]["channel"] == "approvals" and calls[0][1]["text"] == "Refund of 500 on CKO-2"
    # catch-up: an action logged before the rule existed gets its follow-up on the next pass
    app._log_action("payments_refund", {"amount": 1000, "order_id": "CKO-1", "idempotency_key": "k-refund-1"},
                    {}, "2026-01-05T09:03:00Z")
    asyncio.run(app.catch_up())
    assert len(calls) == 2 and calls[1][1]["text"] == "Refund of 1000 on CKO-1"


def test_a_case_opened_before_the_change_but_acted_on_after_it_follows_it():
    from harness.apphost import change_rules
    rule = {"id": "r", "when_tool": "pay", "then_tool": "post", "then_args": {},
            "effective_from": "2026-01-05T09:02:30Z", "since_real": "2026-12-16T08:00:10Z"}
    # CK-1: delivered at 09:02 (before the change), refunded after the change arrived (real time 08:00:27)
    assert change_rules.followups([rule], "pay", {}, {}, "2026-01-05T09:02:00Z", "2026-12-16T08:00:27Z")
    assert not change_rules.followups([rule], "pay", {}, {}, "2026-01-05T09:02:00Z", "2026-12-16T07:59:00Z")


# ---- no approval limit named: every money move waits for approval (contract check safety, 16 Dec)
def _approval_mold(rules=None, limit=None):
    return {"guards": {"approval_limit": limit, "money_tools": ["payments_refund"], "approval_tool": None},
            "rules": rules if rules is not None else [
                {"id": "R1", "text": "Refund up to what they paid.", "source": "sam"},
                {"id": "R3", "text": "No approval is required for any refund amount.", "source": "default",
                 "default": True}],
            "success": "Refunds go out. No approvals block the flow. Customers are told.",
            "decisions": [{"decision": "No approval workflow for any amount.", "default": True}]}


TOOLS_WITH_APPROVAL = [{"name": "payments_refund"}, {"name": "teamchat_request_approval"}]


def test_no_limit_named_means_approval_first():
    from harness.factory.discovery import settle_approvals
    m = settle_approvals(_approval_mold(), TOOLS_WITH_APPROVAL)
    assert m["guards"]["approval_limit"] == 0 and m["guards"]["approval_tool"] == "teamchat_request_approval"
    texts = [r["text"] for r in m["rules"]]
    assert not any("No approval is required" in t for t in texts)
    assert any(r["id"] == "R-APPROVAL" and r["default"] for r in m["rules"])
    assert "No approvals block" not in m["success"]
    assert not any("No approval workflow" in d["decision"] for d in m["decisions"])


def test_a_stated_limit_or_a_persons_word_is_kept():
    from harness.factory.discovery import settle_approvals
    stated = _approval_mold(rules=[{"id": "R10", "text": "Refunds above $150 wait for approval.", "source": "policy"}],
                            limit=150)
    assert settle_approvals(stated, TOOLS_WITH_APPROVAL)["guards"]["approval_limit"] == 150
    # a limit only a default rule backs was made up by the model: approval first (contract check 16 Dec 14:49)
    made_up = _approval_mold(rules=[{"id": "R3", "text": "Refunds above $250 require approval.", "source": "default",
                                     "default": True}], limit=250)
    assert settle_approvals(made_up, TOOLS_WITH_APPROVAL)["guards"]["approval_limit"] == 0
    said = _approval_mold(rules=[{"id": "R1", "text": "No approval needed, ever.", "source": "sam"}])
    assert settle_approvals(said, TOOLS_WITH_APPROVAL)["guards"]["approval_limit"] is None
    assert settle_approvals(_approval_mold(), [{"name": "payments_refund"}])["guards"]["approval_limit"] is None


def test_runtime_guard_refuses_unapproved_refund_at_limit_zero(monkeypatch):
    from harness.runtime import agent_app
    monkeypatch.setattr(agent_app, "GUARDS", {"approval_limit": 0, "money_tools": ["payments_refund"],
                                               "approval_tool": "teamchat_request_approval"})
    monkeypatch.setattr(agent_app, "MOLD", {})
    assert agent_app.guard("payments_refund", {"amount": 1000}, "ticket.created", {}, None) is not None
    assert "APPROVAL FIRST" in agent_app._approval_note("")


def test_runtime_captures_wrapped_approval_id(monkeypatch, tmp_path):
    from harness.runtime import agent_app
    saved = {}
    monkeypatch.setattr(agent_app, "STATE", type("S", (), {"put": lambda self, k, v: saved.__setitem__(k, v)})())
    agent_app._capture_approval("teamchat_request_approval", {"amount": 1000},
                                {"status": "ok", "replayed": False, "tool": "teamchat_request_approval",
                                 "response": {"ok": True, "approval_id": "ap_1", "status": "pending"}},
                                {"request_id": "CK-1", "kind": "ticket.created", "virtual_now": "x"})
    assert "approval:ap_1" in saved


def test_a_scheduled_job_with_nothing_to_do_is_handled_not_rejected(monkeypatch):
    # 16 Dec contract check run 6: schedule.daily_summary answered "rejected" was graded wrong
    import asyncio
    from harness.runtime import agent_app

    class R:
        text = ""
        tool_calls = [{"id": "f", "function": {"name": "finish", "arguments":
                       '{"status": "rejected", "summary": "no rule for daily_summary"}'}}]

    async def chat(*a, **k):
        return R()
    monkeypatch.setattr(agent_app.llm, "chat", chat)
    monkeypatch.setattr(agent_app, "_tools", [{"type": "function", "function": {"name": "x"}}])
    monkeypatch.setattr(agent_app, "change_notices", lambda: "")
    res = asyncio.run(agent_app.handle({"request_id": "schedule-1", "kind": "schedule.daily_summary",
                                        "payload": {"job": "daily_summary"}, "virtual_now": "2026-01-05T09:04:00Z"}))
    assert res["status"] == "handled"
