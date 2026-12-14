"""Checking that a call came from Sim Hours.

Primary: Standard Webhooks (lead tutor, Slack, 14 Dec 2026; spec v1.0.0):
  headers  webhook-id, webhook-timestamp (unix seconds), webhook-signature: "v1,<base64>" (space-separated list)
  signed   "{webhook-id}.{webhook-timestamp}.{raw request body}"
  key      the registration secret "whsec_<base64>": the HMAC-SHA256 key is the base64-decoded part after whsec_
  fresh    the timestamp must be within 300 s of our clock
  There is no bearer token on calls to the harness: the signature is the authentication.

Fallback: the brief's original wording (Authorization: Bearer <secret> plus
  X-SimHours-Signature: t=<unix>,v1=<hex HMAC-SHA256 of "<t>.<raw body>">). Used only when the Standard
  Webhooks headers are absent, and verified just as strictly.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import time
from typing import Mapping

TOLERANCE_S = 300


def secret_key(secret: str) -> bytes:
    """HMAC key from the registration secret: base64-decode the part after 'whsec_'."""
    raw = secret.strip()
    if raw.startswith("whsec_"):
        raw = raw[len("whsec_"):]
    try:
        return base64.b64decode(raw, validate=True)
    except (binascii.Error, ValueError):
        return raw.encode()   # not base64: use the text itself (only for local tests with plain secrets)


def standard_signature(secret: str, msg_id: str, timestamp: int | str, body: bytes) -> str:
    mac = hmac.new(secret_key(secret), f"{msg_id}.{timestamp}.".encode() + body, hashlib.sha256).digest()
    return "v1," + base64.b64encode(mac).decode()


def sign_standard(secret: str, msg_id: str, body: bytes, timestamp: int | None = None) -> dict[str, str]:
    """Headers Sim Hours would send (used by our fake Sim Hours and tests)."""
    ts = int(time.time()) if timestamp is None else timestamp
    return {"webhook-id": msg_id, "webhook-timestamp": str(ts),
            "webhook-signature": standard_signature(secret, msg_id, ts, body)}


def verify_standard(secret: str, headers: Mapping[str, str], body: bytes,
                    now: float | None = None) -> tuple[bool, str]:
    msg_id = headers.get("webhook-id")
    ts = headers.get("webhook-timestamp")
    sigs = headers.get("webhook-signature")
    if not (msg_id and ts and sigs):
        return False, "missing webhook headers"
    try:
        ts_i = int(ts)
    except ValueError:
        return False, "bad webhook-timestamp"
    now = time.time() if now is None else now
    if abs(now - ts_i) > TOLERANCE_S:
        return False, "stale webhook-timestamp"
    expected = standard_signature(secret, msg_id, ts_i, body).split(",", 1)[1]
    for sig in sigs.split():
        version, _, value = sig.partition(",")
        if version == "v1" and hmac.compare_digest(value, expected):
            return True, "ok"
    return False, "signature mismatch"


# ---------------- the brief's original wording (fallback)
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
    parts = [p.strip().split("=", 1) for p in sig_header.split(",") if "=" in p]
    try:
        t = int(dict(parts)["t"])
    except (KeyError, ValueError):
        return False, "bad signature timestamp"
    now = time.time() if now is None else now
    if abs(now - t) > TOLERANCE_S:
        return False, "stale signature"
    expected = hmac.new(secret.encode(), f"{t}.".encode() + body, hashlib.sha256).hexdigest()
    if any(k == "v1" and hmac.compare_digest(expected, v) for k, v in parts):
        return True, "ok"
    return False, "signature mismatch"


def authenticate(secret: str, headers: Mapping[str, str], body: bytes,
                 now: float | None = None) -> tuple[bool, str, str | None]:
    """Returns (ok, reason, webhook_id). Standard Webhooks when its headers are present, else the brief's form."""
    if not secret:
        return False, "no secret configured", None
    if headers.get("webhook-signature") or headers.get("webhook-id"):
        ok, reason = verify_standard(secret, headers, body, now)
        return ok, reason, headers.get("webhook-id")
    ok, reason = verify(secret, headers.get("authorization"), headers.get("x-simhours-signature"), body, now)
    return ok, reason, None
