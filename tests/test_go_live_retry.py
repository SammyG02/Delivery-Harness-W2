"""The go-live calls (mark_build_complete, report_change_live) keep trying through a platform outage."""
import asyncio

import pytest

from harness.core import config
from harness.factory import orders
from harness.world import WorldError


class _Factory:
    def __init__(self, answers):
        self.answers, self.calls = list(answers), 0

    async def call(self, tool, args):
        self.calls += 1
        a = self.answers.pop(0)
        if isinstance(a, Exception):
            raise a
        return a


@pytest.fixture(autouse=True)
def _quick(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA", tmp_path)
    slept = []

    async def sleep(s):
        slept.append(s)
    monkeypatch.setattr(orders.asyncio, "sleep", sleep)
    return slept


def _go(factory):
    return asyncio.run(orders._go_live(factory, "mark_build_complete", {"order_id": "o1"}, "o1"))


def test_an_outage_of_502s_then_internal_is_waited_out(_quick):
    f = _Factory([WorldError("mark_build_complete", "502 Bad Gateway", True)] * 7
                 + [WorldError("mark_build_complete", "internal error, please try again later")] + [{"ok": 1}])
    assert _go(f) == {"ok": 1} and f.calls == 9
    assert max(_quick) == orders.GO_LIVE_MAX_WAIT_S and _quick[0] == 2.0


def test_already_done_after_a_lost_reply_counts_as_success():
    f = _Factory([WorldError("mark_build_complete", "503", True),
                  WorldError("mark_build_complete", "build already marked complete for this order")])
    assert _go(f) is None and f.calls == 2


def test_a_permanent_error_is_raised_at_once():
    f = _Factory([WorldError("mark_build_complete", "release.endpoints.base_url is required")])
    with pytest.raises(WorldError):
        _go(f)
    assert f.calls == 1


def test_it_gives_up_when_the_retry_window_is_spent(monkeypatch):
    monkeypatch.setattr(orders, "GO_LIVE_RETRY_S", 5.0)
    f = _Factory([WorldError("mark_build_complete", "503", True)] * 10)
    with pytest.raises(WorldError):
        _go(f)
    assert f.calls < 10
