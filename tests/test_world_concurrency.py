"""19 Dec, Larkspur try 2: 112 tickets arrived ~11 s apart and the fallback app worked on all of them at once,
each with retries: ~100 world calls a minute. Sim Hours answered 429 "too many requests; slow down", then calls
timed out, and no ticket finished. An app's world client must cap how many calls it has in flight."""
import asyncio
from types import SimpleNamespace

from harness.world import World


class SlowClient:
    def __init__(self, box):
        self.box = box

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def call_tool(self, tool, args):
        self.box["now"] += 1
        self.box["peak"] = max(self.box["peak"], self.box["now"])
        await asyncio.sleep(0.05)
        self.box["now"] -= 1
        return SimpleNamespace(is_error=False, content=[], structured_content={"ok": True, "data": {"x": 1}})


def test_an_app_world_client_keeps_at_most_n_calls_in_flight():
    box = {"now": 0, "peak": 0}
    w = World("http://unused", "t", label="app:test", max_in_flight=3)
    w._schemas = {}
    w._client = lambda: SlowClient(box)

    async def many():
        await asyncio.gather(*(w.call("orders_get", {"order_id": f"O-{i}"}) for i in range(12)))
    asyncio.run(many())
    assert box["peak"] == 3


def test_no_cap_unless_asked():
    box = {"now": 0, "peak": 0}
    w = World("http://unused", "t", label="factory:test")
    w._schemas = {}
    w._client = lambda: SlowClient(box)

    async def many():
        await asyncio.gather(*(w.call("orders_get", {"order_id": f"O-{i}"}) for i in range(6)))
    asyncio.run(many())
    assert box["peak"] == 6
