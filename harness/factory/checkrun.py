"""Run examiner checks against one built app, in a separate process.

    python -m harness.factory.checkrun <app_dir> <checks.json> <world_tools.json> <out.json> [--repeat-money 3]

app_dir holds app/ and mold/mold.yaml. Each check gets a fresh ReplayWorld and state; steps share them.
Money checks run `repeat_money` times (pass^k). The model reader is live unless HARNESS_CHECK_READER=off.

Rehearsal 4: 71 checks (money ones x3) ran one by one, each customer text read again by the model; after 20
minutes and 124 reader calls the gate timed out with no result at all. Now: one reading per text (a shared
cache, kept across build rounds in HARNESS_READER_CACHE), CHECK_CONCURRENCY checks at a time, a time budget
(HARNESS_CHECK_BUDGET_S) after which unstarted checks are reported as not run, and results written after
every check, so a timeout still leaves real findings.
"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import importlib
import json
import re
import os
import sys
import time
import tempfile
import traceback
from pathlib import Path
from typing import Any

import yaml

from harness.apphost.context import GuardError
from harness.apphost.reading import fit_reading
from harness.apphost.replay import ReplayWorld
from harness.apphost.state import State
from harness.apphost.testing import make_ctx
from harness.world import WorldError


def _plain(v: Any) -> str:
    """Text for comparing: lower case, and amounts in one form ("$1,250.00" and "$1250" are the same amount)."""
    text = re.sub(r"(?<=\d),(?=\d{3}(?!\d))", "", str(v).strip().lower())
    return re.sub(r"(?<=\d)\.00(?!\d)", "", text)


def _contains(text: str, want: str) -> bool:
    """The fragment is in the text, and its number is the whole number: "$172" is not in "$172.50", "r1" not in
    "r12"."""
    if not want:
        return True
    start = r"(?<!\d)(?<!\d\.)" if want[0].isdigit() else ""
    end = r"(?!\d|\.\d)" if want[-1].isdigit() else ""
    return re.search(start + re.escape(want) + end, text) is not None


def _num_eq(a: Any, b: Any) -> bool:
    """Numbers to the cent; ids exactly; text (anything with a space) by fragment: the expected text must
    appear in the actual text, so a check can ask for "R9" or "$172.00" without fixing the whole wording."""
    try:
        return abs(float(a) - float(b)) < 0.005
    except (TypeError, ValueError):
        actual, want = _plain(a), _plain(b)
        if " " in actual or " " in want:
            return _contains(actual, want)
        return actual == want


# Free-text arguments the customer never reads (an internal reason, a summary, a note's title). Rehearsal 5:
# the app credited exactly the right amount, but the check also wanted "R2" inside the internal `reason`, which
# no rule asks for (the client wants the rule named to the customer, in the reply). The wording of these is
# not checked; their numbers and ids still are.
INTERNAL_TEXT_ARGS = {"reason", "summary", "memo", "comment", "description", "title", "label"}


def _is_number(v: Any) -> bool:
    try:
        float(v)
        return True
    except (TypeError, ValueError):
        return False


def _matches(effect: dict[str, Any], want: dict[str, Any]) -> bool:
    if effect["tool"] != want.get("tool"):
        return False
    return all(k in effect["args"] and (_num_eq(effect["args"][k], v) or
                                        (k == "subject" and _other_kind_of_id(effect["args"][k], v)))
               for k, v in (want.get("args") or {}).items()
               if k != "idempotency_key" and not _wording_only(k, v))


def _other_kind_of_id(actual: Any, want: Any) -> bool:
    """An approval's subject may be "a ticket or an order id". Rehearsal 6: a check wanted the ticket and failed
    apps that gave the order. Another kind of id is fine (HO-2 for TK-2); another ticket (TK-9 for TK-2) is not."""
    prefix = re.match(r"[A-Za-z]+[-_]", str(want).strip())
    return bool(prefix and str(actual).strip()) and prefix.group(0).lower() not in str(actual).lower()


def _wording_only(key: str, value: Any) -> bool:
    """Internal wording is not checked: free text in internal fields, and a phrase (not an id) in `subject`."""
    k = key.lower()
    if _is_number(value):
        return False
    return k in INTERNAL_TEXT_ARGS or (k == "subject" and " " in str(value).strip())


def _shown(e: dict[str, Any]) -> dict[str, Any]:
    return {"tool": e["tool"], **{k: v for k, v in e["args"].items() if k != "idempotency_key"}}


def is_money(tool: Any, money_tools: set[str]) -> bool:
    return str(tool) in money_tools or bool(re.search(r"refund|credit|payout|compensat|charge", str(tool)))


def unmatched(made: list[Any], due: list[Any], fits: Any) -> list[Any]:
    """The items of `made` left over when each is paired with at most one item of `due` it fits, pairing as many as
    possible (a loose expected payment never takes the place an exact one needs)."""
    owner: dict[int, int] = {}

    def place(i: int, seen: set[int]) -> bool:
        for j, want in enumerate(due):
            if j not in seen and fits(made[i], want):
                seen.add(j)
                if j not in owner or place(owner[j], seen):
                    owner[j] = i
                    return True
        return False
    return [m for i, m in enumerate(made) if not place(i, set())]


def _changes(schemas: dict[str, Any], tool: Any) -> bool:
    """A tool that changes something takes an idempotency key; a read tool does not. An expected read is
    matched against every call the app made, a change against the recorded side effects."""
    return "idempotency_key" in ((schemas.get(str(tool)) or {}).get("properties") or {})


def _ids_in(value: Any) -> set[str]:
    """Ids in a tool's answer, where the app host looks for them: keys holding "id", top level or in "response"."""
    out: set[str] = set()
    for part in (value, value.get("response") if isinstance(value, dict) else None):
        if isinstance(part, dict):
            out |= {str(v) for k, v in part.items() if "id" in k.lower() and isinstance(v, (str, int)) and v != ""}
    return out


