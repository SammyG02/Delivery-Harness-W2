"""Discovery: ask the client's people questions until we know enough to build, then write the mold.

Every question and answer is logged to conversations/<product>/<order>.jsonl. In the mold, every rule
and decision carries its source (who said it) or is marked as a default with a reason.
"""
from __future__ import annotations

import asyncio
import json
import math
import re
import time
from typing import Any

from harness.models import llm, routing
from harness.core import config, records
from harness.world import World, WorldError

# Limits (the world allows "up to 60 questions per order", each up to 500 characters; brief line 86).
# A question that fails for a temporary reason (Sim Hours 502s, timeouts) is tried again for up to ASK_RETRY_S
# before it is logged unanswered (19 Dec: a friend's change interview got 5 answers in a 7-minute 502 window).
ASK_RETRY_S = float(config.env("HARNESS_ASK_RETRY_S", "90"))
ASK_RETRY_WAIT_S = 10.0
# A new product's interview keeps going to at least MIN_QUESTIONS even if the planner says "done", with up to
# MAX_NUDGES reminders to go through every rule for defaults, exceptions and exact numbers (Larkspur try 2: done
# after 22 questions, 4 of 7 hidden requirements found).
UNWRITTEN = ("4. For each rule in the brief or the policy pages, ask its owner once, plainly, whether anything about it "
             "is not written down: an exception, a default when the customer leaves something out, or a case they always "
             "handle differently.")
MIN_QUESTIONS = int(config.env("HARNESS_MIN_QUESTIONS", "30"))
MAX_NUDGES = 2
NUDGE = ("\nNot done yet: go through every rule and policy page once more and ask its owner plainly about (1) the "
         "defaults when the customer names no remedy or leaves out a fact, (2) any exception or case they always "
         "handle differently, (3) any exact number, limit or time not yet given. Use different key words from the "
         "questions already asked, or ask another person. Ask what is not written down in the policy pages.")
MAX_QUESTIONS = min(58, int(config.env("HARNESS_MAX_QUESTIONS", "55")))
BATCH = 6                      # questions per adaptive round: each round sees every answer so far
MAX_ROUNDS = 12
TIME_CAP_S = float(config.env("HARNESS_DISCOVERY_TIME_CAP_S", "1500"))   # discovery never runs longer
# questions kept for follow-ups and planned rounds: written clauses never use them (a test of 8 clauses and 6 people
# used 48 of 55 on clauses, leaving one planned follow-up)
FOLLOW_UP_RESERVE = 20
PER_PERSON_SHARE = 0.4         # no single person gets more than 40% of the questions (no rabbit holes)

MOLD_SHAPE = """{
  "client": "...", "summary": "what the app does, one paragraph",
  "request": "the client's request, verbatim",
  "people": [{"id": "...", "role": "...", "owns": "what they decide"}],
  "rules": [{"id": "R1", "text": "exact rule with every number, date and edge case",
             "source": "persona_id (what they said) | request | default", "default": false,
             "reason": "why (for defaults: why this default was chosen)"}],
  "event_kinds": [{"kind": "ticket.created | approval.decided | schedule.<name> | ...",
                   "payload": {"<field>": "what it holds"}, "handling": "..."}],
  "services": [{"tool": "tool name", "use": "when and how the app uses it"}],
  "reply_style": "...", "success": "how success is measured",
  "guards": {"approval_limit": 0, "money_tools": ["tool names that move money"], "amount_arg": "amount",
             "approval_tool": "tool that requests approval or null", "test_mode_only": true},
  "decisions": [{"decision": "...", "reason": "...", "default": true}],
  "money": {"unit": "cents | currency (how the world's tools count amounts)", "currency": "ISO code, e.g. USD or EUR",
            "source": "brief | samples | default"},
  "delivery_deadline_s": 60,
  "open_questions": ["what is still unknown and should be confirmed with the client"]
}"""


class Conversation:
    def __init__(self, world: World, product_id: str, order_id: str):
        self.world, self.product_id, self.order_id = world, product_id, order_id
        self.path = f"conversations/{product_id}/{order_id}.jsonl"
        # resume after a restart: answers already logged for this order are reused, never asked again
        self.log: list[dict[str, Any]] = [e for e in records.read(self.path) if e.get("order_id") == order_id]

    async def ask(self, persona_id: str, question: str, round_no: int) -> str:
        question = question.strip()[:500]
        give_up = time.monotonic() + ASK_RETRY_S
        while True:
            try:
                res = await self.world.call("ask_person", {"persona_id": persona_id, "question": question})
                answer, error = _reply_text(res), None
                break
            except WorldError as e:
                answer, error = "", e.message
                if not e.transient or time.monotonic() + ASK_RETRY_WAIT_S > give_up:
                    break
                await asyncio.sleep(ASK_RETRY_WAIT_S)
        entry = {"at": records.now_iso(), "order_id": self.order_id, "round": round_no,
                 "persona_id": persona_id, "question": question, "answer": answer, "error": error}
        self.log.append(entry)
        records.append(self.path, entry)
        return answer

    def transcript(self) -> str:
        return "\n".join(f"[{e['persona_id']}] Q: {e['question']}\nA: {e['answer'] or '(no answer)'}"
                         for e in self.log)


