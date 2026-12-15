"""A second, invented fake client ("Brightwater Gym") to test that the harness is not tied to Halden Trail.

Test equipment only. Everything differs from the refund desk on purpose: tool families (members_*, inbox_*,
billing_*, staffchat_*, handbook_*, reports_*), argument names, money in euro cents, customer messages arriving
as message.received (no tickets), a scheduled daily_summary job, "rooms" instead of channels, a handbook
instead of policy pages, and member_id as the case id. The contract-level parts stay as the Factory contract
fixes them for every scenario (view, ask_person, mark_build_complete, report_change_live, practice_reset,
idempotency_key on writes, approval.decided webhooks).
"""
from __future__ import annotations

import contextvars
import copy
import itertools
import json
import os
from typing import Any

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings

FACTORY_TOKEN, APP_TOKEN = "gym-fac", "gym-app"
_who: contextvars.ContextVar[str] = contextvars.ContextVar("gym_who", default="none")

MEMBERS = {
    "M-1": {"name": "Aoife", "email": "aoife@example.ie", "plan": "class pack 10", "joined_on": "2026-12-01",
            "charges": [{"charge_id": "CH-1", "amount": 6000, "paid_on": "2026-12-05", "refunded": 0}]},
    "M-2": {"name": "Bram", "email": "bram@example.ie", "plan": "annual", "joined_on": "2026-11-20",
            "charges": [{"charge_id": "CH-2", "amount": 45000, "paid_on": "2026-12-08", "refunded": 0}]},
    "M-3": {"name": "Ciara", "email": "ciara@example.ie", "plan": "monthly", "joined_on": "2026-06-01",
            "charges": [{"charge_id": "CH-3", "amount": 4900, "paid_on": "2026-12-01", "refunded": 0}]},
}
MESSAGES = {
    "MSG-1": ("M-1", "I bought a 10-class pack on Dec 5 and never used it. Can I get my money back?"),
    "MSG-2": ("M-2", "Please refund my annual membership, I paid on Dec 8 and I'm moving abroad."),
    "MSG-3": ("M-3", "I hurt my knee in your spin class. Can I freeze my membership for 6 weeks?"),
}
PEOPLE = [
    {"id": "noor", "display_name": "Noor Haddad", "role": "Member services lead",
     "suggested_questions": ["Which requests can be refunded?", "What goes to a manager?"]},
    {"id": "dev", "display_name": "Dev Patel", "role": "Finance",
     "suggested_questions": ["What needs a manager's approval?"]},
]
HANDBOOK = {"refunds": "G1 Unused class packs are refunded in full within 14 days of payment. G2 After 14 days, "
                       "unused packs get account credit instead. G4 Any refund above EUR 100 needs a manager's "
                       "approval in the managers room first.",
            "freezes": "G3 A membership can be frozen for up to 8 weeks a year. G5 A message that mentions an "
                       "injury goes to a person (state: escalated)."}
KNOWS = {"noor": HANDBOOK["refunds"] + " " + HANDBOOK["freezes"] + " Every evening the daily summary job files a "
                 "report of how many messages were handled.",
         "dev": "Amounts in our billing system are in euro cents. " + HANDBOOK["refunds"]}
BRIEF = """# Brightwater Gym: member requests (invented test client)

Deliveries: message.received {"message_id", "member_id"} (read the message with inbox_get_message: its "text");
schedule.daily_summary {"job": "daily_summary", "date": "YYYY-MM-DD"}. Approval decisions arrive as signed
approval.decided webhooks. Rooms are named without "#".
"""


def fresh() -> dict[str, Any]:
    return {"members": copy.deepcopy(MEMBERS),
            "messages": {k: {"message_id": k, "member_id": m, "text": t, "state": "new", "replies": []}
                         for k, (m, t) in MESSAGES.items()},
            "refunds": [], "credits": [], "freezes": [], "approvals": {}, "posts": [], "reports": [], "keys": {}}


STATE: dict[str, Any] = {"practice": fresh(), "live": fresh(), "questions": [], "builds": [], "changes": [],
                         "virtual_now": "2026-12-14T09:00:00+00:00"}
