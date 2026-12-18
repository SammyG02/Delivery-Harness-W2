"""Explorer: learn what the real world looks like before building, so builder and examiner use real shapes.

1. read_brief: the scenario brief the world offers ("reading the brief", brief line 45), from `view`, MCP
   resources, and any read tool named like a brief. It describes the delivery kinds and payloads (line 98).
2. sample: a few read-only calls on the PRACTICE copy (factory token), keeping the real responses.

Safety: only client-service tools that take no idempotency_key are called ("Every call that changes
something takes an idempotency_key", brief line 95). The world's own tools are never called here: they take
no key but do change things (ask_person spends a question; mark_build_complete starts the shift).
"""
from __future__ import annotations

import json
import re
from typing import Any

from harness.core import records
from harness.models import llm, routing
from harness.world import World, WorldError

WORLD_TOOLS = {"view", "ask_person", "mark_build_complete", "report_change_live", "practice_reset"}
# safety net: whole words in a tool's name that mean it changes something (matched per word, so
# "payments_get_order" is not caught by "pay")
RISKY_WORDS = {"reset", "complete", "report", "approve", "submit", "delete", "cancel", "send", "create",
               "update", "set", "post", "refund", "credit", "pay", "charge", "issue", "close", "reply",
               "note", "request", "exchange", "replacement", "label", "write", "add", "remove", "mark",
               "skip", "pause", "resume", "swap", "merge", "file", "freeze", "book", "assign", "move", "transfer",
               "approve", "reject", "escalate", "suspend", "renew", "upgrade", "downgrade", "trigger", "notify",
               "publish"}   # not nouns that read tools use too (order, schedule, email, run): get_order is a read
MAX_SAMPLE_CALLS = 12
BRIEF_LIMIT = 30000


def is_read_only(tool: dict[str, Any]) -> bool:
    name = tool["name"].lower()
    props = (tool.get("inputSchema") or {}).get("properties") or {}
    return (tool["name"] not in WORLD_TOOLS and "idempotency_key" not in props
            and not (set(re.split(r"[^a-z0-9]+", name)) & RISKY_WORDS))


def _text(x: Any) -> str:
    return x if isinstance(x, str) else json.dumps(x, ensure_ascii=False, default=str)


async def read_brief(world: World, product_id: str, view: Any, tools: list[dict[str, Any]]) -> str:
    """Everything the world says about the scenario, as one text (may be empty)."""
    parts: list[str] = []
    if isinstance(view, dict):
        for k, v in view.items():
            if any(w in k.lower() for w in ("brief", "scenario", "kinds", "payload", "events", "description")):
                parts.append(f"## view.{k}\n{_text(v)}")
    for res in await world.list_resources():
        try:
            parts.append(f"## resource {res['uri']} ({res.get('name')})\n{await world.read_resource(res['uri'])}")
        except Exception as e:  # a resource that can't be read is noted, not fatal
            parts.append(f"## resource {res['uri']}: could not read ({type(e).__name__})")
    for t in tools:
        required = (t.get("inputSchema") or {}).get("required") or []
        if "brief" in t["name"].lower() and not required and is_read_only(t):
            try:
                parts.append(f"## tool {t['name']}\n{_text(await world.call(t['name'], {}))}")
            except WorldError as e:
                parts.append(f"## tool {t['name']}: error {e.message[:200]}")
    parts += await read_documents(world, tools)
    brief = "\n\n".join(parts)[:BRIEF_LIMIT]
    records.append(f"conversations/{product_id}/explorer.jsonl", {
        "at": records.now_iso(), "event": "brief", "chars": len(brief), "sources": [p.split("\n")[0] for p in parts]})
    return brief


MAX_DOCUMENTS = 12
DOC_WORDS = ("policy", "policies", "doc", "docs", "page", "pages", "handbook", "faq", "kb", "article", "guide")


