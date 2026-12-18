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
    if spec.get("practice"):
        return await run_practice(wd, spec["practice"], stub, schemas, mold, fixtures)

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


MIN_REPLY = 40   # characters: a shorter reply tells the customer nothing


class _Stub:
    """Stands in for the reader model in a practice case: every reading is what the builder gave."""
    def __init__(self, returns: dict[str, Any] | None):
        self.returns = returns

    def wrap(self, ctx: Any, seen: dict[str, Any] | None = None) -> None:   # a stub never fails: nothing to flag
        async def read(text: str, fields: dict[str, Any], instructions: str = "") -> dict[str, Any] | None:
            from harness.apphost.reading import fit_reading
            return fit_reading(self.returns, fields)   # fitted as the live reader fits it
        ctx.read = read


async def run_practice(wd: Path, number: Any, stub: dict[str, Any] | None, schemas: dict[str, Any],
                       mold: dict[str, Any], samples: dict[str, Any]) -> dict[str, Any]:
    """One solved practice case, judged exactly as the gate judges a hidden check. 17 Dec: the free model could not
    write a case's data as JSON, so in two whole rounds the app was never tried once."""
    from harness.factory.checkrun import run_check
    cases = json.loads((wd / "PRACTICE.json").read_text()) if (wd / "PRACTICE.json").exists() else []
    case = next((c for c in cases if c.get("case") == number), None)
    if case is None:
        return {"error": f"no practice case {number}; there are {[c.get('case') for c in cases]}"}
    replies: list[str] = []
    try:
        handle = importlib.import_module("app.handlers").handle
    except Exception:
        return {"error": "app.handlers could not be imported:\n" + traceback.format_exc()[-2500:]}

    async def watched(ctx: Any) -> Any:
        call = ctx.call

        async def spy(tool: str, args: dict[str, Any] | None = None, **k: Any) -> Any:
            replies.extend(str(v) for a, v in (args or {}).items() if a in ("text", "body", "message") and "reply" in tool)
            return await call(tool, args, **k)
        ctx.call = spy
        return await handle(ctx)
    res = await run_check(watched, {**case, "id": f"practice-{number}"}, schemas, mold, samples, _Stub(stub))
    problems = list(res["problems"])
    problems += [f"this reply tells the customer nothing: {r!r}; write what happens, the amount and the rule"
                 for r in replies if len(r) < MIN_REPLY]
    return {"case": number, "title": case.get("title"), "passed": not problems, "problems": problems,
            "working": case.get("working") if problems else None}


def main() -> None:
    wd, inp, out = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
    res = asyncio.run(run(wd, json.loads(inp.read_text())))
    out.write_text(json.dumps(res, indent=1, default=str))


if __name__ == "__main__":
    main()