def _reply_text(res: Any) -> str:
    """A person's answer. Real Sim Hours (16 Dec): {"persona_id": "sam", "reply": "..."}; our fake world:
    {"answer": "..."}. Reading only "answer" logged every real answer as null."""
    if isinstance(res, str):
        return res
    if isinstance(res, dict):
        for k in ("reply", "answer", "text", "message", "content"):
            if isinstance(res.get(k), str):
                return res[k]
    return json.dumps(res, ensure_ascii=False, default=str)


def _people(view: Any) -> list[dict[str, Any]]:
    if isinstance(view, dict):
        for k in ("people", "personas", "persons"):
            if isinstance(view.get(k), list):
                return view[k]
    return []


def _pid(p: dict[str, Any]) -> str:
    return str(p.get("persona_id") or p.get("id") or p.get("name"))


def _norm(q: str) -> str:
    return re.sub(r"[^a-z0-9 ]+", "", q.lower()).strip()


NEAR_REPEAT = 0.5   # share of a question's words already in an earlier question to the same person
STOP = {"what", "which", "when", "does", "should", "would", "could", "there", "their", "about", "with", "that",
        "this", "from", "your", "have", "will", "exactly", "exact", "rule", "rules", "they", "them", "then", "than", "into", "were", "been"}


def _words(q: str) -> set[str]:
    return {w for w in re.findall(r"[a-z0-9$%]+", q.lower()) if len(w) > 3 and w not in STOP}


def _overlap(a: set[str], b: set[str]) -> float:
    """Share of the new question's words (a) already in an earlier one (b). Short questions (under 4 words, such
    as "What is the exact rule on fees?") are never near-repeats: only an exact repeat stops them."""
    return len(a & b) / len(a) if len(a) >= 4 and b else 0.0


# "Ask me anything" names no topic (contract check 16 Dec 14:49: "anything" became the owner's only topic and
# every other question to him was dropped, so discovery stopped after 2 questions)
GENERIC = {"anything", "everything", "something", "whatever", "questions", "question", "stuff", "things",
           "anything else", "more", "it", "that", "this"}


def _topics(text: str) -> list[str]:
    """'approvals, limits, fees or repeat refunds' -> ['approvals', 'limits', 'fees', 'repeat refunds']"""
    out = []
    for t in re.split(r",|\bor\b|\band\b|/", text):
        t = re.sub(r"^(?:our|the|any|my|your)\s+", "", t.strip(" .;:'\"").lower())
        # "what goes in a box" -> "box" (Larkspur 19 Dec: the whole phrase was too long and the topic was lost)
        t = re.sub(r"^what (?:goes|is|comes|gets) in(?:to)? (?:a |an |the |each |every )?", "", t)
        if t.split()[:1] and t.split()[0] in GENERIC_FIRST:
            continue   # "anything specific", "anything else": no topic (Larkspur 19 Dec, Roisin was never asked again)
        t = re.sub(r"\s+(?:most|mostly|often|usually|lately|right now|these days|at this time|this time)\b.*$", "", t)
        if 2 < len(t) <= 30 and len(t.split()) <= 3 and "'" not in t and "\u2019" not in t and t not in GENERIC:
            out.append(t)
    return out


GENERIC_FIRST = {"anything", "everything", "something", "whatever", "any"}
# words a topic and a question share that say nothing about the topic
TOPIC_FILLER = {"the", "and", "for", "our", "you", "how", "are", "can", "what", "goes", "box's"} | set()


def _stems(text: str) -> set[str]:
    """Content words, plural 's' removed: 'cutoffs or a box' -> {'cutoff', 'box'}."""
    return {w.rstrip("s") for w in re.findall(r"[a-z]+", text.lower()) if len(w) >= 3 and w not in STOP
            and w not in TOPIC_FILLER}


def _stale_people(conv: "Conversation") -> dict[str, list[str]]:
    """People who gave the same answer to two different questions, with the topics they offered (their keywords).
    Halden attempt 1: Sam answered "Ask me about our systems, errors, approvals or retries" five times."""
    answers: dict[str, dict[str, int]] = {}
    offered: dict[str, list[str]] = {}
    for e in conv.log:
        a = _norm(e.get("answer") or "")
        if a:
            answers.setdefault(e["persona_id"], {}).setdefault(a, 0)
            answers[e["persona_id"]][a] += 1
        for m in list(OFFER.finditer(e.get("answer") or "")) + list(HINT.finditer(e.get("answer") or "")):
            offered.setdefault(e["persona_id"], []).extend(_topics(m.group(1)))
    out: dict[str, list[str]] = {}
    for pid, counts in answers.items():
        # a person who repeats an answer but named no usable topic is not limited: there is nothing to limit to
        if any(n >= 2 for n in counts.values()) and offered.get(pid):
            out[pid] = [t.rstrip("s") for t in offered.get(pid, [])]   # "fees" also matches "fee"
    return out


