import asyncio
import json
from types import SimpleNamespace

from harness.factory import smoke
from harness.models import llm
from harness.world import World

GOOD = '''from harness.apphost import Ctx
async def handle(ctx: Ctx) -> dict:
    return ctx.result("handled", "ok " + ctx.kind)
'''
BAD = '''from harness.apphost import Ctx
async def handle(ctx: Ctx) -> dict:
    raise KeyError("delivered_on")
'''


def make_app(tmp_path, code):
    (tmp_path / "app").mkdir()
    (tmp_path / "app" / "__init__.py").write_text("")
    (tmp_path / "app" / "handlers.py").write_text(code)
    (tmp_path / "mold").mkdir()
    (tmp_path / "mold" / "mold.yaml").write_text("client: test\n")
    return tmp_path


def fake_env(monkeypatch):
    async def fake_chat(*a, **k):
        return SimpleNamespace(text=json.dumps({"deliveries": [
            {"kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z", "payload": {"ticket_id": "T-1"}}]}))
    resets = []

    async def fake_call(self, tool, args=None, **k):
        resets.append(tool)
        return {"ok": True}
    monkeypatch.setattr(llm, "chat", fake_chat)
    monkeypatch.setattr(World, "call", fake_call)
    return resets


def test_smoke_passes_working_app_and_resets_practice(monkeypatch, tmp_path):
    resets = fake_env(monkeypatch)
    out = asyncio.run(smoke.run("p", make_app(tmp_path, GOOD), "http://127.0.0.1:9/mcp", "fac", "brief",
                                {"t": {}}, {}, "2026-12-14T09:00:00Z"))
    assert out["ok"] and out["results"][0]["result"]["status"] == "handled"
    assert resets == ["practice_reset"]


def test_smoke_blocks_crashing_app(monkeypatch, tmp_path):
    fake_env(monkeypatch)
    out = asyncio.run(smoke.run("p", make_app(tmp_path, BAD), "http://127.0.0.1:9/mcp", "fac", "brief",
                                {"t": {}}, {}, ""))
    assert not out["ok"] and out["crashed"] == 1
    assert "KeyError" in smoke.feedback(out)


def test_smoke_skips_without_practice_data(tmp_path):
    out = asyncio.run(smoke.run("p", tmp_path, "u", "t", "", {}, {}, ""))
    assert out["ok"] and out["skipped"]
