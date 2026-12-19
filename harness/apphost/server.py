"""HTTP host for a built app: GET /health, POST /deliver -> app.handlers.handle(ctx).

Run as: python -m harness.apphost.server   (cwd = the version's directory, which holds app/ and mold/)
Environment: see harness/deploy.py (APP_PORT, APP_VERSION, APP_PRODUCT_ID, APP_STATE_DIR, WORLD_*, models).
"""
from __future__ import annotations

import asyncio
import contextlib
import importlib
import os
import sys
import traceback
from pathlib import Path
from typing import Any

import uvicorn
import yaml
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from harness.core import records
from harness.models import routing
from harness.world import World, WorldError

from harness.apphost import approval_poll
from harness.apphost.context import Ctx, GuardError
from harness.apphost.state import State

APP_DIR = Path(os.environ.get("APP_DIR", ".")).resolve()
sys.path.insert(0, str(APP_DIR))
PORT = int(os.environ.get("APP_PORT", "9000"))
VERSION = os.environ.get("APP_VERSION", "0")
PRODUCT = os.environ.get("APP_PRODUCT_ID", "product")
MOLD: dict[str, Any] = yaml.safe_load((APP_DIR / "mold" / "mold.yaml").read_text()) or {}
STATE_FOLDER = Path(os.environ.get("APP_STATE_DIR", "."))
STATE = State(STATE_FOLDER / "app_state.sqlite3")
WORLD = World(os.environ.get("WORLD_MCP_URL", ""), os.environ.get("WORLD_APP_TOKEN", ""),
              max_in_flight=int(os.environ.get("APP_WORLD_MAX_IN_FLIGHT", "4")),   # 19 Dec: 429 at ~100 calls/min
              label=f"app:{PRODUCT}:{VERSION}", log_path=f"deliveries/world-calls/{PRODUCT}.jsonl",
              transient_window_s=float(os.environ.get("APP_WORLD_RETRY_S", "150")))   # wait out short outages
READER = [m for m in os.environ.get("HARNESS_READER_MODELS", "").split(",") if m] or routing.route("reader")["models"]
handlers = importlib.import_module("app.handlers")


async def _load_tools() -> None:
    """The world's tool list tells which calls need an idempotency key. Retried; if the world stays
    unreachable, ctx.call refuses every call (never a side effect without its key) and the case is deferred."""
    for delay in (0, 1, 2, 4):
        await asyncio.sleep(delay)
        try:
            await WORLD.list_tools()
            return
        except Exception:
            continue


async def health(_: Request) -> JSONResponse:
    return JSONResponse({"ok": True, "version": VERSION, "product": PRODUCT})


def _approval_id(body: dict[str, Any]) -> str:
    if not str(body.get("kind") or "").startswith("approval"):
        return ""
    return str((body.get("payload") or {}).get("approval_id") or "")


def _backup() -> Any | None:
    """The generic agent, in this process: it handles a case the built app crashed on. It shares this product's
    state folder and reads what the built app already did, so it repeats nothing. Off in the practice smoke run
    (APP_BACKUP=0), where a crash must block the release."""
    if os.environ.get("APP_BACKUP", "1") == "0":
        return None
    from harness.runtime import agent_app
    return agent_app


async def _rescue(body: dict[str, Any], ctx: Ctx, res: dict[str, Any]) -> dict[str, Any]:
    """After a crash: the backup agent's result, if the app had changed nothing yet; else the app's own `res`."""
    agent = None if ctx.effects else _backup()
    if agent is None:
        return res
    out = await agent.handle_delivery(body)
    return {**out, "summary": f"[backup agent, after: {res['summary'][:80]}] {out.get('summary', '')}"}


def _agents_approval(aid: str) -> bool:
    """An approval the backup agent asked for: its decision goes back to the agent, not to the built app."""
    return bool(aid and (STATE_FOLDER / "runtime_state.sqlite3").exists() and (agent := _backup())
                and agent.STATE.get(f"approval:{aid}"))


async def deliver(request: Request) -> JSONResponse:
    return JSONResponse(await handle_delivery(await request.json()))


