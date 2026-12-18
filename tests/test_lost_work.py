"""18 Dec: deliveries or changes that could be lost. One test per bug; each failed before its fix."""
from harness import hooks


def test_two_different_updates_on_one_ticket_are_two_events():
    a = hooks.event_id("ticket.updated", {"ticket_id": "TK-1", "message": "It arrived broken"})
    b = hooks.event_id("ticket.updated", {"ticket_id": "TK-1", "message": "Here is a photo"})
    again = hooks.event_id("ticket.updated", {"message": "It arrived broken", "ticket_id": "TK-1"})
    assert a != b and a == again                                 # a retry of the same update is still one event
    assert hooks.event_id("approval.decided", {"approval_id": "ap-7", "decision": "approved"}) == "approval.decided:ap-7"
    assert hooks.event_id("ticket.created", {"ticket_id": "TK-1", "subject": "x"}) == "ticket.created:TK-1"
    assert hooks.event_id("signoff.decided", {"signoff_id": "S-1"}) == "signoff.decided:S-1"
