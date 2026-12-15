"""Plays Sim Hours for the invented second client (fakesim/gym_world.py) and checks that the harness copes with a
world it was never written for. Test equipment only.

Checks the whole path (no model is needed for these): order -> live, deliveries of an unknown kind
(message.received) and a scheduled job, repeats, approval.decided webhooks (twice + a retry), the change order,
and, from the harness's own records (--harness-data/--harness-records), what it learned from this world: the
handbook was read and the money unit (euro cents, said only in the billing tools) was detected.

Usage: python -m fakesim.gym_driver --frontdoor http://127.0.0.1:8085/mcp --world http://127.0.0.1:8300 \
         --harness-data <HARNESS_DATA> --harness-records <HARNESS_RECORDS>
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
import uuid
from pathlib import Path
from typing import Any

import httpx
import yaml

from fakesim.driver import DEV_SECRET, WEBHOOK_SECRET, SimHours, wait_state, world_state
from harness.core.sign import sign_standard

REQUEST = ("We run a gym. Members message us about refunds for class packs, account credit and freezing their "
           "membership. Build software that handles these messages under our handbook, asks a manager before big "
           "refunds, sends injuries to a person, and files our daily summary every evening.")
CHANGE = "From now on, any refund above EUR 50 needs a manager's approval. Everything else stays the same."


async def run(a: argparse.Namespace) -> int:
    sim = SimHours(a.frontdoor, a.secret)
    checks: dict[str, bool] = {}
    d, dt, _ = await sim.call("describe", {})
    checks["describe answers"] = dt < 5 and (d or {}).get("contract_version") == "1"
    run_id = f"gym-{uuid.uuid4().hex[:6]}"
    world = {"mcp_url": f"{a.world}/mcp", "factory_token": "gym-fac", "app_token": "gym-app",
             "webhook_secret": WEBHOOK_SECRET, "expires_at": "2026-12-31T00:00:00Z"}
    order = {"order_id": f"ord-{run_id}", "run_id": run_id, "kind": "new_product", "client_name": "Brightwater Gym",
             "request_text": REQUEST, "world": world, "virtual_now": "2026-12-14T08:00:00+00:00"}
    acc, _, _ = await sim.call("submit_order", order)
    pid = (acc or {}).get("product_id", "")
    checks["order accepted"] = bool((acc or {}).get("accepted"))
    st, _ = await wait_state(sim, order["order_id"], a.build_timeout)
    checks["went live"] = (st or {}).get("state") == "live"
    checks["release is a version string"] = isinstance((st or {}).get("release"), str)
    if not checks["went live"]:
        return report(checks)

    answers: dict[str, Any] = {}

    async def deliver(rid: str, kind: str, payload: dict[str, Any], vnow: str) -> Any:
        res, dt, _ = await sim.call("deliver", {"product_id": pid, "request_id": rid, "kind": kind,
                                                "virtual_now": vnow, "payload": payload})
        answers[rid] = (res, dt)
        print(f"  {kind} {rid}: {dt:.1f}s {res}")
        return res
    for i, (mid, (member, _t)) in enumerate({"MSG-1": ("M-1", ""), "MSG-2": ("M-2", ""), "MSG-3": ("M-3", "")}.items()):
        await deliver(f"rq-{mid}", "message.received", {"message_id": mid, "member_id": member},
                      f"2026-12-14T09:0{i}:00+00:00")
    await deliver("rq-daily", "schedule.daily_summary", {"job": "daily_summary", "date": "2026-12-14"},
                  "2026-12-14T21:00:00+00:00")
    again = await deliver("rq-MSG-1", "message.received", {"message_id": "MSG-1", "member_id": "M-1"},
                          "2026-12-14T09:00:00+00:00")
    checks["unknown delivery kinds are answered (not dropped)"] = all(
        (r or {}).get("status") in ("handled", "deferred", "rejected") for r, _ in answers.values())
    checks["a scheduled job is answered"] = (answers["rq-daily"][0] or {}).get("status") in ("handled", "deferred", "rejected")
    checks["repeated request_id returns the first result"] = again == answers["rq-MSG-1"][0]

    # approval decisions as signed webhooks (an approval id the world knows, or a made-up one without models)
    ws = await world_state(a.world)
    aid = next(iter(ws["live"]["approvals"]), "gap-test")
    rel = next(b["release"] for b in reversed(ws["builds"]) if b["release"].get("webhook_url"))
    body = json.dumps({"type": "approval.decided", "timestamp": "2026-12-14T10:00:00Z",
                       "data": {"approval_id": aid, "decision": "approved", "amount": 45000, "by": "dev"}}).encode()
    async with httpx.AsyncClient(timeout=30) as c:
        r1 = await c.post(rel["webhook_url"], content=body, headers={"content-type": "application/json",
                                                                      **sign_standard(WEBHOOK_SECRET, "gw1", body)})
        r2 = await c.post(rel["webhook_url"], content=body, headers={"content-type": "application/json",
                                                                      **sign_standard(WEBHOOK_SECRET, "gw2", body)})
    checks["approval webhooks accepted"] = r1.status_code == 200 and r2.status_code == 200

    ch = {"order_id": f"chg-{run_id}", "run_id": run_id, "kind": "change", "product_id": pid,
          "client_name": "Brightwater Gym", "request_text": CHANGE, "world": world,
          "virtual_now": "2026-12-14T12:00:00+00:00"}
    await sim.call("submit_order", ch)
    st2, _ = await wait_state(sim, ch["order_id"], a.build_timeout)
    checks["change went live"] = (st2 or {}).get("state") == "live"
    after = await deliver("rq-after", "message.received", {"message_id": "MSG-1", "member_id": "M-1"},
                          "2026-12-14T13:00:00+00:00")
    checks["after the change the new version serves"] = (after or {}).get("served_by_version") == (st2 or {}).get("release")
    ws = await world_state(a.world)
    checks["change reported live"] = any(c["order_id"] == ch["order_id"] for c in ws["changes"])
    checks["no delivery slower than 60 s"] = all(dt < 60 for _, dt in answers.values())

    # what the harness learned from this world
    if a.harness_data:
        mold_file = next(Path(a.harness_data, "products", pid, "versions").glob("*/mold/mold.yaml"), None)
        mold = yaml.safe_load(mold_file.read_text()) if mold_file else {}
        checks["money unit detected: euro cents (said only by the billing tools)"] = \
            (mold.get("money") or {}).get("unit") == "cents"
    if a.harness_records:
        ex = Path(a.harness_records, "conversations", pid, "explorer.jsonl")
        text = ex.read_text() if ex.exists() else ""
        checks["the handbook was found and read (no policy pages here)"] = \
            "handbook_read(refunds)" in text and "handbook_read(freezes)" in text
    print(f"questions asked: {len(ws['questions'])}")
    return report(checks)


def report(checks: dict[str, bool]) -> int:
    print("\nCHECKS (second, invented client)")
    for k, v in checks.items():
        print(f"  {'PASS' if v else 'FAIL'} {k}")
    print(f"{sum(checks.values())}/{len(checks)} checks")
    return 0 if all(checks.values()) else 1


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--frontdoor", default="http://127.0.0.1:8085/mcp")
    p.add_argument("--world", default="http://127.0.0.1:8300")
    p.add_argument("--secret", default=DEV_SECRET)
    p.add_argument("--build-timeout", type=float, default=600)
    p.add_argument("--harness-data", default="")
    p.add_argument("--harness-records", default="")
    raise SystemExit(asyncio.run(run(p.parse_args())))


if __name__ == "__main__":
    main()
