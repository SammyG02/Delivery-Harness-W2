"""Exact money and date helpers (no floats in decisions)."""
from __future__ import annotations

from datetime import date, datetime, timezone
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


def zone(name: object):
    """A time zone from its name ("Europe/Dublin"); UTC when the name is empty or unknown."""
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    if isinstance(name, str) and name.strip():
        try:
            return ZoneInfo(name.strip())
        except (ZoneInfoNotFoundError, ValueError):
            pass
    return timezone.utc


def in_zone(when: str | datetime, tz: object) -> datetime:
    """A moment on the clock of the zone named `tz`. A time with an offset or Z (ctx.virtual_now) is converted;
    a time without one (a local cutoff or delivery time) is taken as already local there.
    in_zone("2026-03-10T02:30:00Z", "America/New_York") -> 2026-03-09 22:30-04:00; compare both sides in one zone."""
    z = zone(tz)
    at = when if isinstance(when, datetime) else datetime.fromisoformat(str(when).strip().replace("Z", "+00:00"))
    return at.replace(tzinfo=z) if at.tzinfo is None else at.astimezone(z)


def days_between(start: str | date | datetime, end: str | date | datetime) -> int:
    """Whole days from start to end. The start day is day 0."""
    return (to_date(end) - to_date(start)).days


# ---------------- the world's money unit (Halden Trail's world counts in US cents: 18000 = $180.00)
MINOR_UNITS = {"cents", "cent", "minor", "minor_units", "minor units", "pence", "penny", "pennies"}


def scale(mold: dict | None) -> int:
    """World units per unit of the client's currency: 100 when the world's tools count in cents, else 1.
    Policy values (limits, fees) stay in the client's currency, as the people said them."""
    m = (mold or {}).get("money") or {}
    if isinstance(m.get("scale"), (int, float)) and m["scale"] > 0:
        return int(m["scale"])
    return 100 if str(m.get("unit") or "").strip().lower() in MINOR_UNITS else 1


def from_world(x: float | int | str | Decimal, factor: int) -> Decimal:
    """A world amount in the client's currency: from_world(18000, 100) -> Decimal('180.00')."""
    return money(Decimal(str(x)) / Decimal(factor))


def to_world(x: float | int | str | Decimal, factor: int) -> int | Decimal:
    """A currency amount in world units: to_world(172, 100) -> 17200; to_world(43.43, 1) -> Decimal('43.43')."""
    if factor == 1:
        return money(x)
    return int((money(x) * factor).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
