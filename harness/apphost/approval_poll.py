"""Backup for approval decisions. Used by built apps (apphost) and the generic runtime alike.

The world tells us about a decision with an approval.decided webhook (harness/hooks.py). If that never
reaches us (the tunnel dropped, every retry was missed), a refund above the limit would wait forever. So each
app also asks the world itself: for every approval it requested and has not seen decided, after a grace
period that leaves the webhook time to arrive, it calls the world's read-only approval lookup (for example
teamchat_get_approval) and, once decided, handles the decision exactly as if the webhook had come.

Nothing happens twice: the app records each handled approval ("approval-done:<id>") and answers any later
copy (webhook, deliver or poll) with the first result; every side effect also carries its fixed key.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import time
from typing import Any, Awaitable, Callable

from harness.world import World, WorldError

POLL_S = float(os.environ.get("APP_APPROVAL_POLL_S", "45"))
GRACE_S = float(os.environ.get("APP_APPROVAL_GRACE_S", "90"))
RETRY_S = 300.0   # a claim older than this is from a try that failed (a handled approval is no longer pending)


def claim(state: Any, approval_id: str, now: float | None = None) -> bool:
    """True if this pass may handle the approval: nobody claimed it, or the last claim is old. A try that failed
    left the approval pending, so it is tried again later, not never."""
    now = time.time() if now is None else now
    key = f"approval-poll:{approval_id}"
    if state.put_if_absent(key, now):
        return True
    if now - float(state.get(key) or 0) > RETRY_S:
        state.put(key, now)
        return True
    return False


def lookup_tool(schemas: dict[str, dict[str, Any]] | None) -> tuple[str, str] | None:
    """(tool, id argument) of the world's read-only approval lookup, or None if it has none."""
    for name, schema in sorted((schemas or {}).items()):
        n = name.lower()
        props = (schema or {}).get("properties") or {}
        if "approval" not in n or "idempotency_key" in props or not re.search(r"(get|status|read|lookup)", n):
            continue
        required = (schema or {}).get("required") or list(props)
        arg = next((a for a in required if "approval" in a.lower() or a.lower() in ("id", "approval")), None)
        if arg is None and len(required) == 1:
            arg = required[0]
        if arg:
            return name, arg
    return None


def decision_of(result: Any) -> str | None:
    """"approved" / "rejected" once the world has a decision; None while it is pending."""
    text = (json.dumps(result, default=str) if not isinstance(result, str) else result).lower()
    m = re.search(r'"(decision|status|state|outcome|result)":\s*"(approved?|rejected|declined|denied)"', text)
    if not m:
        return None
    return "approved" if m.group(2).startswith("approv") else "rejected"


async def poll_once(world: World, pending: list[tuple[str, dict[str, Any]]], claim: Callable[[str], bool],
                    handle: Callable[[dict[str, Any]], Awaitable[Any]], virtual_now: str,
                    now: float | None = None) -> list[str]:
    """One pass over the pending approvals. Returns the approval ids handled in this pass."""
    if world._schemas is None:
        try:
            await world.list_tools()
        except Exception:
            return []
    found = lookup_tool(world._schemas)
    if not found:
        return []
    tool, arg = found
    now = time.time() if now is None else now
    handled: list[str] = []
    for aid, rec in pending:
        if now - float(rec.get("requested_at") or 0) < GRACE_S:
            continue
        try:
            res = await world.call(tool, {arg: aid}, retries=1)
        except WorldError:
            continue
        decision = decision_of(res)
        if not decision or not claim(aid):
            continue
        await handle({"request_id": f"poll:{aid}", "kind": "approval.decided",
                      "virtual_now": virtual_now or rec.get("virtual_now") or "",
                      "payload": {"approval_id": aid, "decision": decision,
                                  "event_id": f"approval.decided:{aid}", "source": "approval lookup"}})
        handled.append(aid)
    return handled


async def run_forever(world: World, pending: Callable[[], list[tuple[str, dict[str, Any]]]],
                      claim: Callable[[str], bool], handle: Callable[[dict[str, Any]], Awaitable[Any]],
                      virtual_now: Callable[[], str]) -> None:
    while True:
        await asyncio.sleep(POLL_S)
        try:
            items = pending()
            if items:
                await poll_once(world, items, claim, handle, virtual_now())
        except Exception:   # the backup must never take the app down
            continue
