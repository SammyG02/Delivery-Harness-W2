"""Client for the Sim Hours world (an MCP server). The token goes in the Authorization header, and also
as a `token` argument when a tool's schema asks for one."""
from __future__ import annotations

import asyncio
import contextlib
import json
import random
import re
import time
from typing import Any

from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import create_mcp_http_client

from harness.core import records

TRANSIENT = ("unavailable", "temporarily", "timeout", "timed out", "try again", "rate limit", "rate-limited",
             "brownout", "overloaded")
# a status code counts only on its own ("503 Service Unavailable", "error 429"), never inside an id: "no such
# order HT-5030" or "ticket T-429 not found" are permanent and must not be retried for minutes
_STATUS = re.compile(r"(?<![\w-])(429|50[234])(?![\w-])")


def is_transient(text: str) -> bool:
    t = text.lower()
    return any(s in t for s in TRANSIENT) or bool(_STATUS.search(t))


def describe_error(e: BaseException) -> str:
    """The real reason inside an error. The MCP client wraps every failure in nested ExceptionGroups whose text
    is only "unhandled errors in a TaskGroup"; open them and name the innermost errors instead."""
    leaves: list[str] = []

    def walk(x: BaseException) -> None:
        if isinstance(x, BaseExceptionGroup):
            for sub in x.exceptions:
                walk(sub)
            return
        text = f"{type(x).__name__}: {x}".strip()
        if text not in leaves:
            leaves.append(text)

    walk(e)
    return "; ".join(leaves)


def _without_channel_hash(args: dict[str, Any] | None, e: "WorldError") -> dict[str, Any] | None:
    """The same arguments with '#' taken off the channel, when the world refused the channel and it began with '#'.
    19 Dec, a friend's Larkspur run: team chat takes "accounts", and "#accounts" fails with channel_unknown. People
    write channels with '#', so an app may pass one on. Nothing moved (the call was refused), so the same key is safe."""
    ch = (args or {}).get("channel")
    if e.transient or not isinstance(ch, str) or not ch.strip().startswith("#") or "channel" not in e.message.lower():
        return None
    return {**(args or {}), "channel": ch.strip().lstrip("#")}


# 19 Dec, Sim Hours after the outage: "once a run is closed or its token returns 401 or expired, stop polling and
# calling with it". A 401 pauses all use of that token; a live run's token never gets one.
TOKEN_REFUSED_PAUSE_S = 120.0


MAX_WAIT_S = 30.0          # longest wait between retries (Sim Hours, 19 Dec: "up to about 30 s")
MAX_RETRY_AFTER_S = 60.0   # a Retry-After is honoured, but never parks a call for minutes


def next_wait(delay: float, retry_after: float | None = None) -> float:
    """Seconds to wait before the next try: the growing delay (capped) plus up to 25% randomness, so many clients
    do not retry in step; at least the server's Retry-After when it sent one."""
    base = min(float(delay), MAX_WAIT_S)
    wait = base * (1 + random.uniform(0, 0.25))
    if retry_after:
        wait = max(wait, min(float(retry_after), MAX_RETRY_AFTER_S))
    return wait


def _cut(text: str) -> str:
    """An error's text for the records: 500 characters, or 6000 when it carries Sim Hours' grade (sent with
    run_ended), so the whole grade is kept (Larkspur try 2: availability, change and consistency were cut off)."""
    return text[:6000] if '"grade"' in text else text[:500]


class WorldError(Exception):
    def __init__(self, tool: str, message: str, transient: bool = False):
        super().__init__(f"{tool}: {message}")
        self.tool, self.message, self.transient = tool, message, transient


