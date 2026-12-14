import asyncio
import time

from harness.models.llm import SharedGate, lane_for


def test_live_traffic_always_has_room(tmp_path):
    g = SharedGate("ep", rpm=3, build_rpm=2, path=tmp_path / "w.sqlite3")
    soon = lambda: time.monotonic() + 0.3   # noqa: E731
    assert asyncio.run(g.acquire(soon(), "build"))
    assert asyncio.run(g.acquire(soon(), "build"))
    assert not asyncio.run(g.acquire(soon(), "build"))      # build lane full: 2 of 3
    assert asyncio.run(g.acquire(soon(), "live"))            # the reserved slot goes to live traffic
    assert not asyncio.run(g.acquire(soon(), "live"))        # whole window full


def test_window_is_shared_between_processes(tmp_path):
    a = SharedGate("ep", rpm=2, build_rpm=2, path=tmp_path / "w.sqlite3")
    b = SharedGate("ep", rpm=2, build_rpm=2, path=tmp_path / "w.sqlite3")   # another process, same file
    assert asyncio.run(a.acquire(time.monotonic() + 0.3, "build"))
    assert asyncio.run(b.acquire(time.monotonic() + 0.3, "build"))
    assert not asyncio.run(a.acquire(time.monotonic() + 0.3, "build"))


def test_lanes():
    assert lane_for("app.read") == "live" and lane_for("runtime.deliver") == "live"
    assert lane_for("builder") == "build" and lane_for("examiner.checks") == "build"
