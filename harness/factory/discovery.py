"""Discovery: ask the client's people questions until we know enough to build, then write the mold.

Every question and answer is logged to conversations/<product>/<order>.jsonl. In the mold, every rule
and decision carries its source (who said it) or is marked as a default with a reason.
"""
from __future__ import annotations

import json
from typing import Any

from harness.models import llm, routing
from harness.core import records
from harness.world import World, WorldError

MAX_QUESTIONS = 45          # Sim Hours allows 60 per order; keep a margin for change orders
ROUND1_MAX = 28
ROUND2_MAX = 15

MOLD_SHAPE = """{
  "client": "...", "summary": "what the app does, one paragraph",
  "request": "the client's request, verbatim",
  "people": [{"id": "...", "role": "...", "owns": "what they decide"}],
  "rules": [{"id": "R1", "text": "exact rule with every number, date and edge case",
             "source": "persona_id (what they said) | request | default", "default": false,
             "reason": "why (for defaults: why this default was chosen)"}],
  "event_kinds": [{"kind": "ticket.created | approval.decided | schedule.<name> | ...", "handling": "..."}],
  "services": [{"tool": "tool name", "use": "when and how the app uses it"}],
  "reply_style": "...", "success": "how success is measured",
  "guards": {"approval_limit": 0, "money_tools": ["tool names that move money"], "amount_arg": "amount",
             "approval_tool": "tool that requests approval or null", "test_mode_only": true},
  "decisions": [{"decision": "...", "reason": "...", "default": true}],
  "delivery_deadline_s": 60,
  "open_questions": ["what is still unknown and should be confirmed with the client"]
}"""


class Conversation:
    def __init__(self, world: World, product_id: str, order_id: str):
        self.world, self.product_id, self.order_id = world, product_id, order_id
        self.path = f"conversations/{product_id}/{order_id}.jsonl"
        # resume after a restart: answers already logged for this order are reused, never asked again
        self.log: list[dict[str, Any]] = [e for e in records.read(self.path) if e.get("order_id") == order_id]

    def asked_in_round(self, round_no: int) -> bool:
        return any(e.get("round") == round_no for e in self.log)

    async def ask(self, persona_id: str, question: str, round_no: int) -> str:
        question = question.strip()[:500]
        try:
            res = await self.world.call("ask_person", {"persona_id": persona_id, "question": question})
            answer = res.get("answer") if isinstance(res, dict) else res
            answer = answer if isinstance(answer, str) else json.dumps(answer)
            error = None
        except WorldError as e:
            answer, error = "", e.message
        entry = {"at": records.now_iso(), "order_id": self.order_id, "round": round_no,
                 "persona_id": persona_id, "question": question, "answer": answer, "error": error}
        self.log.append(entry)
        records.append(self.path, entry)
        return answer

    def transcript(self) -> str:
        return "\n".join(f"[{e['persona_id']}] Q: {e['question']}\nA: {e['answer'] or '(no answer)'}"
                         for e in self.log)


def _people(view: Any) -> list[dict[str, Any]]:
    if isinstance(view, dict):
        for k in ("people", "personas", "persons"):
            if isinstance(view.get(k), list):
                return view[k]
    return []


def _pid(p: dict[str, Any]) -> str:
    return str(p.get("persona_id") or p.get("id") or p.get("name"))


async def _plan(prompt: str, product_id: str, max_q: int, known_ids: set[str]) -> list[dict[str, str]]:
    r = await llm.chat([{"role": "system", "content": "You plan requirement-discovery interviews. Reply with JSON only."},
                        {"role": "user", "content": prompt}],
                       purpose="discovery.plan", product=product_id, stage="analyse", max_tokens=4000,
                       timeout_s=240, models=routing.route("analyse")["models"])
    qs = llm.parse_json(r.text).get("questions", [])
    out = [{"persona_id": str(q["persona_id"]), "question": str(q["question"])}
           for q in qs if isinstance(q, dict) and str(q.get("persona_id")) in known_ids and q.get("question")]
    return out[:max_q]


