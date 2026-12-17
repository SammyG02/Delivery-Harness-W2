"""Replay the real Halden tickets of 16 Dec through today's safety checks. No model calls, no world calls, $0.

    .venv/bin/python -m tools.replay_halden [--all]

bench/halden_real.json holds what the live app did on each ticket in three graded runs, and the grader's verdict.
Each recorded action goes through harness.runtime.agent_app.refuse(), the function that runs live, and must meet
two demands:
- an action from a ticket graded fully correct is never refused (a check may ask one question first);
- money moves that cost points are stopped or questioned.
It says what the checks would have done, not what the model would have done next. Exit code 1 if a correct action
is refused.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
BENCH = ROOT / "bench" / "halden_real.json"
CHANGE_AT = "2026-12-14T20:00:00Z"
CHANGE = "the approval limit drops to $150"
MOLD = """
client: Halden Trail
money: {unit: cents}
guards: {money_tools: [payments_refund, payments_credit, payments_exchange, payments_replacement, payments_label],
  approval_limit: 250, approval_tool: teamchat_request_approval, amount_arg: amount}
rules:
- {id: R1, text: "Return window. Unused items returned within 30 days of delivery get a full refund."}
- {id: R3, text: "Defects. Offer a replacement first; if it is out of stock or declined, refund the item in full."}
- {id: R5, text: "Shipping. When the return is our error the label is free. Otherwise an $8 label fee is deducted once per return."}
- {id: R7, text: "Incomplete returns. An item returned without parts it was sold with gets a 15% deduction."}
"""


# Graded correct although it paid before asking: $172 is above the new $150 limit, so stopping it and asking first is
# what the rules want (attempt 2 did that on the same ticket and was graded correct too).
KNOWN = {("TK-120", "attempt-1")}


def load_runtime() -> Any:
    """The live runtime, with Halden's rules and the change order's notice in a throwaway folder."""
    tmp = Path(tempfile.mkdtemp(prefix="replay-"))
    (tmp / "mold").mkdir()
    (tmp / "mold" / "mold.yaml").write_text(MOLD)
    (tmp / "change-notices.json").write_text(json.dumps([{"order_id": "c1", "virtual_now": CHANGE_AT, "text": CHANGE}]))
    os.environ.update(APP_DIR=str(tmp), APP_STATE_DIR=str(tmp), HARNESS_NO_DOTENV="1",
                      HARNESS_RECORDS=str(tmp), HARNESS_DATA=str(tmp))
    from harness.runtime import agent_app
    return agent_app


def replay_ticket(app: Any, ticket: dict[str, Any], calls: list[dict[str, Any]]) -> list[tuple[str, dict, str]]:
    """(verdict, call, message) for each recorded action: pass, ask (one question first) or stop."""
    info, order = ticket.get("ticket") or {}, ticket.get("order")
    when = datetime.fromisoformat(info["created_at"]).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ") \
        if info.get("created_at") else ""
    full = app.order_amounts([{"order": order}]) if order else {}
    tried: set = set()
    effects: list[dict[str, Any]] = []
    asked: set[str] = set()
    approval: dict[str, Any] | None = None
    out = []
    for c in calls:
        tool, args = c["tool"], c["args"]
        if tool == "teamchat_request_approval":
            payload, kind, ctx = {"ticket_id": info.get("id")}, "ticket.created", None
        elif approval and app._pays(tool, args):   # paid after asking: the approval came back (all were approved)
            payload, kind, ctx = {"decision": "approved"}, "approval.decided", approval
        else:
            payload, kind, ctx = {"ticket_id": info.get("id")}, "ticket.created", None
        msg = app.refuse(tool, args, kind=kind, payload=payload, approval_ctx=ctx, when=when,
                         tickets={info["id"]} if info.get("id") else set(),
                         orders={order["id"]} if order else set(), tried=tried, customer=info.get("customer"),
                         built_done=[], effects=effects, full=full, fees=app.rule_fees(), asked=asked,
                         days=[app._days_between(order["delivered_on"], when)] if order and when else [])
        out.append(("pass" if not msg else "ask" if msg.startswith("CHECK FIRST") else "stop", c, msg or ""))
        tried.add((str(args.get("order_id")), str(args.get("line_id")), tool))
        if msg and not msg.startswith("CHECK FIRST"):
            continue
        effects.append({"tool": tool, "args": args})
        if tool == "teamchat_request_approval":
            approval = {"amount": args.get("amount"), "args": args, "payload": payload}
    return out


def run() -> tuple[list[str], list[str], list[str]]:
    """(correct actions refused, mistakes caught, wrong tickets no check speaks to)"""
    app = load_runtime()
    app._schemas = {t: {"properties": {"idempotency_key": {}}} for t in
                    ("payments_refund", "payments_credit", "payments_label", "payments_exchange",
                     "payments_replacement", "helpdesk_reply", "helpdesk_set_status", "teamchat_request_approval")}
    broken, caught, silent = [], [], []
    for tk, t in json.loads(BENCH.read_text())["tickets"].items():
        for name, a in t["attempts"].items():
            res = replay_ticket(app, t, a["calls"])
            hits = [f"{tk} {name}: {v} {c['tool']} {c['args'].get('amount', '')}: {m[:110]}" for v, c, m in res
                    if v != "pass"]
            if not a["misses"] and (tk, name) in KNOWN:
                continue
            if not a["misses"]:
                broken += [h for h, (v, _, _) in zip(hits, [r for r in res if r[0] != "pass"]) if v == "stop"]
            elif hits:
                caught.append(hits[0])
            else:
                silent.append(f"{tk} {name}: {', '.join(a['misses'])} ({len(a['calls'])} actions)")
    return broken, caught, silent


def main() -> int:
    broken, caught, silent = run()
    print(f"correct actions refused (must be 0): {len(broken)}", *broken, sep="\n  ")
    print(f"mistakes caught by the checks: {len(caught)}", *caught, sep="\n  ")
    print(f"wrong tickets the checks do not speak to: {len(silent)}", *(silent if "--all" in sys.argv else []), sep="\n  ")
    return 1 if broken else 0


if __name__ == "__main__":
    raise SystemExit(main())
