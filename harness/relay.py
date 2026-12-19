"""Relay transport: the harness connects out to Sim Hours, so it needs no public address (contract guide,
"Relay transport (behind NAT)"; the lead tutor recommended it on 15 Dec).

    POST https://<sim hours>/api/mcp/relay   (MCP over Streamable HTTP, Authorization: Bearer <swrelay.v1.…>)
    loop: endpoint_inbox_next(wait_s=20) -> endpoint_inbox_ack(message_id) -> handle -> endpoint_reply
    kinds: call (a front-door tool call), health, probe, webhook (the world's outbound webhooks)

Every item is handled by the same functions as the HTTPS front door (describe, submit_order, order_status,
deliver) and the same webhook path (harness/hooks.py), so both transports behave the same. Nothing over the
relay is Standard-Webhooks signed: the relay key authenticates both sides.

The guide does not show the exact JSON of an inbox item (Swan: "not covered by the docs"), so items are
read tolerantly (several likely field names) and every item is logged with its secrets removed
(ledger/relay-items.jsonl) so the first real connection shows the true shape. Unacknowledged items come back
after 30 s with the same message_id; we acknowledge at once and answer a repeat with the first output.
"""
from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import re
import threading
import time
from typing import Any

from harness.core import config, records
from harness.world import World, WorldError, _result_data, next_wait

# The relay allows at most 4 long-polls per endpoint, and a dropped session's polls stay counted for up to WAIT_S.
# With 3 pollers a reconnect went over 4 ("relay_too_many_polls", 16 Dec) and each refusal triggered another
# reconnect. 2 pollers leave room for the old session's polls to expire.
POLLERS = 2
WAIT_S = 20


def _wait_s() -> int:
    """HARNESS_RELAY_WAIT_S overrides the long-poll wait (19 Dec: 20 s polls failed at their timeout)."""
    try:
        v = int(config.env("HARNESS_RELAY_WAIT_S") or WAIT_S)
    except ValueError:
        return WAIT_S
    return v if 1 <= v <= 60 else WAIT_S


WAIT_S = _wait_s()
SECRET_KEYS = re.compile(r"(token|secret|key|password|authorization)", re.I)
_replied: dict[str, dict[str, Any]] = {}   # message_id -> what we replied (a repeat gets the same reply)
_lock = threading.Lock()


def relay_url() -> str:
    base = config.env("SIMHOURS_BASE_URL", "https://simhours.10academy.org").rstrip("/")
    return config.env("SIMHOURS_RELAY_URL") or f"{base}/api/mcp/relay"


def redact(x: Any) -> Any:
    if isinstance(x, dict):
        return {k: ("<redacted>" if SECRET_KEYS.search(str(k)) and k != "idempotency_key" else redact(v))
                for k, v in x.items()}
    if isinstance(x, list):
        return [redact(v) for v in x]
    return x


def _first(d: dict[str, Any], *names: str) -> Any:
    for n in names:
        if isinstance(d, dict) and d.get(n) not in (None, ""):
            return d[n]
    return None


def parse_call(item: dict[str, Any]) -> tuple[str | None, dict[str, Any]]:
    """(tool name, arguments) from a call item, whatever the exact field names turn out to be."""
    for holder in (item, item.get("call"), item.get("request"), item.get("message"), item.get("body"),
                   item.get("payload")):
        if isinstance(holder, str):
            try:
                holder = json.loads(holder)
            except json.JSONDecodeError:
                continue
        if not isinstance(holder, dict):
            continue
        params = holder.get("params") if isinstance(holder.get("params"), dict) else {}
        name = _first(holder, "tool", "name", "tool_name") or _first(params, "name", "tool")
        args = _first(holder, "arguments", "args", "input") or _first(params, "arguments", "args", "input") or {}
        if name and holder.get("method") in (None, "tools/call") and isinstance(args, dict):
            return str(name), args
    return None, {}


