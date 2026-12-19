"""Traffic channel: each deliver call goes to the product's live version.

- The same request_id twice returns the first result and changes nothing (stored result, or the same
  in-flight task when the repeat arrives while the first is still running).
- events (approval.decided, webhooks) are also de-duplicated by event_id, since the same event can arrive
  twice (and webhooks from the world arrive here too: harness/hooks.py).
- Every delivery is recorded with the version that served it (deliveries/<run_id>.jsonl).
- If the app is not done before the deadline margin, the answer is `deferred` and the app finishes in the
  background; the final outcome is recorded when it arrives.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any

import httpx

from harness.core import config, records, store
from harness import deploy

_inflight: dict[str, asyncio.Future] = {}
_payloads: dict[str, dict[str, Any]] = {}   # kept until the delivery is logged (evidence of real payload shapes)


def deadline_s(product_id: str) -> float:
    p = store.get_product(product_id)
    d = float(((p or {}).get("data") or {}).get("delivery_deadline_s") or config.env("HARNESS_DEADLINE_S", "60"))
    return max(10.0, d - 15.0)  # answer with margin for the tunnel and Sim Hours


# 19 Dec, Larkspur try 2: on the relay a delivery can arrive with much less than its 60 s left, and the reply can take
# many seconds to be accepted. The answer budget is the delivery's own deadline (when the relay gives it) minus room
# for the reply trip, never the full budget from arrival (199 of 304 were on time).
REPLY_MARGIN_S = float(config.env("HARNESS_REPLY_MARGIN_S", "20"))
MIN_BUDGET_S = 3.0
_deadlines: dict[str, float] = {}   # request_id -> wall-clock time its answer is due (from the relay item)


def note_deadline(request_id: str, at: float) -> None:
    _deadlines[str(request_id)] = float(at)


def answer_budget(product_id: str, request_id: str) -> float:
    """Seconds to wait for the app before answering "deferred"."""
    b = deadline_s(product_id)
    at = _deadlines.pop(str(request_id), None)
    if at:
        b = min(b, at - time.time() - REPLY_MARGIN_S)
    return max(MIN_BUDGET_S, b)


# 19 Dec, Larkspur try 3 (consistency 0 of 4): Sim Hours re-sends a case under a new request id ("again-LK-1"). A case
# that already has a final result (handled or rejected; same kind and same payload) gets that result at once.
FINAL = ("handled", "rejected")
_cases: dict[str, str] = {}   # request_id -> its case key, until a late result is stored
_case_req: dict[str, str] = {}   # case key -> the first request id that carried it
_tasks: dict[str, tuple[asyncio.Task, str]] = {}   # request id -> (its app request, version), while it runs


def _case_key(product_id: str, kind: str, payload: dict[str, Any] | None) -> str | None:
    if not payload or str(kind).startswith("schedule."):
        return None
    import hashlib
    import json
    digest = hashlib.sha256(json.dumps([kind, payload], sort_keys=True, default=str).encode()).hexdigest()[:24]
    return f"{product_id}:case:{digest}"


_last_vnow: dict[str, str] = {}   # product -> the latest virtual time a delivery carried (for webhooks)


def last_virtual_now(product_id: str) -> str:
    return _last_vnow.get(product_id, "")


def _event_id(kind: str, payload: dict[str, Any]) -> str | None:
    """The event's own id, so the same event under a new request id (or webhook-id) changes nothing: any
    delivery that carries an event_id (webhooks always do, see harness/hooks.py), and approvals by their
    nested event id as well."""
    if not isinstance(payload, dict):
        return None
    eid = payload.get("event_id")
    if not eid and kind.startswith("approval") and isinstance(payload.get("event"), dict):
        eid = payload["event"].get("event_id")
    return str(eid) if eid else None


async def deliver(product_id: str, request_id: str, kind: str, virtual_now: str,
                  payload: dict[str, Any]) -> dict[str, Any]:
    key = f"{product_id}:{request_id}"
    if virtual_now and not request_id.startswith("wh:") and virtual_now > _last_vnow.get(product_id, ""):
        _last_vnow[product_id] = virtual_now
    done = store.get_delivery(key)
    if done:
        _log(product_id, request_id, kind, virtual_now, done["result"], 0.0, repeat=True)
        return done["result"]
    if key in _inflight:
        res = await asyncio.shield(_inflight[key])
        _log(product_id, request_id, kind, virtual_now, res, 0.0, repeat=True)
        return res

    eid = _event_id(kind, payload)
    if eid:
        ekey = f"{product_id}:event:{eid}"
        first = store.get_delivery(ekey)
        if first or ekey in _inflight:
            prior = first["result"] if first else await asyncio.shield(_inflight[ekey])
            if first or store.get_delivery(ekey):   # the first copy succeeded (a failure is never stored)
                res = {**prior, "request_id": request_id,
                       "summary": f"duplicate of event {eid}; no action taken. First result: {prior.get('summary', '')}"}
                store.put_delivery(key, product_id, request_id, res, res.get("served_by_version"))
                _log(product_id, request_id, kind, virtual_now, res, 0.0, repeat=True)
                return res
            # the first copy failed: its answer is not this one's; this copy gets its own try below

    ckey = _case_key(product_id, kind, payload)
    earlier = store.get_delivery(ckey) if ckey else None
    if earlier and (earlier.get("result") or {}).get("status") in FINAL:
        prior = earlier["result"]
        res = {**prior, "request_id": request_id,
               "summary": f"same case as an earlier delivery; its result: {prior.get('summary', '')}"[:2000]}
        store.put_delivery(key, product_id, request_id, res, res.get("served_by_version"))
        _log(product_id, request_id, kind, virtual_now, res, 0.0, repeat=True)
        return res
    # Larkspur try 4 (consistency 5 of 12): the original copy of this case is still being worked: wait for its
    # result within this copy's own deadline, instead of starting it again and answering "deferred"
    orig = _case_req.get(ckey) if ckey else None
    running = _tasks.get(orig) if orig and orig != request_id else None
    if running is not None and not running[0].done():
        try:
            out = await asyncio.wait_for(asyncio.shield(running[0]), timeout=answer_budget(product_id, request_id))
            st = out.get("status") if isinstance(out, dict) and out.get("status") in ("handled", "deferred", "rejected") else "deferred"
            res = {"request_id": request_id, "status": st, "served_by_version": running[1],
                   "summary": f"same case as an earlier delivery; its result: {(out or {}).get('summary', '')}"[:2000]}
        except (asyncio.TimeoutError, Exception):   # noqa: BLE001 - the original goes on; this copy is answered now
            res = {"request_id": request_id, "status": "deferred", "served_by_version": running[1],
                   "summary": "same case as an earlier delivery, still being worked; it will be finished once"}
        if res["status"] in FINAL:
            store.put_delivery(key, product_id, request_id, res, res.get("served_by_version"))
        _log(product_id, request_id, kind, virtual_now, res, 0.0, repeat=True)
        return res
    if ckey:
        _cases[request_id] = ckey
        _case_req.setdefault(ckey, request_id)

    _payloads[request_id] = payload
    fut: asyncio.Future = asyncio.get_running_loop().create_future()
    _inflight[key] = fut
    if eid:
        _inflight[f"{product_id}:event:{eid}"] = fut
    t0 = time.monotonic()
    budget_end = time.monotonic() + answer_budget(product_id, request_id)   # one budget for the whole answer
    try:
        res = await _forward(product_id, request_id, kind, virtual_now, payload, budget_end)
        # the version process could not be reached (e.g. it died): one more try on the current live version,
        # only with time left in the same budget, so the answer is never pushed past the deadline
        if res.get("_error") and res.get("_unreachable") and budget_end - time.monotonic() > 5:
            res = await _forward(product_id, request_id, kind, virtual_now, payload, budget_end)
    except Exception as e:  # never let an exception lose the delivery
        res = {"request_id": request_id, "status": "rejected", "served_by_version": None,
               "summary": f"harness error: {type(e).__name__}", "_error": True}
    res.pop("_unreachable", None)
    failed = res.pop("_error", False)
    if not failed:   # a failure is not stored, so Sim Hours' retry (same request_id) gets a real second chance
        store.put_delivery(key, product_id, request_id, res, res.get("served_by_version"))
        if eid:
            store.put_delivery(f"{product_id}:event:{eid}", product_id, request_id, res, res.get("served_by_version"))
        if ckey and res.get("status") in FINAL:
            store.put_delivery(ckey, product_id, request_id, res, res.get("served_by_version"))
            _cases.pop(request_id, None)
    fut.set_result(res)
    _inflight.pop(key, None)
    if eid:
        _inflight.pop(f"{product_id}:event:{eid}", None)
    _log(product_id, request_id, kind, virtual_now, res, time.monotonic() - t0)
    return res


async def _forward(product_id: str, request_id: str, kind: str, virtual_now: str,
                   payload: dict[str, Any], budget_end: float) -> dict[str, Any]:
    p = store.get_product(product_id)
    if not p or not p.get("live_version"):
        return {"request_id": request_id, "status": "rejected", "served_by_version": None,
                "summary": "unknown product or no live version"}
    version = p["live_version"]
    v = store.get_version(product_id, version)
    assert v is not None
    budget = max(1.0, budget_end - time.monotonic())
    body = {"request_id": request_id, "kind": kind, "virtual_now": virtual_now, "payload": payload}
    deploy.inflight[(product_id, version)] = deploy.inflight.get((product_id, version), 0) + 1
    task = asyncio.get_running_loop().create_task(_post(v["port"], body))
    _tasks[request_id] = (task, version)
    task.add_done_callback(lambda _t: _tasks.pop(request_id, None))
    try:
        app_res = await asyncio.wait_for(asyncio.shield(task), timeout=budget)
        status = app_res.get("status") if app_res.get("status") in ("handled", "deferred", "rejected") else "handled"
        out = {"request_id": request_id, "status": status, "served_by_version": version,
               "summary": str(app_res.get("summary", ""))[:2000]}
        if app_res.get("retryable"):   # e.g. the world was down: answer now, but let a retry try again
            out["_error"] = True
        return out
    except asyncio.TimeoutError:
        task.add_done_callback(lambda t: _late(product_id, request_id, version, t))
        return {"request_id": request_id, "status": "deferred", "served_by_version": version,
                "summary": "accepted; the app is still working on it and will finish it"}
    except Exception as e:
        return {"request_id": request_id, "status": "rejected", "served_by_version": version,
                "summary": f"app error: {type(e).__name__}", "_error": True,
                "_unreachable": isinstance(e, (httpx.ConnectError, httpx.RemoteProtocolError))}
    finally:
        if task.done():
            deploy.inflight[(product_id, version)] -= 1
        else:
            task.add_done_callback(lambda _t: deploy.inflight.__setitem__(
                (product_id, version), deploy.inflight[(product_id, version)] - 1))


# How long the harness waits for the app on one delivery. While it waits, the ticket counts as in flight, so a
# change-over does not stop the version working on it. 600 s was too short: on Halden (16 Dec) 11 slow tickets
# passed it and the old version was stopped 5 s after the last of them acted.
APP_REQUEST_S = float(config.env("HARNESS_APP_REQUEST_S", "1800"))


async def _post(port: int, body: dict[str, Any]) -> dict[str, Any]:
    async with httpx.AsyncClient(timeout=httpx.Timeout(APP_REQUEST_S, connect=5)) as c:
        r = await c.post(f"http://127.0.0.1:{port}/deliver", json=body)
        r.raise_for_status()
        return r.json()


def _late(product_id: str, request_id: str, version: str, task: asyncio.Task) -> None:
    out = {"error": repr(task.exception())} if task.exception() else task.result()
    ckey = _cases.pop(request_id, None)
    if ckey and isinstance(out, dict) and out.get("status") in FINAL and not out.get("retryable"):
        store.put_delivery(ckey, product_id, request_id, {**out, "request_id": request_id,
                                                          "served_by_version": version}, version)
    records.append(_path(product_id), {"at": records.now_iso(), "event": "finished_after_deferred",
                                       "product_id": product_id, "request_id": request_id,
                                       "served_by_version": version, "app_result": out})


def _path(product_id: str) -> str:
    p = store.get_product(product_id)
    run = (p or {}).get("run_id") or "no-run"
    return f"deliveries/{run}.jsonl"


def _log(product_id: str, request_id: str, kind: str, virtual_now: str, res: dict[str, Any],
         latency: float, repeat: bool = False) -> None:
    records.append(_path(product_id), {
        "at": records.now_iso(), "product_id": product_id, "request_id": request_id, "kind": kind,
        "virtual_now": virtual_now, "status": res.get("status"), "served_by_version": res.get("served_by_version"),
        "summary": res.get("summary"), "latency_s": round(latency, 3), "repeat": repeat,
        "payload": None if repeat else _payloads.pop(request_id, None)})