def _doc_tools(tools: list[dict[str, Any]]) -> list[tuple[dict[str, Any], dict[str, Any] | None]]:
    """(list tool, read tool) pairs of the world's read-only documents, e.g. policy_list + policy_read."""
    by_name = {t["name"]: t for t in tools if is_read_only(t)}
    pairs = []
    for name, t in by_name.items():
        m = re.match(r"^(.*?)[_.-]?(list|index|all)$", name)
        if not m or not any(w in set(re.split(r"[^a-z]+", name.lower())) for w in DOC_WORDS):
            continue
        prefix = m.group(1)
        reader = next((by_name[n] for n in by_name if n != name and n.startswith(prefix) and
                       re.search(r"(read|get|show|page|open)$", n)), None)
        pairs.append((t, reader))
    return pairs


def _doc_ids(listing: Any) -> list[str]:
    items = listing
    if isinstance(listing, dict):
        items = next((v for v in listing.values() if isinstance(v, list)), [listing])
    ids: list[str] = []
    for it in items if isinstance(items, list) else []:
        if isinstance(it, dict):
            v = next((it[k] for k in ("id", "page_id", "policy_id", "slug", "doc_id", "name", "title") if it.get(k)),
                     None)
            if v is not None:
                ids.append(str(v))
        elif isinstance(it, (str, int)):
            ids.append(str(it))
    return ids


async def read_documents(world: World, tools: list[dict[str, Any]]) -> list[str]:
    """The client's written documents the world offers (Halden Trail's returns policy R1-R12 is a policy page):
    list them, then read each one, so discovery and the mold start from the written rules and the interview
    can go after what is not written down. Read-only tools only."""
    parts: list[str] = []
    for lister, reader in _doc_tools(tools):
        try:
            listing = await world.call(lister["name"], {}, retries=1)
        except WorldError as e:
            parts.append(f"## tool {lister['name']}: error {e.message[:200]}")
            continue
        parts.append(f"## tool {lister['name']}\n{_text(listing)[:4000]}")
        if reader is None:
            continue
        schema = reader.get("inputSchema") or {}
        required = schema.get("required") or list((schema.get("properties") or {}))[:1]
        if len(required) != 1:
            continue
        for doc in _doc_ids(listing)[:MAX_DOCUMENTS]:
            try:
                text = await world.call(reader["name"], {required[0]: doc}, retries=1)
                parts.append(f"## {reader['name']}({doc})\n{_text(text)[:8000]}")
            except WorldError as e:
                parts.append(f"## {reader['name']}({doc}): error {e.message[:200]}")
    return parts


