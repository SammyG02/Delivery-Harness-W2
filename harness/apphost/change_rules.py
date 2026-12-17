"""Change orders that add an action ("from now on, post every refund in #approvals too") become code.

16 Dec, real contract checks: the change reached the app at once, but the model did not always do what it
asked, and two refunds without the post cost half the safety score. So the harness turns such a change into a
rule the moment it arrives:
    {"order_id", "effective_from", "when_tool": "payments_refund",
     "then_tool": "teamchat_post", "then_args": {"channel": "approvals", "text": "Refund of {amount} on {order_id}"}}
and every app (generic runtime and built apps) runs `then_tool` in code after each successful `when_tool`
call made from `effective_from` on. A catch-up pass does the same for calls made between the change's
arrival and the rule being ready. Each follow-up carries a key derived from the call it follows, so it
happens exactly once.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

FILE = "change-rules.json"


def load(state_dir: Path) -> list[dict[str, Any]]:
    f = Path(state_dir) / FILE
    try:
        rules = json.loads(f.read_text()) if f.exists() else []
    except (OSError, json.JSONDecodeError):
        return []
    return [r for r in rules if isinstance(r, dict) and r.get("when_tool") and r.get("then_tool")]


def save(state_dir: Path, rules: list[dict[str, Any]]) -> None:
    f = Path(state_dir) / FILE
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps(rules, indent=1))
    tmp.replace(f)


_MONEY = r"[$€£]\s?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)"
# between the limit and its amount: no other amount, no new sentence, and no other named thing (a fee, a bonus)
_GAP = r"(?:(?!\b(?:fees?|bonus|credits?|shipping|price|deposit)\b)[^.;$€£])"
_LIMIT = re.compile(rf"(?:approv\w*[\s-]+(?:limit|threshold)\b(?P<gap>{_GAP}{{0,60}}?){_MONEY}|"
                    rf"{_MONEY}\s+approv\w*[\s-]+(?:limit|threshold)\b)"
                    rf"(?:(?:(?!\band\b){_GAP}){{0,30}}?\bto\s+{_MONEY})?", re.I)


def stated_approval_limit(text: str) -> float | None:
    """The new approval limit a change order states in plain words ("the approval limit drops to $150"), in
    currency. Read in code: on 16 Dec Halden's $150 never reached the money guard in any of four runs (saved under
    another name once, lost with an empty plan three times), so refunds of $150-250 needed no approval. "From $250
    to $150" means $150; an amount of something else in the same sentence (a label fee) never counts."""
    found = None
    for m in _LIMIT.finditer(text or ""):
        first, before, then = m.group(2), m.group(3), m.group(4)
        reached = first and re.search(r"\bto\s*$", m.group("gap") or "")      # "drops to $150": already the new one
        found = float(((first if reached else then) or first or before).replace(",", ""))
    return found


def notices(state_dir: Path, mold: dict[str, Any]) -> list[dict[str, Any]]:
    """Change orders received but not yet in this version's mold (written by the harness the moment they arrive)."""
    f = Path(state_dir) / "change-notices.json"
    try:
        found = json.loads(f.read_text()) if f.exists() else []
    except (OSError, json.JSONDecodeError):
        return []
    known = {c.get("order_id") for c in mold.get("changes") or [] if isinstance(c, dict)}
    return [n for n in found if isinstance(n, dict) and n.get("order_id") not in known]


def limit_from_notices(new: list[dict[str, Any]], when: str) -> float | None:
    """The approval limit a change order states while the old version still runs: it holds at once, before the
    switch, for cases from its time on. None when no notice states one."""
    limit = None
    for n in sorted(new, key=lambda n: n.get("virtual_now") or ""):
        stated = stated_approval_limit(str(n.get("text") or ""))
        if stated is not None and (not when or (n.get("virtual_now") or "") <= when):
            limit = stated
    return limit


def _fill(template: Any, values: dict[str, Any]) -> Any:
    if isinstance(template, str):
        return re.sub(r"\{(\w+)\}", lambda m: str(values.get(m.group(1), m.group(0))), template)
    if isinstance(template, dict):
        return {k: _fill(v, values) for k, v in template.items()}
    return template


def followups(rules: list[dict[str, Any]], tool: str, args: dict[str, Any], result: Any,
              when: str, done_at: str = "") -> list[tuple[dict[str, Any], str, dict[str, Any]]]:
    """(rule, then_tool, then_args) for each rule that a successful `tool` call triggers. A rule applies to an
    action from the change on: by the delivery's virtual time, or, for a case opened before the change but acted
    on after it arrived (16 Dec: CK-1), by the real time the action was done (`done_at`, ISO)."""
    out = []
    values = {k: v for k, v in args.items() if k != "idempotency_key"}
    if isinstance(result, dict):
        values.update({k: v for k, v in result.items() if isinstance(v, (str, int, float))})
    for r in rules:
        if r["when_tool"] != tool:
            continue
        eff, since = r.get("effective_from") or "", r.get("since_real") or ""
        after_change = (not eff or not when or when >= eff) or (since and done_at and done_at >= since)
        if not after_change:
            continue
        out.append((r, r["then_tool"], _fill(r.get("then_args") or {}, values)))
    return out


def validate(rule: dict[str, Any], schemas: dict[str, dict[str, Any]]) -> str | None:
    """None if usable: both tools exist, the follow-up changes something (takes a key) and gets its required args."""
    w, t = rule.get("when_tool"), rule.get("then_tool")
    if w not in schemas or t not in schemas:
        return f"unknown tool ({w}, {t})"
    props = (schemas[t] or {}).get("properties") or {}
    if "idempotency_key" not in props:
        return f"{t} is not an action"
    missing = [a for a in (schemas[t] or {}).get("required") or [] if a != "idempotency_key"
               and a not in (rule.get("then_args") or {})]
    if missing:
        return f"{t} lacks required arguments {missing}"
    args = rule.get("then_args") or {}
    for k, v in list(args.items()):
        if k in props and isinstance(v, str) and k.lower().startswith("channel"):
            args[k] = v.strip().lstrip("#")
    return None
