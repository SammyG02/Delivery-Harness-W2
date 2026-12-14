"""Examiner: writes checks from the client's rules, on a different model from the builder.

It reads only the mold, the discovery transcript and the world's tool schemas (never the app's code).
Checks are data, stored in a separate checks repository that builders never see:

{"id": "C-R1-a", "rules": ["R1", "R5"], "money": true, "title": "...",
 "fixtures": {"tool": [{"when": {...}, "returns": {...}}]},
 "steps": [{"delivery": {"kind": "...", "virtual_now": "...", "payload": {...}},
            "expect": {"status": ["handled"],
                       "effects": [{"tool": "...", "args": {...}}],      # must happen (argument subset)
                       "forbid": [{"tool": "...", "args": {...}}]}}]}    # must not happen
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from harness.core import config, records
from harness.models import llm, routing
from harness.forge import LocalForge

CHECKS_FORGE = LocalForge(config.DATA / "checks-repos")

SHAPE = """{"checks": [{"id": "C-R1-a", "rules": ["R1"], "money": true, "title": "short",
  "fixtures": {"<read tool>": [{"when": {"<arg>": "<value>"}, "returns": {}}],
               "<approval tool>": [{"returns": {"approval_id": "AP-1"}}]},
  "steps": [{"delivery": {"kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z", "payload": {}},
             "expect": {"status": ["handled", "deferred"],
                        "effects": [{"tool": "<tool>", "args": {"amount": 172.0}}],
                        "forbid": [{"tool": "<money tool>"}]}}]}]}"""


def checks_repo(product_repo: str) -> str:
    return f"{product_repo}-checks"


async def write_checks(product_id: str, product_repo: str, mold: dict[str, Any], transcript: str,
                       tools: list[dict[str, Any]], samples: dict[str, Any], stage: str = "examine",
                       focus_rules: list[str] | None = None, existing: list[dict[str, Any]] | None = None,
                       brief: str = "") -> tuple[list[dict[str, Any]], str]:
    """Write (or extend) the check set. Returns (checks, commit sha in the checks repo)."""
    rules = [r for r in (mold.get("rules") or []) if not focus_rules or r.get("id") in focus_rules]
    tool_text = json.dumps([{"name": t["name"], "input": t.get("inputSchema"), "sample": samples.get(t["name"])}
                            for t in tools], default=str)[:14000]
    have = {c["id"] for c in existing or []}
    checks: list[dict[str, Any]] = list(existing or [])
    # one call per batch of rules keeps each reply small enough for free models
    covered = lambda: {x for c in checks for x in c.get("rules", [])}  # noqa: E731
    shape_notes: dict[str, list[str]] = {}   # rule id -> why its checks were set aside
    queue = [[r] for r in rules] or [[]]
    # second pass: any rule still without a check is retried once, asking for fewer checks
    queue += [None]
    retry_pass = False
    while queue:
        batch = queue.pop(0)
        if batch is None:
            retry_pass = True
            queue = [[r] for r in rules if r.get("id") not in covered()]
            continue
        prompt = f"""You are the examiner. Write executable checks for these rules of the client's app. You never see
the app's code; you write what the client's rules require, with exact amounts.

Rule to cover now (write {'exactly 2 short' if retry_pass else '2 to 4 compact'} checks; money rules need a positive and a negative case; include
boundaries such as exactly-at-limit and one-day-over):
{json.dumps(batch, ensure_ascii=False)}

The whole mold (for context, policy values and guards):
{json.dumps({k: v for k, v in mold.items() if k != 'transcript'}, ensure_ascii=False, default=str)[:12000]}

The world's tools (input schemas and sample responses; fixtures must look like the samples):
{tool_text}

Scenario brief from the world (delivery payloads must follow it):
{brief[:6000] or '(none found)'}

Interview transcript (what the people said):
{transcript[:6000]}
{"Your previous checks for this rule used field names the real data does not have: " + "; ".join(shape_notes.get(batch[0].get("id"), [])[:4]) + ". Use only the real field names from the samples." if batch and shape_notes.get(batch[0].get("id")) else ""}