class World:
    def __init__(self, mcp_url: str, token: str, label: str = "world", log_path: str | None = None,
                 transient_window_s: float = 0.0, max_in_flight: int = 0):
        """transient_window_s: keep retrying temporary errors (503, network) for this long, beyond the fixed
        retries. Live apps use a long window: in rehearsal 3 a 15-second help-desk outage outlasted the
        ~15 s of fixed retries and six tickets were never handled. The front door answers "deferred" at the
        deadline and lets the app finish, so waiting out an outage loses nothing."""
        self.url, self.token, self.label, self.log_path = mcp_url, token, label, log_path
        self.transient_window_s = transient_window_s
        self._schemas: dict[str, dict[str, Any]] | None = None
        self.last_http_error: str | None = None   # what Sim Hours answered the last refused request with
        self.refused_until = 0.0   # after a 401 the token is not used again before this (time.monotonic())
        # at most this many calls in flight at once (0: no cap). 19 Dec, Larkspur try 2: an app working on 112
        # tickets at once sent ~100 calls a minute and Sim Hours answered 429 "too many requests; slow down".
        self.max_in_flight = max(0, int(max_in_flight))
        self._sem: asyncio.Semaphore | None = None
        self.retry_after: float | None = None   # seconds, from the last refused response's Retry-After

    def _limit(self) -> Any:
        if not self.max_in_flight:
            return contextlib.nullcontext()
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.max_in_flight)
        return self._sem

    def _client(self) -> Client:
        http = create_mcp_http_client(headers={"Authorization": f"Bearer {self.token}"})
        http.event_hooks = {"request": [], "response": [self._on_response]}
        return Client(streamable_http_client(self.url, http_client=http), read_timeout_seconds=60)

    async def _on_response(self, response: Any) -> None:
        """Keep the status and the start of the body of any refused request: the MCP client turns them into
        "Server returned an error response" and drops both (19 Dec, contract check 01a28d76)."""
        if response.status_code < 400:
            return
        try:
            ra = response.headers.get("retry-after")
            self.retry_after = float(ra) if ra else None
        except ValueError:
            self.retry_after = None
        try:
            body = (await response.aread()).decode("utf-8", "replace").strip()
        except Exception as e:  # the body itself may fail to arrive
            body = f"(body unreadable: {type(e).__name__})"
        self.last_http_error = f"HTTP {response.status_code} {response.reason_phrase}: {body[:300]}".strip()
        if response.status_code == 401:   # the token is expired or the run closed (Sim Hours, 19 Dec): stop using it
            self.refused_until = time.monotonic() + TOKEN_REFUSED_PAUSE_S

    def _refused(self, tool: str) -> None:
        if self.refused_until == float("inf"):
            raise WorldError(tool, "not called: Sim Hours said this run has ended", False)
        if time.monotonic() < self.refused_until:
            raise WorldError(tool, f"not called: Sim Hours refused this token (401) less than "
                                   f"{int(TOKEN_REFUSED_PAUSE_S)} s ago; the run is probably over", False)

    def _run_over(self, text: str) -> bool:
        """Sim Hours said the run has ended: never worth retrying, and the token is paused like after a 401
        (Sim Hours, 19 Dec: stop calling once a run is closed)."""
        if "run_ended" in text or "the run has ended" in text:
            self.refused_until = float("inf")   # for good: the run is over (Larkspur try 2 called on after close)
            return True
        return False

    def _transient(self, text: str) -> bool:
        return not self._run_over(text) and is_transient(text)

    def _why(self, e: BaseException) -> str:
        why = describe_error(e)
        return f"{self.last_http_error} | {why}" if self.last_http_error else why

    async def list_tools(self, retries: int = 3, wait_out: bool = False) -> list[dict[str, Any]]:
        """The world's tools, with a few quick retries (about 7 s). wait_out=True also waits out an outage for the
        client's transient window: the fallback app's first step on a ticket is this list, and one Sim Hours
        hiccup failed two tickets at once (19 Dec contract check 01a28dec). Callers with their own retry loop
        (built apps, the smoke test's unreachable practice world) keep the short form."""
        delay, attempt = 1.0, 0
        until = time.monotonic() + (self.transient_window_s if wait_out else 0.0)
        while True:
            self._refused("list_tools")
            self.last_http_error = None
            try:
                async with self._limit():
                    async with self._client() as c:
                        res = await c.list_tools()
                break
            except Exception as e:
                self._log("list_tools", {}, None, attempt, self._why(e)[:1000])
                if (attempt >= retries and time.monotonic() + delay > until) or time.monotonic() < self.refused_until:
                    raise
            await asyncio.sleep(next_wait(delay, self.retry_after))
            self.retry_after = None
            delay, attempt = min(delay * 2, MAX_WAIT_S), attempt + 1
        tools = [{"name": t.name, "description": t.description or "", "inputSchema": t.input_schema,
                  "outputSchema": getattr(t, "output_schema", None)} for t in res.tools]
        self._schemas = {t["name"]: t["inputSchema"] for t in tools}
        return tools

    async def list_resources(self) -> list[dict[str, Any]]:
        """MCP resources the world offers (for example a scenario brief). Empty if it offers none."""
        try:
            async with self._client() as c:
                res = await c.list_resources()
            return [{"uri": str(r.uri), "name": r.name, "description": getattr(r, "description", None),
                     "mimeType": getattr(r, "mime_type", None)} for r in res.resources]
        except Exception:
            return []

    async def read_resource(self, uri: str) -> str:
        async with self._client() as c:
            res = await c.read_resource(uri)
        return "\n".join(getattr(x, "text", "") or "" for x in res.contents)

    async def call(self, tool: str, args: dict[str, Any] | None = None, *, retries: int = 4,
                   context: dict[str, Any] | None = None) -> Any:
        """Call a world tool; a channel refused because it was written with '#' is tried once without it."""
        try:
            return await self._call(tool, args, retries=retries, context=context)
        except WorldError as e:
            plain = _without_channel_hash(args, e)
            if plain is None:
                raise
            return await self._call(tool, plain, retries=retries, context=context)

    async def _call(self, tool: str, args: dict[str, Any] | None = None, *, retries: int = 4,
                    context: dict[str, Any] | None = None) -> Any:
        """Call a world tool. Transient errors (503 and the like) are retried with backoff.
        Safe to retry because every call that changes something carries a fixed idempotency_key."""
        args = normalize_args(args)
        if self._schemas is None:
            try:
                await self.list_tools()
            except Exception:
                self._schemas = {}
        props = ((self._schemas or {}).get(tool) or {}).get("properties", {})
        if "token" in props and "token" not in args:
            args["token"] = self.token
        delay = 1.0
        last: WorldError | None = None
        until = time.monotonic() + self.transient_window_s
        attempt = -1
        while True:
            attempt += 1
            final = attempt >= retries and time.monotonic() + delay > until
            self._refused(tool)
            self.last_http_error = None
            try:
                async with self._limit():
                    async with self._client() as c:
                        res = await c.call_tool(tool, args)
                data = _result_data(res)
                data, env_error = unwrap_envelope(data)
                if env_error is None:
                    data, env_error = unwrap_response(data)
                if env_error is not None and not res.is_error:
                    raise WorldError(tool, _cut(env_error), self._transient(env_error))
                if res.is_error:
                    text = json.dumps(data) if not isinstance(data, str) else data
                    if data in (None, "", "null"):   # 16 Dec: teamchat_post failed as "null"; keep the raw reply
                        raw = [getattr(c, "text", None) or repr(c) for c in (res.content or [])]
                        text = f"no reason given (raw: {raw!r}; structured: {res.structured_content!r})"
                    transient = not self._run_over(text) and (is_transient(text) or _bare(text, tool))
                    raise WorldError(tool, _cut(text), transient)
                self._log(tool, args, data, attempt, None)
                return data
            except WorldError as e:
                last = e
                self._log(tool, args, None, attempt, e.message)
                if not e.transient or final:
                    raise
            except Exception as e:  # network or protocol errors: treat as transient
                last = WorldError(tool, self._why(e)[:500], True)
                self._log(tool, args, None, attempt, last.message)
                if final:
                    raise last from e
            await asyncio.sleep(next_wait(delay, self.retry_after))
            self.retry_after = None
            delay = min(delay * 2, MAX_WAIT_S)

    def _log(self, tool: str, args: dict[str, Any], data: Any, attempt: int, error: str | None) -> None:
        if not self.log_path:
            return
        safe_args = {k: v for k, v in args.items() if k != "token"}
        records.append(self.log_path, {"at": records.now_iso(), "who": self.label, "tool": tool,
                                       "args": safe_args, "attempt": attempt, "error": error,
                                       "result": data if error is None else None})


