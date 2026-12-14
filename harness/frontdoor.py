"""Front door: an MCP server implementing Factory contract v1 (describe, submit_order, order_status, deliver).

Every call must carry `Authorization: Bearer <registration secret>` and a fresh, valid X-SimHours-Signature.
Before a secret is configured (first registration), only describe and the MCP handshake are answered.
"""
from __future__ import annotations

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from typing import Any

import uvicorn
from mcp.server.mcpserver import MCPServer
from mcp.server.transport_security import TransportSecuritySettings
from pydantic import BaseModel

from harness.core import config, engine, records, sign, store
from harness import deploy, traffic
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


class Status(BaseModel):
    state: str
    stage: str
    note: str
    release: dict[str, Any] | None


class Delivered(BaseModel):
    request_id: str
    status: str
    served_by_version: str | None
    summary: str


@mcp.tool()
def describe() -> Describe:
    """Describe this harness: contract version, name, version, repo, coding harnesses and models."""
    stages = routing.table().get("stages", {})
    harnesses = sorted({s.get("harness", "") for s in stages.values() if s.get("harness")})
    models = sorted({m for s in stages.values() for m in s.get("models") or []})
    return Describe(contract_version="1", name=config.NAME, version=config.VERSION, repo_url=config.REPO_URL,
                    harnesses=harnesses, models=models)


@mcp.tool()
async def submit_order(order_id: str, run_id: str = "", kind: str = "new_product", product_id: str | None = None,
                       client_name: str = "", request_text: str = "", world: dict[str, Any] | None = None,
                       virtual_now: str = "", model_gateway: dict[str, Any] | None = None) -> Accepted:
    """Accept an order (new_product or change). Works in the background. The same order_id twice is one order."""
    order = {"order_id": order_id, "run_id": run_id, "kind": kind, "product_id": product_id,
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
        engine.submit(orders.process(order_id))
        return Accepted(accepted=True, product_id=pid, message="accepted; working in the background")
    existing = store.get_order(order_id)
    return Accepted(accepted=True, product_id=existing["product_id"] if existing else pid,
                    message="already accepted (same order_id)")


@mcp.tool()
def order_status(order_id: str) -> Status:
    """State of an order: queued, discovering, building, testing, deploying, live or failed."""
    o = store.get_order(order_id)
    if not o:
        return Status(state="failed", stage="unknown", note="unknown order_id", release=None)
    return Status(state=o["state"], stage=o["stage"] or "", note=o["note"] or "", release=o["release"])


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
        return await _mcp_app(scope, receive, send)
    if scope["type"] != "http":
        return await _mcp_app(scope, receive, send)
    path = scope.get("path", "")
    if path == "/healthz" or (path == "/" and scope.get("method") == "GET"):
        return await _respond(send, 200, {"ok": True, "name": config.NAME, "version": config.VERSION})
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
    if secret:
        ok, reason = sign.verify(secret, headers.get("authorization"), headers.get("x-simhours-signature"), body)
    else:
        ok, reason = _unsigned_allowed(body), "no secret configured: handshake/describe only"
    if not ok:
        records.append("ledger/frontdoor-rejects.jsonl", {"at": records.now_iso(), "path": path,
                                                          "method": scope.get("method"), "reason": reason})
        return await _respond(send, 401, {"error": "unauthorized", "reason": reason})

    sent = False

    async def replay() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await asyncio.Event().wait()  # no more body; wait until cancelled
        return {"type": "http.disconnect"}

    await _mcp_app(scope, replay, send)


@asynccontextmanager
async def _lifespan_hooks():  # pragma: no cover - used by main()
    yield


def main() -> None:
    logging.basicConfig(level=logging.INFO)
    engine.submit(deploy.restore())
    # resume orders that were in progress when the harness stopped
    for o in store.orders_in_states(("queued", "discovering", "building", "testing", "deploying")):
        records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "resume_order",
                                               "order_id": o["order_id"], "state": o["state"]})
        engine.submit(orders.process(o["order_id"]))
    try:
        uvicorn.run(app, host="0.0.0.0", port=config.PORT, log_level="info", timeout_keep_alive=30)
    finally:
        deploy.stop_all()


if __name__ == "__main__":
    main()
