"""Front door: an MCP server implementing Factory contract v1 (describe, submit_order, order_status, deliver).

Every call must carry a fresh, valid Standard Webhooks signature (webhook-id, webhook-timestamp,
webhook-signature) made with the registration secret; there is no bearer token (lead tutor, 14 Dec).
The brief's original form (Bearer + X-SimHours-Signature) is also accepted, verified just as strictly.
A repeated webhook-id never causes new work: the first response is sent again (core/webhook_ids.py).
Before a secret is configured (first registration), only describe and the MCP handshake are answered.
"""
from __future__ import annotations

import asyncio
import json
import logging
from typing import Any

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel, model_serializer

from harness.core import config, engine, records, sign, store, webhook_ids
from harness import deploy, hooks, traffic
from harness.models import routing
from harness.factory import orders

log = logging.getLogger("frontdoor")
mcp = MCPServer(config.NAME, version=config.VERSION,
                instructions="Delivery harness front door (Factory contract v1).")


class Describe(BaseModel):
    contract_version: str
    name: str
    version: str
    repo_url: str
    harnesses: list[str]
    models: list[str]


class Accepted(BaseModel):
    accepted: bool
    product_id: str
    message: str


class _NoNulls(BaseModel):
    """Optional fields are left out, never sent as null: the contract's output schema types them as strings,
    so null fails Check contract's output_schema rule (15 Dec)."""

    @model_serializer(mode="wrap")
    def _drop_nulls(self, handler: Any) -> dict[str, Any]:
        return {k: v for k, v in handler(self).items() if v is not None}


class Status(_NoNulls):
    state: str
    stage: str
    note: str
    release: str | None = None   # the live version, e.g. "1.0.0" (contract guide: a string, not an object)


class Delivered(_NoNulls):
    request_id: str
    status: str
    served_by_version: str | None = None
    summary: str


@mcp.tool()
def describe() -> Describe:
    """Describe this harness: contract version, name, version, repo, coding harnesses and models."""
    stages = {name: routing.route(name) for name in routing.table().get("stages", {})}
    harnesses = sorted({s.get("harness", "") for s in stages.values() if s.get("harness")})
    models = sorted({m for s in stages.values() for m in s.get("models") or []})
    return Describe(contract_version="1", name=config.NAME, version=config.VERSION, repo_url=config.REPO_URL,
                    harnesses=harnesses, models=models)


@mcp.tool()
async def submit_order(order_id: str, run_id: str = "", kind: str = "new_product", product_id: str | None = None,
                       client_name: str = "", request_text: str = "", world: dict[str, Any] | None = None,
                       virtual_now: str = "", model_gateway: dict[str, Any] | None = None) -> Accepted:
    """Accept an order (new_product or change). Works in the background. The same order_id twice is one order."""
    # one order per run and order id: Sim Hours reuses order ids across runs (16 Dec, "check-order-1" twice)
    key = f"{run_id}/{order_id}" if run_id else order_id
    order = {"order_id": order_id, "order_key": key, "run_id": run_id, "kind": kind, "product_id": product_id,
             "client_name": client_name, "request_text": request_text, "world": world or {},
             "virtual_now": virtual_now, "model_gateway": model_gateway, "received_at": records.now_iso()}
    pid = orders.product_id_for(order)
    if kind == "change" and not store.get_product(pid):
        return Accepted(accepted=False, product_id=pid, message="unknown product_id for change order")
    if kind != "change" and not (world or {}).get("mcp_url"):
        return Accepted(accepted=False, product_id=pid, message="order has no world.mcp_url")
    is_new = store.insert_order(order, pid)
    if is_new:
        records.append("ledger/orders.jsonl", {k: v for k, v in order.items() if k not in ("world", "model_gateway")}
                       | {"product_id": pid})
        if kind != "change":
            orders.register_product(order, pid)
        else:
            orders.post_change_notice(pid, order)   # running versions see it at once, before plan and switch
            if orders.world_is_real(_order_world_url(order, pid)):
                engine.submit(orders.compile_change_rules(pid, order))   # "also do Y after X" becomes code
        url = _order_world_url(order, pid)
        if not orders.world_is_real(url):   # Check contract: a synthetic world, so no background world calls
            store.update_order(key, state="queued", stage="queued",
                               note="synthetic world (contract check): nothing is built")
        else:
            engine.submit(orders.process(key))
        return _accepted(pid, url)
    # The same order_id again gets exactly the first answer (Check contract's idempotent rule compares them).
    existing = store.get_order(key)
    if existing:
        pid = existing["product_id"]
        order = existing.get("payload") or order
    return _accepted(pid, _order_world_url(order, pid))


