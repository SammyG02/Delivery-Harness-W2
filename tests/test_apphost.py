import asyncio
from decimal import Decimal

import pytest

from harness.apphost import GuardError, days_between, money
from harness.apphost.testing import make_ctx

SCHEMAS = {
    "get_order": {"type": "object", "properties": {"order_number": {"type": "string"}}},
    "refund": {"type": "object", "properties": {"amount": {"type": "number"}, "idempotency_key": {"type": "string"}}},
    "request_approval": {"type": "object", "properties": {"amount": {"type": "number"},
                                                          "idempotency_key": {"type": "string"}}},
}
MOLD = {"guards": {"money_tools": ["refund"], "amount_arg": "amount", "approval_tool": "request_approval"},
        "policy": {"versions": [
            {"effective_from": None, "params": {"approval_limit": 250, "window_days": 30}},
            {"effective_from": "2026-12-14T14:00:00Z", "params": {"approval_limit": 150}}]}}


def run(c):
    return asyncio.run(c)


def test_money_and_days():
    assert money(120 * 60 / 140 - 8) == Decimal("43.43")
    assert money("51.425") == Decimal("51.43")          # half up, not banker's rounding
    assert days_between("2026-12-01", "2026-12-14T09:00:00Z") == 13
    assert days_between("2026-11-14", "2026-12-14") == 30   # day 30 is inside a 30-day window


def test_policy_versions_follow_case_time(tmp_path):
    before, _ = make_ctx({"kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z"}, {}, SCHEMAS, MOLD, tmp_path)
    after, _ = make_ctx({"kind": "ticket.created", "virtual_now": "2026-12-14T15:00:00Z"}, {}, SCHEMAS, MOLD, tmp_path)
    assert before.policy == {"approval_limit": 250, "window_days": 30}
    assert after.policy == {"approval_limit": 150, "window_days": 30}


def test_guard_blocks_money_above_limit_without_approval(tmp_path):
    ctx, world = make_ctx({"kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z"}, {}, SCHEMAS, MOLD, tmp_path)
    run(ctx.call("refund", {"amount": 250}, key="r:1"))          # exactly at the limit: allowed
    with pytest.raises(GuardError):
        run(ctx.call("refund", {"amount": 250.01}, key="r:2"))
    assert [e["args"]["amount"] for e in world.effects] == [250]


def test_side_effect_needs_key_and_happens_once(tmp_path):
    ctx, world = make_ctx({"kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z"}, {}, SCHEMAS, MOLD, tmp_path)
    with pytest.raises(ValueError):
        run(ctx.call("refund", {"amount": 10}))
    run(ctx.call("refund", {"amount": 10}, key="r:T1"))
    # a re-sent request (new request id, new ctx, same state) must not refund again
    ctx2, _ = make_ctx({"kind": "ticket.created", "request_id": "rq-2", "virtual_now": "2026-12-14T09:00:00Z"}, {},
                       SCHEMAS, MOLD, tmp_path, state=ctx.state, world=world)
    run(ctx2.call("refund", {"amount": 10}, key="r:T1"))
    assert len(world.effects) == 1


def test_approval_flow_allows_exactly_the_approved_amount(tmp_path):
    fixtures = {"request_approval": [{"returns": {"approval_id": "AP-7"}}]}
    ctx, world = make_ctx({"kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z"}, fixtures, SCHEMAS, MOLD,
                          tmp_path)
    aid = run(ctx.request_approval("request_approval", {"amount": 412}, key="T2", amount=412,
                                   context={"ticket": "T2"}))
    assert aid == "AP-7"
    later, _ = make_ctx({"kind": "approval.decided", "virtual_now": "2026-12-14T16:00:00Z",
                         "payload": {"event_id": "e1", "approval_id": "AP-7", "decision": "approved"}},
                        {}, SCHEMAS, MOLD, tmp_path, state=ctx.state, world=world)
    d = later.approval_decision()
    assert d["approved"] and d["found"] and d["context"] == {"ticket": "T2"}
    assert later.policy["approval_limit"] == 250        # policy of when the case was opened, not of now
    with pytest.raises(GuardError):
        run(later.call("refund", {"amount": 500}, key="r:T2"))
    run(later.call("refund", {"amount": 412}, key="r:T2"))
    assert world.effects[-1]["args"]["amount"] == 412


def test_rejected_approval_moves_no_money(tmp_path):
    ctx, world = make_ctx({"kind": "approval.decided", "payload": {"approval_id": "X", "decision": "rejected"}},
                          {}, SCHEMAS, MOLD, tmp_path)
    with pytest.raises(GuardError):
        run(ctx.call("refund", {"amount": 5}, key="r:x"))


def test_no_world_call_without_the_tool_list(tmp_path):
    from harness.world import WorldError
    ctx, world = make_ctx({"kind": "ticket.created"}, {}, SCHEMAS, MOLD, tmp_path)
    world._schemas = None            # the world's tool list could not be loaded
    with pytest.raises(WorldError):
        run(ctx.call("refund", {"amount": 5}, key="r:1"))
    assert world.calls == []
