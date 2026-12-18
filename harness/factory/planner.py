"""Planner: turns the mold into (1) named policy values kept as data and (2) issues, one per rule group.

For a change order it decides whether the change only moves policy values (a fast data release through
the same gate) or needs new logic (a builder run).
"""
from __future__ import annotations

import json
from typing import Any

from harness.apphost import change_rules
from harness.core import records
from harness.models import llm, routing

FALLBACK_GROUP = 4   # rules per issue when the planner model gives no usable issues


async def _ask_json(prompt: str, product_id: str, purpose: str, max_tokens: int = 8000) -> dict[str, Any] | None:
    """One planning question, asked at most twice. A reply cut off at max_tokens (finish_reason "length") or
    broken JSON is asked again with a request to be shorter. Returns None if both fail; the caller decides."""
    shorter = ""
    for attempt in range(2):
        try:
            r = await llm.chat([{"role": "system", "content": "You plan software builds precisely. JSON only."},
                                {"role": "user", "content": prompt + shorter}],
                               purpose=purpose, product=product_id, stage="plan", max_tokens=max_tokens,
                               timeout_s=420, models=routing.route("plan")["models"])
            if getattr(r, "finish_reason", None) == "length":   # cut off: even if the JSON parses, part of the plan is missing
                raise ValueError(f"reply cut off at {max_tokens} tokens")
            out = llm.parse_json(r.text)
            if isinstance(out, dict):
                return out
            raise ValueError("reply is not a JSON object")
        except llm.BudgetStop:
            raise   # kill switch or request cap: stop now, never retry around it
        except (ValueError, llm.LLMError) as e:
            records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "planner_reply_unusable",
                                                   "product": product_id, "purpose": purpose, "attempt": attempt + 1,
                                                   "error": f"{type(e).__name__}: {e}"[:300]})
        shorter = "\n\nYour last reply was cut off or was not valid JSON. Reply again, much shorter: no prose."
    return None


def fallback_issues(mold: dict[str, Any], only: set[str] | None = None) -> list[dict[str, Any]]:
    """Issues made by the harness from the mold's rules, in order, when the planner model fails: the builder
    always gets a task list. Each issue quotes its rules, so nothing is lost; only the grouping is plainer."""
    rules = [r for r in mold.get("rules") or [] if isinstance(r, dict) and r.get("id")
             and (only is None or str(r["id"]) in only)]
    issues = []
    for i in range(0, len(rules), FALLBACK_GROUP):
        group = rules[i:i + FALLBACK_GROUP]
        ids = [str(r["id"]) for r in group]
        body = "Implement these rules exactly (policy values from ctx.policy):\n" + "\n".join(
            f"- {r['id']}: {r.get('text', '')}" for r in group)
        issues.append({"title": f"Rules {', '.join(ids)}", "body": body, "rules": ids})
    return issues