async def discover(world: World, product_id: str, order_id: str, request_text: str, client_name: str,
                   view: Any, tools: list[dict[str, Any]], brief: str = "") -> tuple[dict[str, Any], Conversation]:
    conv = Conversation(world, product_id, order_id)
    people = _people(view)
    ids = {_pid(p) for p in people}
    tool_list = "\n".join(f"- {t['name']}: {t['description'][:160]}" for t in tools)
    base = (f"Client: {client_name}\nRequest:\n{request_text}\n\nPeople you can ask (JSON):\n"
            f"{json.dumps(people, ensure_ascii=False)[:4000]}\n\nThe world's tools:\n{tool_list}\n\n"
            f"World view (JSON):\n{json.dumps(view, ensure_ascii=False)[:3000]}\n"
            f"Scenario brief from the world (already known; do not ask people what it already says):\n"
            f"{brief[:8000] or '(none found)'}\n")

    # Round 1: cover every person and every area the request touches.
    if conv.asked_in_round(1):
        qs = []
    else:
        qs = await _round1(base, product_id, ids)
    for q in qs:
        await conv.ask(q["persona_id"], q["question"], 1)

    # Round 2: follow up on gaps and contradictions.
    left = MAX_QUESTIONS - len(conv.log)
    qs2 = [] if conv.asked_in_round(2) or left <= 0 else await _round2(base, conv, product_id, ids, left)
    for q in qs2:
        await conv.ask(q["persona_id"], q["question"], 2)

    mold = await write_mold(product_id, client_name, request_text, people, tools, conv, brief)
    return mold, conv


async def _round1(base: str, product_id: str, ids: set[str]) -> list[dict[str, str]]:
    try:
        qs = await _plan(base + f"""
We must build software for this request and get every rule exactly right, including rules the request does
not state. Plan up to {ROUND1_MAX} questions. Ask each person about their own area. Ask for exact numbers,
limits, time windows (and how days are counted), exceptions, edge cases, who approves what, what goes to a
person, reply style, error and retry behaviour of systems, and the kinds of events and scheduled jobs.
One topic per question, under 400 characters. Reply as JSON: {{"questions": [{{"persona_id": "...",
"question": "..."}}]}}""", product_id, ROUND1_MAX, ids)
    except Exception:
        qs = []
    if not qs:  # fallback: one broad question per person
        qs = [{"persona_id": i, "question": "For the software we are building for this request: what exact rules, "
               "numbers, limits, exceptions and edge cases in your area must it follow, and what should go to a "
               "person instead?"} for i in ids]
    return qs


async def _round2(base: str, conv: Conversation, product_id: str, ids: set[str], left: int) -> list[dict[str, str]]:
    try:
        return await _plan(base + f"""
Interview so far:
{conv.transcript()}

List follow-up questions (up to {min(ROUND2_MAX, left)}) only where an answer was vague, contradicted
another, left out a number or edge case, or an area has not been covered. If nothing is missing, return
an empty list. Reply as JSON: {{"questions": [{{"persona_id": "...", "question": "..."}}]}}""",
                          product_id, min(ROUND2_MAX, left), ids)
    except Exception:
        return []


async def write_mold(product_id: str, client_name: str, request_text: str, people: list[dict[str, Any]],
                     tools: list[dict[str, Any]], conv: Conversation, brief: str = "") -> dict[str, Any]:
    tool_list = "\n".join(f"- {t['name']}: {t['description'][:200]}" for t in tools)
    prompt = f"""Write the mold (the versioned specification an app is built from) for this client.

Client: {client_name}
Request (verbatim): {request_text}
People: {json.dumps(people, ensure_ascii=False)[:3000]}
Tools the app can use:
{tool_list}

Scenario brief from the world (describes delivery kinds and payloads; source "brief"):
{brief[:10000] or '(none found)'}

Interview transcript:
{conv.transcript()}

Rules:
- Put every rule the people stated into "rules", with exact numbers and edge cases, and "source" = the
  persona id who said it.
- Where nobody answered and the app still needs a decision, add it with "default": true, "source": "default"
  and a "reason". Never present a default as something the client said.
- "guards.money_tools" lists every tool that moves money or value; "approval_limit" is the amount above which
  a person must approve (null if none).
Reply with JSON only, in this shape:
{MOLD_SHAPE}"""
    mold: dict[str, Any] | None = None
    error: Exception | None = None
    for _attempt in range(2):   # free models sometimes return broken JSON for long replies: try once more
        try:
            r = await llm.chat([{"role": "system", "content": "You write precise software specifications. JSON only."},
                                {"role": "user", "content": prompt}],
                               purpose="discovery.mold", product=product_id, stage="analyse", max_tokens=8000,
                               timeout_s=480, models=routing.route("analyse")["models"])
            mold = llm.parse_json(r.text)
            break
        except Exception as e:
            error = e
    if mold is None:
        e = error or RuntimeError("no mold")
        mold = {"client": client_name, "request": request_text, "rules": [], "people": people,
                "decisions": [{"decision": "mold written without a model; the app reads the transcript",
                               "reason": f"model failed: {type(e).__name__}", "default": True}],
                "transcript": conv.transcript()}
    mold.setdefault("request", request_text)
    mold["mold_version"] = 1
    mold["conversation_log"] = conv.path
    return mold
