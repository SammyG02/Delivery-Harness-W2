"""Reading world records whatever shape they come in. Written by the harness author, not by agents.

A friend's real Halden run (16 Dec): the live orders tool answered {"order": {..., "lines": {"L1": {...}}}}
(lines keyed by line id, wrapped in "order"); the hidden tests had assumed a plain list of lines, and 35 of
41 tickets crashed on that one difference. The practice copy had no orders, so nobody had seen the real shape.
Apps read orders and lines through these helpers, so every shape below works.
"""
from __future__ import annotations

import re
from typing import Any

WRAPPERS = ("order", "record", "result", "data", "response", "item")


def order_record(res: Any) -> dict[str, Any]:
    """The order itself, from {"order": {...}}, {"data": {"order": {...}}}, {"response": {...}} or the bare
    order. Returns {} when there is none."""
    cur = res
    for _ in range(4):
        if not isinstance(cur, dict):
            return {}
        if "lines" in cur or "line_items" in cur or "items" in cur:
            return cur
        inner = next((cur[k] for k in WRAPPERS if isinstance(cur.get(k), dict)), None)
        if inner is None:
            return cur
        cur = inner
    return cur if isinstance(cur, dict) else {}


def order_lines(res: Any) -> list[dict[str, Any]]:
    """Every line of an order as a list of dicts, each with "line_id" set. Accepts lines as a list
    ([{"line_id": "L1", ...}]) or as a mapping keyed by line id ({"L1": {...}}), inside any of the wrappers
    order_record accepts. A line without its own id gets the mapping key (or its position, from 1)."""
    order = order_record(res)
    raw = next((order[k] for k in ("lines", "line_items", "items") if k in order), None)
    out: list[dict[str, Any]] = []
    if isinstance(raw, dict):
        for key, line in raw.items():
            if isinstance(line, dict):
                out.append({**line, "line_id": str(line.get("line_id") or line.get("id") or key)})
    elif isinstance(raw, list):
        for i, line in enumerate(raw, 1):
            if isinstance(line, dict):
                out.append({**line, "line_id": str(line.get("line_id") or line.get("id") or i)})
    return out


def order_line(res: Any, line_id: Any) -> dict[str, Any] | None:
    """One line by its id ("L1" also matches a line whose id is "1", and the other way round)."""
    want = str(line_id)
    lines = order_lines(res)
    for line in lines:
        if line["line_id"] == want:
            return line
    bare = want.lstrip("Ll")
    for line in lines:
        if line["line_id"].lstrip("Ll") == bare:
            return line
    return None


def record(res: Any, name: str) -> dict[str, Any]:
    """One record by its name, with the answer's other fields kept: record(res, "ticket") gives the ticket's
    fields from {"ticket": {...}, "replies": 0}, {"result": {"ticket": {...}}} or the bare ticket."""
    cur = res
    for _ in range(4):
        if not isinstance(cur, dict):
            return {}
        if isinstance(cur.get(name), dict):
            outer = {k: v for k, v in cur.items() if k != name}   # an empty field inside never hides a full one
            return {**outer, **{k: v for k, v in cur[name].items() if v not in ("", None) or not outer.get(k)}}
        inner = next((cur[k] for k in WRAPPERS if k != name and isinstance(cur.get(k), dict)), None)
        if inner is None:
            return cur
        cur = inner
    return cur if isinstance(cur, dict) else {}


def with_both_ids(res: Any) -> Any:
    """The same answer, where a named record has its id under both usual names: {"ticket": {"id": "T1"}} also gets
    "ticket_id", and the other way round. 17 Dec: the example said ticket_id, the live world says id, and nine of
    ten cases crashed on that. Nothing is changed or removed, only the missing name is added."""
    if not isinstance(res, dict):
        return res
    out = {}
    for name, value in res.items():
        value = with_both_ids(value)
        if isinstance(value, dict) and name not in WRAPPERS[1:]:
            own = f"{name}_id"
            if "id" in value and own not in value:
                value = {**value, own: value["id"]}
            elif own in value and "id" not in value:
                value = {**value, "id": value[own]}
        out[name] = value
    return out


def defuse_marks(text: str) -> str:
    """Customer text with its own <customer_message> marks made harmless, so it can never close ours early."""
    return re.sub("customer_message", "customer-message", text, flags=re.I)


def lines_field(res: Any) -> dict[str, Any]:
    """The ctx.read field for "which items is this about": the model picks from the order's own line ids. 17 Dec:
    asked openly for "items", it answered with the order number, and the app asked the customer what they had
    already said. With one item on the order there is nothing to pick."""
    lines = [x for x in order_lines(res) if x["line_id"] != "SHIP"]
    names = "; ".join(f"{x['line_id']} = {x.get('name') or x.get('title') or x.get('sku') or 'item'}" for x in lines)
    return {"type": "array", "items": {"type": "string", "enum": [x["line_id"] for x in lines]},
            "description": f"Ids of the order lines the message is about. The order has: {names}. "
                           f"Empty only when the message could mean several of them."}
