"""Settings, read from the environment (and from .env when it exists). Secrets are never logged."""
from __future__ import annotations

import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _load_dotenv() -> None:
    env = ROOT / ".env"
    if not env.exists():
        return
    for line in env.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        os.environ.setdefault(k.strip(), v.strip().strip('"').strip("'"))


if os.environ.get("HARNESS_NO_DOTENV") != "1":   # agent-written code never gets the .env file's keys
    _load_dotenv()


def env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


NAME = "verified-delivery-harness"
VERSION = "0.1.0"

# Working state (sqlite, app versions, logs). In the Sim Hours sandbox: SIMHOURS_WORKDIR.
DATA = Path(env("SIMHOURS_WORKDIR") or env("HARNESS_DATA") or str(ROOT / "var")).resolve()
# Graded records: ledger/, conversations/, deliveries/ (committed to the harness repo).
RECORDS = Path(env("HARNESS_RECORDS") or (str(DATA / "records") if env("SIMHOURS_WORKDIR") else str(ROOT))).resolve()

PORT = int(env("PORT", "8080"))
REPO_URL = env("HARNESS_REPO_URL", "")


def secret() -> str:
    """Registration secret from Sim Hours (read each time so a restart is not needed after setting it).
    SIMHOURS_SIGNING_SECRET is the contract guide's name; SIMHOURS_SECRET is ours from before."""
    return env("SIMHOURS_SIGNING_SECRET") or env("SIMHOURS_SECRET")


def public_url() -> str:
    """The front door's public https address (the tunnel), without a trailing slash. Empty over Relay.
    Used for release.webhook_url and endpoints.health, so the world can POST its webhooks to us."""
    return env("HARNESS_PUBLIC_URL").rstrip("/")


def transport() -> str:
    """relay (connect out to Sim Hours, no public address) or https (the default)."""
    return "relay" if env("HARNESS_TRANSPORT").lower() == "relay" else "https"


DATA.mkdir(parents=True, exist_ok=True)