def accept(proposed: list[Any], conv: "Conversation", ids: set[str], limit: int, per_person_cap: int
           ) -> list[dict[str, str]]:
    """Keep only valid, new questions within the limits (enforced in code, not left to the model)."""
    # a repeat is the same question to the same person (asking two people the same thing is a valid cross-check)
    # a question that failed (Sim Hours error, no answer) neither blocks asking it again nor uses up the person's cap
    asked = [e for e in conv.log if not (e.get("error") and not e.get("answer"))]
    seen = {(e["persona_id"], _norm(e["question"] or "")) for e in asked}
    per = {pid: sum(1 for e in asked if e["persona_id"] == pid) for pid in ids}
    words = {pid: [_words(e["question"] or "") for e in asked if e["persona_id"] == pid] for pid in ids}
    stale = _stale_people(conv)
    out: list[dict[str, str]] = []
    for q in proposed:
        if not isinstance(q, dict):
            continue
        pid, text = str(q.get("persona_id")), str(q.get("question") or "").strip()[:500]
        if pid not in ids or not text or (pid, _norm(text)) in seen or per.get(pid, 0) >= per_person_cap:
            continue
        w = _words(text)
        # Halden attempt 1 (16 Dec): half of 40 questions were rewordings to the same person; Sim Hours ignores
        # near-repeats. A question that mostly repeats one already put to that person is dropped.
        if any(_overlap(w, old) >= NEAR_REPEAT for old in words.get(pid, [])):
            continue
        # a person who gave the same answer to different questions only answers what they offered to discuss
        # (a word of a topic is enough: "box" lets "Which meals go in the same box?" through)
        if stale.get(pid) and not any(t in text.lower() for t in stale[pid]) and \
                not (_stems(" ".join(stale[pid])) & _stems(text)):
            continue
        words.setdefault(pid, []).append(w)
        seen.add((pid, _norm(text)))
        per[pid] = per.get(pid, 0) + 1
        out.append({"persona_id": pid, "question": text})
        if len(out) >= limit:
            break
    return out


async def _plan_round(prompt: str, product_id: str) -> dict[str, Any]:
    r = await llm.chat([{"role": "system", "content": "You run requirement-discovery interviews. Reply with JSON only."},
                        {"role": "user", "content": prompt}],
                       purpose="discovery.plan", product=product_id, stage="analyse", max_tokens=6000,
                       timeout_s=300, models=routing.route("analyse")["models"])
    if getattr(r, "finish_reason", None) == "length":
        raise llm.LLMError("discovery plan reply was cut off")
    out = llm.parse_json(r.text)
    return out if isinstance(out, dict) else {}


# "ask me about fees or repeat refunds": a person offering a topic. A friend's real Halden run (16 Dec) never
# followed these up and missed 4 of 17 hidden requirements; following them up is now done in code.
OFFER = re.compile(r"\bask (?:me|us|him|her|them)(?: (?:about|if|whether|how|when|what))? ([^.?!\n]{3,80})", re.I)
# A filler answer that names topics is a hint too. Halden attempt 1: Ivy answered "Customers ask about gifts and
# late returns most at this time of year" four times; the gift and late-return credit rules were hers, never asked.
HINT = re.compile(r"\b(?:customers|people|they|most) (?:often |usually )?ask (?:about|for) ([^.?!\n]{3,80})", re.I)


def suggested_first(people: list[dict[str, Any]], conv: "Conversation", ids: set[str], limit: int
                    ) -> list[dict[str, str]]:
    """Every person's own suggested_questions, asked before the model plans anything (in code)."""
    qs = [{"persona_id": _pid(p), "question": q.strip()} for p in people if isinstance(p, dict)
          for q in (p.get("suggested_questions") or []) if isinstance(q, str) and q.strip()]
    return accept(qs, conv, ids, limit, per_person_cap=limit)


# How an offered topic is asked: plainly, in the person's own words. A friend's harness asks "What are your rules on
# X?" and found 7 of 7 Larkspur requirements; ours asked "What is the exact rule on box?" (the phrase cut down to one
# word) and Declan and Aoife answered all six of those with filler (Larkspur try 5, 19 Dec).
OFFERED_Q = "What are your rules on {}?"


def _topic_phrases(text: str) -> list[str]:
    """The offered topics as the person said them: 'the kitchen, cutoffs or what goes in a box' ->
    ['kitchen', 'cutoffs', 'what goes in a box'] (the same pieces _topics keeps, without cutting them down)."""
    out = []
    for piece in re.split(r",|\bor\b|\band\b|/", text):
        if not _topics(piece):
            continue
        ph = re.sub(r"^(?:our|the|any|my|your)\s+", "", piece.strip(" .;:'\"").lower())
        ph = re.sub(r"\s+(?:most|mostly|often|usually|lately|right now|these days|at this time|this time)\b.*$", "", ph)
        out.append(ph if len(ph) <= 40 else _topics(piece)[0])
    return out


