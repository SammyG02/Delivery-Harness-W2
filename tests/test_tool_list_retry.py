"""19 Dec contract check 01a28dec (46): Sim Hours answered "Internal server error" / 503 "server is busy" for about
a minute. The fallback app's first step on a ticket, loading the world's tool list, had no retry, so CK-1 and its
repeat failed at once. Other calls already wait out an outage. Also: after Sim Hours said run_ended, the app kept
retrying; the run is over, so it must stop."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from harness import world as W
from harness.world import World, WorldError


class FakeClient:
    def __init__(self, box):
        self.box = box

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def list_tools(self):
        self.box["list"] += 1
        if self.box["list"] <= self.box["fail"]:
            raise RuntimeError("MCPError: Internal server error")
        return SimpleNamespace(tools=[SimpleNamespace(name="helpdesk_get_ticket", description="", input_schema={},
                                                      output_schema=None)])

    async def call_tool(self, tool, args):
        self.box["calls"] += 1
        text = json.dumps({"data": None, "error": {"code": "run_ended", "message": "the run has ended"},
                           "grade": {"note": "retry shortly; timeout"}})
        return SimpleNamespace(is_error=True, content=[SimpleNamespace(text=text)], structured_content={"result": None})


@pytest.fixture
def fake(monkeypatch):
    monkeypatch.setattr(W, "next_wait", lambda d, retry_after=None: 0.0)
    box = {"list": 0, "fail": 0, "calls": 0}

    def make(fail=0, window=0.0):
        box["fail"] = fail
        w = World("http://unused", "t", label="app:test", transient_window_s=window)
        w._client = lambda: FakeClient(box)
        return w
    return make, box


def test_the_tool_list_is_retried_through_a_short_outage(fake):
    make, box = fake
    w = make(fail=2)
    tools = asyncio.run(w.list_tools())
    assert [t["name"] for t in tools] == ["helpdesk_get_ticket"] and box["list"] == 3


def test_the_fallback_app_waits_out_the_outage_and_others_do_not(fake, monkeypatch):
    make, box = fake
    w = make(fail=8, window=150.0)
    assert len(asyncio.run(w.list_tools(wait_out=True))) == 1 and box["list"] == 9
    box["list"] = 0
    with pytest.raises(Exception):
        asyncio.run(make(fail=99, window=150.0).list_tools())      # short form: a few tries, then the error
    assert box["list"] <= 4
    from pathlib import Path        # the app module loads its mold at import, so read its source instead
    src = Path(__file__).resolve().parents[1].joinpath("harness/runtime/agent_app.py").read_text()
    assert "await WORLD.list_tools(wait_out=True)" in src


def test_a_long_outage_still_ends_in_an_error(fake):
    make, box = fake
    w = make(fail=99)
    with pytest.raises(Exception):
        asyncio.run(w.list_tools())
    assert 2 <= box["list"] <= 6


def test_run_ended_stops_retrying_and_pauses_the_token(fake):
    make, box = fake
    w = make(window=3.0)
    w._schemas = {}
    with pytest.raises(WorldError) as e:
        asyncio.run(w.call("helpdesk_get_ticket", {"ticket_id": "CK-2"}))
    assert box["calls"] == 1 and not e.value.transient
    with pytest.raises(WorldError):
        asyncio.run(w.call("helpdesk_get_ticket", {"ticket_id": "CK-2"}))
    assert box["calls"] == 1      # not called again: the run is over


def test_a_bare_unavailable_reply_is_still_retried(fake, monkeypatch):
    make, box = fake
    w = make()
    assert w._transient("temporarily unavailable") is True
    assert w._run_over("helpdesk: no such ticket") is False and w.refused_until == 0.0