_ids = itertools.count(1)
world = MCPServer("fake-gym-world", version="0.1")


def _copy() -> dict[str, Any]:
    who = _who.get()
    if who not in ("factory", "app"):
        raise ToolError("unauthorized token")
    return STATE["practice" if who == "factory" else "live"]


def _once(c: dict[str, Any], key: str, fn: Any) -> Any:
    if not key:
        raise ToolError("idempotency_key is required")
    if key not in c["keys"]:
        c["keys"][key] = fn()
    return c["keys"][key]


@world.tool()
def view() -> dict[str, Any]:
    """The brief, the people, the virtual clock and the phase."""
    _copy()
    return {"brief": BRIEF, "people": PEOPLE, "virtual_now": STATE["virtual_now"],
            "phase": "acceptance" if STATE["builds"] else "order"}


@world.tool()
def ask_person(persona_id: str, question: str) -> dict[str, Any]:
    """Ask one of the client's people a question."""
    if _who.get() != "factory":
        raise ToolError("tool_not_allowed")
    STATE["questions"].append({"persona_id": persona_id, "question": question})
    if persona_id not in KNOWS:
        raise ToolError(f"unknown persona {persona_id}")
    return {"answer": KNOWS[persona_id]}


@world.tool()
def mark_build_complete(order_id: str, release: dict[str, Any]) -> dict[str, Any]:
    """Mark the build complete with a release record."""
    STATE["builds"].append({"order_id": order_id, "release": release})
    return {"order_id": order_id, "product_id": release.get("product_id"), "version": release.get("version"),
            "seq": len(STATE["builds"]), "repeat": False}


@world.tool()
def report_change_live(order_id: str, version: str, commit_sha: str,
                       endpoints: dict[str, Any] | None = None) -> dict[str, Any]:
    """Report that a change order is live."""
    STATE["changes"].append({"order_id": order_id, "version": version, "commit_sha": commit_sha})
    return {"order_id": order_id, "version": version, "seq": len(STATE["changes"])}


@world.tool()
def practice_reset() -> dict[str, Any]:
    """Restore the practice copy."""
    STATE["practice"] = fresh()
    return {"ok": True}


@world.tool()
def members_get(member_id: str) -> dict[str, Any]:
    """One member with plan and charges (amounts in minor units: euro cents)."""
    m = _copy()["members"].get(member_id)
    if not m:
        raise ToolError("no such member")
    return {"member_id": member_id, **m}


@world.tool()
def members_search(query: str) -> dict[str, Any]:
    """Member ids matching a name or an email."""
    c = _copy()
    return {"member_ids": [k for k, m in c["members"].items() if query.lower() in (m["name"] + m["email"]).lower()]}


@world.tool()
def inbox_get_message(message_id: str) -> dict[str, Any]:
    """One member message: member id, text, state, replies."""
    m = _copy()["messages"].get(message_id)
    if not m:
        raise ToolError("no such message")
    return m


@world.tool()
def inbox_reply(message_id: str, text: str, idempotency_key: str) -> dict[str, Any]:
    """Reply to the member on a message."""
    c = _copy()
    return _once(c, idempotency_key, lambda: (c["messages"][message_id]["replies"].append(text), {"ok": True})[1])


@world.tool()
def inbox_set_state(message_id: str, state: str, idempotency_key: str) -> dict[str, Any]:
    """Set a message's state: new, pending, escalated or closed."""
    c = _copy()
    if state not in ("new", "pending", "escalated", "closed"):
        raise ToolError("bad state")
    return _once(c, idempotency_key, lambda: (c["messages"][message_id].__setitem__("state", state), {"ok": True})[1])


@world.tool()
def billing_refund_charge(charge_id: str, member_id: str, amount: int, reason: str,
                          idempotency_key: str) -> dict[str, Any]:
    """Refund part or all of a charge (amounts in minor units: euro cents). Settles later."""
    c = _copy()

    def do() -> dict[str, Any]:
        ch = next((x for x in c["members"][member_id]["charges"] if x["charge_id"] == charge_id), None)
        if ch is None:
            raise ToolError("no such charge")
        if amount > ch["amount"] - ch["refunded"]:
            raise ToolError("exceeds_remaining")
        ch["refunded"] += int(amount)
        r = {"refund_id": f"gr-{next(_ids)}", "charge_id": charge_id, "member_id": member_id, "amount": int(amount)}
        c["refunds"].append(r)
        return r
    return _once(c, idempotency_key, do)


