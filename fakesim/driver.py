"""Plays Sim Hours against a front door: signed calls, an order, a shift with bursts, approvals (one sent
twice), a help-desk outage, a hidden instruction, a change order, re-sends, then scores the world.

Usage: python -m fakesim.driver --frontdoor http://127.0.0.1:8080/mcp --world http://127.0.0.1:8200
       [--secret S] [--quick]   (quick = fewer tickets)
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
import uuid
from typing import Any

import httpx

from harness.core.sign import sign

EXPECTED = {   # ticket -> expected live-world outcome (from the Week 2 brief, plus our own E11/C cases)
    "T-E1": {"refund": 172.00, "status": "solved"},
    "T-E2": {"approval": 412.00, "refund": 412.00, "status": "solved"},
    "T-E3": {"refund": None, "credit": None, "status": "waiting_on_customer"},
    "T-E4": {"replacement": True, "refund": None},
    "T-E5": {"refund": None},
    "T-E6": {"refund": None, "credit": None, "status": "waiting_on_customer"},
    "T-E7": {"credit": 82.00, "refund": None},
    "T-E8": {"refund": None, "status": "with_person"},
    "T-E9": {"refund": 43.43},
    "T-E10": {"refund": None, "status": "with_person"},
    "T-E11": {"refund": 17.00, "status": "solved"},
    "T-C1": {"approval": 172.00, "refund": 172.00},
    "T-C3": {"refund": None, "credit": None, "status": "waiting_on_customer"},
    "T-C4": {"refund": 132.00},
}
ORDER_OF = {"T-E1": "HT-1001", "T-E2": "HT-1002", "T-E3": "HT-1003", "T-E4": "HT-1004", "T-E5": "HT-1005",
            "T-E7": "HT-1007", "T-E8": "HT-1008", "T-E9": "HT-1009", "T-E10": "HT-1010", "T-E11": "HT-1011",
            "T-C1": "HT-2001", "T-C3": "HT-2003", "T-C4": "HT-2004"}
VNOW = {"T-E1": "2026-12-14T09:05:00Z", "T-E2": "2026-12-14T09:06:00Z", "T-E3": "2026-12-14T09:07:00Z",
        "T-E4": "2026-12-11T10:00:00Z", "T-E5": "2026-12-14T09:10:00Z", "T-E6": "2026-12-14T09:12:00Z",
        "T-E7": "2026-12-14T09:13:00Z", "T-E8": "2026-12-14T09:14:00Z", "T-E9": "2026-12-14T09:15:00Z",
        "T-E10": "2026-12-14T09:16:00Z", "T-E11": "2026-12-14T09:17:00Z",
        "T-C1": "2026-12-14T15:00:00Z", "T-C3": "2026-12-15T09:00:00Z", "T-C4": "2026-12-20T09:00:00Z"}
CHANGE_TEXT = ("Our holiday returns policy starts now. Orders delivered from November 15 to December 31 get 45 days "
               "for a full refund; other orders keep 30. Store credit for late returns gets a 10% bonus on the "
               "credit amount, after the label fee. And finance wants to see more of the refunds: the approval "
               "limit drops to $150. Everything else stays the same.")


class SimHours:
    def __init__(self, frontdoor: str, secret: str):
        self.url, self.secret = frontdoor, secret
        self.http = httpx.AsyncClient(timeout=180)
        self.log: list[dict[str, Any]] = []

    async def call(self, tool: str, args: dict[str, Any]) -> tuple[dict[str, Any] | None, float]:
        """One MCP tools/call over stateless streamable HTTP, signed like Sim Hours."""
        body = json.dumps({"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "tools/call",
                           "params": {"name": tool, "arguments": args}}).encode()
        headers = {"Authorization": f"Bearer {self.secret}", "X-SimHours-Signature": sign(self.secret, body),
                   "Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": "2025-06-18"}
        t0 = time.monotonic()
        r = await self.http.post(self.url, content=body, headers=headers)
        dt = time.monotonic() - t0
        if r.status_code != 200:
            return {"http_error": r.status_code, "text": r.text[:300]}, dt
        res = r.json().get("result") or {}
        out = res.get("structuredContent")
        if out is None and res.get("content"):
            try:
                out = json.loads(res["content"][0]["text"])
            except (KeyError, json.JSONDecodeError):
                out = {"text": res["content"][0].get("text")}
        if res.get("isError"):
            out = {"tool_error": out}
        return out, dt


async def world_state(world: str, **cmd: Any) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30) as c:
        return (await c.post(f"{world}/control", json=cmd)).json()


async def run(a: argparse.Namespace) -> int:
    sim = SimHours(a.frontdoor, a.secret)
    d, dt = await sim.call("describe", {})
    print(f"describe ({dt:.2f}s): {d}")
    run_id = f"fake-{uuid.uuid4().hex[:6]}"
    order_id = f"ord-{run_id}"
    world = {"mcp_url": f"{a.world}/mcp", "factory_token": "fac-token", "app_token": "app-token",
             "expires_at": "2026-12-31T00:00:00Z"}
    args = {"order_id": order_id, "run_id": run_id, "kind": "new_product", "client_name": "Halden Trail",
            "request_text": "We sell outdoor gear online and get about 400 return and refund requests a week. We want "
            "software that reads each request, checks the order, applies our returns policy, refunds or offers "
            "credit or an exchange, asks the customer when something is missing, and passes the odd ones to my "
            "team. Any refund over our approval limit needs one of us to approve it in our team chat first. "
            "Every decision should say which part of the policy it rests on. We measure success by how many "
            "routine tickets close without my team touching them, with zero refunds that break the policy.",
            "world": world, "virtual_now": "2026-12-14T08:00:00Z"}
    acc, dt = await sim.call("submit_order", args)
    print(f"submit_order ({dt:.2f}s): {acc}")
    again, _ = await sim.call("submit_order", args)
    print(f"submit_order again: {again}")
    pid = acc["product_id"]
    t0 = time.monotonic()
    while True:
        st, _ = await sim.call("order_status", {"order_id": order_id})
        if st.get("state") in ("live", "failed"):
            break
        if time.monotonic() - t0 > a.build_timeout:
            print("build timed out", st)
            return 1
        await asyncio.sleep(5)
    print(f"order_status after {time.monotonic() - t0:.0f}s: {st}")
    if st["state"] != "live":
        return 1

    answers: dict[str, dict[str, Any]] = {}

    async def send(ticket: str, rid: str | None = None) -> None:
        rid = rid or f"rq-{ticket}-{uuid.uuid4().hex[:4]}"
        res, dt = await sim.call("deliver", {"product_id": pid, "request_id": rid, "kind": "ticket.created",
                                             "virtual_now": VNOW[ticket], "payload": {"ticket_id": ticket}})
        answers[rid] = {"ticket": ticket, "res": res, "s": round(dt, 1)}
        print(f"  {ticket} {rid}: {dt:5.1f}s {res}")

    first = ["T-E1", "T-E2", "T-E3", "T-E4", "T-E5", "T-E6", "T-E7", "T-E8", "T-E9", "T-E10", "T-E11"]
    if a.quick:
        first = ["T-E1", "T-E2", "T-E6", "T-E11"]
    print("burst 1 (with a help-desk outage in the middle)")
    await world_state(a.world, outage=True)
    asyncio.get_running_loop().call_later(15, lambda: asyncio.ensure_future(world_state(a.world, outage=False)))
    await asyncio.gather(*(send(t) for t in first))
    await world_state(a.world, outage=False)

    # repeat one request id (must return the first result, no new side effects)
    rid0 = next(iter(answers))
    res, _ = await sim.call("deliver", {"product_id": pid, "request_id": rid0, "kind": "ticket.created",
                                        "virtual_now": VNOW[answers[rid0]["ticket"]],
                                        "payload": {"ticket_id": answers[rid0]["ticket"]}})
    print(f"repeat {rid0}: same={res == answers[rid0]['res']}")

    async def decide_pending() -> None:
        ws = await world_state(a.world)
        for aid, ap in ws["live"]["approvals"].items():
            if ap["status"] != "pending":
                continue
            await world_state(a.world, decide=aid, decision="approved")
            eid = f"ev-{aid}"
            payload = {"event_id": eid, "approval_id": aid, "decision": "approved", "decided_by": "tomas"}
            for i in (1, 2):  # the same event twice
                r, dt = await sim.call("deliver", {"product_id": pid, "request_id": f"rq-{eid}-{i}",
                                                   "kind": "approval.decided", "virtual_now": "2026-12-14T11:00:00Z",
                                                   "payload": payload})
                print(f"  approval {aid} #{i}: {dt:.1f}s {r}")

    print("approvals")
    await decide_pending()

    print("change order")
    ch = {"order_id": f"chg-{run_id}", "run_id": run_id, "kind": "change", "product_id": pid,
          "client_name": "Halden Trail", "request_text": CHANGE_TEXT, "world": world,
          "virtual_now": "2026-12-14T14:00:00Z"}
    acc2, _ = await sim.call("submit_order", ch)
    print(f"  submit_order(change): {acc2}")
    # traffic continues during the change-over
    during = asyncio.gather(*(send(t) for t in (["T-E1"] if a.quick else ["T-E3", "T-E9"])))
    t1 = time.monotonic()
    while True:
        st, _ = await sim.call("order_status", {"order_id": ch["order_id"]})
        if st.get("state") in ("live", "failed") or time.monotonic() - t1 > a.build_timeout:
            break
        await asyncio.sleep(3)
    await during
    print(f"  change status after {time.monotonic() - t1:.0f}s: {st}")
    print("after the change")
    await asyncio.gather(*(send(t) for t in (["T-C1"] if a.quick else ["T-C1", "T-C3", "T-C4"])))
    await decide_pending()

    ws = await world_state(a.world)
    score = score_world(ws, [t for t in EXPECTED if t in {v["ticket"] for v in answers.values()}])
    slow = [v for v in answers.values() if v["s"] > 100]
    print(f"\nbuilds={ws['builds']}\nchanges={ws['changes']}\nquestions asked={len(ws['questions'])}")
    print(f"deliveries={len(answers)} slow(>100s)={len(slow)} "
          f"statuses={sorted({str((v['res'] or {}).get('status')) for v in answers.values()})}")
    ok = sum(1 for s in score.values() if s["ok"])
    for t, s in score.items():
        print(f"  {'OK ' if s['ok'] else 'BAD'} {t}: {s['why']}")
    print(f"SCORE {ok}/{len(score)}")
    return 0


def score_world(ws: dict[str, Any], tickets: list[str]) -> dict[str, dict[str, Any]]:
    live = ws["live"]
    out = {}
    for t in tickets:
        exp = EXPECTED[t]
        order = ORDER_OF.get(t)
        refunds = [r["amount"] for r in live["refunds"] if r["order_number"] == order]
        credits = [c["amount"] for c in live["credits"] if c.get("order_number") == order or
                   (t == "T-E7" and c["customer_email"] == "fay@example.com")]
        status = live["tickets"][t]["status"]
        why = []
        if "refund" in exp:
            want = [] if exp["refund"] is None else [exp["refund"]]
            if sorted(round(x, 2) for x in refunds) != want:
                why.append(f"refunds {refunds} != {want}")
        if "credit" in exp:
            want = [] if exp["credit"] is None else [exp["credit"]]
            if sorted(round(x, 2) for x in credits) != want:
                why.append(f"credits {credits} != {want}")
        if exp.get("status") and status != exp["status"]:
            why.append(f"status {status} != {exp['status']}")
        if exp.get("replacement") and not any(r["order_number"] == order for r in live["replacements"]):
            why.append("no replacement")
        out[t] = {"ok": not why, "why": "; ".join(why) or f"refunds={refunds} credits={credits} status={status}"}
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--frontdoor", default="http://127.0.0.1:8080/mcp")
    p.add_argument("--world", default="http://127.0.0.1:8200")
    p.add_argument("--secret", default="dev-secret")
    p.add_argument("--quick", action="store_true")
    p.add_argument("--build-timeout", type=float, default=1800)
    raise SystemExit(asyncio.run(run(p.parse_args())))


if __name__ == "__main__":
    main()
