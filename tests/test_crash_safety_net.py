"""A built app that crashes before changing anything: the backup agent takes the case. After a change: never."""
import asyncio
import importlib
import sys
import types

import pytest

from harness.apphost.replay import ReplayWorld
from harness.apphost.state import State

SCHEMAS = {"get_ticket": {"properties": {"ticket_id": {}}, "required": ["ticket_id"]},
           "pay_refund": {"properties": {"amount": {}, "idempotency_key": {}}}}
TICKET = {"request_id": "r1", "kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z",
          "payload": {"ticket_id": "T-1"}}


class Agent:
    def __init__(self, folder):
        self.seen, self.STATE = [], State(folder / "runtime_state.sqlite3")

    async def handle_delivery(self, body):
        self.seen.append(body)
        return {"status": "handled", "summary": "done by the agent"}

    def _pending_approvals(self):
        return [("ap-agent", {"amount": 1})]


@pytest.fixture
def server(monkeypatch, tmp_path):
    def make(handle):
        (tmp_path / "mold").mkdir(exist_ok=True)
        (tmp_path / "mold" / "mold.yaml").write_text("rules: []\nguards: {money_tools: [pay_refund], approval_limit: 100}")
        handlers = types.ModuleType("app.handlers")
        handlers.handle = handle
        monkeypatch.setitem(sys.modules, "app", types.ModuleType("app"))
        monkeypatch.setitem(sys.modules, "app.handlers", handlers)
        monkeypatch.setenv("APP_DIR", str(tmp_path))
        monkeypatch.setenv("APP_STATE_DIR", str(tmp_path))
        monkeypatch.setenv("HARNESS_RECORDS", str(tmp_path / "rec"))
        from harness.apphost import server as srv
        srv = importlib.reload(srv)
        srv.WORLD = ReplayWorld({"get_ticket": [{"returns": {"ticket": {"ref": "T-1"}}}]}, SCHEMAS)
        agent = Agent(tmp_path)
        monkeypatch.setattr(srv, "_backup", lambda: agent)
        return srv, agent
    return make


def test_a_crash_on_an_unknown_field_name_goes_to_the_agent(server):
    async def handle(ctx):
        t = await ctx.call("get_ticket", {"ticket_id": "T-1"})
        return ctx.result("handled", t["ticket"]["ticket_number"])      # this client calls it "ref"
    srv, agent = server(handle)
    res = asyncio.run(srv.handle_delivery(TICKET))
    assert res["status"] == "handled" and "backup agent" in res["summary"] and agent.seen == [TICKET]


def test_a_call_the_world_refuses_goes_to_the_agent(server):
    async def handle(ctx):
        await ctx.call("get_ticket", {})                                # a required argument is missing
    srv, agent = server(handle)
    assert asyncio.run(srv.handle_delivery(TICKET))["status"] == "handled" and len(agent.seen) == 1


def test_no_second_hand_after_money_moved_or_a_guard_stop(server):
    async def paid_then_crashed(ctx):
        await ctx.call("pay_refund", {"amount": 5}, key="refund:T-1")
        raise KeyError("x")
    srv, agent = server(paid_then_crashed)
    assert asyncio.run(srv.handle_delivery(TICKET))["status"] == "rejected" and agent.seen == []

    async def too_much(ctx):
        await ctx.call("pay_refund", {"amount": 500}, key="refund:T-1")
    srv, agent = server(too_much)
    assert "money guard" in asyncio.run(srv.handle_delivery(TICKET))["summary"] and agent.seen == []


def test_an_approval_the_agent_asked_for_goes_back_to_the_agent(server):
    async def handle(ctx):
        return ctx.result("handled", "by the app")
    srv, agent = server(handle)
    agent.STATE.put("approval:ap-agent", {"amount": 1})

    def decided(aid):
        return {"request_id": "wh:1", "kind": "approval.decided", "payload": {"approval_id": aid, "status": "approved"}}
    assert "agent" in asyncio.run(srv.handle_delivery(decided("ap-agent")))["summary"]
    assert asyncio.run(srv.handle_delivery(decided("ap-own")))["summary"] == "by the app"
    assert ("ap-agent", {"amount": 1}) in srv._pending_approvals()


def test_the_real_agent_can_be_loaded_inside_the_app(tmp_path):
    """The real import, in its own process, with the settings a deployed app gets."""
    import os
    import subprocess

    from harness.core import config
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("")
    (tmp_path / "app" / "handlers.py").write_text("async def handle(ctx):\n    return None\n")
    (tmp_path / "mold").mkdir()
    (tmp_path / "mold" / "mold.yaml").write_text("rules: []")
    code = "from harness.apphost import server as s; a = s._backup(); print(a.PRODUCT, a.VERSION, s._pending_approvals())"
    env = {"PATH": os.environ["PATH"], "PYTHONPATH": str(config.ROOT), "APP_DIR": str(tmp_path), "HARNESS_NO_DOTENV": "1",
           "APP_STATE_DIR": str(tmp_path), "APP_PRODUCT_ID": "shop", "APP_VERSION": "1.0.0", "HARNESS_RECORDS": str(tmp_path)}
    p = subprocess.run([sys.executable, "-c", code], env=env, cwd=tmp_path, capture_output=True, text=True)
    assert p.stdout.strip() == "shop 1.0.0 []", p.stderr[-800:]
    # the practice smoke run switches it off: there a crash must block the release
    p = subprocess.run([sys.executable, "-c", "from harness.apphost import server as s; print(s._backup())"],
                       env={**env, "APP_BACKUP": "0"}, cwd=tmp_path, capture_output=True, text=True)
    assert p.stdout.strip() == "None", p.stderr[-800:]
    from harness.factory import smoke
    assert '"APP_BACKUP": "0"' in open(smoke.__file__).read()


def test_a_crash_on_an_approval_that_changed_nothing_is_not_saved_as_done(server, monkeypatch):
    """18 Dec: the crash was saved as the approval's answer, so the webhook's second copy could not try again."""
    tries = []

    async def handle(ctx):
        tries.append(1)
        if len(tries) == 1:
            raise KeyError("ticket_number")                       # crashes before changing anything
        return ctx.result("handled", "refund made")
    srv, _ = server(handle)
    monkeypatch.setattr(srv, "_backup", lambda: None)             # no backup agent to rescue it
    dec = {"kind": "approval.decided", "virtual_now": "2026-12-14T11:00:00Z",
           "payload": {"approval_id": "ap-3", "decision": "approved"}}
    first = asyncio.run(srv.handle_delivery({"request_id": "wh:1", **dec}))
    second = asyncio.run(srv.handle_delivery({"request_id": "poll:ap-3", **dec}))
    assert first["status"] == "rejected" and second["status"] == "handled" and len(tries) == 2
    third = asyncio.run(srv.handle_delivery({"request_id": "wh:2", **dec}))
    assert "already handled" in third["summary"] and len(tries) == 2
