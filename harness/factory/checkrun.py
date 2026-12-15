"""Run examiner checks against one built app, in a separate process.

    python -m harness.factory.checkrun <app_dir> <checks.json> <world_tools.json> <out.json> [--repeat-money 3]

app_dir holds app/ and mold/mold.yaml. Each check gets a fresh ReplayWorld and state; steps share them.
Money checks run `repeat_money` times (pass^k). The model reader is live unless HARNESS_CHECK_READER=off.
"""
from __future__ import annotations

import argparse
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
from harness.apphost.state import State
from harness.apphost.testing import make_ctx


def _num_eq(a: Any, b: Any) -> bool:
    """Numbers to the cent; ids exactly; text (anything with a space) by fragment: the expected text must
    appear in the actual text, so a check can ask for "R9" or "$172.00" without fixing the whole wording."""
    try:
        return abs(float(a) - float(b)) < 0.005
    except (TypeError, ValueError):
        actual, want = str(a).strip().lower(), str(b).strip().lower()
        if " " in actual or " " in want:
            return want in actual
        return actual == want


def _matches(effect: dict[str, Any], want: dict[str, Any]) -> bool:
    if effect["tool"] != want.get("tool"):
        return False
    return all(k in effect["args"] and _num_eq(effect["args"][k], v)
               for k, v in (want.get("args") or {}).items() if k != "idempotency_key")


def _shown(e: dict[str, Any]) -> dict[str, Any]:
    return {"tool": e["tool"], **{k: v for k, v in e["args"].items() if k != "idempotency_key"}}


def _changes(schemas: dict[str, Any], tool: Any) -> bool:
    """A tool that changes something takes an idempotency key; a read tool does not. An expected read is
    matched against every call the app made, a change against the recorded side effects."""
    return "idempotency_key" in ((schemas.get(str(tool)) or {}).get("properties") or {})


def _merge(own: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    merged = {k: list(v) for k, v in (own or {}).items()}
    for tool, entries in (base or {}).items():
        merged[tool] = merged.get(tool, []) + list(entries)
    return merged


async def run_check(handle: Any, check: dict[str, Any], schemas: dict[str, Any], mold: dict[str, Any],
                    base: dict[str, Any] | None = None) -> dict[str, Any]:
    world = ReplayWorld(_merge(check.get("fixtures") or {}, base or {}), schemas)
    with tempfile.TemporaryDirectory() as tmp:
        state = State(Path(tmp) / "s.sqlite3")
        problems: list[str] = []   # full detail, for the ledger
        public: list[str] = []     # for the builder: what was observed, never the expected values
        for i, step in enumerate(check.get("steps") or []):
            before, before_calls = len(world.effects), len(world.calls)
            d = {"request_id": f"rq-{check['id']}-{i}", **(step.get("delivery") or {})}
            ctx, _ = make_ctx(d, {}, schemas, mold, tmp, state=state, world=world)
            try:
                res = await asyncio.wait_for(handle(ctx), timeout=90)
            except Exception as e:
                problems.append(f"step {i}: app raised {type(e).__name__}: {str(e)[:200]}")
                public.append(f"a {d.get('kind')} delivery made the app raise {type(e).__name__}: {str(e)[:200]}")
                continue
            exp = step.get("expect") or {}
            new = world.effects[before:]
            reads = world.calls[before_calls:]   # every call, reads included (effects are only the changes)
            want_status = exp.get("delivery_status") or exp.get("status")
            if want_status and (res or {}).get("status") not in want_status:
                problems.append(f"step {i}: status {(res or {}).get('status')} not in {want_status}")
                public.append(f"a {d.get('kind')} delivery ended with status {(res or {}).get('status')}, "
                              f"which the rule does not allow here")
            seen = [_shown(e) for e in new]
            seen_reads = [_shown(e) for e in reads]
            for want in exp.get("effects") or []:
                is_change = _changes(schemas, want.get("tool"))
                pool, did = (new, seen) if is_change else (reads, seen_reads)
                if not any(_matches(e, want) for e in pool):
                    what = "changes" if is_change else "calls"
                    public.append(f"a {d.get('kind')} delivery did not lead to the required {want.get('tool')} "
                                  f"call with the right arguments; the app's {what}: {did}")
                    problems.append(f"step {i}: expected {want.get('tool')} {want.get('args') or ''}; got {did}")
            for bad in exp.get("forbid") or []:
                if any(_matches(e, bad) for e in new):
                    problems.append(f"step {i}: must not call {bad.get('tool')} {bad.get('args') or ''}")
                    public.append(f"a {d.get('kind')} delivery led to a {bad.get('tool')} call the rule forbids")
        return {"id": check["id"], "rules": check.get("rules", []), "money": bool(check.get("money")),
                "ok": not problems, "problems": problems, "public": public}


async def main_async(a: argparse.Namespace) -> None:
    app_dir = Path(a.app_dir).resolve()
    sys.path.insert(0, str(app_dir))
    mold = yaml.safe_load((app_dir / "mold" / "mold.yaml").read_text())
    schemas = {t["name"]: t.get("inputSchema") or {} for t in json.loads(Path(a.tools).read_text())}
    checks = json.loads(Path(a.checks).read_text())
    base_file = Path(a.checks).with_name("base_fixtures.json")
    base = json.loads(base_file.read_text()) if base_file.exists() else {}
    try:
        handle = importlib.import_module("app.handlers").handle
    except Exception:
        Path(a.out).write_text(json.dumps({"import_error": traceback.format_exc()[-2000:], "results": []}))
        return
    results = []
    for c in checks:
        if c.get("shape_mismatch") or c.get("set_aside") or c.get("superseded_by"):
            continue   # bad test data, or written before a change that made it outdated; listed in COVERAGE.md
        runs = [await run_check(handle, c, schemas, mold, base) for _ in range(a.repeat_money if c.get("money") else 1)]
        r = runs[0] if all(x["ok"] for x in runs) else next(x for x in runs if not x["ok"])
        r["runs"], r["passed_runs"] = len(runs), sum(1 for x in runs if x["ok"])
        r["ok"] = r["passed_runs"] == r["runs"]
        results.append(r)
    Path(a.out).write_text(json.dumps({"results": results}, indent=1))


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("app_dir")
    p.add_argument("checks")
    p.add_argument("tools")
    p.add_argument("out")
    p.add_argument("--repeat-money", type=int, default=3)
    asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    main()
