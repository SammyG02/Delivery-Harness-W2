"""The world's outbound webhooks (approval.decided, refund.settled, ...) reach the product's live app.

Factory contract guide: the world POSTs them to release.webhook_url (over Relay they arrive as kind
"webhook"), signed with Standard Webhooks using world.webhook_secret, as
    {"type": "<event>", "timestamp": "<iso>", "data": {...}}
and retries at +5 s, +30 s and +2 min (max 4 attempts; HTTP 410 stops at once). "Deduplicate on webhook-id
and event ids."

Each webhook becomes one delivery on the traffic channel, the same path as deliver:
    request_id  = "wh:<webhook-id>"          (a retried webhook is the same delivery: the first result)
    kind        = the envelope's type        (e.g. approval.decided)
    payload     = data + event_id            (event_id = <type>:<approval_id | refund_id | ...>, so the same
                                              event under a new webhook-id changes nothing)
    virtual_now = the last virtual time a delivery of this product carried (the envelope's timestamp if
                  there was none yet); policy times come from the case, not from the webhook.
We answer 200 at once and let the app work in the background: a webhook has no deadline we must meet, and a
slow answer would only make the world retry.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from harness import traffic
from harness.core import engine, records, sign, store

ID_FIELDS = ("approval_id", "refund_id", "credit_id", "ticket_id", "order_id", "event_id", "id")


ONE_TIME_IDS = ("approval_id", "refund_id", "credit_id", "event_id")   # each names one event, never repeated
REPEATING = {"updated", "changed", "replied", "commented", "message", "messaged", "received", "noted", "added",
             "edited", "note", "reply", "comment"}


def event_id(kind: str, data: dict[str, Any]) -> str | None:
    """The same event under a new webhook-id gives the same id. A ticket or order can have many events of one kind
    (two updates on TK-1), so its id alone is not the event: then a fingerprint of the content is added."""
    subject, _, verb = kind.partition(".")
    for k in [*ID_FIELDS, *(k for k in sorted(data) if k.endswith("_id"))]:   # then a client's own (signoff_id, ...)
        v = data.get(k)
        if not (isinstance(v, (str, int)) and str(v)):
            continue
        if k in ONE_TIME_IDS or (k == f"{subject}_id" and verb.rsplit(".", 1)[-1] not in REPEATING):
            return f"{kind}:{v}"
        content = hashlib.sha256(json.dumps(data, sort_keys=True, default=str).encode()).hexdigest()[:10]
        return f"{kind}:{v}:{content}"
    return None


def to_delivery(product_id: str, webhook_id: str, envelope: dict[str, Any]) -> dict[str, Any]:
    kind = str(envelope.get("type") or envelope.get("kind") or "webhook")
    data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
    payload = dict(data)
    eid = event_id(kind, data)
    if eid and "event_id" not in payload:
        payload["event_id"] = eid
    payload.setdefault("webhook_timestamp", envelope.get("timestamp"))
    return {"product_id": product_id, "request_id": f"wh:{webhook_id}", "kind": kind,
            "virtual_now": traffic.last_virtual_now(product_id) or str(envelope.get("timestamp") or ""),
            "payload": payload}


def accept(product_id: str, webhook_id: str, envelope: dict[str, Any]) -> dict[str, Any]:
    """Hand one webhook to the traffic channel (in the background). Returns what we answer the world."""
    d = to_delivery(product_id, webhook_id, envelope)
    records.append(traffic._path(product_id), {"at": records.now_iso(), "event": "webhook_received",
                                               "product_id": product_id, "webhook_id": webhook_id,
                                               "kind": d["kind"], "event_id": d["payload"].get("event_id")})
    engine.submit(traffic.deliver(product_id, d["request_id"], d["kind"], d["virtual_now"], d["payload"]))
    return {"received": True, "request_id": d["request_id"]}


async def http(scope: dict[str, Any], receive: Any, send: Any, product_id: str) -> None:
    """POST /hooks/<product_id>: verify, then accept. 410 for a product we do not have (stops retries)."""
    chunks: list[bytes] = []
    while True:
        msg = await receive()
        if msg["type"] == "http.disconnect":
            return
        chunks.append(msg.get("body", b""))
        if not msg.get("more_body"):
            break
    body = b"".join(chunks)
    headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
    p = store.get_product(product_id)
    if p is None:
        return await _answer(send, 410, {"error": "unknown product"}, product_id, headers, "unknown product")
    secret = ((p.get("data") or {}).get("webhook_secret")) or ""
    ok, reason = sign.verify_standard(secret, headers, body) if secret else (False, "no webhook secret for product")
    if not ok:
        return await _answer(send, 401, {"error": "unauthorized", "reason": reason}, product_id, headers, reason)
    try:
        envelope = json.loads(body or b"{}")
    except json.JSONDecodeError:
        return await _answer(send, 400, {"error": "body is not JSON"}, product_id, headers, "not JSON")
    if not isinstance(envelope, dict):
        return await _answer(send, 400, {"error": "envelope is not an object"}, product_id, headers, "not an object")
    out = accept(product_id, headers["webhook-id"], envelope)
    await _answer(send, 200, out, product_id, headers, None)


async def _answer(send: Any, status: int, obj: dict[str, Any], product_id: str, headers: dict[str, str],
                  problem: str | None) -> None:
    if problem:
        records.append("ledger/webhook-rejects.jsonl", {"at": records.now_iso(), "product_id": product_id,
                                                        "status": status, "webhook_id": headers.get("webhook-id"),
                                                        "reason": problem})
    body = json.dumps(obj).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})
