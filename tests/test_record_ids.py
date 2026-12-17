"""A record's id is readable as "id" and as "<record>_id", whichever the world uses."""
import asyncio

from harness.apphost.shapes import with_both_ids
from harness.apphost.testing import make_ctx


def test_both_names_are_there_and_nothing_else_changes():
    live = {"ticket_id": "T1", "ticket": {"id": "T1", "text": "hi"}}
    assert with_both_ids(live) == {"ticket_id": "T1", "ticket": {"id": "T1", "ticket_id": "T1", "text": "hi"}}
    assert with_both_ids({"order": {"order_id": "O1"}})["order"] == {"order_id": "O1", "id": "O1"}
    both = {"ticket": {"id": "A", "ticket_id": "B"}}
    assert with_both_ids(both) == both and live["ticket"] == {"id": "T1", "text": "hi"}   # input untouched
    for same in (None, [1], "x", {"count": 0, "returns": []}, {"data": {"id": 1}}):
        assert with_both_ids(same) == same


def test_an_app_reads_either_name_through_ctx_call(tmp_path):
    ctx, _ = make_ctx({"kind": "ticket.created"}, {"get_ticket": [{"returns": {"ticket": {"id": "T1"}}}]},
                      {"get_ticket": {"properties": {"ticket_id": {}}}}, {}, tmp_path)
    res = asyncio.run(ctx.call("get_ticket", {"ticket_id": "T1"}))
    assert res["ticket"]["ticket_id"] == res["ticket"]["id"] == "T1"