async def sample(world: World, product_id: str, tools: list[dict[str, Any]], brief: str, view: Any,
                 transcript: str) -> dict[str, Any]:
    """Real responses from read-only tools on the practice copy: {tool_name: response}."""
    readers = [t for t in tools if is_read_only(t)]
    samples: dict[str, Any] = {}
    calls = 0

    def skip(name: str, args: Any, why: str) -> None:
        records.append(f"conversations/{product_id}/explorer.jsonl", {
            "at": records.now_iso(), "event": "skipped", "tool": name, "args": args, "why": why})

    async def try_call(name: str, args: dict[str, Any]) -> None:
        nonlocal calls
        if calls >= MAX_SAMPLE_CALLS:
            return skip(name, args, "call budget used")
        if name in samples:
            return skip(name, args, "already sampled")
        if name not in {t["name"] for t in readers}:
            return skip(name, args, "not a read-only client tool")
        calls += 1
        try:
            out = await world.call(name, args, retries=1)
            if out not in (None, "", [], {}):
                samples[name] = out
            ok, err = True, None
        except WorldError as e:
            ok, err = False, e.message[:200]
        records.append(f"conversations/{product_id}/explorer.jsonl", {
            "at": records.now_iso(), "event": "sample", "tool": name, "args": args, "ok": ok, "error": err})

    # 1) tools that need no arguments (lists, summaries)
    for t in readers:
        if not ((t.get("inputSchema") or {}).get("required")):
            await try_call(t["name"], {})
    # 2) a model proposes calls with ids it can see in the brief, the view, the answers and the samples so far
    for _round in range(2):
        missing = [t for t in readers if t["name"] not in samples]
        if not missing or calls >= MAX_SAMPLE_CALLS:
            break
        prompt = f"""We want one real example response from each of these read-only tools, from the practice copy of a
client's systems. Propose calls with argument values that probably exist (ids, emails, numbers you can see in the
material below). Use only values that appear below; never invent ids.

Tools: {json.dumps([{"name": t["name"], "input": t.get("inputSchema")} for t in missing], default=str)[:6000]}

Scenario brief: {brief[:6000]}
View: {_text(view)[:3000]}
Samples so far: {_text(samples)[:6000]}
Interview: {transcript[:3000]}

Reply with JSON only: {{"calls": [{{"tool": "...", "args": {{}}}}]}} (at most {MAX_SAMPLE_CALLS - calls} calls)"""
        try:
            r = await llm.chat([{"role": "system", "content": "You plan safe read-only API calls. JSON only."},
                                {"role": "user", "content": prompt}],
                               purpose="explorer.plan", product=product_id, stage="analyse", max_tokens=2000,
                               timeout_s=180, models=routing.route("analyse")["models"])
            proposed = llm.parse_json(r.text).get("calls", [])
        except Exception as e:
            skip("-", None, f"planning failed: {type(e).__name__}")
            break
        records.append(f"conversations/{product_id}/explorer.jsonl", {
            "at": records.now_iso(), "event": "proposed", "round": _round, "calls": proposed})
        if not proposed:
            break
        for c in proposed:
            if isinstance(c, dict) and isinstance(c.get("args"), dict):
                await try_call(str(c.get("tool")), c["args"])
            else:
                skip(str(c)[:80], None, "malformed proposal")
    records.append(f"conversations/{product_id}/explorer.jsonl", {
        "at": records.now_iso(), "event": "samples_done", "tools_sampled": sorted(samples), "world_calls": calls,
        "read_only_tools": sorted(t["name"] for t in readers)})
    return samples


_ID_KEY = re.compile(r"^[A-Za-z]{0,6}[-_]?\d+$")


def _keyed_by_id(d: dict[str, Any]) -> bool:
    """{"L1": {...}, "L2": {...}}: every key an id, every value a record."""
    return bool(d) and all(_ID_KEY.match(str(k)) and isinstance(v, dict) for k, v in d.items())


def shape_problems(fixture: Any, sample: Any, path: str = "") -> list[str]:
    """Field names in an examiner fixture that the real sample does not have (lenient: missing fields are
    fine, extra unknown ones are not). Looks one level into lists of objects."""
    probs: list[str] = []
    if isinstance(fixture, dict) and isinstance(sample, dict) and _keyed_by_id(sample) and _keyed_by_id(fixture):
        # records keyed by their own ids ({"L1": {...}}): another id (L2) is another record, not an unknown field
        model = next(iter(sample.values()))
        for k, v in fixture.items():
            probs += shape_problems(v, sample.get(k, model), f"{path}.{k}" if path else k)
    elif isinstance(fixture, dict) and isinstance(sample, dict):
        unknown = sorted(set(fixture) - set(sample))
        if unknown:
            probs.append(f"{path or 'response'} has fields the real data does not: {unknown} "
                         f"(real fields: {sorted(sample)})")
        for k in set(fixture) & set(sample):
            probs += shape_problems(fixture[k], sample[k], f"{path}.{k}" if path else k)
    elif isinstance(fixture, list) and isinstance(sample, list) and fixture and sample:
        if isinstance(fixture[0], dict) and isinstance(sample[0], dict):
            probs += shape_problems(fixture[0], sample[0], f"{path}[]")
    return probs
