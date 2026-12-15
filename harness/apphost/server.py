"""HTTP host for a built app: GET /health, POST /deliver -> app.handlers.handle(ctx).

Run as: python -m harness.apphost.server   (cwd = the version's directory, which holds app/ and mold/)
Environment: see harness/deploy.py (APP_PORT, APP_VERSION, APP_PRODUCT_ID, APP_STATE_DIR, WORLD_*, models).
"""
from __future__ import annotations

import asyncio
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

from harness.apphost.context import Ctx, GuardError
from harness.apphost.state import State

APP_DIR = Path(os.environ.get("APP_DIR", ".")).resolve()
sys.path.insert(0, str(APP_DIR))
PORT = int(os.environ.get("APP_PORT", "9000"))
VERSION = os.environ.get("APP_VERSION", "0")
PRODUCT = os.environ.get("APP_PRODUCT_ID", "product")
MOLD: dict[str, Any] = yaml.safe_load((APP_DIR / "mold" / "mold.yaml").read_text()) or {}
STATE = State(Path(os.environ.get("APP_STATE_DIR", ".")) / "app_state.sqlite3")
WORLD = World(os.environ.get("WORLD_MCP_URL", ""), os.environ.get("WORLD_APP_TOKEN", ""),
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


async def deliver(request: Request) -> JSONResponse:
    body = await request.json()
    if WORLD._schemas is None:
        await _load_tools()
    ctx = Ctx(product_id=PRODUCT, version=VERSION, delivery=body, mold=MOLD, world=WORLD, state=STATE,
              reader_models=READER)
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
    except Exception as e:
        res = {"status": "rejected", "summary": f"app error ({type(e).__name__}); not handled"}
        _issue("error", body, traceback.format_exc()[-2000:])
    records.append(f"deliveries/app-{PRODUCT}.jsonl", {"at": records.now_iso(), "version": VERSION,
                                                       "request_id": body.get("request_id"),
                                                       "kind": body.get("kind"), "result": res,
                                                       "effects": ctx.effects})
    return JSONResponse(res)


def _issue(kind: str, body: dict[str, Any], detail: str) -> None:
    """Watching: what goes wrong becomes input for the next build."""
    records.append(f"deliveries/problems-{PRODUCT}.jsonl", {"at": records.now_iso(), "version": VERSION,
                                                            "kind": kind, "request_id": body.get("request_id"),
                                                            "delivery_kind": body.get("kind"), "detail": detail})


app = Starlette(routes=[Route("/health", health), Route("/deliver", deliver, methods=["POST"])])

if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
