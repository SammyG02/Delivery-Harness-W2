"""Claude through Anthropic's own API (official SDK), behind the same chat() the rest of the harness uses.

The harness speaks the OpenAI chat format. This module translates one request to the Messages API and the reply
back, and reports the real cost of the call. It is used only when HARNESS_MODEL_PROFILE=claude; llm.chat() has
already checked the money cap before it gets here.

Differences handled here, so no caller needs to know them:
- temperature and a forced tool choice are refused by the current models: neither is sent; a reply without the
  required tool call is retried by llm.chat() like any other failed attempt.
- thinking blocks must go back unchanged: the raw reply is kept by tool-call id and replayed as it was.
- all results of one turn go back in a single user message.
- thinking counts against max_tokens, so small limits are raised.
"""
from __future__ import annotations

import json
from collections import OrderedDict
from typing import Any

import httpx

# USD per million tokens: input, output, cache read (Anthropic price list, checked 2026-12-16). A cache write costs
# 1.25x input. Haiku's prices hold for prompts up to 100K tokens and are 5x beyond.
PRICES = {"claude-haiku-5-5": (0.10, 0.50, 0.01), "claude-sonnet-5-5": (2.0, 10.0, 0.10),
          "claude-opus-5-5": (4.0, 20.0, 0.20)}
UNKNOWN_PRICE = (10.0, 50.0, 1.0)   # a model not listed is counted at the dearest rate, so the cap still holds
MIN_OUTPUT = 4000

_raw: OrderedDict[str, tuple[str, list[Any]]] = OrderedDict()   # first tool-call id -> (model, reply blocks)


def is_claude(model: str) -> bool:
    return model.startswith("claude-")


def cost(model: str, usage: dict[str, Any]) -> float:
    inp, out, read = PRICES.get(model, UNKNOWN_PRICE)
    fresh, cached, written = usage["input"], usage["cache_read"], usage["cache_write"]
    k = 5 if model == "claude-haiku-5-5" and fresh + cached + written > 100_000 else 1
    return k * (fresh * inp + written * inp * 1.25 + cached * read + usage["output"] * out) / 1e6


def to_messages(messages: list[dict[str, Any]], model: str, replay: bool = True) -> tuple[str, list[dict[str, Any]]]:
    """(system text, Messages API messages) from OpenAI-format messages."""
    system: list[str] = []
    out: list[dict[str, Any]] = []

    def add(role: str, blocks: list[Any]) -> None:
        if not blocks:
            return
        if out and out[-1]["role"] == role:
            out[-1]["content"] += blocks
        else:
            out.append({"role": role, "content": list(blocks)})

    for m in messages:
        role, text = m.get("role"), m.get("content") or ""
        if role == "system":
            system.append(text)
        elif role == "tool":
            add("user", [{"type": "tool_result", "tool_use_id": m["tool_call_id"], "content": text or "(empty)"}])
        elif role == "assistant":
            calls = m.get("tool_calls") or []
            kept = _raw.get(calls[0]["id"]) if calls and replay else None
            ids = [c["id"] for c in calls]
            if kept and kept[0] == model and [b["id"] for b in kept[1] if b.get("type") == "tool_use"] == ids:
                add("assistant", kept[1])
                continue
            blocks: list[Any] = [{"type": "text", "text": text}] if text.strip() else []
            for c in calls:
                blocks.append({"type": "tool_use", "id": c["id"], "name": c["function"]["name"],
                               "input": json.loads(c["function"].get("arguments") or "{}")})
            add("assistant", blocks)
        elif text:
            add("user", [{"type": "text", "text": text}])
    return "\n\n".join(system), out


def to_tools(tools: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    return [{"name": t["function"]["name"], "description": t["function"].get("description") or "",
             "input_schema": t["function"].get("parameters") or {"type": "object", "properties": {}}}
            for t in tools or []]


class Reply:
    """What llm.chat() reads from an HTTP response, filled from the SDK's answer or its error."""

    def __init__(self, status_code: int, body: dict[str, Any], headers: Any = None):
        self.status_code, self._body, self.headers = status_code, body, headers or {}
        self.text = json.dumps(body, default=str)

    def json(self) -> dict[str, Any]:
        return self._body


def from_message(model: str, msg: dict[str, Any]) -> Reply:
    blocks = msg.get("content") or []
    calls = [{"id": b["id"], "type": "function",
              "function": {"name": b["name"], "arguments": json.dumps(b.get("input") or {})}}
             for b in blocks if b.get("type") == "tool_use"]
    if calls:
        _raw[calls[0]["id"]] = (model, blocks)
        while len(_raw) > 2000:
            _raw.popitem(last=False)
    stop = msg.get("stop_reason")
    if stop == "refusal":   # the next model in the chain is tried
        return Reply(200, {"error": f"refusal: {msg.get('stop_details')}"})
    u = msg.get("usage") or {}
    use = {"input": u.get("input_tokens") or 0, "cache_read": u.get("cache_read_input_tokens") or 0,
           "cache_write": u.get("cache_creation_input_tokens") or 0, "output": u.get("output_tokens") or 0}
    return Reply(200, {
        "provider": "anthropic",
        "choices": [{"finish_reason": "length" if stop == "max_tokens" else "stop", "message": {
            "role": "assistant", "content": "".join(b["text"] for b in blocks if b.get("type") == "text"),
            "tool_calls": calls or None}}],
        "usage": {"prompt_tokens": use["input"] + use["cache_read"] + use["cache_write"],
                  "completion_tokens": use["output"], "cached_tokens": use["cache_read"],
                  "cost": round(cost(model, use), 8)}})


def make_client(api_key: str, base_url: str | None) -> Any:
    import anthropic   # only the claude profile needs the package
    return anthropic.AsyncAnthropic(api_key=api_key, base_url=base_url, max_retries=0)   # llm.chat() retries


async def send(api_key: str, base_url: str | None, body: dict[str, Any], model: str, timeout: float) -> Reply:
    """One request. Errors come back as a Reply with the status code; network trouble as the httpx errors that
    llm.chat() already handles."""
    import anthropic
    tools = to_tools(body.get("tools"))
    must_call = body.get("tool_choice") not in (None, "auto", "none")
    async with make_client(api_key, base_url) as client:
        for replay in (True, False):
            system, messages = to_messages(body["messages"], model, replay)
            if must_call:
                system += "\n\nAlways answer by calling one or more of the tools, never with text alone."
            args: dict[str, Any] = {"model": model, "messages": messages, "timeout": timeout,
                                    "max_tokens": max(MIN_OUTPUT, int(body["max_tokens"])),
                                    "cache_control": {"type": "ephemeral"}}
            if system.strip():
                args["system"] = system.strip()
            if tools:
                args["tools"] = tools
            try:
                msg = await client.messages.create(**args)
                return from_message(model, msg.to_dict())
            except anthropic.APITimeoutError as e:
                raise httpx.ReadTimeout(str(e)) from e
            except anthropic.APIConnectionError as e:
                raise httpx.ConnectError(str(e)) from e
            except anthropic.APIStatusError as e:
                if e.status_code == 400 and "thinking" in str(e).lower() and replay:
                    continue   # the kept thinking no longer fits this conversation: send it once without
                low_credit = e.status_code == 400 and "credit balance" in str(e).lower()
                return Reply(402 if low_credit else e.status_code, {"error": str(e)[:500]}, e.response.headers)
    raise AssertionError("unreachable")
