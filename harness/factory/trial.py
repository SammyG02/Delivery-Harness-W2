"""Try the app in a builder workdir on one delivery, against a scripted world, and report what it did.

    python -m harness.factory.trial <workdir> <in.json> <out.json>

in.json: {"delivery": {"kind", "virtual_now", "payload"}, "fixtures": {tool: [{"when", "returns"}]},
          "reader_returns": {...} | null}
Read tools the agent gives no fixture for answer with their sample response from world_tools.json. No model is
reachable here: ctx.read returns `reader_returns` (or None, as when the model is down). This is the builder's
own quick feedback; the examiner's checks are never used here.
"""
from __future__ import annotations

import asyncio
import importlib
import json
import sys
import tempfile
import traceback
from pathlib import Path
from typing import Any

import yaml

from harness.apphost.replay import ReplayWorld
from harness.apphost.testing import make_ctx


def _strip(call: dict[str, Any]) -> dict[str, Any]:
    return {"tool": call["tool"], **{k: v for k, v in call["args"].items() if k != "idempotency_key"}}


async def run(wd: Path, spec: dict[str, Any]) -> dict[str, Any]:
    sys.path.insert(0, str(wd))
    mold = yaml.safe_load((wd / "mold.yaml").read_text())
    tools = json.loads((wd / "world_tools.json").read_text())
    schemas = {t["name"]: t.get("inputSchema") or {} for t in tools}
    fixtures = {k: list(v) for k, v in (spec.get("fixtures") or {}).items() if isinstance(v, list)}
    for t in tools:   # the agent's fixtures first; the sample answers anything else
        if t.get("sample_response") is not None:
            fixtures.setdefault(t["name"], []).append({"returns": t["sample_response"]})
    world = ReplayWorld(fixtures, schemas)
    stub = spec.get("reader_returns")

    async def reader(text: str, fields: dict[str, Any], instructions: str = "") -> dict[str, Any] | None:
        return stub

    try:
        handle = importlib.import_module("app.handlers").handle
    except Exception:
        return {"error": "app.handlers could not be imported:\n" + traceback.format_exc()[-2500:]}
    with tempfile.TemporaryDirectory() as tmp:
        ctx, _ = make_ctx(spec.get("delivery") or {}, {}, schemas, mold, tmp, reader=reader, world=world)
        try:
            result = await asyncio.wait_for(handle(ctx), timeout=60)
            error = None
        except Exception:
            result, error = None, traceback.format_exc()[-2500:]
    return {"result": result, "calls": [_strip(c) for c in world.calls], "error": error}


def main() -> None:
    wd, inp, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    res = asyncio.run(run(wd, json.loads(inp.read_text())))
    out.write_text(json.dumps(res, indent=1, default=str))


if __name__ == "__main__":
    main()