ENVELOPE_KEYS = {"ok", "data", "error", "grade"}


def unwrap_envelope(data: Any) -> tuple[Any, str | None]:
    """The real Sim Hours world answers every tool as {"ok", "data", "error", "grade"} (16 Dec: view, helpdesk_*,
    payments_*, teamchat_*, mark_build_complete). Returns (data, None) when ok, (None, error text) when not.
    Anything else (our fake world, other servers) is returned as it is."""
    # extra keys do not matter (18 Dec: Sim Hours added "scoring"); "ok" with "data" or "error" is the envelope
    if isinstance(data, dict) and isinstance(data.get("ok"), bool) and ("data" in data or "error" in data):
        if data.get("ok") is False:
            e = data.get("error")
            if isinstance(e, dict):
                return None, f"{e.get('code', '')}: {e.get('message', '')}".strip(": ")
            return None, str(e or "error")
        return data.get("data"), None
    return data, None


RESPONSE_KEYS = {"status", "replayed", "response", "tool"}


def unwrap_response(data: Any) -> tuple[Any, str | None]:
    """Inside the envelope the real world wraps each record again: {status, replayed, response, tool} (seen on
    every contract-check call, 16 Dec). An error arrives as a normal answer: status "error", response
    {error: "order_unknown"}. A friend's notes: an app that does not check this treats the error as a record and
    may act on it. Returns (the record, None) or (None, error text). Anything else is returned as it is."""
    if not (isinstance(data, dict) and "response" in data and "status" in data and set(data) <= RESPONSE_KEYS):
        return data, None
    if str(data.get("status")).lower() in ("error", "failed", "fail"):
        r = data.get("response")
        if isinstance(r, dict):
            msg = r.get("error") or r.get("message") or r.get("code") or json.dumps(r, default=str)
            if isinstance(msg, dict):
                msg = msg.get("message") or msg.get("code") or json.dumps(msg, default=str)
        else:
            msg = r
        return None, str(msg or "error")
    return data.get("response"), None


