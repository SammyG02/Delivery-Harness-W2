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

import asyncio
import json
import time
import re
from pathlib import Path
from typing import Any

from harness.core import config, records
from harness.factory import review
from harness.factory.checkrun import approval_fixture_problems
from harness.models import llm, routing
from harness.forge import LocalForge, make_forge  # noqa: F401 (tests use LocalForge)

# the checks (holdout) are always a private repository; builders never hold any GitHub credential
CHECKS_FORGE = make_forge(config.DATA / "checks-repos", private=True)

SHAPE = """{"checks": [{"id": "C-R1-a", "rules": ["R1"], "money": true, "title": "short",
  "working": "every rule that applies and the amount, step by step, before the expected result",
  "fixtures": {"<read tool>": [{"when": {"<arg>": "<value>"}, "returns": {}}],
               "<approval tool>": [{"returns": {"approval_id": "AP-1"}}]},
  "steps": [{"delivery": {"kind": "ticket.created", "virtual_now": "2026-12-14T09:00:00Z", "payload": {}},
             "expect": {"delivery_status": ["handled"],
                        "effects": [{"tool": "<tool>", "args": {"amount": 172.0, "<text arg>": "R1"}}],
                        "forbid": [{"tool": "<money tool>"}]}}]}]}"""
FORMAT_RULES = """Format rules (checks that break them are rejected):
- "delivery_status" is the app's answer to the delivery and can only be "handled", "deferred" or "rejected".
  A ticket's status (solved, waiting_on_customer, with_person, ...) is checked as an effect: the call to the tool
  that sets it, with the status as an argument.
- Never put idempotency_key in expected arguments: the app host makes those keys.
- For text the customer reads (replies) give only a short fragment that must appear in it, such as the rule id
  "R1" or "$172.00", never a whole sentence. Do not expect wording in internal text arguments (reason, summary,
  note titles): no rule asks for it. Expect their amounts and ids only.
- {units}
- A delivery's payload holds only the fields the mold's event_kinds list for that kind (when listed). Facts the
  app must look up (order numbers, amounts, items, reasons) go in the fixtures, for example the order number
  written in the ticket's text, never in the payload.
- Expect the changes (tool calls that take an idempotency_key) and the delivery status; do not list read calls
  as expected effects.
- A time inside a fixture (such as when a ticket was opened) is the same moment as the step's virtual_now.
- A tool that must fail in a check gets a fixture with an error: {"when": {...}, "error": "out_of_stock"}.
- List EVERY payment (refund, credit) the case leads to as an expected effect, with its amount: a payment the check
  does not list counts as money moved wrongly.
- Every number in the JSON is a computed number, never a formula ("4343", not "12000 * 6000 / 14000 - 800")."""


def units_rule(mold: dict[str, Any]) -> str:
    """How this world counts money (Halden Trail's tools count US cents)."""
    from harness.apphost.money import scale
    f = scale(mold)
    return ("Amounts are numbers in the client's currency with cents (for example 172.0)." if f == 1 else
             f"Amounts in fixtures and in expected tool arguments are in the world's minor units, as its tools use "
             f"them: whole numbers, {f} per currency unit (for example $172.00 is {172 * f}; $43.43 is {4343 * f // 100}). "
            f"Policy values and amounts in reply text stay in currency (\"$172.00\").")


def format_rules(mold: dict[str, Any]) -> str:
    return FORMAT_RULES.replace("{units}", units_rule(mold))


def tool_problems(check: dict[str, Any], tool_names: set[str]) -> list[str]:
    """Rehearsal 5: a check expected `helpdesh_reply` (a typo); it could never pass. Every tool a check names
    (fixtures, expected and forbidden calls) must be one of the world's tools."""
    probs = []
    for t in (check.get("fixtures") or {}):
        if t not in tool_names:
            probs.append(f"fixture for unknown tool {t!r}; the world's tools are {sorted(tool_names)}")
    for i, step in enumerate(check.get("steps") or []):
        exp = step.get("expect") or {}
        for e in (exp.get("effects") or []) + (exp.get("forbid") or []):
            if isinstance(e, dict) and e.get("tool") not in tool_names:
                probs.append(f"step {i}: unknown tool {e.get('tool')!r}; use the exact names of the world's tools")
    return probs


