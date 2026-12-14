"""Sim Hours request signing: X-SimHours-Signature: t=<unix>,v1=<hex HMAC-SHA256 of "<t>.<raw body>"> (RFC 2104)."""
from __future__ import annotations

import hashlib
import hmac
import time

TOLERANCE_S = 300


def sign(secret: str, body: bytes, t: int | None = None) -> str:
    t = int(time.time()) if t is None else t
    mac = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    return f"t={t},v1={mac}"


def verify(secret: str, auth_header: str | None, sig_header: str | None, body: bytes,
           now: float | None = None) -> tuple[bool, str]:
    if not secret:
        return False, "no secret configured"
    if not auth_header or not hmac.compare_digest(auth_header.strip(), f"Bearer {secret}"):
        return False, "bad bearer"
    if not sig_header:
        return False, "missing signature"
    parts = dict(p.strip().split("=", 1) for p in sig_header.split(",") if "=" in p)
    try:
        t = int(parts["t"])
    except (KeyError, ValueError):
        return False, "bad signature timestamp"
    now = time.time() if now is None else now
    if abs(now - t) > TOLERANCE_S:
        return False, "stale signature"
    expected = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    # Accept any v1 value (a sender may list several during secret rotation).
    given = [v for k, v in (p.strip().split("=", 1) for p in sig_header.split(",") if "=" in p) if k == "v1"]
    if any(hmac.compare_digest(expected, g) for g in given):
        return True, "ok"
    return False, "signature mismatch"
