"""Deployment: each released version of each product runs as its own process on its own port.

App contract (any app the harness runs, generated or generic):
  app.json in the app directory: {"cmd": ["{python}", "-m", "..."] }   ({python} = this interpreter)
  GET  /health   -> 200 {"ok": true, "version": "..."}
  POST /deliver  {request_id, kind, virtual_now, payload} -> {status, summary}
Environment given to the app: APP_PORT, APP_VERSION, APP_PRODUCT_ID, APP_STATE_DIR (shared by all versions
of a product), WORLD_MCP_URL, WORLD_APP_TOKEN, model settings, HARNESS_RECORDS.
"""
from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import subprocess
import threading
import sys
from pathlib import Path
from typing import Any

import httpx

from harness.core import config, records, store

_procs: dict[tuple[str, str], subprocess.Popen] = {}
inflight: dict[tuple[str, str], int] = {}

MODEL_ENV = ("OPENROUTER_API_KEY", "OPENROUTER_PAID_API_KEY", "HARNESS_MODELS", "HARNESS_FREE_ONLY", "HARNESS_RPM", "HARNESS_BUILD_RPM",
             "HARNESS_REQUEST_CAP", "HARNESS_LIVE_RESERVE", "HARNESS_READER_MODELS",   # apps obey the run's cap too
             "SIMHOURS_MODEL_OPENAI_BASE_URL", "SIMHOURS_MODEL_ANTHROPIC_BASE_URL", "SIMHOURS_MODEL_API_KEY",
             "SIMHOURS_BUDGET_USD", "HARNESS_PAID_FALLBACK_USD", "HARNESS_PAID_FROM_START",
             "HARNESS_DELIVERY_TRIES", "HARNESS_MODEL_PROFILE", "HARNESS_PAID_CAP_USD", "HARNESS_ANTHROPIC_BASE_URL")


def model_env() -> dict[str, str]:
    """The model settings a child process gets. The Claude key only travels when the claude profile is on."""
    names = MODEL_ENV + (("ANTHROPIC_API_KEY",) if os.environ.get("HARNESS_MODEL_PROFILE", "").strip().lower()
                         == "claude" else ())
    env = {k: os.environ[k] for k in names if k in os.environ}
    # per-stage model choices (HARNESS_MODELS_RUNTIME, _READER, ...) reach the children too: names, no secrets
    return {**env, **{k: v for k, v in os.environ.items() if k.startswith("HARNESS_MODELS_")}}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def state_dir(product_id: str) -> Path:
    d = config.DATA / "products" / product_id / "state"
    d.mkdir(parents=True, exist_ok=True)
    return d


def start(product_id: str, version: str, app_dir: Path, world_url: str, app_token: str) -> int:
    manifest = json.loads((app_dir / "app.json").read_text())
    cmd = [sys.executable if part == "{python}" else part for part in manifest["cmd"]]
    port = free_port()
    env = {**{k: os.environ[k] for k in ("PATH", "HOME", "LANG") if k in os.environ}, **model_env()}
    env.update({
        "APP_PORT": str(port), "APP_VERSION": version, "APP_PRODUCT_ID": product_id,
        "APP_STATE_DIR": str(state_dir(product_id)), "APP_DIR": str(app_dir),
        "WORLD_MCP_URL": world_url, "WORLD_APP_TOKEN": app_token,
        "HARNESS_RECORDS": str(config.RECORDS), "HARNESS_DATA": str(config.DATA),
        "PYTHONPATH": str(config.ROOT), "PYTHONUNBUFFERED": "1",
        "HARNESS_NO_DOTENV": "1",   # agent-written code: only the model key above, never the .env file's other keys
    })
    log_dir = config.DATA / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)
    log = open(log_dir / f"{product_id}-{version}.log", "ab")
    proc = subprocess.Popen(cmd, cwd=app_dir, env=env, stdout=log, stderr=subprocess.STDOUT,
                            start_new_session=True)
    _procs[(product_id, version)] = proc
    store.put_version(product_id, version, port=port, pid=proc.pid, state="starting", app_dir=str(app_dir))
    records.append("ledger/deployments.jsonl", {"at": records.now_iso(), "product": product_id,
                                                "version": version, "event": "start", "port": port,
                                                "pid": proc.pid})
    return port


async def wait_healthy(product_id: str, version: str, timeout_s: float = 60) -> bool:
    v = store.get_version(product_id, version)
    if not v:
        return False
    deadline = asyncio.get_running_loop().time() + timeout_s
    async with httpx.AsyncClient(timeout=3) as c:
        while asyncio.get_running_loop().time() < deadline:
            proc = _procs.get((product_id, version))
            if proc is not None and proc.poll() is not None:
                break
            try:
                r = await c.get(f"http://127.0.0.1:{v['port']}/health")
                if r.status_code == 200 and r.json().get("version") == version:
                    store.put_version(product_id, version, state="healthy")
                    return True
            except (httpx.HTTPError, ValueError):
                pass
            await asyncio.sleep(0.5)
    store.put_version(product_id, version, state="unhealthy")
    return False


