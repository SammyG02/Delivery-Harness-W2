"""The order's first world call (view) keeps trying through a Sim Hours outage. 18 Dec, Larkspur try 1: every call
with the run's token hung for minutes; view failed 5 times in 6 minutes and the order was marked failed for good,
with nearly 2 hours of the run left."""
import asyncio

import pytest

from harness.factory import orders
from harness.world import WorldError


class Factory:
    def __init__(self, fails, error=None):
        self.fails, self.error, self.calls = fails, error, 0

    async def call(self, tool, args=None, **k):
        assert tool == "view"
        self.calls += 1
        if self.calls <= self.fails:
            raise self.error or WorldError("view", "ExceptionGroup: initialize timed out", True)
        return {"ok": True, "data": {"run": {"phase": {"id": "order", "real_limit_s": 3600}}}}


@pytest.fixture(autouse=True)
def quick(monkeypatch):
    monkeypatch.setattr(orders, "VIEW_RETRY_WAIT_S", 0.0)
    monkeypatch.setattr(orders, "records", type("R", (), {"append": staticmethod(lambda *a, **k: None),
                                                          "now_iso": staticmethod(lambda: "t")}))


def test_view_keeps_trying_while_the_run_has_time(monkeypatch):
    monkeypatch.setattr(orders, "time_left_s", lambda pid: 5000.0)
    f = Factory(fails=12)
    view = asyncio.run(orders._first_view(f, "o-1", "p-1"))
    assert f.calls == 13 and view["ok"] is True


def test_view_gives_up_when_too_little_of_the_run_is_left(monkeypatch):
    monkeypatch.setattr(orders, "time_left_s", lambda pid: orders.VIEW_GIVE_UP_LEFT_S - 1)
    f = Factory(fails=99)
    with pytest.raises(WorldError):
        asyncio.run(orders._first_view(f, "o-1", "p-1"))
    assert f.calls == 1


def test_a_lasting_error_is_not_retried(monkeypatch):
    monkeypatch.setattr(orders, "time_left_s", lambda pid: 5000.0)
    f = Factory(fails=99, error=WorldError("view", "unknown run token", False))
    with pytest.raises(WorldError):
        asyncio.run(orders._first_view(f, "o-1", "p-1"))
    assert f.calls == 1


def test_without_a_known_expiry_it_tries_a_bounded_number_of_times(monkeypatch):
    monkeypatch.setattr(orders, "time_left_s", lambda pid: None)
    f = Factory(fails=99)
    with pytest.raises(WorldError):
        asyncio.run(orders._first_view(f, "o-1", "p-1"))
    assert f.calls == orders.VIEW_TRIES_NO_EXPIRY
