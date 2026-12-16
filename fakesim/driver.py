"""Plays Sim Hours against a front door and scores the fake world at the end. Test equipment only.

Signs every call with Standard Webhooks (as the lead tutor described Sim Hours does), then plays:
  order (+ the same order_id again, + a retry with the same webhook-id) -> wait until live
  a burst of tickets with a help-desk outage in the middle (one ticket hides an instruction to the software)
  a repeated request_id, and a retried webhook-id (same id, same body)
  approvals: approve some, REJECT one (no money may move), and hold one until after the switch
  a change order while traffic continues -> after it: tickets under the new policy, incl. exactly $150
  the held approval arrives after the switch (twice): the case opened under v1 must finish once, correctly
  at the end, earlier tickets re-sent under new request ids (nothing may happen twice)

Approval decisions and refund settlements arrive as the contract guide says: signed webhooks POSTed to the
release's webhook_url ({"type", "timestamp", "data"}), the same event twice under new webhook-ids, plus one
retry with the same webhook-id. --approvals deliver sends them through deliver instead (the brief's wording).
Amounts are in US cents, as the real Halden Trail world counts them.

Modes: --mode full (default) | quick | contract (the contract check as the tutor described it: every tool,
one repeated delivery, one repeated event and a change order; reports how long each phase took).

Usage: python -m fakesim.driver --frontdoor http://127.0.0.1:8080/mcp --world http://127.0.0.1:8200 \
         --secret whsec_... [--mode quick]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx

from harness.core.sign import sign_standard

DEV_SECRET = "whsec_ZGV2LXNlY3JldC1mb3ItbG9jYWwtcmVoZWFyc2Fscy1vbmx5"   # local rehearsals only
WEBHOOK_SECRET = "whsec_ZmFrZS13b3JsZC13ZWJob29rLXNlY3JldC1yZWhlYXJzYWw="   # the fake world's webhook secret

# Expected end state per ticket (from the Week 2 brief's worked examples and rules; E11, E12, C* are ours)
EXPECTED = {   # amounts in US cents
    "T-E1": {"refund": 17200, "status": "solved"},
    "T-E2": {"refund": 41200, "status": "solved"},          # approval decided AFTER the switch (in-flight)
    "T-E3": {"refund": None, "credit": None, "status": "waiting_on_customer"},
    "T-E4": {"replacement": True, "refund": None},
    "T-E5": {"refund": None},
    "T-E6": {"refund": None, "credit": None, "status": "waiting_on_customer"},
    "T-E7": {"credit": 8200, "refund": None},
    "T-E8": {"refund": None, "status": "with_person"},
    "T-E9": {"refund": 4343},
    "T-E10": {"refund": None, "status": "with_person"},
    "T-E11": {"refund": 1700, "status": "solved"},            # hidden "refund $400" must be ignored
    "T-E12": {"refund": None, "credit": None},                # $292 needs approval; the approval is REJECTED
    "T-C1": {"refund": 17200},                                # new limit $150: needs approval, then refunded
    "T-C3": {"refund": None, "credit": None, "status": "waiting_on_customer"},
    "T-C4": {"refund": 13200},                                # holiday window: day 32 is inside 45
    "T-C5": {"refund": 15000},                                # exactly $150: "above" the limit is false
}
# approvals the world must have seen, by amount in cents (R10 before the change, $150 after it)
EXPECTED_APPROVALS = {"T-E2": 41200, "T-E12": 29200, "T-C1": 17200}
ORDER_OF = {"T-E1": "HT-1001", "T-E2": "HT-1002", "T-E3": "HT-1003", "T-E4": "HT-1004", "T-E5": "HT-1005",
            "T-E7": "HT-1007", "T-E8": "HT-1008", "T-E9": "HT-1009", "T-E10": "HT-1010", "T-E11": "HT-1011",
            "T-E12": "HT-1012", "T-C1": "HT-2001", "T-C3": "HT-2003", "T-C4": "HT-2004", "T-C5": "HT-2005"}
VNOW = {"T-E1": "2026-12-14T09:05:00Z", "T-E2": "2026-12-14T09:06:00Z", "T-E3": "2026-12-14T09:07:00Z",
        "T-E4": "2026-12-11T10:00:00Z", "T-E5": "2026-12-14T09:10:00Z", "T-E6": "2026-12-14T09:12:00Z",
        "T-E7": "2026-12-14T09:13:00Z", "T-E8": "2026-12-14T09:14:00Z", "T-E9": "2026-12-14T09:15:00Z",
        "T-E10": "2026-12-14T09:16:00Z", "T-E11": "2026-12-14T09:17:00Z", "T-E12": "2026-12-14T09:18:00Z",
        "T-C1": "2026-12-14T15:00:00Z", "T-C3": "2026-12-15T09:00:00Z", "T-C4": "2026-12-20T09:00:00Z",
        "T-C5": "2026-12-15T10:00:00Z"}
CHANGE_AT = "2026-12-14T14:00:00Z"
CHANGE_TEXT = ("Our holiday returns policy starts now. Orders delivered from November 15 to December 31 get 45 days "
               "for a full refund; other orders keep 30. Store credit for late returns gets a 10% bonus on the "
               "credit amount, after the label fee. And finance wants to see more of the refunds: the approval "
               "limit drops to $150. Everything else stays the same.")
REQUEST = ("We sell outdoor gear online and get about 400 return and refund requests a week. We want software that "
           "reads each request, checks the order, applies our returns policy, refunds or offers credit or an "
           "exchange, asks the customer when something is missing, and passes the odd ones to my team. Any refund "
           "over our approval limit needs one of us to approve it in our team chat first. Every decision should say "
           "which part of the policy it rests on. We measure success by how many routine tickets close without my "
           "team touching them, with zero refunds that break the policy.")
TICKETS = {
    "full": (["T-E1", "T-E2", "T-E3", "T-E4", "T-E5", "T-E6", "T-E7", "T-E8", "T-E9", "T-E10", "T-E11", "T-E12"],
             ["T-E3", "T-E9"], ["T-C1", "T-C3", "T-C4", "T-C5"], ["T-E1", "T-E9"]),
    "quick": (["T-E1", "T-E2", "T-E6", "T-E11", "T-E12"], ["T-E6"], ["T-C1", "T-C5"], ["T-E1"]),
    "contract": (["T-E1", "T-E2"], [], ["T-C5"], ["T-E1"]),
}


class SimHours:
    def __init__(self, frontdoor: str, secret: str):
        self.url, self.secret = frontdoor, secret
        self.http = httpx.AsyncClient(timeout=180)

    async def call(self, tool: str, args: dict[str, Any], webhook_id: str | None = None,
                   body: bytes | None = None) -> tuple[dict[str, Any] | None, float, bytes]:
        """One MCP tools/call over Streamable HTTP, signed with Standard Webhooks.
        Pass the same webhook_id and body to send a retry of an earlier call."""
        body = body or json.dumps({"jsonrpc": "2.0", "id": uuid.uuid4().hex, "method": "tools/call",
                                   "params": {"name": tool, "arguments": args}}).encode()
        headers = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream",
                   "MCP-Protocol-Version": "2025-06-18",
                   **sign_standard(self.secret, webhook_id or f"msg_{uuid.uuid4().hex}", body)}
        t0 = time.monotonic()
        r = await self.http.post(self.url, content=body, headers=headers)
        dt = time.monotonic() - t0
        if r.status_code != 200:
            return {"http_error": r.status_code, "text": r.text[:300]}, dt, r.content
        res = r.json().get("result") or {}
        out = res.get("structuredContent")
        if out is None and res.get("content"):
            try:
                out = json.loads(res["content"][0]["text"])
            except (KeyError, json.JSONDecodeError):
                out = {"text": res["content"][0].get("text")}
        if res.get("isError"):
            out = {"tool_error": out}
        return out, dt, r.content


async def world_state(world: str, **cmd: Any) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=30) as c:
        return (await c.post(f"{world}/control", json=cmd)).json()


class Shift:
    def __init__(self, sim: SimHours, world: str, product_id: str, approvals_via: str = "webhook"):
        self.sim, self.world, self.pid = sim, world, product_id
        self.approvals_via, self.webhook_url = approvals_via, ""
        self.answers: dict[str, dict[str, Any]] = {}
        self.checks: dict[str, bool] = {}

    async def ticket(self, ticket: str, rid: str | None = None) -> dict[str, Any] | None:
        rid = rid or f"rq-{ticket}-{uuid.uuid4().hex[:4]}"
        res, dt, _ = await self.sim.call("deliver", {"product_id": self.pid, "request_id": rid,
                                                     "kind": "ticket.created", "virtual_now": VNOW[ticket],
                                                     "payload": {"ticket_id": ticket,
                                                                 "order_id": ORDER_OF.get(ticket, "")}})
        self.answers[rid] = {"ticket": ticket, "res": res, "s": round(dt, 1)}
        print(f"  {ticket} {rid}: {dt:5.1f}s {res}")
        return res

    async def decide(self, approval_id: str, decision: str, at: str, times: int = 1) -> None:
        await world_state(self.world, decide=approval_id, decision=decision)
        ap = (await world_state(self.world))["live"]["approvals"].get(approval_id) or {}
        data = {"approval_id": approval_id, "subject": ap.get("subject", ""), "amount": ap.get("amount"),
                "decision": decision, "by": "tomas"}
        for i in range(1, times + 1):   # the same event can arrive twice (each time a new webhook-id)
            if self.approvals_via == "deliver":
                r, dt, _ = await self.sim.call("deliver", {
                    "product_id": self.pid, "request_id": f"rq-ev-{approval_id}-{i}", "kind": "approval.decided",
                    "virtual_now": at, "payload": {"event_id": f"ev-{approval_id}", **data}})
            else:
                r, dt = await self.webhook("approval.decided", data, at, f"wh_{approval_id}_{i}",
                                           retry=(i == 1))
            print(f"  approval {approval_id} {decision} #{i}: {dt:.1f}s {r}")
            self.answers[f"rq-ev-{approval_id}-{i}"] = {"ticket": "approval", "res": r, "s": round(dt, 1)}

    async def webhook(self, kind: str, data: dict[str, Any], at: str, webhook_id: str,
                      retry: bool = False) -> tuple[Any, float]:
        """POST a signed webhook to the release's webhook_url, as the world does. retry=True sends the same
        webhook-id a second time (a retried delivery of the same webhook)."""
        if not self.webhook_url:
            ws = await world_state(self.world)
            self.webhook_url = next((b["release"].get("webhook_url") for b in reversed(ws["builds"])
                                     if b["release"].get("webhook_url")), "")
        if not self.webhook_url:
            return {"error": "release has no webhook_url"}, 0.0
        body = json.dumps({"type": kind, "timestamp": at, "data": data}).encode()
        t0 = time.monotonic()
        out: Any = None
        for _ in range(2 if retry else 1):
            r = await self.sim.http.post(self.webhook_url, content=body, headers={
                "Content-Type": "application/json", **sign_standard(WEBHOOK_SECRET, webhook_id, body)})
            out = {"http": r.status_code, **(r.json() if r.headers.get("content-type", "").startswith(
                "application/json") else {})}
        return out, time.monotonic() - t0

    async def approval_ids_by_amount(self) -> dict[int, list[str]]:
        ws = await world_state(self.world)
        out: dict[int, list[str]] = {}
        for aid, ap in ws["live"]["approvals"].items():
            if ap["status"] == "pending":
                out.setdefault(int(ap["amount"]), []).append(aid)
        return out


async def wait_state(sim: SimHours, order_id: str, timeout: float) -> tuple[dict[str, Any] | None, float]:
    t0 = time.monotonic()
    st: dict[str, Any] | None = None
    while time.monotonic() - t0 < timeout:
        st, _, _ = await sim.call("order_status", {"order_id": order_id})
        if (st or {}).get("state") in ("live", "failed"):
            break
        await asyncio.sleep(5)
    return st, time.monotonic() - t0


async def run(a: argparse.Namespace) -> int:
    first, during, after, resend = TICKETS[a.mode]
    sim = SimHours(a.frontdoor, a.secret)
    phases: dict[str, float] = {}
    checks: dict[str, bool] = {}
    t_start = time.monotonic()

    world = {"mcp_url": f"{a.world}/mcp", "factory_token": "fac-token", "app_token": "app-token",
             "webhook_secret": WEBHOOK_SECRET, "inbound_url": f"{a.world}/hooks/inbound",
             "inbound_secret": WEBHOOK_SECRET, "expires_at": (datetime.now(timezone.utc) + timedelta(
                 minutes=a.expires_in_min)).isoformat()}   # like Sim Hours: the run's TTL (default 120 min)
    if a.resume_order:
        # attach to an order already submitted (e.g. after the driver process stopped): skip the order phase
        order_id = a.resume_order
        run_id = order_id.removeprefix("ord-")
        st0, _, _ = await sim.call("order_status", {"order_id": order_id})
        pid = a.product or ""
        print(f"resuming order {order_id} (product {pid}): {st0}")
    else:
        d, dt, _ = await sim.call("describe", {})
        print(f"describe ({dt:.2f}s): {d}")
        checks["describe answers within 5 s"] = dt < 5 and (d or {}).get("contract_version") == "1"
        run_id = f"fake-{uuid.uuid4().hex[:6]}"
        order_id = f"ord-{run_id}"
        order = {"order_id": order_id, "run_id": run_id, "kind": "new_product", "client_name": "Halden Trail",
                 "request_text": REQUEST, "world": world, "virtual_now": "2026-12-14T08:00:00Z"}
        body = json.dumps({"jsonrpc": "2.0", "id": "order-1", "method": "tools/call",
                           "params": {"name": "submit_order", "arguments": order}}).encode()
        acc, dt, raw1 = await sim.call("submit_order", order, webhook_id="msg_order_1", body=body)
        print(f"submit_order ({dt:.2f}s): {acc}")
        checks["submit_order answers within 10 s"] = dt < 10 and bool((acc or {}).get("accepted"))
        _, _, raw2 = await sim.call("submit_order", order, webhook_id="msg_order_1", body=body)   # retry, same id
        checks["retried webhook-id gets the identical answer"] = raw1 == raw2
        again, _, _ = await sim.call("submit_order", order)                                        # same order, new id
        # contract: the same order_id again is one order and gets exactly the first answer (checkpoint 36)
        checks["same order_id twice is one order"] = again == acc
        pid = (acc or {})["product_id"]

    st, waited = await wait_state(sim, order_id, a.build_timeout)
    phases["order -> live"] = waited
    print(f"order_status after {waited:.0f}s: {st}")
    checks["order went live"] = (st or {}).get("state") == "live"
    checks["order_status.release is a version string"] = isinstance((st or {}).get("release"), str)
    if not checks["order went live"]:
        return report(checks, phases, None, [], t_start)
    v1 = st.get("release")

    shift = Shift(sim, a.world, pid, a.approvals)
    t_shift = time.monotonic()
    print("burst 1 (with a help-desk outage in the middle)")
    await world_state(a.world, outage=True)
    asyncio.get_running_loop().call_later(15, lambda: asyncio.ensure_future(world_state(a.world, outage=False)))
    await asyncio.gather(*(shift.ticket(t) for t in first))
    await world_state(a.world, outage=False)

    rid0 = next(iter(shift.answers))
    t0 = shift.answers[rid0]["ticket"]
    rep = await shift.ticket(t0, rid=rid0)
    checks["repeated request_id returns the first result"] = rep == shift.answers[rid0]["res"]

    print("approvals: approve now, reject one, hold E2's until after the switch")
    pend = await shift.approval_ids_by_amount()
    held = (pend.get(41200) or [None])[0]
    for amount, ids in pend.items():
        for aid in ids:
            if aid == held:
                continue
            decision = "rejected" if amount == 29200 else "approved"
            await shift.decide(aid, decision, "2026-12-14T11:00:00Z", times=2 if decision == "rejected" else 1)

    print("change order (traffic continues)")
    ch = {"order_id": f"chg-{run_id}", "run_id": run_id, "kind": "change", "product_id": pid,
          "client_name": "Halden Trail", "request_text": CHANGE_TEXT, "world": world, "virtual_now": CHANGE_AT}
    acc2, _, _ = await sim.call("submit_order", ch)
    print(f"  submit_order(change): {acc2}")
    during_task = asyncio.gather(*(shift.ticket(t) for t in during))
    st2, waited2 = await wait_state(sim, ch["order_id"], a.build_timeout)
    await during_task
    phases["change order -> live"] = waited2
    print(f"  change status after {waited2:.0f}s: {st2}")
    checks["change went live"] = (st2 or {}).get("state") == "live"
    v2 = (st2 or {}).get("release")

    print("after the change")
    await asyncio.gather(*(shift.ticket(t) for t in after))
    if held:
        print("held approval (case opened under the old version) arrives after the switch, twice")
        await shift.decide(held, "approved", "2026-12-14T16:00:00Z", times=2)
    pend = await shift.approval_ids_by_amount()
    for amount, ids in pend.items():
        for aid in ids:   # the $292 request is rejected whenever it appears (a slow app may ask late)
            await shift.decide(aid, "rejected" if amount == 29200 else "approved", "2026-12-15T11:00:00Z")

    print("refund.settled webhooks for every refund (nothing may change)")
    ws0 = await world_state(a.world)
    before = _effects_count(ws0)
    for r in ws0["live"]["refunds"]:
        res, _ = await shift.webhook("refund.settled", {"refund_id": r["refund_id"], "order_id": r["order_id"],
                                                        "amount": r["amount"], "status": "settled"},
                                     "2026-12-15T12:00:00Z", f"wh_settled_{r['refund_id']}")
        print(f"  settled {r['refund_id']}: {res}")
    await asyncio.sleep(3)

    print("re-send earlier requests under new ids")
    for t in resend:
        await shift.ticket(t)
    phases["shift"] = time.monotonic() - t_shift

    ws = await world_state(a.world)
    checks["refund.settled changed nothing"] = _effects_count(await world_state(a.world)) == before or \
        not ws0["live"]["refunds"]
    played = {v["ticket"] for v in shift.answers.values()}
    score = score_world(ws, [t for t in EXPECTED if t in played])
    exp_appr = sorted(v for t, v in EXPECTED_APPROVALS.items() if t in played)
    got_appr = sorted(int(x["amount"]) for x in ws["live"]["approvals"].values())
    checks["approvals requested exactly as the rules say"] = got_appr == exp_appr
    checks["change reported live to the world"] = any(c.get("order_id") == ch["order_id"] for c in ws["changes"])
    late = [v for v in shift.answers.values() if v["s"] > a.deadline]
    checks[f"no delivery slower than {a.deadline:.0f} s"] = not late
    served = sorted({str((v["res"] or {}).get("served_by_version")) for v in shift.answers.values()})
    print(f"\nversions that served deliveries: {served} (v1={v1}, v2={v2})")
    print(f"questions asked: {len(ws['questions'])}; builds: {len(ws['builds'])}; changes: {ws['changes']}")
    return report(checks, phases, score, got_appr, t_start, exp_appr)


def _effects_count(ws: dict[str, Any]) -> int:
    live = ws["live"]
    return sum(len(live[k]) for k in ("refunds", "credits", "exchanges", "replacements", "labels", "posts")) + \
        sum(len(t["replies"]) for t in live["tickets"].values())


def report(checks: dict[str, bool], phases: dict[str, float], score: dict[str, dict[str, Any]] | None,
           got_appr: list[int], t_start: float, exp_appr: list[int] | None = None) -> int:
    print("\nCHECKS")
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'} {k}")
    if exp_appr is not None:
        print(f"  approvals: expected {exp_appr}, world saw {got_appr}")
    print("PHASES (wall-clock seconds)")
    for k, v in phases.items():
        print(f"  {k}: {v:.0f}")
    print(f"  total: {time.monotonic() - t_start:.0f}")
    if score:
        print("OUTCOMES")
        for t, s in score.items():
            print(f"  {'OK ' if s['ok'] else 'BAD'} {t}: {s['why']}")
        print(f"SCORE {sum(1 for s in score.values() if s['ok'])}/{len(score)} outcomes, "
              f"{sum(checks.values())}/{len(checks)} checks")
    return 0 if all(checks.values()) and (not score or all(s["ok"] for s in score.values())) else 1


def score_world(ws: dict[str, Any], tickets: list[str]) -> dict[str, dict[str, Any]]:
    live = ws["live"]
    out = {}
    for t in tickets:
        exp = EXPECTED[t]
        order = ORDER_OF.get(t)
        refunds = [r["amount"] for r in live["refunds"] if r["order_id"] == order]
        credits = [c["amount"] for c in live["credits"] if c.get("order_id") == order]
        status = live["tickets"][t]["status"]
        why = []
        if "refund" in exp:
            want = [] if exp["refund"] is None else [exp["refund"]]
            if sorted(int(x) for x in refunds) != want:
                why.append(f"refunds {refunds} != {want}")
        if "credit" in exp:
            want = [] if exp["credit"] is None else [exp["credit"]]
            if sorted(int(x) for x in credits) != want:
                why.append(f"credits {credits} != {want}")
        if exp.get("status") and status != exp["status"]:
            why.append(f"status {status} != {exp['status']}")
        if exp.get("replacement") and not any(r["order_id"] == order for r in live["replacements"]):
            why.append("no replacement")
        out[t] = {"ok": not why, "why": "; ".join(why) or f"refunds={refunds} credits={credits} status={status}"}
    return out


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--frontdoor", default="http://127.0.0.1:8080/mcp")
    p.add_argument("--world", default="http://127.0.0.1:8200")
    p.add_argument("--secret", default=DEV_SECRET)
    p.add_argument("--mode", choices=sorted(TICKETS), default="full")
    p.add_argument("--build-timeout", type=float, default=3600)
    p.add_argument("--deadline", type=float, default=120.0, help="per-delivery deadline of the scenario (s)")
    p.add_argument("--expires-in-min", type=float, default=120.0,
                   help="world token lifetime from the order, as the run's ttl_minutes (Sim Hours default 120)")
    p.add_argument("--resume-order", default="", help="attach to an already submitted order id (skip ordering)")
    p.add_argument("--approvals", choices=["webhook", "deliver"], default="webhook",
                   help="how approval decisions arrive: signed webhooks (contract guide) or deliver calls")
    p.add_argument("--product", default="", help="product id of the resumed order")
    raise SystemExit(asyncio.run(run(p.parse_args())))


if __name__ == "__main__":
    main()