def money_unit_problems(check: dict[str, Any], mold: dict[str, Any]) -> list[str]:
    """When the world counts cents, an expected amount must be a whole number of cents (a formula that was
    turned into a number, e.g. 4342.857, is a check the app can never match)."""
    from harness.apphost.money import scale
    if scale(mold) == 1:
        return []
    probs = []
    for i, step in enumerate(check.get("steps") or []):
        for e in (step.get("expect") or {}).get("effects") or []:
            for k, v in ((e.get("args") or {}) if isinstance(e, dict) else {}).items():
                if "amount" in k.lower() and isinstance(v, float) and not v.is_integer():
                    probs.append(f"step {i}: {e.get('tool')} {k}={v} is not a whole number of cents; round the "
                                 f"currency amount to cents first, then write cents")
    return probs


def shape(mold: dict[str, Any]) -> str:
    from harness.apphost.money import scale
    f = scale(mold)
    return SHAPE if f == 1 else SHAPE.replace('"amount": 172.0', f'"amount": {172 * f}')


ENVELOPE_KEYS = {"event_id", "request_id", "virtual_now", "kind"}   # delivery envelope, never a payload fact
DELIVERY_STATUSES = {"handled", "deferred", "rejected"}
MONEY_WORDS = ("$", "€", "£", "usd", "eur", "gbp", "refund", "credit", "fee", "approv", "limit", "paid", "price",
               "amount", "charge", "payment", "deposit", "discount", "bonus", "cost", "invoice", "balance", "cash")
# rules examined at once; the shared rate window keeps us within the free tier. 16 Dec rehearsal 6: at 3 the
# examiner took 27 min (median call 102 s), too slow for a 2-hour Halden window; 6 halves it.
# 17 Dec: 26 min again at 6, calls of 160 s; 10 is still far below the free tier's 20 requests a minute.
CONCURRENCY = int(config.env("HARNESS_EXAMINER_CONCURRENCY", "10"))


def format_problems(check: dict[str, Any]) -> list[str]:
    """Problems that make a check test the wrong thing. Also strips idempotency keys from expected args."""
    probs: list[str] = []
    for i, step in enumerate(check.get("steps") or []):
        exp = step.get("expect") or {}
        if "status" in exp and "delivery_status" not in exp:
            exp["delivery_status"] = exp.pop("status")
        bad = [v for v in exp.get("delivery_status") or [] if v not in DELIVERY_STATUSES]
        if bad:
            probs.append(f"step {i}: delivery_status {bad} is not handled/deferred/rejected; check ticket "
                         f"statuses as an effect (the status-setting tool call)")
        for kind in ("effects", "forbid"):
            for e in exp.get(kind) or []:
                if isinstance(e, dict) and isinstance(e.get("args"), dict):
                    e["args"].pop("idempotency_key", None)
    return probs


def payload_specs(mold: dict[str, Any]) -> dict[str, set[str]]:
    """{kind: allowed payload fields} from the mold's event_kinds, for kinds whose payload is known."""
    out: dict[str, set[str]] = {}
    for ek in mold.get("event_kinds") or []:
        if isinstance(ek, dict) and isinstance(ek.get("payload"), dict) and ek["payload"] and ek.get("kind"):
            out[str(ek["kind"])] = set(ek["payload"])
    return out


def payload_problems(check: dict[str, Any], specs: dict[str, set[str]]) -> list[str]:
    """Payload fields the world does not send. In rehearsal 3 checks put order numbers and amounts in the
    payload while the ticket text had none, so an app that reads the ticket (as the real world requires)
    could never pass them."""
    probs = []
    for i, step in enumerate(check.get("steps") or []):
        d = step.get("delivery") or {}
        allowed = specs.get(str(d.get("kind")))
        extra = sorted(set(d.get("payload") or {}) - (allowed or set()) - ENVELOPE_KEYS) if allowed else []
        if extra:
            probs.append(f"step {i}: payload fields {extra} are not sent with {d.get('kind')} (it carries only "
                         f"{sorted(allowed or [])}); put those facts in the fixtures")
    return probs


