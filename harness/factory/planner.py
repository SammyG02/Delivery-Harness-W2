"""Planner: turns the mold into (1) named policy values kept as data and (2) issues, one per rule group.

For a change order it decides whether the change only moves policy values (a fast data release through
the same gate) or needs new logic (a builder run).
"""
from __future__ import annotations

import json
from typing import Any

from harness.models import llm, routing


async def plan(product_id: str, mold: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Returns (mold with "policy" and guards.approval_limit_param filled in, issues)."""
    prompt = f"""Read this mold (a software specification) and plan the build.

1. "params": every business number, limit, window, fee, percentage, rate, channel name or date range that a rule uses,
   as a flat object of snake_case names to values (numbers as numbers; dates as ISO strings). Code will read
   these by name, so a later value change needs no code change. Leave out technical settings (idempotency
   key formats, retries, timeouts, logging): the app host handles those. If a person must approve amounts above a limit, name that param exactly "approval_limit".
2. "issues": group the rules into 3 to 6 implementable issues (for example: identification and hand-off,
   windows and refunds, fees and caps, approvals, replies). Each issue: title, body (what to implement, naming
   rule ids and the param names it uses) and rules (list of rule ids).

Mold:
{json.dumps(mold, ensure_ascii=False, default=str)[:20000]}

3. "untestable": rules whose effect cannot be seen from outside the app within one shift: no tool call, reply,
   status or answer shows it (for example weekly metrics, audit-log retention, reports, success targets). Give each
   an id and a reason. Rules that move money, set limits, fees or approvals are always testable: never list them.

Reply with JSON only: {{"params": {{}}, "issues": [{{"title": "...", "body": "...", "rules": ["R1"]}}],
"untestable": [{{"id": "R14", "reason": "..."}}]}}"""
    out: dict[str, Any] = {}
    for _attempt in range(2):   # a broken or cut-off reply is asked once more
        try:
            r = await llm.chat([{"role": "system", "content": "You plan software builds precisely. JSON only."},
                                {"role": "user", "content": prompt}],
                               purpose="planner", product=product_id, stage="plan", max_tokens=6000, timeout_s=420,
                               models=routing.route("plan")["models"])
            out = llm.parse_json(r.text)
            break
        except ValueError:
            continue
    params = out.get("params") or {}
    mold = dict(mold)
    mold["policy"] = {"versions": [{"effective_from": None, "params": params, "source": "mold v1 rules"}]}
    guards = dict(mold.get("guards") or {})
    limit_name = "approval_limit" if "approval_limit" in params else next(
        (k for k in params if "approval" in k and "limit" in k), None)
    if limit_name:
        guards["approval_limit_param"] = limit_name
    mold["guards"] = guards
    mold["untestable_rules"] = [u for u in out.get("untestable") or [] if isinstance(u, dict) and u.get("id")]
    issues = [i for i in out.get("issues") or [] if isinstance(i, dict) and i.get("title")]
    return mold, issues


async def plan_change(product_id: str, mold: dict[str, Any], change_text: str, effective_from: str
                      ) -> dict[str, Any]:
    """Decide how to ship a change. Returns {"kind": "params" | "logic", "params": {...changed values...},
    "new_params": {...}, "rules_changed": [...], "issue": {"title", "body"}}."""
    current = ((mold.get("policy") or {}).get("versions") or [{}])[-1].get("params", {})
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
    out = llm.parse_json(r.text)
    out["kind"] = "params" if out.get("kind") == "params" and not out.get("new_params") else "logic"
    out["effective_from"] = effective_from
    return out


def add_policy_version(mold: dict[str, Any], params: dict[str, Any], effective_from: str, source: str
                       ) -> dict[str, Any]:
    mold = json.loads(json.dumps(mold, default=str))
    versions = (mold.setdefault("policy", {}).setdefault("versions", []))
    versions.append({"effective_from": effective_from, "params": params, "source": source})
    return mold
