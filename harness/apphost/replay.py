"""ReplayWorld: a scripted stand-in for the world, used by builder unit tests and by examiner checks.

Fixtures: {tool_name: [{"when": {arg: value, ...}, "returns": <any>} , ...]}. The first entry whose `when`
matches the call's arguments (a subset match) is returned; an entry with "error" raises it.
Calls that carry an idempotency_key are recorded (once per key) in `.effects`.
"""
from __future__ import annotations

import copy
import itertools
from typing import Any

from harness.world import WorldError, normalize_args


class ReplayWorld:
    def __init__(self, fixtures: dict[str, list[dict[str, Any]]], schemas: dict[str, dict[str, Any]]):
        self.fixtures = copy.deepcopy(fixtures)
        self._schemas = schemas
        self.calls: list[dict[str, Any]] = []
        self.effects: list[dict[str, Any]] = []
        self._keys: dict[str, Any] = {}
        self._ids = itertools.count(1)

    async def list_tools(self) -> list[dict[str, Any]]:
        return [{"name": n, "description": "", "inputSchema": s} for n, s in self._schemas.items()]

    async def call(self, tool: str, args: dict[str, Any] | None = None, **_: Any) -> Any:
        args = normalize_args(args)   # like the real client: channel names without "#"
        self.calls.append({"tool": tool, "args": args})
        if tool not in self._schemas:
            raise WorldError(tool, "unknown tool")
        # like the real world's MCP server: a call without a required argument is refused (extra ones are ignored)
        missing = [r for r in (self._schemas.get(tool) or {}).get("required") or [] if r not in args]
        if missing:
            self.calls.append({"tool": tool, "args": args, "refused": f"missing {missing}"})
            raise WorldError(tool, f"validation error: missing required arguments {missing}")
        key = args.get("idempotency_key")
        if key and key in self._keys:
            return self._keys[key]
        out = self._match(tool, args)
        if isinstance(out, dict) and "error" in out and len(out) == 1:
            err = WorldError(tool, str(out["error"]), transient="503" in str(out["error"]))
            err.scripted = True   # the world itself answered with this error (not a wrong call by the app)
            raise err
        if key:
            self._keys[key] = out
            self.effects.append({"tool": tool, "args": args})
        return out

    def _match(self, tool: str, args: dict[str, Any]) -> Any:
        for entry in self.fixtures.get(tool, []):
            when = entry.get("when") or {}
            if all(str(args.get(k)) == str(v) for k, v in when.items()):
                if entry.get("once"):
                    self.fixtures[tool].remove(entry)
                return copy.deepcopy(entry.get("error") and {"error": entry["error"]} or entry.get("returns"))
        if "idempotency_key" in ((self._schemas.get(tool) or {}).get("properties") or {}):
            return {"ok": True, "id": f"{tool}-{next(self._ids)}"}
        raise WorldError(tool, f"no fixture for {tool} with {args}")
