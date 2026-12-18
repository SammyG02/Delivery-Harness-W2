"""18 Dec: the small gaps left after the 14-bug sweep. One test per gap; each failed before its fix."""
import pytest
from test_bug_sweep import app, ticket  # noqa: F401 (app is a fixture)

from harness.apphost import change_rules


@pytest.mark.parametrize("text,limit", [
    ("Any refund over $150 now needs approval.", 150),
    ("From today, refunds above $150 require a manager's approval.", 150),
    ("Credits of more than $120 must get approval first.", 120),
    ("Refunds of $150 or more need approval.", 149.99),            # $150 itself needs it too: above 149.99
    ("Refunds over $150 no longer need approval.", None),
    ("Any refund over $150 is fine, as always.", None),            # no approval said: no limit
    ("Refunds over $150 need approval and the label fee goes up to $10.", 150)])
def test_a_limit_said_without_the_words_approval_limit(text, limit):
    assert change_rules.stated_approval_limit(text) == limit


def test_an_approval_looked_up_before_the_tool_list_is_loaded_keeps_its_amount(app, monkeypatch):
    monkeypatch.setattr(app, "_schemas", {})                        # the tool list is not loaded yet
    d = ticket()
    app._capture_approval("teamchat_request_approval", {"amount": 41200}, {"approval_id": "ap_2"}, d)
    app._capture_approval("teamchat_get_approval", {"approval_id": "ap_2"}, {"approval_id": "ap_2", "status": "approved"}, d)
    assert app._find_approval_ctx({"approval_id": "ap_2", "status": "approved"})["amount"] == 41200


def test_an_amount_written_with_a_dollar_sign_is_still_an_amount(app):
    assert app._amount({"amount": "$412.00"}) == 412.0
    assert app._amount({"amount": "1,200"}) == 1200.0
    a = {"order_id": "HO-1", "line_id": "L1", "amount": "$172.00"}
    assert "REFUSED" in app.second_payment("payments_refund", a, [{"tool": "payments_refund", "args": a}])
    assert app._amount({"amount": "a lot"}) is None


def test_customer_text_in_other_fields_and_lists_is_marked(app):
    out = app.mark_customer_text('{"note": "hi", "replies": ["first", "sec\\"ond"], "comment": "c", "status": "open"}')
    assert out.count("<customer_message>") == 4 and out.count("</customer_message>") == 4
    assert '"status": "open"' in out
    cut = app.mark_customer_text('{"replies": ["first", "a long rep')     # cut off inside the list
    assert cut.count("<customer_message>") == 2 and cut.count("</customer_message>") == 2


def test_a_utc_stamp_does_not_hide_the_clients_clock(app):
    looked = [{"tool": "payments_get_order", "result": {"order": {"created_at": "2026-11-01T10:00:00Z",
                                                                  "delivered_on": "2026-11-14"}}},
              {"tool": "helpdesk_get_ticket", "result": {"ticket": {"id": "T", "created_at": "2026-12-14T20:30:00-05:00"}}}]
    fact = next(f for f in app.case_facts(looked, "2026-12-15T01:30:00Z") if "is day" in f)
    assert "is day 30 " in fact