async def plan(product_id: str, mold: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Returns (mold with "policy" and guards.approval_limit_param filled in, issues).

    Two small questions instead of one large one: in rehearsal 3 the single reply (params + issues +
    untestable) was cut off at 6000 tokens twice and the build started with no issues."""
    mold_text = json.dumps(mold, ensure_ascii=False, default=str)[:20000]
    values = await _ask_json(f"""Read this mold (a software specification).

1. "params": every business number, limit, window, fee, percentage, rate, channel name or date range that a rule
   uses, as a flat object of snake_case names to values (numbers as numbers; dates as ISO strings). Code will read
   these by name, so a later value change needs no code change. Leave out technical settings (idempotency key
   formats, retries, timeouts, logging): the app host handles those. If a person must approve amounts above a
   limit, name that param exactly "approval_limit". Money values are in the client's currency as the people say
   them (250 for $250, 8 for an $8 fee), never in cents, even when the world's tools count cents.
2. "untestable": rules whose effect cannot be seen from outside the app within one shift: no tool call, reply,
   status or answer shows it (for example weekly metrics, audit-log retention, reports, success targets). Give each
   an id and a short reason. Rules that move money, set limits, fees or approvals are always testable: never list them.

Mold:
{mold_text}

Reply with JSON only: {{"params": {{}}, "untestable": [{{"id": "R14", "reason": "..."}}]}}""",
                           product_id, "planner.params")
    if values is None:
        # without policy values the builder would hard-code numbers and a later value change would not reach
        # the app: stop here; the order falls back to the generic runtime (logged as build_pipeline_failed)
        raise llm.LLMError("planner could not produce the policy values (two unusable replies)")
    params = values.get("params") if isinstance(values.get("params"), dict) else {}
    plan_out = await _ask_json(f"""Group the rules of this mold into 3 to 6 implementable issues (for example:
identification and hand-off, windows and refunds, fees and caps, approvals, replies). Every rule id belongs to
exactly one issue. Each issue: "title", "body" (at most 3 sentences: what to implement, naming the param names
it reads) and "rules" (rule ids).

Param names the code reads: {json.dumps(sorted(params))}

Mold:
{mold_text}

Reply with JSON only: {{"issues": [{{"title": "...", "body": "...", "rules": ["R1"]}}]}}""",
                               product_id, "planner.issues")
    issues = [i for i in (plan_out or {}).get("issues") or [] if isinstance(i, dict) and i.get("title")]
    from_fallback = not issues
    if from_fallback:
        issues = fallback_issues(mold)
    covered = {str(r) for i in issues for r in i.get("rules") or []}
    missing = {str(r["id"]) for r in mold.get("rules") or [] if isinstance(r, dict) and r.get("id")} - covered
    if missing:   # a rule in no issue would never be built: give it an issue of its own
        issues += fallback_issues(mold, only=missing)
    if from_fallback or missing or not params:   # loud: a silent empty plan cost rehearsal 3 its build
        records.append("ledger/events.jsonl", {
            "at": records.now_iso(), "event": "planner_degraded", "product": product_id,
            "params": len(params), "issues": len(issues), "rules_added_by_harness": sorted(missing),
            "issues_from": "fallback (one issue per group of rules)" if from_fallback else "planner"})
    mold = dict(mold)
    mold["policy"] = {"versions": [{"effective_from": None, "params": params, "source": "mold v1 rules"}]}
    guards = dict(mold.get("guards") or {})
    limit_name = "approval_limit" if "approval_limit" in params else next(
        (k for k in params if "approval" in k and "limit" in k), None)
    if limit_name:
        guards["approval_limit_param"] = limit_name
        if params.get(limit_name) is None and guards.get("approval_limit") is not None:
            params[limit_name] = guards["approval_limit"]   # a null param must not switch the guard off
    mold["guards"] = guards
    mold["untestable_rules"] = [u for u in values.get("untestable") or [] if isinstance(u, dict) and u.get("id")]
    return mold, issues


async def plan_change(product_id: str, mold: dict[str, Any], change_text: str, effective_from: str
                      ) -> dict[str, Any]:
    """Decide how to ship a change. Returns {"kind": "params" | "logic", "params": {...changed values...},
    "new_params": {...}, "rules_changed": [...], "issue": {"title", "body"}}."""
    current: dict[str, Any] = {}   # every version in order: a change stores only what it changed
    for v in (mold.get("policy") or {}).get("versions") or []:
        current.update((v or {}).get("params") or {})
    prompt = f"""A client sent a change order for a live app. Current policy values (code reads these by name):
{json.dumps(current, ensure_ascii=False)}

Rules (mold): {json.dumps(mold.get('rules'), ensure_ascii=False, default=str)[:10000]}

Change order: {change_text}

Answer in JSON:
- "params": the existing param names whose values change, with their new values;
- "new_params": params the change introduces (new names) with values;
- "kind": "params" if changing values of existing params fully implements the change, else "logic"
  (for example a new condition, a new bonus, a window that depends on a new date range);
- "rules_changed": rule ids affected; "issue": {{"title": "...", "body": "what the code must now do"}}.
JSON only."""
    r = await llm.chat([{"role": "system", "content": "You analyse change requests precisely. JSON only."},
                        {"role": "user", "content": prompt}],
                       purpose="planner.change", product=product_id, stage="plan", max_tokens=3000,
                       timeout_s=300, models=routing.route("plan")["models"])
    if getattr(r, "finish_reason", None) == "length":   # even if the JSON parses, part of the plan is missing
        raise ValueError("change plan cut off at max_tokens")
    out = llm.parse_json(r.text)
    out["kind"] = "params" if out.get("kind") == "params" and not out.get("new_params") else "logic"
    out["effective_from"] = effective_from
    return out


def settle_change(mold: dict[str, Any], change: dict[str, Any], change_text: str) -> dict[str, Any]:
    """Put a new approval limit where the guards read it, whatever the model called it or whether it planned at all
    (attempt 1 saved Halden's $150 as "refund_approval_limit"; the guard went on using $250)."""
    name = (mold.get("guards") or {}).get("approval_limit_param") or "approval_limit"
    values = {**(change.get("new_params") or {}), **(change.get("params") or {})}
    limit = change_rules.stated_approval_limit(change_text)
    if limit is None and name not in values:   # not in plain words: a limit the plan named differently
        alike = [v for k, v in values.items() if "approv" in k and ("limit" in k or "threshold" in k)
                 and isinstance(v, (int, float))]
        limit = float(alike[0]) if len(alike) == 1 else None
    if limit is None:
        return change
    return {**change, "params": {**(change.get("params") or {}), name: limit}}


def add_policy_version(mold: dict[str, Any], params: dict[str, Any], effective_from: str, source: str
                       ) -> dict[str, Any]:
    mold = json.loads(json.dumps(mold, default=str))
    versions = (mold.setdefault("policy", {}).setdefault("versions", []))
    versions.append({"effective_from": effective_from, "params": params, "source": source})
    return mold