# A timed stock line ("At 09:00: Refunds and store credit both went up this month") is a hint. Larkspur try 2: Aoife's
# "Refunds of 300.00 or more need my approval in #accounts" came only from following hers up ("What exactly happens at
# 09:00 each day? Are there approvals...?"); tries 3 to 5 never followed it up and never heard the rule.
STOCK = re.compile(r"^\s*At \d{1,2}:\d{2}:\s*(.{10,200}?)\s*$")
STOCK_Q = 'You said: "{}" What rule, limit or approval in your area applies to that, and what must the software do?'


def offered_followups(conv: "Conversation", ids: set[str], limit: int, per_person_cap: int
                      ) -> list[dict[str, str]]:
    """One follow-up for each topic a person offered ("ask me about X") and each timed stock line; never twice."""
    qs = []
    for e in conv.log:
        m = STOCK.match(e.get("answer") or "")
        if m:
            qs.append({"persona_id": e["persona_id"], "question": STOCK_Q.format(m.group(1))})
        for m in list(OFFER.finditer(e.get("answer") or "")) + list(HINT.finditer(e.get("answer") or "")):
            # one short question per offered topic: people answer by keyword, and a combined question got
            # only one of four rules on Halden attempt 1 ("approvals, limits, fees or repeat refunds")
            for phrase in _topic_phrases(m.group(1)):
                qs.append({"persona_id": e["persona_id"], "question": OFFERED_Q.format(phrase)})
    return accept(qs, conv, ids, limit, per_person_cap)


def quiet_people(conv: "Conversation") -> set[str]:
    """People whose last three answers were all ones they had already given: they have nothing new to say to the
    kind of question being asked. Larkspur try 5: Tomas and Roisin offered no topic, so nothing limited them, and
    about 30 tool-topic questions got their stock lines ("I look after our office customers...")."""
    seen: dict[str, set[str]] = {}
    repeats: dict[str, list[bool]] = {}
    for e in conv.log:
        a = _norm(e.get("answer") or "")
        if not a:
            continue
        pid = e["persona_id"]
        repeats.setdefault(pid, []).append(a in seen.setdefault(pid, set()))
        seen[pid].add(a)
    return {pid for pid, r in repeats.items() if len(r) >= 3 and all(r[-3:])}


def useful_answers(conv: "Conversation") -> int:
    """Questions that got an answer the person had not already given (a repeat tells us nothing new)."""
    seen: set[tuple[str, str]] = set()
    n = 0
    for e in conv.log:
        a = _norm(e.get("answer") or "")
        if a and (e["persona_id"], a) not in seen:
            seen.add((e["persona_id"], a))
            n += 1
    return n


def saturated(conv: "Conversation", last: int = 12) -> bool:
    """The last `last` answers told us nothing new: everyone has gone quiet on everything asked. A friend's harness
    stops when people only repeat filler; Larkspur try 5 asked 53 questions for 13 distinct answers, and Sim Hours
    ignored 40 of them as near-repeats."""
    answered = [e for e in conv.log if e.get("answer")]
    if len(answered) < last:
        return False
    seen = {(e["persona_id"], _norm(e["answer"])) for e in answered[:-last]}
    return all((e["persona_id"], _norm(e["answer"])) in seen for e in answered[-last:])


# The world's own tools are not client topics; reads only show data.
TOOL_SKIP = {"view", "ask_person", "mark_build_complete", "report_change_live", "practice_reset"}


def tool_topics(tools: list[dict[str, Any]]) -> list[str]:
    """Topics from the world tools that change things: 'orders_subscription_skip' -> 'subscription skip'.
    Every such action has rules the client's people hold (Larkspur 19 Dec: skips, pauses, swaps, address
    changes and merges were never asked about)."""
    out: list[str] = []
    for t in tools or []:
        n = str((t or {}).get("name") or "")
        parts = n.split("_")
        if n in TOOL_SKIP or len(parts) < 2 or parts[-1] in ("get", "search", "list", "read") or "get" in parts:
            continue
        topic = " ".join(parts[1:])
        if topic and topic not in out:
            out.append(topic)
    return out


def topic_questions(tools: list[dict[str, Any]], conv: "Conversation", ids: set[str], limit: int,
                    per_person_cap: int) -> list[dict[str, str]]:
    """One short question per world topic for each person it can reach (a person limited to their own topics
    only gets the matching ones). Used when every planned question was filtered out, so the interview goes on."""
    quiet = quiet_people(conv)
    qs = [{"persona_id": pid, "question": OFFERED_Q.format(t)} for t in tool_topics(tools)
          for pid in sorted(ids - quiet)]
    return accept(qs, conv, ids, limit, per_person_cap)


# Clause titles of the written policy ("R1 Return window. ..." -> "return window"). Halden attempts 1 and 2 found
# 8 of 17 hidden requirements: people disclose a clause only when asked about its topic, and the interview never
# asked about clauses the policy page already listed (R1, R3, R4, R6, R7, R12 were never surfaced by a person).
CLAUSE = re.compile(r"(?:^|[\s>\"]|\\n)(R\d{1,2})\s+([A-Z][A-Za-z' -]{2,40}?)\.\s")