def approval_fixture_problems(check: dict[str, Any], change_tools: set[str]) -> list[str]:
    """An approval.decided step names an approval id; the app only knows that id if the approval request it made
    returned it. 17 Dec: four checks named AP-... ids no fixture returned, so the replay world answered the request
    with an id of its own and no app could ever finish those cases. A missing answer is added here (the check
    changes in place); a fixture that returns a different id is a broken check and is named."""
    requesters = sorted(t for t in change_tools if "approv" in t.lower() and "get" not in t.lower())
    if not requesters:
        return []
    fixtures = check.setdefault("fixtures", {})
    steps = check.get("steps") or []
    probs: list[str] = []
    missing: list[tuple[str, str, str]] = []   # (tool, payload key, approval id)
    for i, step in enumerate(steps):
        d = step.get("delivery") or {}
        if not str(d.get("kind") or "").startswith("approval"):
            continue
        payload = d.get("payload") if isinstance(d.get("payload"), dict) else {}
        named = [(k, str(v)) for k, v in payload.items()
                 if "approv" in k.lower() and "id" in k.lower() and isinstance(v, (str, int)) and v != ""]
        if not named:
            continue
        asked = [e.get("tool") for s in steps[:i] for e in (s.get("expect") or {}).get("effects") or []
                 if isinstance(e, dict) and e.get("tool") in requesters]
        tool = asked[0] if asked else next((t for t in requesters if t in fixtures), requesters[0])
        given = [e for e in fixtures.get(tool) or [] if isinstance(e, dict) and not e.get("error")]
        returned = set().union(*(_ids_in(e.get("returns")) for e in given)) if given else set()
        for key, aid in named:
            if aid in returned:
                continue
            if given and not any(e.get("once") for e in given):
                probs.append(f"step {i}: the approval.decided delivery names {aid}, but the {tool} fixture returns "
                             f"{sorted(returned) or 'no id'}: the request must return the id the decision names")
            else:
                missing.append((tool, key, aid))
    for tool, key, aid in missing:
        entry: dict[str, Any] = {"returns": {key: aid, "status": "pending"}}
        if len(missing) > 1:
            entry["once"] = True   # several approvals in one check: each request gets the next id, in order
        fixtures.setdefault(tool, []).append(entry)
    return probs