async def switch(product_id: str, new_version: str) -> str | None:
    """Blue-green: point traffic at the new (healthy) version. The old one keeps serving what it already
    has, then stops once it has no deliveries in flight."""
    p = store.get_product(product_id)
    old = p["live_version"] if p else None
    store.set_live(product_id, new_version)
    store.put_version(product_id, new_version, state="live")
    records.append("ledger/deployments.jsonl", {"at": records.now_iso(), "product": product_id,
                                                "event": "switch", "from": old, "to": new_version})
    if old and old != new_version:
        store.put_version(product_id, old, state="draining")
        asyncio.get_running_loop().create_task(_drain_and_stop(product_id, old))
    return old


# A draining version is stopped once nothing is in flight, and at the latest after this: longer than the harness
# waits for one delivery (traffic.APP_REQUEST_S), so no ticket still being worked is cut off.
DRAIN_MAX_S = float(config.env("HARNESS_DRAIN_MAX_S", "1860"))


async def _drain_and_stop(product_id: str, version: str, max_wait_s: float | None = None) -> None:
    max_wait_s = DRAIN_MAX_S if max_wait_s is None else max_wait_s
    waited = 0.0
    while inflight.get((product_id, version), 0) > 0 and waited < max_wait_s:
        await asyncio.sleep(1)
        waited += 1
    await asyncio.sleep(30)  # grace for anything that slipped in at the switch
    stop(product_id, version, reason=f"drained after {waited:.0f}s")


def stop(product_id: str, version: str, reason: str = "") -> None:
    proc = _procs.pop((product_id, version), None)
    if proc and proc.poll() is None:
        os.killpg(proc.pid, signal.SIGTERM)
        threading.Timer(20, _force_stop, args=(proc,)).start()   # it gets 20 s to finish, then it is killed
    elif proc is None:
        _stop_orphan(product_id, version)
    store.put_version(product_id, version, state="stopped")
    records.append("ledger/deployments.jsonl", {"at": records.now_iso(), "product": product_id,
                                                "version": version, "event": "stop", "reason": reason})


def _stop_orphan(product_id: str, version: str) -> None:
    """A version started before the harness restarted: no handle, but its process id is saved. It is stopped only if
    that process really is this version (its own settings say so), never another that got the same id."""
    v = store.get_version(product_id, version) or {}
    pid = v.get("pid")
    try:
        env = Path(f"/proc/{int(pid)}/environ").read_bytes().split(b"\0")
    except (TypeError, ValueError, OSError):
        return
    if f"APP_PRODUCT_ID={product_id}".encode() in env and f"APP_VERSION={version}".encode() in env:
        try:
            os.killpg(int(pid), signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass


def _force_stop(proc: subprocess.Popen) -> None:
    if proc.poll() is None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _run_ended(expires_at: Any) -> bool:
    """True when the run's tokens have expired (an expiry that is missing or unreadable counts as not ended)."""
    from datetime import datetime, timezone
    import time
    if not expires_at:
        return False
    try:
        t = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
    except ValueError:
        return False
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.timestamp() < time.time()


def _closed(product_id: str) -> bool:
    """Sim Hours answered "run_ended" to this product's app: the run is closed although its token has not expired.
    Larkspur try 5 closed at 22:09 with its token valid until 23:38; each harness restart in between brought its app
    back, and the app's catch-up sent Sim Hours more calls for a run that was over."""
    path = config.RECORDS / f"deliveries/world-calls/{product_id}.jsonl"
    try:
        with open(path, "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 400_000))
            return b"run_ended" in f.read()
    except OSError:
        return False


async def restore() -> None:
    """After a harness restart, bring each product's live version back if it is not answering."""
    for p in store.all_products():
        ver = p.get("live_version")
        if not ver:
            continue
        v = store.get_version(p["product_id"], ver)
        data: dict[str, Any] = p.get("data") or {}
        if not v or not data.get("world_url"):
            continue
        if _run_ended(data.get("expires_at")) or _closed(p["product_id"]):
            continue   # its run is over: the app would only call Sim Hours with an expired token (19 Dec advice)
        try:
            async with httpx.AsyncClient(timeout=2) as c:
                if (await c.get(f"http://127.0.0.1:{v['port']}/health")).status_code == 200:
                    continue
        except httpx.HTTPError:
            pass
        try:   # one broken product must not keep the others from coming back
            start(p["product_id"], ver, Path(v["app_dir"]), data["world_url"], data["app_token"])
            await wait_healthy(p["product_id"], ver)
        except Exception as e:
            records.append("ledger/deployments.jsonl", {"at": records.now_iso(), "product": p["product_id"],
                                                        "version": ver, "event": "restore_failed",
                                                        "error": f"{type(e).__name__}: {e}"[:300]})


def stop_all() -> None:
    for (pid, ver) in list(_procs):
        stop(pid, ver, reason="harness shutdown")
