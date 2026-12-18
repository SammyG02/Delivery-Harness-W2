"""Fit a reader-model answer to the fields the app asked for (plain code, no model).

The reader is asked for JSON-schema fields (an enum, a boolean, a number) but a model sometimes answers in words:
"Never used, still in its bag" where the enum allows only unused | used | damaged, "yes" for a boolean, "$24.50"
for a number. The app then sees a value it does not know and asks the customer a fact they already gave (a peer
harness saw exactly this on a real Halden run). Each field is fitted to its own schema:

- enum: an exact value is kept; a value that differs only in case, spaces, hyphens or underscores is mapped onto
  the allowed one; anything else becomes None, so the app's own fallback runs. Words are never searched for an
  allowed value: "never used" contains "used", and mapping it there would turn the meaning around.
- boolean: true/false, yes/no, y/n, 1/0 (as words or numbers); anything else becomes None.
- number / integer: a number is kept; text such as "$24.50", "24.50 USD" or "1,200" becomes the number; anything
  else becomes None. An integer field takes only whole numbers.
- string: a number or boolean becomes its text; other types are left alone.
- any other schema (object, array, no type), and keys the app did not ask for, are left as they are.
"""
from __future__ import annotations

import re
from typing import Any

_TRUE = {"true", "yes", "y", "1"}
_FALSE = {"false", "no", "n", "0"}
_NUMBER = re.compile(r"^[^\d\-+.]*([-+]?\d[\d,]*(?:\.\d+)?|[-+]?\.\d+)[^\d]*$")


def _norm(v: Any) -> str:
    return re.sub(r"[\s_\-]+", "", str(v).strip().lower())


def _types(schema: dict[str, Any]) -> set[str]:
    t = schema.get("type")
    return {t} if isinstance(t, str) else {x for x in t if isinstance(x, str)} if isinstance(t, list) else set()


def _to_number(v: Any) -> float | None:
    if isinstance(v, bool):
        return None
    if isinstance(v, (int, float)):
        return float(v)
    if isinstance(v, str):
        m = _NUMBER.match(v.strip())
        if m:
            try:
                return float(m.group(1).replace(",", ""))
            except ValueError:
                return None
    return None


def fit_value(value: Any, schema: Any) -> Any:
    """One value fitted to one field's schema (see the module docstring)."""
    if value is None or not isinstance(schema, dict):
        return value
    enum = schema.get("enum")
    if isinstance(enum, list) and enum:
        if value in enum:
            return value
        hits = [e for e in enum if _norm(e) == _norm(value)]
        return hits[0] if len(hits) == 1 else None
    types = _types(schema)
    if not types:
        return value
    if "boolean" in types:
        if isinstance(value, bool):
            return value
        word = str(value).strip().lower()
        if word in _TRUE:
            return True
        if word in _FALSE:
            return False
        return value if types - {"boolean", "null"} and not isinstance(value, (int, float)) else None
    if types & {"number", "integer"}:
        n = _to_number(value)
        if n is None:
            return value if types - {"number", "integer", "null"} else None
        if "number" not in types:   # an integer field
            return int(n) if n.is_integer() else None
        return int(n) if isinstance(value, int) and not isinstance(value, bool) else n
    if "string" in types and isinstance(value, (bool, int, float)):
        return str(value).lower() if isinstance(value, bool) else str(value)
    return value


def fit_reading(out: Any, fields: Any) -> Any:
    """The reader's answer with every asked-for field fitted to its schema. Anything that is not a dict of fields
    (None when the model is down) is returned unchanged."""
    if not isinstance(out, dict) or not isinstance(fields, dict):
        return out
    return {k: (fit_value(v, fields[k]) if k in fields else v) for k, v in out.items()}