def parse_webhook(item: dict[str, Any]) -> tuple[str | None, str, dict[str, Any] | None]:
    """(product_id, webhook_id, envelope {"type", "timestamp", "data"}) from a webhook item."""
    env: Any = None
    for k in ("envelope", "webhook", "body", "payload", "event", "message"):
        v = item.get(k)
        if isinstance(v, str):
            try:
                v = json.loads(v)
            except json.JSONDecodeError:
                continue
        if isinstance(v, dict) and ("type" in v or "data" in v):
            env = v
            break
    if env is None and "type" in item and "data" in item:
        env = {k: item[k] for k in ("type", "timestamp", "data") if k in item}
    wid = str(_first(item, "webhook_id", "webhook-id", "id") or item.get("message_id") or "")
    pid = _first(item, "product_id") or (_first(env or {}, "product_id") if env else None)
    if not pid:
        run = _first(item, "run_id") or _first(env or {}, "run_id") or _first((env or {}).get("data") or {}, "run_id")
        pid = _product_for_run(str(run)) if run else _only_product()
    return (str(pid) if pid else None), wid, env


def _product_for_run(run_id: str) -> str | None:
    from harness.core import store
    with store._lock:
        row = store.db().execute("SELECT product_id FROM products WHERE run_id=? ORDER BY created_at DESC",
                                 (run_id,)).fetchone()
    return row[0] if row else None


def _only_product() -> str | None:
    """With one open run per endpoint (max_open_runs: 1), the newest product is the one being served."""
    from harness.core import store
    with store._lock:
        row = store.db().execute("SELECT product_id FROM products ORDER BY created_at DESC").fetchone()
    return row[0] if row else None


def note_item_deadline(item: dict[str, Any]) -> None:
    """Tell the traffic channel when a delivery's answer is due (the relay item's deadline_ms)."""
    from harness import traffic
    name, args = parse_call(item)
    dl = item.get("deadline_ms")
    if name == "deliver" and isinstance(args, dict) and args.get("request_id") and isinstance(dl, (int, float)):
        traffic.note_deadline(str(args["request_id"]), float(dl) / 1000.0)


async def handle(item: dict[str, Any]) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """(output, error) for one inbox item."""
    from harness import frontdoor, hooks
    kind = str(_first(item, "kind", "type") or "").lower()
    if kind in ("health", "probe", "ping"):
        return frontdoor.describe().model_dump(), None
    if kind != "webhook" and isinstance(item.get("data"), dict) and "." in str(item.get("type") or ""):
        kind = "webhook"   # an envelope delivered as the item itself
    if kind == "webhook":
        pid, wid, env = parse_webhook(item)
        if not pid or env is None:
            return None, {"code": "unknown_product" if env is not None else "bad_webhook"}
        return hooks.accept(pid, wid, env), None
    name, args = parse_call(item)
    try:
        note_item_deadline(item)
    except Exception:   # never let a malformed deadline stop the delivery
        pass
    tools = {"describe": frontdoor.describe, "submit_order": frontdoor.submit_order,
             "order_status": frontdoor.order_status, "deliver": frontdoor.deliver}
    if name not in tools:
        return None, {"code": "unknown_tool" if name else "unreadable_item"}
    known = inspect.signature(tools[name]).parameters
    args = {k: v for k, v in args.items() if k in known}   # a field we do not know is ignored, not refused
    try:
        out = tools[name](**args)
        if asyncio.iscoroutine(out):
            out = await out
    except TypeError:
        return None, {"code": "bad_arguments"}
    return (out.model_dump() if hasattr(out, "model_dump") else out), None


class RelaySession:
    """One MCP connection to the relay, kept open for the whole loop. Opening one costs about 2 s (initialize
    and the first round trip), and a health item must be answered within 5 s: a new connection for each ack
    and reply made Check health time out (7.8 s, 15 Dec)."""

    def __init__(self, url: str, key: str):
        self._world = World(url, key, label="relay", log_path=None)
        self.client: Any = None

    @contextlib.asynccontextmanager
    async def open(self):
        async with self._world._client() as c:
            self.client = c
            try:
                yield self
            finally:
                self.client = None

    async def call(self, tool: str, args: dict[str, Any], **_: Any) -> Any:
        if self.client is None:   # not opened (one-off use): fall back to a connection per call
            return await self._world.call(tool, args, retries=0)
        res = await self.client.call_tool(tool, args)
        data = _result_data(res)
        if res.is_error:
            raise WorldError(tool, (data if isinstance(data, str) else json.dumps(data))[:500], False)
        return data