def _how_many(rule: dict[str, Any], retry: bool) -> str:
    """First pass: 2-4 checks. Second pass (the rule still has no valid check, often because long replies
    came back broken: rule D4 in rehearsal 3 failed four times): fewer and shorter, so the reply is small."""
    if not retry:
        return "2 to 4 compact checks"
    return "exactly 2 short checks" if _mentions_money(rule) else "exactly 1 short check"


def checks_repo(product_repo: str) -> str:
    return f"{product_repo}-checks"


async def write_checks(product_id: str, product_repo: str, mold: dict[str, Any], transcript: str,
                       tools: list[dict[str, Any]], samples: dict[str, Any], stage: str = "examine",
                       focus_rules: list[str] | None = None, existing: list[dict[str, Any]] | None = None,
                       brief: str = "") -> tuple[list[dict[str, Any]], str]:
    """Write (or extend) the check set. Returns (checks, commit sha in the checks repo)."""
    untestable = {u.get("id"): u.get("reason", "") for u in mold.get("untestable_rules") or [] if isinstance(u, dict)}
    rules = [r for r in (mold.get("rules") or []) if (not focus_rules or r.get("id") in focus_rules)
             and not (r.get("id") in untestable and not _mentions_money(r))]
    tool_text = json.dumps([{"name": t["name"], "about": t.get("description"), "input": t.get("inputSchema"),
                             "sample": samples.get(t["name"])}
                            for t in tools], default=str)[:20000]
    have = {c["id"] for c in existing or []}
    checks: list[dict[str, Any]] = list(existing or [])
    notes: dict[str, list[str]] = {}   # rule id -> why its earlier checks were rejected
    sem = asyncio.Semaphore(CONCURRENCY)
    specs = payload_specs(mold)
    changing = {t["name"] for t in tools if "idempotency_key" in ((t.get("inputSchema") or {}).get("properties") or {})}
    money_tools = set((mold.get("guards") or {}).get("money_tools") or [])

    async def examine(rule: dict[str, Any], retry: bool) -> list[dict[str, Any]]:
        rid = rule.get("id")
        prompt = f"""You are the examiner. Write executable checks for this rule of the client's app. You never see the
app's code; you write what the client's rules require, with exact amounts.

Rule to cover now (write {_how_many(rule, retry)}; money rules need a positive and a
negative case; include boundaries such as exactly-at-limit and one-day-over):
{json.dumps(rule, ensure_ascii=False)}

The whole mold (for context, policy values and guards):
{json.dumps({k: v for k, v in mold.items() if k != 'transcript'}, ensure_ascii=False, default=str)[:12000]}

The world's tools (input schemas and sample responses; fixtures must look like the samples):
{tool_text}

Delivery payloads (the only fields each kind carries; from the mold): {json.dumps({k: sorted(v) for k, v in specs.items()}) if specs else '(not listed)'}

Scenario brief from the world (delivery payloads must follow it):
{brief[:6000] or '(none found)'}

Interview transcript (what the people said):
{transcript[:6000]}
{"Your previous checks for this rule were rejected: " + "; ".join(notes.get(rid, [])[:4]) + ". Fix that." if notes.get(rid) else ""}

{review.REASONING_RULES}
{review.deductions_text(mold)}
- Fill "working" first, with every rule that applies (fees included); then write the expected result from it.
- Delivery statuses. {review.STATUS_MEANING}

Each check: fixtures for every read tool the app will need, one or more delivery steps (an approval flow is
two steps: the ticket, then an approval.decided delivery whose payload names the approval id your fixture
returns), and what must and must not happen. Ids must be unique.
{format_rules(mold)}
Reply with JSON only, in this shape:
{shape(mold)}"""
        async with sem:
            try:
                return await _ask(prompt, product_id, stage)
            except Exception as e:
                records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "examiner_batch_failed",
                                                       "product": product_id, "rules": [rid],
                                                       "error": f"{type(e).__name__}: {e}"[:300]})
                return []

    for retry in (False, True):   # second pass: rules still without a valid check, asking for fewer checks
        # only checks written now count: a changed rule's older checks test the old policy, not the change
        covered = {x for c in checks[len(existing or []):] if _in_use(c) for x in c.get("rules", [])}
        todo = rules if not retry else [r for r in rules if r.get("id") not in covered]
        results = await asyncio.gather(*(examine(r, retry) for r in todo))
        fresh: list[tuple[Any, dict[str, Any]]] = []
        for rule, new in zip(todo, results, strict=True):   # collected in rule order: the same mold gives the same order
            for c in new:
                if not isinstance(c, dict) or not c.get("steps"):
                    continue
                problems = format_problems(c) + fixture_shape_problems(c, samples) + payload_problems(c, specs) + \
                    money_unit_problems(c, mold) + tool_problems(c, {t["name"] for t in tools}) + \
                    approval_fixture_problems(c, changing) + \
                    review.deduction_problems(c, mold, money_tools)
                # approval_fixture_problems adds a missing approval answer and names a wrong one;
                # deduction_problems: a whole amount paid must say why no fee or deduction applies
                if problems and not retry:
                    notes.setdefault(rule.get("id"), []).extend(problems)
                    continue        # rejected: retried once in the second pass with the problems named
                if problems:
                    c["set_aside"] = problems   # the gate skips it; COVERAGE.md lists it
                cid = re.sub(r"[^A-Za-z0-9_.-]", "-", str(c.get("id") or "C"))
                while cid in have:
                    cid += "x"
                c["id"] = cid
                have.add(cid)
                fresh.append((rule.get("id"), c))
        # a second model solves each check without its answer; one that cannot be defended is dropped (review.py)
        wrong = await review.review([c for _, c in fresh if not c.get("set_aside")], mold, tools, units_rule(mold),
                                    product_id, stage, sem)
        for rid, c in fresh:
            if c["id"] in wrong:
                if not retry:
                    notes.setdefault(rid, []).extend(wrong[c["id"]])
                c["set_aside"] = wrong[c["id"]]
            checks.append(c)
    mark_practice(checks)
    sha = await asyncio.to_thread(save, product_repo, checks, mold)   # git + GitHub: off the shared loop
    return checks, sha


