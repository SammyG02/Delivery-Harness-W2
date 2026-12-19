"""19 Dec, Larkspur try 2: 199 of 304 deliveries were answered in time. The harness always waited 45 s from
arrival before answering "deferred", but on the relay deliveries often arrived late (28 s, 25 s, 20 s left) and
replies took up to 22 s to be accepted, so those answers were late by design. The answer budget must come from
the delivery's own deadline, with room for the reply trip."""
import time

from harness import relay, traffic


def test_budget_comes_from_the_deliverys_own_deadline(monkeypatch):
    monkeypatch.setattr(traffic, "deadline_s", lambda pid: 45.0)
    now = time.time()
    traffic.note_deadline("R-1", now + 28.0)            # arrived with 28 s left
    b = traffic.answer_budget("p", "R-1")
    assert b <= 28.0 - traffic.REPLY_MARGIN_S + 0.5
    assert traffic.answer_budget("p", "R-2") == 45.0     # no deadline known: the usual budget
    traffic.note_deadline("R-3", now + 5.0)              # nearly out of time: still a short try, never negative
    assert traffic.answer_budget("p", "R-3") == traffic.MIN_BUDGET_S


def test_the_relay_passes_each_deliverys_deadline(monkeypatch):
    seen = {}
    monkeypatch.setattr(traffic, "note_deadline", lambda rid, at: seen.update({rid: at}))
    item = {"kind": "call", "tool": "deliver", "deadline_ms": 1797674049558,
            "args": {"product_id": "p", "request_id": "LR-9", "kind": "ticket.created", "payload": {}}}
    relay.note_item_deadline(item)
    assert abs(seen["LR-9"] - 1797674049.558) < 0.001