class Relay:
    def __init__(self, key: str, url: str | None = None):
        self.world: Any = RelaySession(url or relay_url(), key)

    async def _one(self, item: dict[str, Any]) -> None:
        mid = str(_first(item, "message_id", "id") or "")
        records.append("ledger/relay-items.jsonl", {"at": records.now_iso(), "message_id": mid,
                                                    "keys": sorted(item), "item": redact(item)})
        with _lock:
            prior = _replied.get(mid)
        t0 = time.monotonic()
        if prior is None:
            try:
                output, error = await handle(item)
            except Exception as e:   # never leave an item unanswered
                output, error = None, {"code": "harness_error", "detail": type(e).__name__}
            prior = {"output": output} if error is None else {"error": error}
            with _lock:
                _replied[mid] = prior
        handle_s = round(time.monotonic() - t0, 3)   # the harness's own time on this item
        last = ""
        for _ in range(3):
            t1 = time.monotonic()
            try:
                res = await self.world.call("endpoint_reply", {"message_id": mid, **prior})
                records.append("ledger/relay-replies.jsonl", {"at": records.now_iso(), "message_id": mid,
                                                              "status": res, "error": prior.get("error"),
                                                              "handle_s": handle_s,
                                                              "reply_s": round(time.monotonic() - t1, 3)})
                return
            except WorldError as e:
                last = e.message
                break   # the relay refused it: retrying will not help
            except Exception as e:
                last = f"{type(e).__name__}: {e}"
                await asyncio.sleep(0.5)
        records.append("ledger/relay-replies.jsonl", {"at": records.now_iso(), "message_id": mid,
                                                      "reply_failed": last[:300], "handle_s": handle_s})

    async def _ack(self, mid: Any) -> None:
        try:
            await self.world.call("endpoint_inbox_ack", {"message_id": mid})
        except Exception:
            pass   # unacknowledged items come back after 30 s; the repeat gets the same reply

    async def poller(self, n: int) -> None:
        failures = 0
        while True:
            try:
                res = await self.world.call("endpoint_inbox_next", {"wait_s": WAIT_S})
                failures = 0
            except Exception as e:
                records.append("ledger/relay-errors.jsonl", {"at": records.now_iso(), "poller": n,
                                                             "error": f"{type(e).__name__}: {e}"[:300]})
                if "relay_too_many_polls" in str(e):
                    # not a broken connection: old polls are still counted; wait for them to expire, never reconnect
                    await asyncio.sleep(5 + 3 * n)
                    continue
                failures += 1
                if failures >= 3:
                    raise   # the connection is broken: start_in_thread reconnects
                await asyncio.sleep(next_wait(2 ** failures))
                continue
            item = res.get("item") if isinstance(res, dict) else None
            if not isinstance(item, dict):
                continue
            loop = asyncio.get_running_loop()
            mid = _first(item, "message_id", "id")
            if mid is not None:   # acknowledge alongside the work, not before it: every round trip counts
                loop.create_task(self._ack(mid))
            loop.create_task(self._one(item))

    async def run(self) -> None:
        async with self.world.open():
            await asyncio.gather(*(self.poller(i) for i in range(POLLERS)))


def crash_wait(crashes: int, ran_s: float) -> float:
    """Seconds before reconnecting after the relay loop's `crashes`-th crash in a row: 2, 4, 8, 16, then 30, with
    a little randomness (Sim Hours, 19 Dec: instant retry loops made the outage worse). A loop that had been
    running for a minute or more was healthy, so it starts again from 2 s."""
    n = 1 if ran_s >= 60 else max(1, crashes)
    return next_wait(2 ** n)


def start_in_thread(key: str) -> threading.Thread:
    """Run the relay loop on its own event loop thread (front-door tools hand work to the engine loop)."""
    def main() -> None:
        crashes = 0
        while True:   # a crashed loop restarts: the relay must keep polling for the whole run
            began = time.monotonic()
            try:
                asyncio.run(Relay(key).run())
            except Exception as e:
                ran = time.monotonic() - began
                crashes = 1 if ran >= 60 else crashes + 1
                records.append("ledger/relay-errors.jsonl", {"at": records.now_iso(), "loop_crash": repr(e)[:300]})
                time.sleep(crash_wait(crashes, ran))
    t = threading.Thread(target=main, name="relay", daemon=True)
    t.start()
    return t