Each check: fixtures for every read tool the app will need, one or more delivery steps (an approval flow is
two steps: the ticket, then an approval.decided delivery whose payload names the approval id your fixture
returns), and what must and must not happen. Amounts are numbers in dollars with cents. Ids must be unique.
Reply with JSON only, in this shape:
{SHAPE}"""
        try:
            new = await _ask(prompt, product_id, stage)
        except Exception as e:
            records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "examiner_batch_failed",
                                                   "product": product_id, "rules": [x.get("id") for x in batch],
                                                   "error": f"{type(e).__name__}: {e}"[:300]})
            continue
        for c in new:
            if not isinstance(c, dict) or not c.get("steps"):
                continue
            problems = fixture_shape_problems(c, samples)
            if problems and not retry_pass:
                for r in c.get("rules") or []:
                    shape_notes.setdefault(r, []).extend(problems)
                continue           # rejected: retried once in the second pass with the problems named
            if problems:
                c["shape_mismatch"] = problems   # set aside: the gate skips it, COVERAGE.md lists it
            cid = re.sub(r"[^A-Za-z0-9_.-]", "-", str(c.get("id") or "C"))
            while cid in have:
                cid += "x"
            c["id"] = cid
            have.add(cid)
            checks.append(c)
    sha = save(product_repo, checks, mold)
    return checks, sha


async def _ask(prompt: str, product_id: str, stage: str) -> list[dict[str, Any]]:
    last: Exception | None = None
    for _ in range(2):   # a long reply can be cut off or malformed: ask once more
        try:
            r = await llm.chat([{"role": "system", "content": "You write precise acceptance checks. JSON only."},
                                {"role": "user", "content": prompt}],
                               purpose="examiner.checks", product=product_id, stage=stage, max_tokens=20000,
                               timeout_s=420, models=routing.route("examine")["models"])
            return llm.parse_json(r.text).get("checks", [])
        except (ValueError, AttributeError) as e:
            last = e
    raise last or ValueError("no checks")


async def write_base_fixtures(product_id: str, product_repo: str, mold: dict[str, Any],
                              tools: list[dict[str, Any]], samples: dict[str, Any], stage: str = "examine"
                              ) -> dict[str, list[dict[str, Any]]]:
    """Neutral default responses for every client read tool (e.g. "no earlier returns"), so a check fails
    only on what it is about. A check's own fixtures come first and override these. Where the world gave no
    real sample, these examples also define the data format that the builder and the checks share
    (see data_shapes); they hold no scenario and no expected result."""
    from harness.factory.explorer import WORLD_TOOLS
    readers = [t for t in tools if t["name"] not in WORLD_TOOLS
               and "idempotency_key" not in ((t.get("inputSchema") or {}).get("properties") or {})]
    prompt = f"""For each read-only tool below, write ONE neutral default response: the answer a normal, unremarkable
case would get when the check does not care about this tool (for example: no earlier returns, no open dispute,
an empty list). Use exactly the shape of the sample response or output schema when one is given. Where none is
given, include every field a real response of this tool would contain, with realistic values: this example
becomes the data format that both the app and its tests follow. Tools:
{json.dumps([{"name": t["name"], "input": t.get("inputSchema"), "output_schema": t.get("outputSchema"),
              "sample": samples.get(t["name"])} for t in readers], default=str)[:12000]}

