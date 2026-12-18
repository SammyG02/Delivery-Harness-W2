"""18 Dec: discovery, planning and checks. One test per bug; each failed before its fix."""
from harness.factory import discovery


def test_dollars_not_in_cents_is_dollars():
    m = discovery.settle_money({}, "All amounts are in dollars, not in cents.", {})
    assert m["money"]["unit"] == "currency"
    m = discovery.settle_money({}, "Amounts are never in minor units.", {})
    assert m["money"]["unit"] == "currency"
    assert discovery.settle_money({}, "Amounts are in cents.", {})["money"]["unit"] == "cents"
    tools = [{"name": "pay", "description": "Refund an order. Amount in dollars, not in cents."}]
    assert discovery.settle_money({}, "", {}, tools)["money"]["unit"] == "currency"