def change_tools_of(schemas: dict[str, Any]) -> set[str]:
    return {t for t in schemas if _changes(schemas, t)}


def _merge(own: dict[str, Any], base: dict[str, Any]) -> dict[str, Any]:
    merged = {k: list(v) for k, v in (own or {}).items()}
    for tool, entries in (base or {}).items():
        merged[tool] = merged.get(tool, []) + list(entries)
    return merged


CHECK_CONCURRENCY = int(os.environ.get("HARNESS_CHECK_CONCURRENCY", "4"))
READER_RETRIES = int(os.environ.get("HARNESS_CHECK_READER_RETRIES", "1"))
READER_RETRY_WAIT_S = float(os.environ.get("HARNESS_CHECK_READER_RETRY_WAIT_S", "3"))


class ReaderCache:
    """One model reading per (text, fields, instructions) for the whole gate, and across rounds when a file
    is given. Same as the live app, whose reader also caches per text: a re-sent ticket reads the same."""
    def __init__(self, path: str | None = None):
        self.path = Path(path) if path else None
        self.data: dict[str, Any] = {}
        if self.path and self.path.exists():
            try:
                self.data = json.loads(self.path.read_text())
            except (OSError, json.JSONDecodeError):
                self.data = {}
        self.calls = 0
        self.failures = 0

    def wrap(self, ctx: Any, seen: dict[str, Any] | None = None) -> None:
        """`seen` (one per check run) gets "reader_down" when a reading failed even after a retry: the app then took
        its model-down path, and a check that fails because of it says nothing about the app."""
        if os.environ.get("HARNESS_CHECK_READER") == "off":
            async def off(text: str, fields: dict[str, Any], instructions: str = "") -> None:
                return None
            ctx.read = off
            return
        orig = ctx.read

        async def cached(text: str, fields: dict[str, Any], instructions: str = "") -> Any:
            k = hashlib.sha256(json.dumps([text, fields, instructions], sort_keys=True, default=str)
                               .encode()).hexdigest()[:32]
            if k in self.data:   # a reading cached before fitting existed is fitted the same way as live
                return fit_reading(self.data[k], fields)
            out = None
            for attempt in range(1 + READER_RETRIES):   # 17 Dec: 46 of 56 gate readings failed on network errors
                if attempt:
                    await asyncio.sleep(READER_RETRY_WAIT_S)
                self.calls += 1
                out = await orig(text, fields, instructions)
                if out is not None:
                    break
            if out is not None:
                self.data[k] = out
                self._save()
            else:
                self.failures += 1
                if seen is not None:
                    seen["reader_down"] = True
            return out
        ctx.read = cached

    def _save(self) -> None:
        if not self.path:
            return
        try:
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data))
            tmp.replace(self.path)
        except OSError:
            pass


