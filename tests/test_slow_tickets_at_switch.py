"""19 Dec: at a change-over the old version was stopped while slow tickets were still running. Halden run 01a27f0e:
the request to the app gave up after 600 s, so 11 slow tickets counted as "not in flight"; the old version was
stopped at 14:02:31, 5 s after TK-118's last call (TK-109 and TK-118 never got their finish recorded). Neither
limit may stop a ticket the app is still working on: the app request waits 30 min, and the drain waits longer."""
import asyncio

from harness import deploy, traffic


def test_the_app_request_and_the_drain_outlast_a_slow_ticket():
    assert traffic.APP_REQUEST_S >= 1800
    assert deploy.DRAIN_MAX_S > traffic.APP_REQUEST_S


def test_the_old_version_is_not_stopped_while_a_ticket_is_in_flight(monkeypatch):
    key = ("p", "1.0.0")
    stopped, clock = [], {"t": 0}
    monkeypatch.setitem(deploy.inflight, key, 1)
    monkeypatch.setattr(deploy, "stop", lambda pid, v, reason="": stopped.append((pid, v)))

    async def fast_sleep(s):
        clock["t"] += s
        if clock["t"] == 700:            # past the old 600 s limit: still working, so still running
            assert stopped == []
        if clock["t"] >= 1200:           # the ticket finishes after 20 minutes
            deploy.inflight[key] = 0
    monkeypatch.setattr(deploy.asyncio, "sleep", fast_sleep)
    asyncio.run(deploy._drain_and_stop("p", "1.0.0"))
    assert stopped == [("p", "1.0.0")] and 1200 <= clock["t"] < 1300