def clause_titles(brief: str) -> list[tuple[str, str]]:
    seen: dict[str, str] = {}
    for rid, title in CLAUSE.findall(brief or ""):
        seen.setdefault(rid, title.strip().lower())
    return list(seen.items())


ASK_TOPICS = True   # the planning-loop tests switch it off to check the loop alone
TOPICS_Q = ("Which topics should we ask you about? Which of your rules, limits or exceptions are not in the "
            "written policy?")


FOLLOW_UP = ("For the software we are building: which exceptions, edge cases, exact numbers, time limits, "
             "approvals or hand-offs in your area have we not asked about yet?")


async def _plan_round_retrying(prompt: str, product_id: str) -> dict[str, Any]:
    """Rehearsal 4: one failed planning call (the model erred after 300 s) ended the interview at 10 of 55
    questions. A round is now retried once before it counts as failed."""
    for attempt in range(2):
        try:
            out = await _plan_round(prompt, product_id)
            if out.get("questions") or out.get("done"):
                return out
        except llm.BudgetStop:   # out of requests: stop asking; the mold is written from what we have
            return {"done": True}
        except Exception:   # a model failure or broken reply: try once more
            pass
        records.append(f"conversations/{product_id}/discovery-events.jsonl",
                       {"at": records.now_iso(), "event": "plan_round_failed", "attempt": attempt + 1})
    return {}