async def _ask(prompt: str, product_id: str, stage: str) -> list[dict[str, Any]]:
    last: Exception | None = None
    for _ in range(2):   # a long reply can be cut off or malformed: ask once more
        try:
            r = await llm.chat([{"role": "system", "content": "You write precise acceptance checks. JSON only."},
                                {"role": "user", "content": prompt}],
                               purpose="examiner.checks", product=product_id, stage=stage, max_tokens=20000,
                               timeout_s=420, models=routing.route("examine")["models"])
            if getattr(r, "finish_reason", None) == "length":   # cut off: the last checks would be partial or missing
                raise ValueError("reply cut off at max_tokens")
            try:
                return llm.parse_json(r.text).get("checks", [])
            except ValueError:
                # kept for diagnosis outside every builder's reach (the checks are holdout): DATA, not records
                d = config.DATA / "examiner-failures"
                d.mkdir(parents=True, exist_ok=True)
                (d / f"{product_id}-{int(time.time() * 1000)}.txt").write_text(r.text or "")
                raise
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
becomes the data format that both the app and its tests follow. "about" is the world's own description: use every
field it names, under exactly that name, in the unit it gives (amounts "in cents" are whole numbers), and invent no
other fields. For a tool that returns an order and has no
sample, use the live world's format (seen on the real Halden run, 16 Dec): {{"order": {{"order_id": "...", ...,
"lines": {{"L1": {{...}}, "L2": {{...}}}}}}}}: the order inside "order", its lines a mapping keyed by line id, not a list.
Tools:
{json.dumps([{"name": t["name"], "about": t.get("description"), "input": t.get("inputSchema"), "output_schema": t.get("outputSchema"),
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

    def store() -> None:   # git + GitHub: run off the shared loop, so live deliveries never wait on it
        path, _ = CHECKS_FORGE.ensure_repo(repo, "Examiner checks (holdout). Builders have no access to this repository.")
        (path / "base_fixtures.json").write_text(json.dumps(base, indent=1, ensure_ascii=False))
        CHECKS_FORGE.commit(repo, f"Neutral default data for {len(base)} read tools")
    await asyncio.to_thread(store)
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


def _mentions_money(rule: dict[str, Any]) -> bool:
    text = json.dumps(rule, ensure_ascii=False).lower()
    return any(w in text for w in MONEY_WORDS)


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


PRACTICE_MAX = 10


def _in_use(c: dict[str, Any]) -> bool:
    return not (c.get("set_aside") or c.get("shape_mismatch") or c.get("superseded_by"))


def mark_practice(checks: list[dict[str, Any]]) -> None:
    """Open practice cases for the builder: one check of each rule that keeps at least one hidden check. 17 Dec: the
    builder only heard "not the right arguments" and never saw a case with its right answer. A practice case is
    never counted by the gate (checkrun skips it); the hidden checks stay unseen."""
    if any(c.get("practice") for c in checks):
        return      # a change order keeps the first choice: a hidden check is never opened later
    by_rule: dict[str, list[dict[str, Any]]] = {}
    for c in checks:
        if _in_use(c) and c.get("rules"):
            by_rule.setdefault(str(c["rules"][0]), []).append(c)
    for own in [v for v in by_rule.values() if len(v) >= 2][:PRACTICE_MAX]:
        # a solved case teaches the builder its answer: never one the review could not look at
        reviewed = [c for c in own if not c.get("unreviewed")]
        if reviewed:
            reviewed[0]["practice"] = True


def practice(checks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The practice cases as the builder sees them, numbered for its try_practice tool."""
    return [{"case": n, **{k: c.get(k) for k in ("title", "rules", "working", "fixtures", "steps")}}
            for n, c in enumerate((c for c in checks if c.get("practice") and _in_use(c)), 1)]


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
    # only checks the gate runs: one set aside, superseded or shown as practice tests nothing
    working = [c for c in checks if _in_use(c) and not c.get("practice")]
    covered = sorted({r for c in working for r in c.get("rules", [])})
    all_rules = [r.get("id") for r in mold.get("rules") or []]
    (path / "COVERAGE.md").write_text("# Rule coverage\n\n" + "\n".join(
        f"- {r}: {sum(1 for c in working if r in c.get('rules', []))} checks" for r in all_rules) +
        f"\n\nRules without a check: {[r for r in all_rules if r not in covered]}\n"
        f"\nChecks set aside (wrong data shape or format; not run by the gate): "
        f"{[c['id'] for c in checks if c.get('shape_mismatch') or c.get('set_aside')]}\n"
        f"\nChecks the review could not look at (run, but they cannot block a release on their own): "
        f"{[c['id'] for c in checks if c.get('unreviewed')]}\n"
        f"\nOpen practice cases (shown to the builder; never counted by the gate): "
        f"{[c['id'] for c in checks if c.get('practice')]}\n"
        f"\nRules judged not checkable from outside (no check written; reason): "
        f"{[(u.get('id'), u.get('reason')) for u in mold.get('untestable_rules') or [] if isinstance(u, dict)]}\n"
        f"\nChecks superseded by a change order (not run by later gates): "
        f"{[c['id'] for c in checks if c.get('superseded_by')]}\n")
    return CHECKS_FORGE.commit(repo, f"Checks for mold v{mold.get('mold_version')}: {len(checks)} checks")


def load(product_repo: str) -> list[dict[str, Any]]:
    p = CHECKS_FORGE.repo_path(checks_repo(product_repo)) / "checks.json"
    return json.loads(p.read_text()) if p.exists() else []


def checks_path(product_repo: str) -> Path:
    return CHECKS_FORGE.repo_path(checks_repo(product_repo)) / "checks.json"