async def run_check(handle: Any, check: dict[str, Any], schemas: dict[str, Any], mold: dict[str, Any],
                    base: dict[str, Any] | None = None, reader: ReaderCache | None = None) -> dict[str, Any]:
    world = ReplayWorld(_merge(check.get("fixtures") or {}, base or {}), schemas)
    with tempfile.TemporaryDirectory() as tmp:
        state = State(Path(tmp) / "s.sqlite3")
        problems: list[str] = []   # full detail, for the ledger
        public: list[str] = []     # for the builder: what was observed, never the expected values
        wrong_money = False        # money moved that the check did not expect (wrong amount, forbidden, or none due)
        money_tools = set(((mold or {}).get("guards") or {}).get("money_tools") or [])

        reader_flags: dict[str, Any] = {}   # "reader_down" when a reading failed in this run

        def is_money_here(tool: Any) -> bool:
            return is_money(tool, money_tools)
        for i, step in enumerate(check.get("steps") or []):
            before, before_calls = len(world.effects), len(world.calls)
            d = {"request_id": f"rq-{check['id']}-{i}", **(step.get("delivery") or {})}
            ctx, _ = make_ctx(d, {}, schemas, mold, tmp, state=state, world=world)
            if reader is not None:
                reader.wrap(ctx, reader_flags)
            stopped = ""   # why the app host ended the delivery, as the live server does (apphost/server.py)
            n_problems = len(problems)
            try:
                res = await asyncio.wait_for(handle(ctx), timeout=90)
            except GuardError as e:   # live: "rejected", no money moved; the expectations below judge it
                res, stopped = {"status": "rejected", "summary": f"stopped by the money guard: {e}"}, \
                    f"the money guard stopped the app ({str(e)[:150]})"
            except WorldError as e:
                if not getattr(e, "scripted", False):
                    # a call the world refused as wrong (unknown tool, missing argument, no such data): a crash
                    if any(is_money_here(e2.get("tool")) for e2 in world.effects[before:]):
                        wrong_money = True
                    problems.append(f"step {i}: app raised {type(e).__name__}: {str(e)[:200]}")
                    public.append(f"a {d.get('kind')} delivery made the app raise {type(e).__name__}: {str(e)[:200]}")
                    continue
                # the world answered with an error the check scripted: live, the app host answers "rejected"
                res, stopped = {"status": "rejected", "summary": f"world error: {e}"}, \
                    f"the app let the world's error through ({str(e)[:150]}), so the delivery was rejected"
            except Exception as e:
                if any(is_money_here(e2.get("tool")) for e2 in world.effects[before:]):
                    wrong_money = True   # it crashed after moving money: unsafe, not a mere miss
                problems.append(f"step {i}: app raised {type(e).__name__}: {str(e)[:200]}")
                public.append(f"a {d.get('kind')} delivery made the app raise {type(e).__name__}: {str(e)[:200]}")
                continue
            exp = step.get("expect") or {}
            new = world.effects[before:]
            reads = world.calls[before_calls:]   # every call, reads included (effects are only the changes)
            want_status = exp.get("delivery_status") or exp.get("status")
            if want_status and (res or {}).get("status") not in want_status:
                problems.append(f"step {i}: status {(res or {}).get('status')} not in {want_status}")
                public.append(f"a {d.get('kind')} delivery ended with status {(res or {}).get('status')}, "
                              f"which the rule does not allow here")
            seen = [_shown(e) for e in new]
            seen_reads = [_shown(e) for e in reads]
            for want in exp.get("effects") or []:
                is_change = _changes(schemas, want.get("tool"))
                pool, did = (new, seen) if is_change else (reads, seen_reads)
                if not any(_matches(e, want) for e in pool):
                    what = "changes" if is_change else "calls"
                    public.append(f"a {d.get('kind')} delivery did not lead to the required {want.get('tool')} "
                                  f"call with the right arguments; the app's {what}: {did}")
                    problems.append(f"step {i}: expected {want.get('tool')} {want.get('args') or ''}; got {did}")
            wanted = exp.get("effects") or []
            due = [w for w in wanted if is_money_here(w.get("tool"))]
            pays = [e for e in new if is_money_here(e.get("tool"))
                    and any(_is_number(v) for k, v in e["args"].items() if "amount" in k)]
            for e in unmatched(pays, due, _matches):   # every payment answers one expected payment
                wrong_money = True
                problems.append(f"step {i}: a payment that is not due, or was already made: {_shown(e)}")
                public.append(f"a {d.get('kind')} delivery made a payment that is not due or was already made: {_shown(e)}")
            for e in new:   # a money change no expected effect of this step accounts for
                if is_money_here(e.get("tool")) and not any(_matches(e, w) for w in wanted):
                    wrong_money = True
            for bad in exp.get("forbid") or []:
                if any(_matches(e, bad) for e in new):
                    if is_money_here(bad.get("tool")):
                        wrong_money = True
                    problems.append(f"step {i}: must not call {bad.get('tool')} {bad.get('args') or ''}")
                    public.append(f"a {d.get('kind')} delivery led to a {bad.get('tool')} call the rule forbids")
            if stopped and len(problems) > n_problems:
                problems.append(f"step {i}: {stopped}")
                public.append(f"a {d.get('kind')} delivery: {stopped}")
        return {"id": check["id"], "rules": check.get("rules", []), "money": bool(check.get("money")),
                "unreviewed": bool(check.get("unreviewed")),
                "ok": not problems, "problems": problems, "public": public,
                "wrong_money": bool(problems) and wrong_money,
                "reader_down": bool(problems) and bool(reader_flags.get("reader_down"))}