def _order_world_url(order: dict[str, Any], pid: str) -> str | None:
    return (order.get("world") or {}).get("mcp_url") or \
        ((store.get_product(pid) or {}).get("data") or {}).get("world_url")


def _accepted(pid: str, url: str | None) -> Accepted:
    if not orders.world_is_real(url):
        return Accepted(accepted=True, product_id=pid, message="accepted (synthetic world: nothing to build)")
    return Accepted(accepted=True, product_id=pid, message="accepted; working in the background")


@mcp.tool()
def order_status(order_id: str) -> Status:
    """State of an order: queued, discovering, building, testing, deploying, live or failed."""
    o = store.find_order(order_id)
    if not o:
        return Status(state="failed", stage="unknown", note="unknown order_id")
    rel = o["release"]
    version = rel.get("version") if isinstance(rel, dict) else rel
    return Status(state=o["state"], stage=o["stage"] or "", note=o["note"] or "",
                  release=str(version) if version else None)


@mcp.tool()
async def deliver(product_id: str, request_id: str, kind: str, virtual_now: str = "",
                  payload: dict[str, Any] | None = None) -> Delivered:
    """Pass a delivery to the product's live version. The same request_id twice returns the first result."""
    res = await engine.run(traffic.deliver(product_id, request_id, kind, virtual_now, payload or {}))
    return Delivered(request_id=request_id, status=res["status"], served_by_version=res.get("served_by_version"),
                     summary=res.get("summary", ""))


# ---------------- HTTP layer: auth + signature on the raw body
_mcp_app = mcp.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0",
                                   transport_security=TransportSecuritySettings(
                                       enable_dns_rebinding_protection=False))
_webhook_ids = webhook_ids.WebhookIds()
UNSIGNED_OK = {"initialize", "notifications/initialized", "tools/list", "ping"}


def _unsigned_allowed(body: bytes) -> bool:
    """Before a secret is set, allow only the handshake and describe."""
    try:
        msgs = json.loads(body or b"{}")
    except json.JSONDecodeError:
        return False
    for m in msgs if isinstance(msgs, list) else [msgs]:
        method = m.get("method")
        if method in UNSIGNED_OK:
            continue
        if method == "tools/call" and (m.get("params") or {}).get("name") == "describe":
            continue
        return False
    return True


async def _respond(send: Any, status: int, obj: dict[str, Any]) -> None:
    body = json.dumps(obj).encode()
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


