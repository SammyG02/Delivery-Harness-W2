"""Helpers for tests of a built app (used by the builder's own tests and by the examiner's checks).

    ctx, world = make_ctx(delivery, fixtures, schemas, mold, tmp_path)
    ctx.read = fake_read              # optional: replace the model reader with a stub
    result = await handle(ctx)
    world.effects                     # the side effects the handler made
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Awaitable, Callable

from harness.apphost.context import Ctx
from harness.apphost.replay import ReplayWorld
from harness.apphost.state import State


def make_ctx(delivery: dict[str, Any], fixtures: dict[str, list[dict[str, Any]]],
             schemas: dict[str, dict[str, Any]], mold: dict[str, Any], state_dir: Path | str,
             product_id: str = "test", version: str = "test",
             reader: Callable[..., Awaitable[dict[str, Any] | None]] | None = None,
             state: State | None = None, world: ReplayWorld | None = None) -> tuple[Ctx, ReplayWorld]:
    world = world or ReplayWorld(fixtures, schemas)
    state = state or State(Path(state_dir) / "state.sqlite3")
    delivery = {"request_id": "rq-test", "virtual_now": "", "payload": {}, **delivery}
    ctx = Ctx(product_id=product_id, version=version, delivery=delivery, mold=mold, world=world,  # type: ignore[arg-type]
              state=state)
    if reader is not None:
        ctx.read = reader  # type: ignore[method-assign]
    return ctx, world