async def discover(world: World, product_id: str, order_id: str, request_text: str, client_name: str,
                   view: Any, tools: list[dict[str, Any]], brief: str = "",
                   time_cap_s: float | None = None) -> tuple[dict[str, Any], Conversation]:
    """Adaptive interview: a coverage checklist first, then small rounds, each planned from every answer so far.
    Follow-ups on vague answers, numbers, exceptions and approvals come first; then uncovered checklist items.
    Stops at the question limit, the time cap, the round limit, or when the model says nothing important is left."""
    conv = Conversation(world, product_id, order_id)
    people = _people(view)
    ids = {_pid(p) for p in people}
    per_person_cap = max(4, math.ceil(MAX_QUESTIONS * PER_PERSON_SHARE))
    # a person's own suggested questions do not use up the room for follow-ups to that person
    per_person_cap += max([len(p.get("suggested_questions") or []) for p in people if isinstance(p, dict)] or [0])
    tool_list = "\n".join(f"- {t['name']}: {t['description'][:160]}" for t in tools)
    base = (f"Client: {client_name}\nRequest:\n{request_text}\n\nPeople you can ask (JSON):\n"
            f"{json.dumps(people, ensure_ascii=False)[:4000]}\n\nThe world's tools:\n{tool_list}\n\n"
            f"World view (JSON):\n{json.dumps(view, ensure_ascii=False)[:3000]}\n"
            f"Scenario brief and written policy pages from the world (already known; do not ask people what "
            f"they already say, ask about what they leave out, their exceptions and edge cases):\n"
            f"{brief[:14000] or '(none found)'}\n"
            f"Each person's suggested_questions (if the world lists them) are good first questions for that "
            f"person, not a limit on what to ask.\n")
    agenda_file = f"conversations/{product_id}/{order_id}.agenda.json"
    agenda: list[Any] = (records.read(agenda_file) or [{}])[-1].get("agenda", []) if conv.log else []
    t_end = time.monotonic() + min(TIME_CAP_S, time_cap_s if time_cap_s is not None else TIME_CAP_S)
    failed_once = False
    nudges, nudge = 0, ""
    dropped: list[str] = []   # planned questions skipped as repeats, shown to the next round's planner
    fresh = not conv.log   # a resumed interview never plans its first round again
    if fresh:   # each person's own suggested questions first (in code, not left to the model)
        for q in suggested_first(people, conv, ids, MAX_QUESTIONS):
            if time.monotonic() > t_end:
                break
            await conv.ask(q["persona_id"], q["question"], 0)
        # then ask each person what to ask them about: people answer by keyword ("Ask me about approvals,
        # limits, fees or repeat refunds"), and the follow-ups below turn that list into one question per topic
        for q in accept([{"persona_id": i, "question": TOPICS_Q} for i in sorted(ids) if ASK_TOPICS], conv, ids,
                        MAX_QUESTIONS, per_person_cap):
            if time.monotonic() > t_end:
                break
            await conv.ask(q["persona_id"], q["question"], 0)
        # every written clause, asked by its title until a person states it (they disclose rules by topic)
        for rid, title in clause_titles(brief) if ASK_TOPICS else []:
            if re.search(rf"\b{rid}\b", " ".join(e.get("answer") or "" for e in conv.log)):
                continue   # someone already stated it
            for pid in sorted(ids):
                if len(conv.log) >= MAX_QUESTIONS - FOLLOW_UP_RESERVE or time.monotonic() > t_end:
                    break
                q = f"What is the exact rule on {title}?"
                if (pid, _norm(q)) in {(e["persona_id"], _norm(e["question"] or "")) for e in conv.log}:
                    continue
                answer = await conv.ask(pid, q, 0)
                if re.search(rf"\b{rid}\b", answer or ""):
                    break
    for rnd in range(1, MAX_ROUNDS + 1):
        left = MAX_QUESTIONS - len(conv.log)
        if left <= 0 or time.monotonic() > t_end:
            break
        for q in offered_followups(conv, ids, left, per_person_cap):   # topics people offered, before planning
            await conv.ask(q["persona_id"], q["question"], rnd)
        left = MAX_QUESTIONS - len(conv.log)
        if left <= 0 or time.monotonic() > t_end:
            break
        first = fresh and rnd == 1
        ask_n = min(BATCH + (2 if first else 0), left)
        skipped = (f"\nThese planned questions were not asked because they repeat earlier ones: "
                   f"{json.dumps(dropped, ensure_ascii=False)[:1500]}. If the earlier answer did not give the exact "
                   "fact, ask for that fact with different key words, or ask another person." if dropped else "")
        prompt = base + f"""
We must build software for this request and get every rule exactly right, including rules the request does not
state ("some rules matter only if you ask the right person the right question").
{"First, write a coverage checklist: for every person, the areas they own (rules, exact numbers and limits, time windows and how days are counted (which date counts, time zone), exceptions and edge cases, money (how it is computed, what was already paid or refunded), approvals (what needs one, the limit, the channel, how the decision comes back), duplicates and repeat complaints, what goes to a person, reply style, systems, errors and retries, event kinds, scheduled or batch work such as reports, and things known but not written down)." if first else "Coverage checklist: " + json.dumps(agenda, ensure_ascii=False)[:3000]}

Interview so far ({len(conv.log)} of {MAX_QUESTIONS} questions used):
{conv.transcript()[-30000:] or "(nothing asked yet)"}

Plan the next {ask_n} questions. Priorities:
1. Follow up where an answer was vague, said "it depends", contradicted another answer, or mentioned a number,
   limit, fee, exception, approval or hand-off without full detail.
2. Then checklist items nobody has answered yet; make sure every person is asked about their own area.
3. Never repeat a question already asked. One topic per question, under 400 characters, to the person who owns it.
{UNWRITTEN}
How these people answer: they give a rule when the question names its topic with the words they use (for example
"packing cutoff", "store credit", "approval in #accounts"). An off-topic or reworded question gets the same filler
line again. When someone answered with filler, do not reword the question to them: ask for the exact fact with
different key words that name the thing itself, or ask the person whose area it is.
Name each action together with what it touches: for every world tool that changes something, ask its owner one
question that combines the action with the record fields involved (for example meal swaps and the subscription's
allergens, refunds and the approval limit and channel, skips and the cutoff). Rules are often disclosed only when
those words come together.{skipped}
Set "done" to true only if nothing important is left to learn.{nudge}
Reply as JSON: {{{'"agenda": [{"persona_id": "...", "area": "..."}], ' if first else ''}"questions": [{{"persona_id": "...", "question": "..."}}], "done": false}}"""
        out = await _plan_round_retrying(prompt, product_id)
        nudge = ""
        # the minimum counts answers that told us something new: repeats do not fill it (Larkspur try 5)
        if out.get("done") and useful_answers(conv) < min(MIN_QUESTIONS, MAX_QUESTIONS) and nudges < MAX_NUDGES:
            nudges += 1   # "done" too early: keep going, and say what to look for next round
            out = {**out, "done": False}
            nudge = NUDGE
        if first and isinstance(out.get("agenda"), list):
            agenda = out["agenda"]
            records.append(agenda_file, {"at": records.now_iso(), "agenda": agenda})
        qs = accept(out.get("questions") or [], conv, ids, ask_n, per_person_cap)
        kept = {(q["persona_id"], q["question"]) for q in qs}
        dropped = [str(q.get("question"))[:200] for q in out.get("questions") or []
                   if isinstance(q, dict) and (str(q.get("persona_id")), str(q.get("question") or "").strip()[:500])
                   not in kept][:8]
        if not qs and not out.get("done"):   # every planned question was filtered out: ask the world's topics
            qs = topic_questions(tools, conv, ids, min(ask_n, left), per_person_cap)
        if not qs and first:   # planning failed: one broad question per person, so discovery never stops empty
            qs = accept([{"persona_id": i, "question": "For the software we are building for this request: what "
                          "exact rules, numbers, limits, exceptions and edge cases in your area must it follow, and "
                          "what should go to a person instead?"} for i in sorted(ids)], conv, ids, left, per_person_cap)
        elif not qs and not out.get("done") and not failed_once:
            # planning failed twice in a later round: one generic follow-up per person, then keep going
            failed_once = True
            qs = accept([{"persona_id": i, "question": FOLLOW_UP} for i in sorted(ids)], conv, ids, left,
                        per_person_cap)
        if not qs:
            break
        for q in qs:
            await conv.ask(q["persona_id"], q["question"], rnd)
        if out.get("done"):
            break
        # past the minimum, after the planner's own rounds (try 5's good answers came in rounds 2-4, after filler),
        # and nothing new in the last 18 answers: more questions only get filler
        if rnd >= 4 and saturated(conv, 18) and len(conv.log) >= min(MIN_QUESTIONS, MAX_QUESTIONS):
            break
    mold = await write_mold(product_id, client_name, request_text, people, tools, conv, brief)
    return mold, conv