def normalize_args(args: dict[str, Any] | None) -> dict[str, Any]:
    """Team-chat channel names go without the "#" (contract guide: "#refund-approvals" returns
    channel_unknown; people and policy pages still write the #). Done here, for every caller."""
    out = dict(args or {})
    for k, v in out.items():
        if "channel" in k.lower() and isinstance(v, str) and v.strip().startswith("#"):
            out[k] = v.strip().lstrip("#")
    return out


def _bare(text: str, tool: str) -> bool:
    """An error with no reason at all ("Error executing tool <name>"): MCP servers send this when the tool
    crashed and the cause is hidden. In rehearsal 3 a help-desk outage arrived exactly like this, was taken
    as permanent and never retried. Retrying is safe (changes carry fixed idempotency keys), so treat it as
    temporary."""
    t = text.strip().strip('"').rstrip(".")
    return t.lower() in (f"error executing tool {tool}".lower(), "error executing tool")


def _result_data(res: Any) -> Any:
    if res.structured_content is not None:
        sc = res.structured_content
        # Servers that wrap a non-object return value put it under "result".
        if isinstance(sc, dict) and set(sc) == {"result"}:
            return sc["result"]
        return sc
    texts = [getattr(c, "text", "") for c in res.content or []]
    joined = "\n".join(t for t in texts if t)
    try:
        return json.loads(joined)
    except (json.JSONDecodeError, TypeError):
        return joined
