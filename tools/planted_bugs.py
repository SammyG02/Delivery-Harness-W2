"""Planted-bug record: which bugs planted into a real build the examiner's checks catch.

    .venv/bin/python -m tools.planted_bugs

The subject is the best build the builder ever made: contract-check-shop build b-20261218T074956-8576, which passed
5 of its 10 checks at the gate on 18 Dec (`ledger/gate.jsonl`, checks commit 9ac75809). The tool copies that build,
plants one bug at a time by an exact text change (listed in BUGS below), runs the same check runner the gate runs
(`harness.factory.checkrun`, money checks 3 times) against the same checks commit, and records which checks that
passed on the untouched build now fail. A bug is caught when at least one such check fails. It makes no model
calls (this build reads no customer text with a model). Results go to `ledger/planted-bugs.jsonl` and
PLANTED_BUGS.md.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from harness.core import config, records

PRODUCT = "contract-check-shop-01a287dc-4aa"
BUILD = "b-20261218T074956-8576"
CHECKS_REPO = "contract-check-shop-checks"
CHECKS_COMMIT = "9ac75809ac8b5ae40bf79124a7adb3e537a02e06"

# (id, what the bug does, file, exact text, replacement)
BUGS = [
    ("skip-approval", "refunds without asking for approval (the approval branch is never taken)",
     "decide.py", "    if refundable > approval_limit:", "    if False:"),
    ("over-refund", "refunds 1.00 more than the order's remaining balance",
     "decide.py", '    refundable = facts.get("refundable", 0)', '    refundable = facts.get("refundable", 0) + 100'),
    ("half-approval", "asks for approval of half the amount it then refunds",
     "decide.py", "            approval_amount=refundable\n", "            approval_amount=refundable // 2\n"),
    ("refund-at-zero", "goes ahead when nothing is left to refund (balance check off by one)",
     "decide.py", "    if refundable <= 0:", "    if refundable < 0:"),
    ("wrong-reply-amount", "tells the customer ten times the amount refunded",
     "act.py", "    amount_dollars = amount / 100", "    amount_dollars = amount / 10"),
    ("wrong-final-status", "closes the ticket as open instead of solved",
     "act.py", '        {"ticket_id": ticket_id, "status": "solved"},', '        {"ticket_id": ticket_id, "status": "open"},'),
]


def _run_checks(app_parent: Path, checks: Path, tools: Path, out: Path) -> dict:
    env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": f"{app_parent}:{config.ROOT}",
           "HARNESS_NO_DOTENV": "1", "HARNESS_DATA": str(app_parent / "data"),
           "HARNESS_RECORDS": str(app_parent / "records"), "HARNESS_LANE": "build",
           "HARNESS_MODEL_PROFILE": "free", "HARNESS_PAID_CAP_USD": "0", "OPENROUTER_API_KEY": "",
           "HARNESS_CHECK_BUDGET_S": "600"}
    r = subprocess.run([sys.executable, "-m", "harness.factory.checkrun", str(app_parent), str(checks),
                        str(tools), str(out), "--repeat-money", "3"], env=env, cwd=app_parent, timeout=900,
                       capture_output=True, text=True)
    if not out.exists():
        raise SystemExit(f"check run failed: {r.stderr[-1500:]}")
    return json.loads(out.read_text())


def main() -> int:
    build = config.DATA / "products" / PRODUCT / "staging" / BUILD     # exactly what the gate ran: app/ and mold/
    tools = config.DATA / "builds" / PRODUCT / BUILD / "world_tools.json"
    repo = config.DATA / "checks-repos" / CHECKS_REPO
    if not (build / "app").exists() or not (repo / ".git").exists():
        print(f"needs the build {build} and the checks repository {repo}")
        return 1
    work = Path(tempfile.mkdtemp(prefix="planted-"))
    checks_dir = work / "checks"
    checks_dir.mkdir()
    tar = subprocess.run(["git", "-C", str(repo), "archive", CHECKS_COMMIT], capture_output=True, check=True).stdout
    subprocess.run(["tar", "-x", "-C", str(checks_dir)], input=tar, check=True)
    checks = checks_dir / "checks.json"

    def subject(name: str) -> Path:
        d = work / name
        shutil.copytree(build, d, ignore=shutil.ignore_patterns("__pycache__"))
        (d / "data").mkdir(exist_ok=True)
        return d

    base = _run_checks(subject("untouched"), checks, tools, work / "untouched.json")
    passed = sorted(r["id"] for r in base["results"] if r["ok"])
    print(f"untouched build: {len(passed)} of {len(base['results'])} checks pass: {passed}")
    rows = []
    for bug_id, what, fname, old, new in BUGS:
        d = subject(bug_id)
        f = d / "app" / fname
        text = f.read_text()
        if text.count(old) != 1:
            print(f"{bug_id}: the text to change is not found exactly once in {fname}; skipped")
            continue
        f.write_text(text.replace(old, new))
        res = _run_checks(d, checks, tools, work / f"{bug_id}.json")
        by_id = {r["id"]: r for r in res["results"]}
        caught_by = sorted(c for c in passed if not by_id.get(c, {}).get("ok"))
        row = {"at": records.now_iso(), "product": PRODUCT, "build": BUILD, "checks_commit": CHECKS_COMMIT,
               "bug": bug_id, "what": what, "file": f"app/{fname}", "change": {"from": old.strip(), "to": new.strip()},
               "checks_passing_untouched": passed, "caught": bool(caught_by), "caught_by": caught_by,
               "rules_of_catching_checks": sorted({x for c in caught_by for x in by_id[c].get("rules", [])})}
        rows.append(row)
        print(f"{bug_id}: {'CAUGHT by ' + ', '.join(caught_by) if caught_by else 'not caught'}")
    for row in rows:
        records.append("ledger/planted-bugs.jsonl", row)
    caught = sum(r["caught"] for r in rows)
    lines = [f"# Planted-bug record\n\n<!-- made by tools/planted_bugs.py; do not edit by hand -->\n\n"
             f"Subject: build `{BUILD}` of `{PRODUCT}` (the builder's best: {len(passed)} of {len(base['results'])} "
             f"checks at the gate, `ledger/gate.jsonl`), checks commit `{CHECKS_COMMIT[:8]}`, money checks run 3 times. "
             f"Each bug is one exact change to the build's code; a bug is caught when a check that passed on the "
             f"untouched build fails. Source: `ledger/planted-bugs.jsonl`.\n\n**{caught} of {len(rows)} planted bugs "
             f"caught.**\n\n| Bug | What it does | File | Caught | By checks (rules) |\n|---|---|---|---|---|"]
    for r in rows:
        lines.append(f"| {r['bug']} | {r['what']} | `{r['file']}` | {'yes' if r['caught'] else '**no**'} | "
                     f"{', '.join(r['caught_by']) or '-'} ({', '.join(r['rules_of_catching_checks']) or '-'}) |")
    missed = [r for r in rows if not r["caught"]]
    if missed:
        lines.append("\nNot caught: " + "; ".join(f"{r['bug']} ({r['what']})" for r in missed)
                     + ". No check that passed on the untouched build exercises that path; see CLAIMS.md.")
    (config.RECORDS / "PLANTED_BUGS.md").write_text("\n".join(lines) + "\n")
    print(f"wrote PLANTED_BUGS.md and ledger/planted-bugs.jsonl: {caught} of {len(rows)} caught")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