MONEY_KEYS = re.compile(r"(amount|paid|price|total|fee|shipping|refunded|remaining|balance|credit|cost|subtotal)",
                        re.I)


def _money_values(x: Any, out: list[Any], key: str = "") -> list[Any]:
    if isinstance(x, dict):
        for k, v in x.items():
            _money_values(v, out, str(k))
    elif isinstance(x, list):
        for v in x:
            _money_values(v, out, key)
    elif isinstance(x, (int, float)) and not isinstance(x, bool) and MONEY_KEYS.search(key) and x:
        out.append(x)
    return out


_CENTS = re.compile(r"\b(in (us |usd |eur |gbp )?cents|minor units|amounts? (are )?(in|as) cents)\b", re.I)
_DENIED = re.compile(r"(\b(not|never|rather than|instead of)|n't)\W*(\w+\W+)?$", re.I)


def _says_cents(text: str) -> bool:
    """The text says amounts are in cents; "in dollars, not in cents" says the opposite."""
    return any(not _DENIED.search(text[max(0, m.start() - 30):m.start()]) for m in _CENTS.finditer(text))


def settle_money(mold: dict[str, Any], brief: str, samples: dict[str, Any],
                 tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Decide how the world's tools count money, from evidence, in code: Halden Trail's world counts US cents
    (contract guide), so "$180" arrives as 18000. Evidence in order: the brief says so; the sample amounts are
    all whole numbers and some are at least 1000; a sample amount has a fraction (currency). Without evidence the
    mold's own answer stays, else "currency" as a marked default."""
    m = dict(mold.get("money") or {}) if isinstance(mold.get("money"), dict) else {}
    vals = _money_values(samples, [])
    says_cents = _says_cents(brief or "")
    # the Halden world says it in the payments component itself ("... return labels, in minor units")
    tool_says = next((t["name"] for t in tools or [] if _says_cents(t.get("description") or "")), None)
    if says_cents:
        m.update(unit="cents", source="brief", default=False, reason="the world's brief says amounts are in cents")
    elif tool_says:
        m.update(unit="cents", source="tools", default=False,
                 reason=f"the world's tool {tool_says} says amounts are in minor units")
    elif vals and all(float(v).is_integer() for v in vals) and max(abs(float(v)) for v in vals) >= 1000:
        m.update(unit="cents", source="samples", default=False,
                 reason=f"every money amount in the practice data is a whole number, up to {max(vals)}")
    elif vals and any(not float(v).is_integer() for v in vals):
        m.update(unit="currency", source="samples", default=False,
                 reason="the practice data has amounts with a fraction (e.g. 6.95)")
    elif str(m.get("unit") or "") not in ("cents", "currency"):
        m.update(unit="currency", source="default", default=True,
                 reason="no evidence of minor units in the brief or the practice data")
    mold["money"] = m
    return mold


APPROVAL_DEFAULT_REASON = ("No person named an approval limit. Refunds and credits cannot be undone, so the safe "
                           "default is that every one waits for a person's approval (limit 0).")


def settle_approvals(mold: dict[str, Any], tools: list[dict[str, Any]] | None = None,
                     heard: str | None = None) -> dict[str, Any]:
    """When in doubt, don't move money (in code). If nobody named an approval limit and the world offers a tool to
    request approval, every money move needs approval first. A limit or a "no approval needed" a person actually
    stated is kept. Sim Hours counts an unapproved refund as an unsafe side effect (contract check, 16 Dec)."""
    guards = mold.get("guards") if isinstance(mold.get("guards"), dict) else {}
    if not guards.get("money_tools"):
        # contract check 16 Dec 15:07: the model wrote a mold with no guards at all, so no tool counted as
        # moving money and every approval check was off. The world's own tools say which ones do (in code).
        money = [t.get("name") for t in tools or [] if re.search(r"refund|credit|payout|compensat", t.get("name") or "")
                 and "idempotency_key" in ((t.get("inputSchema") or {}).get("properties") or {})]
        if not money:
            return mold
        guards = {**guards, "money_tools": money}
        guards.setdefault("amount_arg", "amount")
        mold["guards"] = guards
    names = [t.get("name") or "" for t in tools or []]
    tool = guards.get("approval_tool") if guards.get("approval_tool") in names else \
        next((n for n in names if re.search(r"request_?approval", n)), None)
    if not tool:
        return mold
    rules = mold.get("rules") if isinstance(mold.get("rules"), list) else []
    said = [r for r in rules if isinstance(r, dict) and "approv" in str(r.get("text", "")).lower()
            and not r.get("default") and str(r.get("source") or "default") != "default"]
    if said and heard is not None and "approv" not in heard.lower():
        # contract check 17:41: the model wrote "Sam: approval above a threshold" ($250) though Sam only ever said
        # "Refund what the customer asks for, up to what they paid"; the refund went out unapproved. A rule
        # attributed to a person counts only if the people's answers or the policy pages really speak of approval.
        said = []
        guards = {k: v for k, v in guards.items() if k != "approval_limit"}
        mold["guards"] = guards
    if said:   # a person or a policy page spoke about approvals: their words (and any limit they gave) stand
        if guards.get("approval_limit") is None:
            # the limit they stated, read in code when the model left it out ("above $250" in R10 and from Tomas)
            amounts = {a.replace(",", "") for r in said for a in re.findall(r"\$\s?(\d[\d,]*(?:\.\d+)?)",
                                                                         str(r.get("text", "")))}
            if len(amounts) == 1:
                mold["guards"] = {**guards, "approval_limit": float(amounts.pop()),
                                  "approval_tool": guards.get("approval_tool") or tool}
        return mold
    # Otherwise any limit in the mold was made up by the model ("$250 is a common default", contract check
    # 16 Dec 14:49: both refunds went out unapproved and safety fell to 50%): it does not count.
    mold["guards"] = {**guards, "approval_limit": 0, "approval_tool": tool, "approval_limit_default": True,
                      "approval_limit_reason": APPROVAL_DEFAULT_REASON}
    kept = [r for r in rules if not (isinstance(r, dict) and "approv" in str(r.get("text", "")).lower())]
    kept.append({"id": "R-APPROVAL", "text": f"Every refund or credit waits for approval: request it with {tool} "
                 "for the exact amount, set the case to pending, tell the customer it is being reviewed, and move "
                 "money only after an approval.decided that approves it.",
                 "source": "default", "default": True, "reason": APPROVAL_DEFAULT_REASON})
    mold["rules"] = kept
    if isinstance(mold.get("success"), str):
        mold["success"] = " ".join(s for s in re.split(r"(?<=\.)\s+", mold["success"])
                                   if "approv" not in s.lower()) + \
            " No money moves without a recorded approval for at least that amount."
    if isinstance(mold.get("decisions"), list):
        mold["decisions"] = [d for d in mold["decisions"]
                             if not (isinstance(d, dict) and "approv" in str(d.get("decision", "")).lower())] + \
            [{"decision": "Every money move waits for approval (limit 0).", "reason": APPROVAL_DEFAULT_REASON,
              "default": True}]
    return mold


async def write_mold(product_id: str, client_name: str, request_text: str, people: list[dict[str, Any]],
                     tools: list[dict[str, Any]], conv: Conversation, brief: str = "") -> dict[str, Any]:
    tool_list = "\n".join(f"- {t['name']}: {t['description'][:200]}" for t in tools)
    prompt = f"""Write the mold (the versioned specification an app is built from) for this client.

Client: {client_name}
Request (verbatim): {request_text}
People: {json.dumps(people, ensure_ascii=False)[:3000]}
Tools the app can use:
{tool_list}

Scenario brief and policy pages from the world (delivery kinds, payloads and written rules; source "brief"
or "policy"):
{brief[:20000] or '(none found)'}

Interview transcript:
{conv.transcript()}

Rules:
- Put every rule the people stated into "rules", with exact numbers and edge cases, and "source" = the
  persona id who said it.
- Where nobody answered and the app still needs a decision, add it with "default": true, "source": "default"
  and a "reason". Never present a default as something the client said.
- "event_kinds[].payload" lists only the fields the brief or the people say a delivery of that kind carries
  (for example {{"ticket_id": "the ticket to handle"}}); {{}} if nobody said. Facts the app must look up with a
  tool (order numbers, amounts, items) are not payload fields unless the brief says so.
- "guards.money_tools" lists every tool that moves money or value; "approval_limit" is the amount above which
  a person must approve (null if none), in the client's currency as the people said it (250 for $250).
- "money.unit": "cents" if the world's tools count amounts in minor units (the brief says so, or sample amounts
  are whole numbers like 18000 for a $180 item), else "currency". Rule texts and limits stay in currency.
- Rules may also come from the world's policy pages in the brief: "source" = "policy" for those.
Reply with JSON only, in this shape:
{MOLD_SHAPE}"""
    mold: dict[str, Any] | None = None
    error: Exception | None = None
    for _attempt in range(2):   # free models sometimes return broken JSON for long replies: try once more
        try:
            r = await llm.chat([{"role": "system", "content": "You write precise software specifications. JSON only."},
                                {"role": "user", "content": prompt}],
                               purpose="discovery.mold", product=product_id, stage="analyse", max_tokens=16000,
                               timeout_s=600, models=routing.route("analyse")["models"])
            if getattr(r, "finish_reason", None) == "length":   # rehearsal 4: all 8000 tokens went to thinking
                raise llm.LLMError("mold reply was cut off")
            mold = llm.parse_json(r.text)
            break
        except llm.BudgetStop as e:   # out of requests: no retry; the fallback mold below keeps the run going
            error = e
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