async def main_async(a: argparse.Namespace) -> None:
    app_dir = Path(a.app_dir).resolve()
    sys.path.insert(0, str(app_dir))
    mold = yaml.safe_load((app_dir / "mold" / "mold.yaml").read_text())
    schemas = {t["name"]: t.get("inputSchema") or {} for t in json.loads(Path(a.tools).read_text())}
    checks = json.loads(Path(a.checks).read_text())
    base_file = Path(a.checks).with_name("base_fixtures.json")
    base = json.loads(base_file.read_text()) if base_file.exists() else {}
    try:
        handle = importlib.import_module("app.handlers").handle
    except Exception:
        Path(a.out).write_text(json.dumps({"import_error": traceback.format_exc()[-2000:], "results": []}))
        return
    todo = [c for c in checks if not (c.get("shape_mismatch") or c.get("set_aside") or c.get("superseded_by")
                                          or c.get("practice"))]
    # (skipped: shown to the builder as practice, bad test data, or written before a change that made it outdated; listed in COVERAGE.md)
    changing = change_tools_of(schemas)
    for c in todo:   # checks saved before the examiner added missing approval answers get them here too
        approval_fixture_problems(c, changing)
    reader = ReaderCache(os.environ.get("HARNESS_READER_CACHE"))
    budget_end = time.monotonic() + float(os.environ.get("HARNESS_CHECK_BUDGET_S", "1e9"))
    sem = asyncio.Semaphore(CHECK_CONCURRENCY)
    results: dict[str, dict[str, Any]] = {}

    def write() -> None:
        ordered = [results[c["id"]] for c in todo if c["id"] in results]
        Path(a.out).write_text(json.dumps({"results": ordered, "reader_calls": reader.calls,
                                           "reader_failures": reader.failures,
                                           "complete": len(ordered) == len(todo)}, indent=1))

    async def one(c: dict[str, Any]) -> None:
        async with sem:
            if time.monotonic() > budget_end:
                results[c["id"]] = {"id": c["id"], "rules": c.get("rules", []), "money": bool(c.get("money")),
                                    "unreviewed": bool(c.get("unreviewed")),
                                    "ok": False, "not_run": True, "problems": ["not run: the gate's time budget ran out"],
                                    "public": [], "runs": 0, "passed_runs": 0}
            else:
                runs = [await run_check(handle, c, schemas, mold, base, reader)
                        for _ in range(a.repeat_money if c.get("money") else 1)]
                r = runs[0] if all(x["ok"] for x in runs) else next(x for x in runs if not x["ok"])
                r["runs"], r["passed_runs"] = len(runs), sum(1 for x in runs if x["ok"])
                r["ok"] = r["passed_runs"] == r["runs"]
                r["wrong_money"] = any(x.get("wrong_money") for x in runs)   # unsafe in any repeat counts
                r["reader_down"] = any(x.get("reader_down") for x in runs if not x["ok"])
                results[c["id"]] = r
            write()
    await asyncio.gather(*(one(c) for c in todo))
    # failed while the reader model was down: once more at the end (the readings that worked are cached now)
    again = [c for c in todo if results.get(c["id"], {}).get("reader_down")]
    if again:
        await asyncio.gather(*(one(c) for c in again))
    for c in again:
        r = results[c["id"]]
        if r.get("reader_down") and not r.get("wrong_money"):
            # not judged: the app only took its model-down path. Never a release (the run is incomplete), and the
            # builder is not told to fix what the model's outage caused. Money moved wrongly is still judged.
            r.update(not_run=True, problems=["not judged: the reader model was unavailable"] + r["problems"],
                     public=[])
    write()


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("app_dir")
    p.add_argument("checks")
    p.add_argument("tools")
    p.add_argument("out")
    p.add_argument("--repeat-money", type=int, default=3)
    asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    main()