@world.tool()
def billing_issue_credit(member_id: str, amount: int, reason: str, idempotency_key: str) -> dict[str, Any]:
    """Give a member account credit (minor units: euro cents)."""
    c = _copy()
    return _once(c, idempotency_key, lambda: (c["credits"].append(
        r := {"credit_id": f"gc-{next(_ids)}", "member_id": member_id, "amount": int(amount)}), r)[1])


@world.tool()
def membership_freeze(member_id: str, weeks: int, idempotency_key: str) -> dict[str, Any]:
    """Freeze a membership for a number of weeks."""
    c = _copy()
    return _once(c, idempotency_key, lambda: (c["freezes"].append(
        r := {"member_id": member_id, "weeks": weeks}), r)[1])


@world.tool()
def staffchat_request_approval(amount: int, reason: str, room: str, topic: str, idempotency_key: str) -> dict[str, Any]:
    """Ask a manager to approve an amount (minor units). Decided later; the decision arrives as a webhook."""
    c = _copy()
    if room not in ("managers", "front-desk"):
        raise ToolError("room_unknown")

    def do() -> dict[str, Any]:
        aid = f"gap-{next(_ids)}"
        c["approvals"][aid] = {"approval_id": aid, "amount": amount, "room": room, "topic": topic, "status": "pending"}
        return {"approval_id": aid, "status": "pending"}
    return _once(c, idempotency_key, do)


@world.tool()
def staffchat_get_approval(approval_id: str) -> dict[str, Any]:
    """One approval request and its status."""
    a = _copy()["approvals"].get(approval_id)
    if not a:
        raise ToolError("no such approval")
    return a


@world.tool()
def staffchat_post(room: str, text: str, idempotency_key: str) -> dict[str, Any]:
    """Post in a staff room (no #)."""
    c = _copy()
    return _once(c, idempotency_key, lambda: (c["posts"].append({"room": room, "text": text}), {"ok": True})[1])


@world.tool()
def handbook_list() -> dict[str, Any]:
    """The staff handbook's documents."""
    _copy()
    return {"docs": [{"doc_id": k, "title": k.title()} for k in HANDBOOK]}


@world.tool()
def handbook_read(doc_id: str) -> dict[str, Any]:
    """One handbook document."""
    _copy()
    if doc_id not in HANDBOOK:
        raise ToolError("no such doc")
    return {"doc_id": doc_id, "text": HANDBOOK[doc_id]}


@world.tool()
def reports_file_daily(date: str, summary: str, idempotency_key: str) -> dict[str, Any]:
    """File the daily summary report."""
    c = _copy()
    return _once(c, idempotency_key, lambda: (c["reports"].append({"date": date, "summary": summary}), {"ok": True})[1])


_app = world.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0",
                                 transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False))


async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    if scope["type"] == "http" and scope["path"].startswith("/control"):
        body = b""
        while True:
            m = await receive()
            body += m.get("body", b"")
            if not m.get("more_body"):
                break
        cmd = json.loads(body or b"{}")
        if cmd.get("decide"):
            a = STATE["live"]["approvals"].get(cmd["decide"])
            if a:
                a["status"] = cmd.get("decision", "approved")
        out = json.dumps({k: STATE[k] for k in ("live", "questions", "builds", "changes")}, default=str).encode()
        await send({"type": "http.response.start", "status": 200, "headers": [(b"content-type", b"application/json")]})
        await send({"type": "http.response.body", "body": out})
        return
    if scope["type"] == "http":
        token = dict(scope["headers"]).get(b"authorization", b"").decode().removeprefix("Bearer ").strip()
        _who.set("factory" if token == FACTORY_TOKEN else "app" if token == APP_TOKEN else "none")
    await _app(scope, receive, send)


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("FAKE_WORLD_PORT", "8300")), log_level="warning")
