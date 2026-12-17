"""Practice smoke run: the gated app handles a few deliveries against the PRACTICE copy before release.

The brief's flow: "builds, tests against the practice services, deploys" (line 46). Shallow on purpose:
2-3 deliveries built from the scenario brief and real practice ids. It blocks a release only when the app
crashes or errors; there is no answer key for practice cases, so outcomes are recorded, not judged.
The app runs in its own process with throwaway state, on the factory token (practice copy only), and the
practice copy is reset afterwards (practice_reset, brief line 95).
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import httpx

from harness import deploy
from harness.core import config, records
from harness.models import llm, routing
from harness.world import World, WorldError

ERROR_MARKERS = ("app error", "stopped by the money guard")


async def plan_deliveries(product_id: str, brief: str, samples: dict[str, Any], mold: dict[str, Any],
                          virtual_now: str) -> list[dict[str, Any]]:
    prompt = f"""Write 3 realistic test deliveries for a client's app, using ONLY ids and values that appear in the
real practice data below, and the payload shapes the scenario brief describes.

Scenario brief: {brief[:6000] or '(none)'}
Real practice data: {json.dumps(samples, default=str)[:6000]}
Event kinds in the mold: {json.dumps(mold.get('event_kinds'), default=str)[:1500]}
Virtual time to use: {virtual_now or '(any recent ISO time)'}

Reply with JSON only: {{"deliveries": [{{"kind": "...", "virtual_now": "...", "payload": {{}}}}]}}"""
    r = await llm.chat([{"role": "system", "content": "You write realistic test inputs. JSON only."},
                        {"role": "user", "content": prompt}],
                       purpose="smoke.plan", product=product_id, stage="evaluate", max_tokens=3000,
                       timeout_s=180, models=routing.route("analyse")["models"])
    out = llm.parse_json(r.text).get("deliveries", [])
    return [d for d in out if isinstance(d, dict) and d.get("kind")][:3]


async def run(product_id: str, staging: Path, world_url: str, factory_token: str, brief: str,
              samples: dict[str, Any], mold: dict[str, Any], virtual_now: str) -> dict[str, Any]:
    """Returns {"ok": bool, "skipped": str | None, "results": [...]}."""
    if not samples and not brief:
        return _record(product_id, staging, {"ok": True, "skipped": "no practice data or brief to build inputs from",
                                             "results": []})
    try:
        deliveries = await plan_deliveries(product_id, brief, samples, mold, virtual_now)
    except Exception as e:
        return _record(product_id, staging, {"ok": True, "skipped": f"could not plan inputs: {type(e).__name__}",
                                             "results": []})
    if not deliveries:
        return _record(product_id, staging, {"ok": True, "skipped": "no inputs planned", "results": []})

    port = deploy.free_port()
    with tempfile.TemporaryDirectory() as state:
        env = {**{k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}, **deploy.model_env()}
        env.update({"APP_PORT": str(port), "APP_VERSION": "smoke", "APP_PRODUCT_ID": f"{product_id}-smoke",
                    "APP_STATE_DIR": state, "APP_DIR": str(staging), "WORLD_MCP_URL": world_url,
                    "WORLD_APP_TOKEN": factory_token,          # practice copy only
                    "APP_BACKUP": "0",   # a crash must show here, never be rescued
                    "HARNESS_RECORDS": str(config.DATA / "smoke-records"), "HARNESS_DATA": str(config.DATA),
                    "PYTHONPATH": f"{staging}:{config.ROOT}", "PYTHONUNBUFFERED": "1",
                    "HARNESS_NO_DOTENV": "1"})
        log = open(staging.parent / f"{staging.name}-smoke.log", "ab")
        proc = subprocess.Popen([sys.executable, "-m", "harness.apphost.server"], cwd=staging, env=env,
                                stdout=log, stderr=subprocess.STDOUT, start_new_session=True)
        results: list[dict[str, Any]] = []
        try:
            async with httpx.AsyncClient(timeout=150) as c:
                for _ in range(60):     # wait for health
                    try:
                        if (await c.get(f"http://127.0.0.1:{port}/health")).status_code == 200:
                            break
                    except httpx.HTTPError:
                        pass
                    await asyncio.sleep(0.5)
                for i, d in enumerate(deliveries):
                    body = {"request_id": f"smoke-{i}", **d}
                    try:
                        res = (await c.post(f"http://127.0.0.1:{port}/deliver", json=body)).json()
                    except (httpx.HTTPError, ValueError) as e:
                        res = {"status": "error", "summary": f"app error: no answer ({type(e).__name__})"}
                    results.append({"delivery": d, "result": res})
        finally:
            if proc.poll() is None:
                os.killpg(proc.pid, signal.SIGTERM)
    try:
        await World(world_url, factory_token, label=f"smoke:{product_id}").call("practice_reset", {})
        reset = "done"
    except WorldError as e:
        reset = f"failed: {e.message[:120]}"
    crashed = [r for r in results if any(m in str((r["result"] or {}).get("summary", "")).lower()
                                         for m in ERROR_MARKERS) or (r["result"] or {}).get("status") == "error"]
    return _record(product_id, staging, {"ok": not crashed, "skipped": None, "results": results,
                                         "crashed": len(crashed), "practice_reset": reset})


def _record(product_id: str, staging: Path, out: dict[str, Any]) -> dict[str, Any]:
    records.append("ledger/smoke.jsonl", {"at": records.now_iso(), "product": product_id, "build": staging.name,
                                          **{k: v for k, v in out.items() if k != "results"},
                                          "results": [{"kind": r["delivery"].get("kind"),
                                                       "status": (r["result"] or {}).get("status"),
                                                       "summary": str((r["result"] or {}).get("summary"))[:300]}
                                                      for r in out.get("results", [])]})
    return out


def feedback(out: dict[str, Any]) -> str:
    lines = ["# Practice run findings", "", "On the client's practice systems, these deliveries made the app fail:"]
    for r in out.get("results", []):
        s = str((r["result"] or {}).get("summary", ""))
        if any(m in s.lower() for m in ERROR_MARKERS) or (r["result"] or {}).get("status") == "error":
            lines.append(f"- a {r['delivery'].get('kind')} delivery with payload "
                         f"{json.dumps(r['delivery'].get('payload'), default=str)[:300]}: {s[:300]}")
    return "\n".join(lines) + "\n"