async def handle_delivery(body: dict[str, Any]) -> dict[str, Any]:
    vnow = str(body.get("virtual_now") or "")
    if vnow and not str(body.get("request_id", "")).startswith(("wh:", "poll:")) and \
            vnow > str(STATE.get("last_virtual_now") or ""):
        STATE.put("last_virtual_now", vnow)
    aid = _approval_id(body)
    first = STATE.get(f"approval-done:{aid}") if aid else None
    if first:   # the same decision by another path (webhook, deliver, poll): the first result, nothing new
        return {**first, "summary": f"approval {aid} already handled; no action taken. {first.get('summary', '')}"}
    if _agents_approval(aid):
        return await _backup().handle_delivery(body)
    if WORLD._schemas is None:
        await _load_tools()
    ctx = Ctx(product_id=PRODUCT, version=VERSION, delivery=body, mold=MOLD, world=WORLD, state=STATE,
              reader_models=READER)
    crashed = False
    try:
        res = await handlers.handle(ctx)
        if not isinstance(res, dict) or res.get("status") not in ("handled", "deferred", "rejected"):
            res = {"status": "handled", "summary": str(res)[:500]}
    except GuardError as e:   # "rejected": nothing will finish this case later (unlike "deferred")
        res = {"status": "rejected", "summary": f"stopped by the money guard: {e}"}
        _issue("guard", body, str(e))
    except WorldError as e:   # the world failed even after retries: a later retry of this delivery may work
        res = {"status": "rejected", "summary": f"app error (world unavailable: {e.tool}); not handled",
               "retryable": e.transient}
        _issue("world", body, str(e))
        if not e.transient:   # the world refused a call the app made wrongly: the same as a crash
            crashed = True
            res = await _rescue(body, ctx, res)
    except Exception as e:
        res = {"status": "rejected", "summary": f"app error ({type(e).__name__}); not handled"}
        _issue("error", body, traceback.format_exc()[-2000:])
        crashed = True
        res = await _rescue(body, ctx, res)
    records.append(f"deliveries/app-{PRODUCT}.jsonl", {"at": records.now_iso(), "version": VERSION,
                                                       "request_id": body.get("request_id"),
                                                       "kind": body.get("kind"), "result": res,
                                                       "effects": ctx.effects})
    # a crash that changed nothing and was not rescued is not the approval's answer: another copy may try again
    unanswered = crashed and not ctx.effects and res.get("status") == "rejected"
    if aid and not res.get("retryable") and not unanswered:
        STATE.put(f"approval-done:{aid}", res)
    return res


def _pending_approvals() -> list[tuple[str, dict[str, Any]]]:
    own = [(k.split(":", 1)[1], v) for k, v in STATE.prefix("approval:")
           if isinstance(v, dict) and not STATE.get(f"approval-done:{k.split(':', 1)[1]}")]
    agent = _backup() if (STATE_FOLDER / "runtime_state.sqlite3").exists() else None
    return own + (agent._pending_approvals() if agent else [])


async def _catch_up_forever() -> None:
    """Extra actions of change orders that are still missing (see Ctx.catch_up)."""
    while True:
        await asyncio.sleep(10)
        try:
            if WORLD._schemas is not None:
                await Ctx(product_id=PRODUCT, version=VERSION, delivery={"request_id": "catch-up", "kind": "catch_up"},
                          mold=MOLD, world=WORLD, state=STATE, reader_models=READER).catch_up()
        except Exception:   # the backup must never take the app down
            continue


@contextlib.asynccontextmanager
async def lifespan(_app: Starlette):  # type: ignore[no-untyped-def]
    task = asyncio.get_running_loop().create_task(approval_poll.run_forever(
        WORLD, _pending_approvals, lambda aid: approval_poll.claim(STATE, aid),
        handle_delivery, lambda: str(STATE.get("last_virtual_now") or "")))
    extra = asyncio.get_running_loop().create_task(_catch_up_forever())
    try:
        yield
    finally:
        task.cancel()
        extra.cancel()


def _issue(kind: str, body: dict[str, Any], detail: str) -> None:
    """Watching: what goes wrong becomes input for the next build."""
    records.append(f"deliveries/problems-{PRODUCT}.jsonl", {"at": records.now_iso(), "version": VERSION,
                                                            "kind": kind, "request_id": body.get("request_id"),
                                                            "delivery_kind": body.get("kind"), "detail": detail})


app = Starlette(routes=[Route("/health", health), Route("/deliver", deliver, methods=["POST"])], lifespan=lifespan)

if __name__ == "__main__":
    # rehearsal 5: a stopped version waited on an endless model call and never exited
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning", timeout_graceful_shutdown=10)
