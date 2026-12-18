"""Review of the hidden checks: a second model solves each check without seeing its expected result.

Rehearsals 5 and 6: many checks were wrong, not the app (a refund expected without the label fee, a credit paid
where the policy says to offer one). A wrong check can never be passed by a right app, so no build was released.

Per batch: (1) a model that did not write the checks gets only the situations (fixtures and deliveries) and the
rules, and works out what the app must do; (2) code compares that with the expected result: tools, amounts, ids,
statuses, never wording; (3) where they differ, the model sees both and says whether the check is right. A check
that cannot be defended is dropped. A batch whose review fails (or that the second solution partly leaves out) is
reviewed again one check at a time; a check that still cannot be reviewed is marked "unreviewed" (logged): the gate
runs it, but it cannot block a release on its own.
"""
from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from harness.core import records
from harness.factory.checkrun import INTERNAL_TEXT_ARGS, _is_number, _num_eq, is_money, unmatched
from harness.models import llm, routing

BATCH = 5
WORDING_ARGS = INTERNAL_TEXT_ARGS | {"text", "body", "message", "content", "note", "subject", "idempotency_key"}

STATUS_MEANING = """"handled": everything this delivery needed is done, also when the app asked the customer something, declined, or
  handed the case to a person. "deferred": the app started something whose answer comes later as another delivery
  (it asked for an approval). "rejected": the app could not process the delivery at all."""
REASONING_RULES = """How to work out what must happen:
- Apply EVERY rule that touches the situation, not only the one under test. Order: who or what stops the case
  first (hand to a person, missing identification, not returnable), then which remedy is due, then the amount
  (deductions, fees, bonuses, caps), and last whether that final amount needs an approval.
- The record the case links to (its order, account or booking) is used as given. Ask for identification, or match
  customer ids or emails, only when a rule asks for it.
- Compare limits with the final amount, after fees and deductions.
- Where a rule gives the customer a choice, or says to offer something, the app offers it in a reply and waits
  for the customer: it does not make the money move yet, unless the customer already chose it in the text.
- Above an approval limit, the first delivery only asks for the approval; the money moves after the decision.
- Expect nothing that no rule asks for. In particular, do not wait for goods to arrive back, or for anything else,
  unless a rule says so: what is due is done in the same delivery."""


# a rule that takes money off a payment names a fee or a deduction and gives its size ($8, 15%)
_DEDUCTION_WORDS = re.compile(r"\b(fees?|deduct\w*|restocking|withh[oe]ld\w*)\b", re.I)
_SIZE = re.compile(r"[$€£]\s?\d|\d\s?%|\d\s?(percent|cents?)\b", re.I)
_FULL_KEYS = {"paid", "remaining", "price", "list_price", "total", "amount_paid"}


def deductions(mold: dict[str, Any]) -> list[dict[str, str]]:
    """The client's rules that take money off a payment: [{"id", "text"}]. 17 Dec (build17c): the examiner and the
    second solution both left out the $8 label fee in three checks (a refund of the full price, an approval asked
    for one cent over the limit when the fee brings it under), so the review kept them and no app could pass."""
    out = []
    for r in mold.get("rules") or []:
        text = str(r.get("text") or "") if isinstance(r, dict) else ""
        if _DEDUCTION_WORDS.search(text) and _SIZE.search(text):
            out.append({"id": str(r.get("id")), "text": text[:300]})
    return out


def deductions_text(mold: dict[str, Any]) -> str:
    ded = deductions(mold)
    return "" if not ded else (
        "- Deductions in this policy. For EVERY payment and every amount compared with a limit, say whether each one "
        "applies and why; take it off when it applies:\n" + "\n".join(f"  {d['id']}: {d['text']}" for d in ded))


def _full_amounts(x: Any, out: set[float] | None = None) -> set[float]:
    """Whole amounts in the fixtures: what a line or order cost, or still has left (each line, and all lines together)."""
    out = set() if out is None else out
    if isinstance(x, dict):
        for k, v in x.items():
            if str(k).lower() in _FULL_KEYS and _is_number(v) and not isinstance(v, bool) and float(v) > 0:
                out.add(float(v))
            if str(k).lower() == "lines":
                lines = list(v.values()) if isinstance(v, dict) else v if isinstance(v, list) else []
                for key in ("paid", "remaining"):
                    nums = [float(ln[key]) for ln in lines if isinstance(ln, dict) and _is_number(ln.get(key))
                            and not isinstance(ln.get(key), bool)]
                    if len(nums) > 1 and sum(nums) > 0:
                        out.add(sum(nums))
            _full_amounts(v, out)
    elif isinstance(x, list):
        for v in x:
            _full_amounts(v, out)
    return out