async def app(scope: dict[str, Any], receive: Any, send: Any) -> None:
    if scope["type"] == "lifespan":
        async def lifespan_receive() -> dict[str, Any]:
            msg = await receive()
            if msg["type"] == "lifespan.shutdown":
                # stop every app version here: uvicorn re-raises SIGTERM after shutdown, so code after
                # uvicorn.run() (a finally block) never runs
                deploy.stop_all()
            return msg
        return await _mcp_app(scope, lifespan_receive, send)
    if scope["type"] != "http":
        return await _mcp_app(scope, receive, send)
    path = scope.get("path", "")
    if path == "/healthz" or (path == "/" and scope.get("method") == "GET"):
        return await _respond(send, 200, {"ok": True, "name": config.NAME, "version": config.VERSION})
    if path.startswith("/hooks/") and scope.get("method") == "POST":   # the world's webhooks (harness/hooks.py)
        return await hooks.http(scope, receive, send, path.removeprefix("/hooks/").strip("/"))
    if path in ("/", ""):   # the front door's address may be registered with or without /mcp
        scope = {**scope, "path": "/mcp", "raw_path": b"/mcp"}
        path = "/mcp"
    # read the whole raw body (needed for the HMAC)
    chunks: list[bytes] = []
    more = True
    while more:
        msg = await receive()
        if msg["type"] == "http.disconnect":
            return
        chunks.append(msg.get("body", b""))
        more = msg.get("more_body", False)
    body = b"".join(chunks)
    headers = {k.decode().lower(): v.decode() for k, v in scope.get("headers", [])}
    secret = config.secret()
    webhook_id: str | None = None
    if secret:
        ok, reason, webhook_id = sign.authenticate(secret, headers, body)
    else:
        ok, reason = _unsigned_allowed(body), "no secret configured: handshake/describe only"
    if not ok:
        return await _reject(send, 401, path, scope, reason)

    # a repeated webhook-id never causes new work (see harness/core/webhook_ids.py)
    if webhook_id:
        state = _webhook_ids.begin(webhook_id, body)
        if state != "new":
            # a signed retry: never act twice, never reject; send the first result (lead tutor, 15 Dec)
            stored = _webhook_ids.stored(webhook_id) or await _webhook_ids.wait_stored(webhook_id)
            records.append("ledger/frontdoor-repeats.jsonl", {"at": records.now_iso(), "webhook_id": webhook_id,
                                                              "state": state, "replayed": stored is not None})
            if stored is not None:
                status, hdrs, resp = stored
                if state == "different_body":
                    hdrs, resp = _with_request_id(body, hdrs, resp)
                await send({"type": "http.response.start", "status": status, "headers": hdrs})
                await send({"type": "http.response.body", "body": resp})
                return
            # no stored answer: the first attempt failed and was released, so this retry is processed normally
            # (submit_order and deliver are idempotent on order_id / request_id: nothing happens twice)
            if _webhook_ids.begin(webhook_id, body) != "new":
                return await _reject(send, 503, path, scope, "repeated webhook-id: the first call is still running")

    sent = False

    async def replay() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.Event().wait()  # no more body; wait until cancelled
        return {"type": "http.disconnect"}

    captured: dict[str, Any] = {"status": None, "headers": [], "body": b""}

    async def capture(msg: dict[str, Any]) -> None:
        if msg["type"] == "http.response.start":
            captured["status"], captured["headers"] = msg["status"], list(msg.get("headers") or [])
        elif msg["type"] == "http.response.body":
            captured["body"] += msg.get("body", b"")
        await send(msg)

    try:
        await _mcp_app(scope, replay, capture if webhook_id else send)
    finally:
        if webhook_id:
            # keep only successful answers for replay; a failed attempt is released so a retry runs again
            # (safe: submit_order and deliver are idempotent by order_id / request_id themselves)
            if captured["status"] is not None and 200 <= captured["status"] < 300:
                _webhook_ids.finish(webhook_id, captured["status"], captured["headers"], captured["body"])
            else:
                _webhook_ids.abandon(webhook_id)


def _with_request_id(body: bytes, hdrs: list[tuple[bytes, bytes]], resp: bytes
                     ) -> tuple[list[tuple[bytes, bytes]], bytes]:
    """The first result, answered under the retry's own JSON-RPC id (a client matches replies by id)."""
    try:
        req, out = json.loads(body), json.loads(resp)
        if isinstance(req, dict) and isinstance(out, dict) and "id" in req:
            out["id"] = req["id"]
            resp = json.dumps(out).encode()
            hdrs = [(k, str(len(resp)).encode() if k.lower() == b"content-length" else v) for k, v in hdrs]
    except (json.JSONDecodeError, TypeError):
        pass
    return hdrs, resp


async def _reject(send: Any, status: int, path: str, scope: dict[str, Any], reason: str) -> None:
    records.append("ledger/frontdoor-rejects.jsonl", {"at": records.now_iso(), "path": path, "status": status,
                                                      "method": scope.get("method"), "reason": reason})
    await _respond(send, status, {"error": "unauthorized" if status == 401 else "conflict", "reason": reason})


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    engine.submit(deploy.restore())
    # resume orders that were in progress when the harness stopped
    for o in store.orders_in_states(("queued", "discovering", "building", "testing", "deploying")):
        url = ((o.get("payload") or {}).get("world") or {}).get("mcp_url") or \
            ((store.get_product(o["product_id"]) or {}).get("data") or {}).get("world_url")
        if not orders.world_is_real(url):   # a contract-check order: there is nothing to resume
            continue
        records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "resume_order",
                                               "order_id": o["order_id"], "state": o["state"]})
        engine.submit(orders.process(o["order_id"]))
        if orders.needs_change_rules(o):   # "also do Y after X" was still being turned into code when we stopped
            engine.submit(orders.compile_change_rules(o["product_id"], o["payload"]))
    if config.transport() == "relay":   # connect out to Sim Hours; the local HTTP server stays for health
        from harness import relay
        key = config.env("SIMHOURS_RELAY_KEY")
        if not key:
            raise SystemExit("HARNESS_TRANSPORT=relay needs SIMHOURS_RELAY_KEY")
        relay.start_in_thread(key)
    uvicorn.run(app, host="0.0.0.0", port=config.PORT, log_level="info", timeout_keep_alive=30)


if __name__ == "__main__":
    main()
