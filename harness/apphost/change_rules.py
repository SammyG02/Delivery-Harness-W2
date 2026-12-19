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


_LIMIT = re.compile(r"approv\w*[\s-]+(?:limit|threshold)\b", re.I)
_MONEY = re.compile(r"[$€£]\s?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)")
_SENTENCE_END = re.compile(r"[.;\n](?!\d)")
# another named thing: the amounts after it are not the limit's ("..., and the label fee goes up to $10")
_OTHER = re.compile(r"\b(?:fees?|bonus|shipping|price|deposit)\b", re.I)
_OTHER_AFTER_AMOUNT = re.compile(r"\b(?:fees?|bonus|shipping|price|deposit|credits?)\b", re.I)
_NEW = re.compile(r"(?:\bto|\bnow|\bbecomes?|\bis|\bbe|->|→|=)\W*$", re.I)     # right before the new amount
_OLD = re.compile(r"(?:\bfrom|\bwas|\bwere|\bnot|\bthan|\binstead of|\bcurrently|\bof|\bby)\W*$", re.I)
_STEP = re.compile(r"\bby\W*$", re.I)     # "down by $100" is a difference, never a limit


def _limit_in(text: str, start: int, end: int, before: str | None) -> float | None:
    """The limit stated in one sentence part text[start:end] after the words "approval limit"; `before` is an amount
    standing right before them ("a $150 approval limit")."""
    found = []
    for m in _MONEY.finditer(text, start, end):
        lead = text[max(start, m.start() - 25):m.start()]
        if _MONEY.search(lead):   # only the words since the previous amount
            lead = lead[list(_MONEY.finditer(lead))[-1].end():]
        if not _STEP.search(lead):
            found.append((float(m.group(1).replace(",", "")), bool(_NEW.search(lead)), bool(_OLD.search(lead))))
    new = [v for v, is_new, _ in found if is_new]
    if new:
        return new[-1]
    rest = [v for v, _, is_old in found if not is_old]
    if before and not rest:
        return float(before.replace(",", ""))
    amounts = rest or [v for v, _, _ in found]
    return min(amounts) if amounts else None     # unclear which one is new: the lower one is the safe one


def stated_approval_limit(text: str) -> float | None:
    """The new approval limit a change order states in plain words ("the approval limit drops to $150"), in
    currency. Read in code: on 16 Dec Halden's $150 never reached the money guard in any of four runs (saved under
    another name once, lost with an empty plan three times), so refunds of $150-250 needed no approval. Old and new
    amount may both be named, in many wordings ("was $250 and is now $150"); other things' amounts never count."""
    text, found = text or "", None
    for m in _LIMIT.finditer(text):
        stop = _SENTENCE_END.search(text, m.end())
        end = stop.start() if stop else len(text)
        again = _LIMIT.search(text, m.end(), end)
        end = again.start() if again else end
        first = _MONEY.search(text, m.end(), end)
        other = _OTHER.search(text, m.end(), end)
        later = _OTHER_AFTER_AMOUNT.search(text, first.end(), end) if first else None
        end = min([end] + [o.start() for o in (other, later) if o])
        lead = re.search(_MONEY.pattern + r"\s+$", text[:m.start()])
        limit = _limit_in(text, m.end(), end, lead.group(1) if lead else None)
        found = found if limit is None else limit
    return found if found is not None else _needs_approval_over(text)


_NEEDS_APPROVAL = re.compile(r"\b(?:needs?|require[sd]?|must (?:get|have|be)|go(?:es)? to)\b[^.;\n]*\bapprov", re.I)
_NOT = re.compile(r"\b(?:no longer|not|never|without)\b|n't\b", re.I)
_OVER = re.compile(r"\b(?:over|above|more than|exceeding|greater than|in excess of)\s+$", re.I)
_OR_MORE = re.compile(r"^\s*(?:or more|or above|and up|and above)\b", re.I)


def _needs_approval_over(text: str) -> float | None:
    """A limit said without the words "approval limit": "any refund over $150 now needs approval". Amounts that are
    not a threshold ("the label fee goes up to $10") never count; "$150 or more" means $150 itself needs it too.
    A sentence that says approval is no longer needed gives none; two thresholds give the lower one."""
    found = []
    for part in re.split(_SENTENCE_END, text or ""):
        if not _NEEDS_APPROVAL.search(part) or _NOT.search(part):
            continue
        for m in _MONEY.finditer(part):
            value = float(m.group(1).replace(",", ""))
            if _OVER.search(part[:m.start()]):
                found.append(value)
            elif _OR_MORE.search(part[m.end():]):
                found.append(round(value - 0.01, 2))
    return min(found) if found else None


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


def in_the_app(mold: dict[str, Any]) -> set[str]:
    """Change orders whose added action is in this version's own code (it was rebuilt for them): the host must not
    do it a second time. A version that only got new values still needs the host to do it."""
    return {str(c.get("order_id")) for c in mold.get("changes") or [] if isinstance(c, dict) and c.get("in_the_app")}


def validate(rule: dict[str, Any], schemas: dict[str, dict[str, Any]]) -> str | None:
    """None if usable: both tools exist, the follow-up changes something (takes a key) and gets its required args."""
    w, t = rule.get("when_tool"), rule.get("then_tool")
    if w not in schemas or t not in schemas:
        return f"unknown tool ({w}, {t})"
    props = (schemas[t] or {}).get("properties") or {}
    if "idempotency_key" not in props:
        return f"{t} is not an action"
    if "approval" in str(t).lower():
        # Larkspur try 5: "missing-item refunds over 20 need Aoife's approval" became "after every refund, request
        # approval": no condition, and the approval after the money. Sim Hours refused all 115 (invalid_args). An
        # approval comes before the money and depends on the amount; the app's model handles it from the change
        # notice (it asked first for LK-21's 37.50 refund).
        return f"{t} asks for approval: it must come before the money, not run after {w}"
    missing = [a for a in (schemas[t] or {}).get("required") or [] if a != "idempotency_key"
               and a not in (rule.get("then_args") or {})]
    if missing:
        return f"{t} lacks required arguments {missing}"
    args = rule.get("then_args") or {}
    for k, v in list(args.items()):
        if k in props and isinstance(v, str) and k.lower().startswith("channel"):
            args[k] = v.strip().lstrip("#")
    return None