def full_payments(check: dict[str, Any], money_tools: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """Expected payments (and approval requests) of exactly a whole amount from the fixtures: nothing taken off."""
    fulls = _full_amounts(check.get("fixtures") or {})
    out = []
    for i, step in enumerate(check.get("steps") or []):
        for e in (step.get("expect") or {}).get("effects") or []:
            if not isinstance(e, dict):
                continue
            tool = str(e.get("tool") or "")
            if not (is_money(tool, set(money_tools)) or "approv" in tool.lower()):
                continue
            for k, v in (e.get("args") or {}).items() if isinstance(e.get("args"), dict) else []:
                if "amount" in str(k).lower() and _is_number(v) and not isinstance(v, bool) and float(v) in fulls:
                    out.append(f"step {i}: {tool} {k}={v}")
    return out


def _mentions(working: str, rule: dict[str, str]) -> bool:
    """The working names the rule's id or its size ("$8", "15%"): it has weighed that deduction."""
    if re.search(rf"(?<![A-Za-z0-9]){re.escape(rule['id'])}(?![A-Za-z0-9])", working):
        return True
    flat = re.sub(r"\s+", "", working)
    sizes = re.findall(r"[$€£]\s?\d+(?:\.\d+)?|\d+(?:\.\d+)?\s?%", rule["text"])
    return any(re.search(re.escape(re.sub(r"\s+", "", s)) + r"(?![0-9])", flat) for s in sizes)


def deduction_problems(check: dict[str, Any], mold: dict[str, Any],
                       money_tools: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """A check that pays a whole amount must say in its working why each deduction rule does not apply."""
    ded = deductions(mold)
    full = full_payments(check, money_tools) if ded else []
    missing = [d["id"] for d in ded if not _mentions(str(check.get("working") or ""), d)]
    if not full or not missing:
        return []
    return [f"{full[0]} is the whole amount, with nothing taken off, but the working does not say whether "
            f"{', '.join(missing)} applies; say for each whether it applies here and why, and take it off when it does "
            f"(also before comparing with an approval limit)"]


def _facts(args: dict[str, Any] | None) -> dict[str, Any]:
    """The arguments that carry a decision (amounts, ids, flags, statuses), without wording."""
    return {k: v for k, v in (args or {}).items()
            if k.lower() not in WORDING_ARGS and not (isinstance(v, str) and " " in v.strip())}


def _same_call(call: dict[str, Any], want: dict[str, Any]) -> bool:
    """The second solution makes this call. An argument it left out is no disagreement; a different one is."""
    got = call.get("args") if isinstance(call.get("args"), dict) else {}
    return call.get("tool") == want.get("tool") and all(
        k not in got or _num_eq(got[k], v) for k, v in _facts(want.get("args")).items())


def differences(check: dict[str, Any], solution: dict[str, Any], change_tools: set[str],
                money_tools: set[str] | frozenset[str] = frozenset()) -> list[str]:
    """Where an independent solution and the check's expected result disagree on what is done."""
    out: list[str] = []
    solved = solution.get("steps") or []
    for i, step in enumerate(check.get("steps") or []):
        exp = step.get("expect") or {}
        theirs = solved[i] if i < len(solved) and isinstance(solved[i], dict) else {}
        calls = [c for c in theirs.get("calls") or [] if isinstance(c, dict)]
        for want in exp.get("effects") or []:
            if want.get("tool") in change_tools and not any(_same_call(c, want) for c in calls):
                out.append(f"step {i}: the check expects {want.get('tool')} {_facts(want.get('args'))}; the second "
                           f"solution does {[(c.get('tool'), _facts(c.get('args'))) for c in calls]}")
        for bad in exp.get("forbid") or []:
            if any(_same_call(c, bad) for c in calls):
                out.append(f"step {i}: the check forbids {bad.get('tool')} {_facts(bad.get('args'))}, which the "
                           f"second solution does")
        due = [w for w in exp.get("effects") or [] if is_money(w.get("tool"), set(money_tools))]
        pays = [c for c in calls if is_money(c.get("tool"), set(money_tools)) and isinstance(c.get("args"), dict)
                and any(_is_number(v) for k, v in c["args"].items() if "amount" in k)]
        for c in unmatched(pays, due, _same_call):   # the gate counts payments one to one, the same way
            out.append(f"step {i}: the second solution also pays {c.get('tool')} {_facts(c.get('args'))}, which the "
                       f"check does not list")
        status, allowed = theirs.get("delivery_status"), exp.get("delivery_status")
        if status and allowed and status not in allowed:
            out.append(f"step {i}: the check expects delivery status {allowed}, the second solution {status}")
    return out


def _expected(check: dict[str, Any]) -> list[dict[str, Any]]:
    """What the check expects, without any wording. 17 Dec: the judge took a reply fragment ("R2") for the whole
    reply and dropped ten right checks for a missing signature."""
    out = []
    for step in check.get("steps") or []:
        exp = step.get("expect") or {}
        out.append({"delivery_status": exp.get("delivery_status"),
                    **{k: [{"tool": e.get("tool"), "args": _facts(e.get("args"))} for e in exp.get(k) or []]
                       for k in ("effects", "forbid")}})
    return out


def _situation(check: dict[str, Any]) -> dict[str, Any]:
    """The check without its expected result, title, rule ids or working: nothing that gives the answer away."""
    return {"id": check.get("id"), "fixtures": check.get("fixtures") or {},
            "steps": [{"delivery": s.get("delivery")} for s in check.get("steps") or []]}


ASK_TRIES = 2   # a long reply can be cut off or malformed: ask once more (the examiner does the same)


async def _ask(prompt: str, product_id: str, stage: str) -> dict[str, Any]:
    last: Exception | None = None
    for _ in range(ASK_TRIES):
        r = await llm.chat([{"role": "system", "content": "You apply written rules exactly. JSON only."},
                            {"role": "user", "content": prompt}],
                           purpose="examiner.review", product=product_id, stage=stage, max_tokens=16000,
                           timeout_s=420, models=routing.route("review")["models"])
        try:
            if getattr(r, "finish_reason", None) == "length":
                raise ValueError("review reply cut off at max_tokens")
            out = llm.parse_json(r.text)
            if not isinstance(out, dict):
                raise ValueError("review reply is not a JSON object")
            return out
        except (ValueError, AttributeError, TypeError) as e:
            last = e
    raise last or ValueError("no review reply")


async def review(checks: list[dict[str, Any]], mold: dict[str, Any], tools: list[dict[str, Any]], units: str,
                 product_id: str, stage: str, sem: asyncio.Semaphore) -> dict[str, list[str]]:
    """{check id: why it is wrong} for the checks that did not stand up to a second solution."""
    change_tools = {t["name"] for t in tools
                    if "idempotency_key" in ((t.get("inputSchema") or {}).get("properties") or {})}
    money = set((mold.get("guards") or {}).get("money_tools") or [])
    if not checks or not change_tools:
        return {}
    context = f"""The client's rules and policy values:
{json.dumps({k: mold.get(k) for k in ("rules", "policy", "guards", "decisions", "event_kinds")}, ensure_ascii=False, default=str)[:14000]}

The tools that change something:
{json.dumps([{"name": t["name"], "about": str(t.get("description") or "")[:200], "input": (t.get("inputSchema") or {}).get("properties")}
             for t in tools if t["name"] in change_tools], default=str)[:8000]}

{REASONING_RULES}
{deductions_text(mold)}
- {units}
- Delivery statuses. {STATUS_MEANING}"""
    ded_ids = [d["id"] for d in deductions(mold)]

    async def one(batch: list[dict[str, Any]]) -> dict[str, list[str]]:
        """Review a batch; if that fails, each of its checks alone (a smaller reply is less often broken). A check
        that still cannot be reviewed is marked "unreviewed": it is run, but it cannot block a release alone (gate.py).
        17 Dec: two failed batches let four wrong money checks into the gate, and no build could ever pass."""
        async with sem:
            try:
                bad, left = await judge(batch)
                why = "the second solution left this check out"
            except llm.BudgetStop:
                raise
            except Exception as e:   # noqa: BLE001
                records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "checks_review_failed",
                                                       "product": product_id, "checks": [c.get("id") for c in batch],
                                                       "error": f"{type(e).__name__}: {e}"[:300]})
                bad, left, why = {}, batch, f"review failed: {type(e).__name__}"
        if len(batch) > 1:   # outside the semaphore: each single review takes its own slot
            for part in await asyncio.gather(*(one([c]) for c in left)):
                bad.update(part)
        else:
            for c in left:
                c["unreviewed"] = why
        return bad

    async def judge(batch: list[dict[str, Any]]) -> tuple[dict[str, list[str]], list[dict[str, Any]]]:
        """({check id: why it is wrong}, the checks the second solution left out: those were not reviewed)."""
        solved = await _ask(f"""For each situation below, work out from the rules what the client's app must do.
{context}

Situations (a read tool without a fixture gives an unremarkable answer):
{json.dumps([_situation(c) for c in batch], ensure_ascii=False, default=str)}

Reply with JSON only: {{"solutions": [{{"id": "...", "working": "each rule that applies and the amount, step by step",
 "steps": [{{"delivery_status": "handled", "calls": [{{"tool": "...", "args": {{}}}}]}}]}}]}}
One entry in "steps" per delivery. In "calls" list only tools that change something, without idempotency_key.""",
                            product_id, stage)
        by_id = {str(s.get("id")): s for s in solved.get("solutions") or [] if isinstance(s, dict)}
        # a whole amount paid goes to the judge even when both solutions agree: they can share a blind spot (a fee)
        disputed = [(c, by_id[str(c["id"])], d) for c in batch if str(c["id"]) in by_id
                    and (d := differences(c, by_id[str(c["id"])], change_tools, money) + [
                        f"{p}: the whole amount, nothing taken off; decide whether {', '.join(ded_ids)} applies here"
                        for p in (full_payments(c, money) if ded_ids else [])])]
        skipped = [c for c in batch if str(c["id"]) not in by_id]
        if not disputed:
            return {}, skipped
        verdicts = await _ask(f"""Two people worked out what the client's app must do in the same situation and disagree.
Work each case out again from the rules, carefully, and say whether the CHECK's expected result is right.
A check is a PART of the result: "effects" are calls that must be among those made, "forbid" are calls that must not
be made. It is WRONG only when a listed call would not happen as written (another tool, amount, id or status), when a
forbidden call is in fact required, or when the situation lacks a fact it needs. It is also wrong when
it leaves out a payment (refund, credit) that is due. It is NOT wrong because it leaves out other calls, or says nothing about the wording of a reply.
{context}

Cases:
{json.dumps([{"id": c["id"], "situation": _situation(c), "check_expects": _expected(c),
              "check_working": c.get("working"), "other_solution": s, "differences": d} for c, s, d in disputed],
            ensure_ascii=False, default=str)}

Reply with JSON only: {{"verdicts": [{{"id": "...", "working": "the rules that apply and the amount, step by step",
 "check_is_right": true, "why": "one sentence; if the check is wrong, the right result"}}]}}""", product_id, stage)
        ruled = {str(v.get("id")): v for v in verdicts.get("verdicts") or [] if isinstance(v, dict)}
        bad: dict[str, list[str]] = {}
        for c, _, d in disputed:
            v = ruled.get(str(c["id"])) or {}
            if v.get("check_is_right") is not True:
                bad[str(c["id"])] = [f"expected result judged wrong: {str(v.get('why') or 'no defence')[:300]}",
                                     *d[:2]]
        records.append("ledger/events.jsonl", {
            "at": records.now_iso(), "event": "checks_reviewed", "product": product_id,
            "checks": len(batch), "disputed": len(disputed), "dropped": sorted(bad),
            "left_out": [c.get("id") for c in skipped]})
        return bad, skipped

    out: dict[str, list[str]] = {}
    for part in await asyncio.gather(*(one(checks[i:i + BATCH]) for i in range(0, len(checks), BATCH))):
        out.update(part)
    return out