Context (the client's mold, abridged): {json.dumps(mold.get("rules"), ensure_ascii=False, default=str)[:4000]}

Reply with JSON only: {{"<tool name>": <default response>, ...}}"""
    try:
        r = await llm.chat([{"role": "system", "content": "You write neutral test data. JSON only."},
                            {"role": "user", "content": prompt}],
                           purpose="examiner.base_fixtures", product=product_id, stage=stage, max_tokens=6000,
                           timeout_s=300, models=routing.route("examine")["models"])
    except llm.LLMError as e:   # no defaults: checks then rely on their own fixtures only
        records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "base_fixtures_failed",
                                               "product": product_id, "error": str(e)[:300]})
        return {}
    try:
        data = llm.parse_json(r.text)
    except ValueError:
        data = {}
    base = {k: [{"returns": v}] for k, v in data.items() if k in {t["name"] for t in readers}}
    repo = checks_repo(product_repo)
    path, _ = CHECKS_FORGE.ensure_repo(repo, "Examiner checks (holdout). Builders have no access to this repository.")
    (path / "base_fixtures.json").write_text(json.dumps(base, indent=1, ensure_ascii=False))
    CHECKS_FORGE.commit(repo, f"Neutral default data for {len(base)} read tools")
    return base


def data_shapes(samples: dict[str, Any], base: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    """One data format per read tool, shared by the builder and the shape check: the real practice sample
    when there is one, else the examiner's neutral example. Only response shapes, never checks."""
    shapes = {tool: entries[0]["returns"] for tool, entries in (base or {}).items()
              if entries and isinstance(entries[0], dict) and "returns" in entries[0]}
    shapes.update(samples or {})
    return shapes


def base_fixtures_path(product_repo: str) -> Path:
    return CHECKS_FORGE.repo_path(checks_repo(product_repo)) / "base_fixtures.json"


def fixture_shape_problems(check: dict[str, Any], samples: dict[str, Any]) -> list[str]:
    """Compare each fixture response with the real sample of the same tool (no model, lenient)."""
    from harness.factory.explorer import shape_problems
    probs: list[str] = []
    for tool, entries in (check.get("fixtures") or {}).items():
        if tool not in samples:
            continue
        for e in entries if isinstance(entries, list) else []:
            if isinstance(e, dict) and "returns" in e:
                probs += [f"{tool}: {p}" for p in shape_problems(e["returns"], samples[tool])]
    return probs


def supersede(checks: list[dict[str, Any]], effective_from: str, order_id: str) -> tuple[list[dict[str, Any]], int]:
    """A change makes older checks dated at or after its effective time possibly wrong (they expect the old
    policy). Those are set aside for later gates (kept in the repo, marked, listed in COVERAGE.md); the
    examiner writes new checks for the changed rules. Checks dated before the change stay valid."""
    eff = _ts(effective_from)
    n = 0
    for c in checks:
        dates = [_ts((s.get("delivery") or {}).get("virtual_now", "")) for s in c.get("steps") or []]
        if eff and not c.get("superseded_by") and any(d and d >= eff for d in dates):
            c["superseded_by"] = order_id
            n += 1
    return checks, n


def _ts(s: str) -> float | None:
    from datetime import datetime
    try:
        return datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def save(product_repo: str, checks: list[dict[str, Any]], mold: dict[str, Any]) -> str:
    repo = checks_repo(product_repo)
    path, _ = CHECKS_FORGE.ensure_repo(repo, "Examiner checks (holdout). Builders have no access to this repository.")
    (path / "checks.json").write_text(json.dumps(checks, indent=1, ensure_ascii=False))
    covered = sorted({r for c in checks for r in c.get("rules", [])})
    all_rules = [r.get("id") for r in mold.get("rules") or []]
    (path / "COVERAGE.md").write_text("# Rule coverage\n\n" + "\n".join(
        f"- {r}: {sum(1 for c in checks if r in c.get('rules', []))} checks" for r in all_rules) +
        f"\n\nRules without a check: {[r for r in all_rules if r not in covered]}\n"
        f"\nChecks set aside for data-shape mismatch (not run by the gate): "
        f"{[c['id'] for c in checks if c.get('shape_mismatch')]}\n"
        f"\nChecks superseded by a change order (not run by later gates): "
        f"{[c['id'] for c in checks if c.get('superseded_by')]}\n")
    return CHECKS_FORGE.commit(repo, f"Checks for mold v{mold.get('mold_version')}: {len(checks)} checks")


def load(product_repo: str) -> list[dict[str, Any]]:
    p = CHECKS_FORGE.repo_path(checks_repo(product_repo)) / "checks.json"
    return json.loads(p.read_text()) if p.exists() else []


def checks_path(product_repo: str) -> Path:
    return CHECKS_FORGE.repo_path(checks_repo(product_repo)) / "checks.json"
