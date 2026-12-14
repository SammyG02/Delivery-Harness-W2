"""Exact money and date helpers (no floats in decisions)."""
from __future__ import annotations

from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal


def money(x: float | int | str | Decimal) -> Decimal:
    """Round to cents, half up: money(51.428) -> Decimal('51.43')."""
    return Decimal(str(x)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def to_date(s: str | date | datetime) -> date:
    if isinstance(s, datetime):
        return s.date()
    if isinstance(s, date):
        return s
    s = s.strip()
    if "T" in s or " " in s:
        return datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    return date.fromisoformat(s[:10])


def days_between(start: str | date | datetime, end: str | date | datetime) -> int:
    """Whole days from start to end. The start day is day 0."""
    return (to_date(end) - to_date(start)).days
