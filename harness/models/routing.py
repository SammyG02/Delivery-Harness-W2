"""Routing: which coding harness and which model chain each stage uses.

The table is data (routing.yaml at the repo root). Every change to it is recorded in ledger/routing.jsonl
with a reason, so RESULTS.md can show each routing change, why it was made and what it did.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

from harness.core import config, records

ROUTING_FILE = config.ROOT / "routing.yaml"


def table() -> dict[str, Any]:
    return yaml.safe_load(ROUTING_FILE.read_text()) if ROUTING_FILE.exists() else {"stages": {}}


def route(stage: str) -> dict[str, Any]:
    """{"harness": ..., "models": [...]} for a stage (e.g. analyse, plan, implement, examine, reader, runtime)."""
    stages = table().get("stages", {})
    r = stages.get(stage) or stages.get("default") or {}
    env_override = config.env(f"HARNESS_MODELS_{stage.upper()}")
    models = [m.strip() for m in env_override.split(",")] if env_override else list(r.get("models") or [])
    return {"harness": r.get("harness", "delivery-harness"), "models": models or None}


def record_change(stage: str, old: list[str] | None, new: list[str], reason: str, evidence: str) -> None:
    records.append("ledger/routing.jsonl", {"at": records.now_iso(), "stage": stage, "from": old, "to": new,
                                            "reason": reason, "evidence": evidence})


def path() -> Path:
    return ROUTING_FILE
