"""Replay every recorded money call of Larkspur runs through the generic runtime's money guards.

Run: .venv/bin/python -m tools.replay_larkspur_money

For each run it reads `deliveries/world-calls/<product>.jsonl` in order, keeps each order's first payments read and
the customer's ticket text, and asks the guards added after tries 5 and 6 (harness/runtime/agent_app.py:
injected, over_paid, approval_over_paid, same_amount_twice) whether each refund, credit and approval request would
have been allowed. It prints the calls the guards would stop. The per-order lock is covered by its own tests
(tests/test_try5_run_fixes.py): these records do not say which ticket made each call.
"""
from __future__ import annotations

import collections
import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
RUNS = {"try 5 (01a29022, score 61)": "larkspur-pantry-01a29022-59d",
        "try 6 (01a290ae, score 70)": "larkspur-pantry-01a290ae-c2f",
        "try 7 (01a290f1, score 96)": "larkspur-pantry-01a290f1-b53"}
MONEY = ["payments_refund", "payments_issue_credit"]
APPROVAL = "teamchat_request_approval"


def main() -> int:
    version = ROOT / "var" / "products" / "larkspur-pantry-01a290ae-c2f" / "versions" / "1.0.0"
    os.environ.setdefault("HARNESS_NO_DOTENV", "1")
    os.environ.setdefault("APP_STATE_DIR", tempfile.mkdtemp())
    if not os.environ.get("APP_DIR"):
        if not (version / "mold" / "mold.yaml").exists():
            print("needs a Larkspur app version under var/products (set APP_DIR to one)")
            return 1
        os.environ["APP_DIR"] = str(version)
    from harness.runtime import agent_app as a
    a.GUARDS = {"money_tools": MONEY, "approval_tool": APPROVAL}
    for label, product in RUNS.items():
        path = ROOT / "deliveries" / "world-calls" / f"{product}.jsonl"
        if not path.exists():
            continue
        texts: dict[str, list[str]] = {}
        pays: dict[str, dict] = {}
        done: dict[str, list[dict]] = collections.defaultdict(list)
        stopped, calls = [], 0
        for line in path.read_text().splitlines():
            d = json.loads(line)
            tool, args, res = d.get("tool"), d.get("args") or {}, d.get("result")
            if d.get("error"):
                continue
            if tool == "helpdesk_get_ticket" and isinstance(res, dict):
                texts[(res.get("ticket") or {}).get("order_id")] = a.customer_texts([res])
            if tool == "payments_get" and isinstance(res, dict) and res.get("order_id"):
                pays.setdefault(res["order_id"], res)
            if tool in MONEY or tool == APPROVAL:
                calls += 1
                oid = str(args.get("order_id") or "")
                seen = {oid: pays[oid]} if oid in pays else {}
                why = a.injected(tool, texts.get(oid, []), False) or a.over_paid(tool, args, seen, done[oid]) or \
                    a.approval_over_paid(tool, args, seen) or a.same_amount_twice(tool, args, done[oid])
                if why:
                    stopped.append(f"  {oid} {tool} {args.get('amount')}: {why[18:110]}")
                elif tool in MONEY:
                    done[oid].append({"tool": tool, "args": args})
        print(f"{label}: {calls} money and approval calls, {len(stopped)} would be stopped")
        print("\n".join(stopped))
    return 0


if __name__ == "__main__":
    sys.exit(main())
