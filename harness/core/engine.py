"""One background event loop (in its own thread) for all harness work: orders, deliveries, deployments.
Work started here is not cancelled when a front-door HTTP request ends or its caller disconnects."""
from __future__ import annotations

import asyncio
import concurrent.futures
import threading
from typing import Any, Coroutine

_loop: asyncio.AbstractEventLoop | None = None
_lock = threading.Lock()


def loop() -> asyncio.AbstractEventLoop:
    global _loop
    with _lock:
        if _loop is None:
            _loop = asyncio.new_event_loop()
            threading.Thread(target=_loop.run_forever, name="harness-engine", daemon=True).start()
        return _loop


def submit(coro: Coroutine[Any, Any, Any]) -> concurrent.futures.Future:
    return asyncio.run_coroutine_threadsafe(coro, loop())


async def run(coro: Coroutine[Any, Any, Any]) -> Any:
    """Await a coroutine that runs on the engine loop, from any other loop. If the caller goes away (a relay
    reconnect ends its loop), the work goes on: a retry of the same request then gets its result, instead of
    waiting forever for work that was cancelled half-way."""
    return await asyncio.shield(asyncio.wrap_future(submit(coro)))
