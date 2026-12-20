"""A delivery that arrives exactly at a change-over (blue-green switch, harness/deploy.py and harness/traffic.py).

The traffic channel reads the live version at the moment a delivery arrives and counts it as in flight on that
version. So a delivery that arrived just before the switch finishes on the old version and is recorded as served by
it; one that arrives just after goes to the new version; the old version is stopped only once nothing is in flight
on it (and after a 30 s grace for anything that slipped in at the switch). No delivery is dropped or served twice.
"""
import asyncio
import time
import uuid

from harness import deploy, traffic
from harness.core import store


def _product():
    pid = f"sw-{uuid.uuid4().hex[:8]}"
    store.upsert_product(pid, "c", "run-sw", "repo", {"delivery_deadline_s": 60})
    store.put_version(pid, "1.0.0", port=1, app_dir="/old", commit_sha="a")
    store.put_version(pid, "1.1.0", port=2, app_dir="/new", commit_sha="b")
    store.set_live(pid, "1.0.0")
    return pid


def test_a_delivery_in_flight_at_the_switch_finishes_on_the_old_version(monkeypatch):
    pid = _product()
    release_old = asyncio.Event()
    served, stopped = [], []

    async def post(port, body):                 # port 1 = version 1.0.0, port 2 = version 1.1.0
        served.append((body["request_id"], port))
        if port == 1:
            await release_old.wait()            # the old version is still working on it
        return {"status": "handled", "summary": f"done on port {port}"}
    monkeypatch.setattr(traffic, "_post", post)
    monkeypatch.setattr(deploy, "stop", lambda p, v, reason="": stopped.append(v))
    real_sleep = asyncio.sleep

    class FastClock:                            # the drain's own waits (1 s polls, 30 s grace) run 100x faster
        def __getattr__(self, name):
            return getattr(asyncio, name)

        @staticmethod
        async def sleep(s):
            await real_sleep(s / 100)
    monkeypatch.setattr(deploy, "asyncio", FastClock())

    async def scenario():
        end = time.monotonic() + 30
        first = asyncio.create_task(traffic._forward(pid, "LK-1", "ticket.created", "", {}, end))
        await asyncio.sleep(0.05)               # LK-1 has reached version 1.0.0
        assert deploy.inflight[(pid, "1.0.0")] == 1
        old = await deploy.switch(pid, "1.1.0")     # the change-over happens now
        assert old == "1.0.0" and store.get_product(pid)["live_version"] == "1.1.0"
        second = await traffic._forward(pid, "LK-2", "ticket.created", "", {}, end)   # arrives right after
        await asyncio.sleep(0.5)                # 50 s of drain time
        assert stopped == []                    # 1.0.0 still has LK-1 in flight: not stopped
        release_old.set()
        first_res = await first
        await asyncio.sleep(0.15)               # 15 s later: inside the 30 s grace, still running
        assert stopped == []
        await asyncio.sleep(0.4)                # past the grace: the drain stops 1.0.0
        return first_res, second

    first, second = asyncio.run(scenario())
    assert first["served_by_version"] == "1.0.0" and first["status"] == "handled"
    assert second["served_by_version"] == "1.1.0" and second["status"] == "handled"
    assert served == [("LK-1", 1), ("LK-2", 2)]  # each delivery served once, by one version
    assert stopped == ["1.0.0"] and deploy.inflight[(pid, "1.0.0")] == 0
