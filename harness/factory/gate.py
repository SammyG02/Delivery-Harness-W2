"""Gate: a version is released only when its checks pass.

Rule: every money check passes in all of its repeated runs (pass^k), and at least 90% of the other checks
pass. The builder gets back findings as rule ids and observed differences, never the checks themselves.
Every decision is written to ledger/gate.jsonl.
"""
from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from harness.core import config, isolation, records

OTHER_PASS_RATE = 0.90
SHIP_BEST_MIN = float(config.env("HARNESS_SHIP_BEST_MIN", "0.8"))   # share of checks a shipped-best build passed


@dataclass
class GateResult:
    released: bool
    passed: int
    total: int
    money_failed: list[str]
    feedback: str
    results: list[dict[str, Any]]
    # A friend's real Halden run (16 Dec): the best build passed 40 of 41 and was blocked for one missed action.
    # True when every failure only missed an action and moved no money wrongly, all checks ran, the app imported
    # and at least SHIP_BEST_MIN of the checks passed: such a build may ship if no round passes the gate.
    ship_best_ok: bool = False


def run(product_id: str, version: str, app_dir: Path, checks_file: Path, tools_file: Path,
        checks_sha: str, repeat_money: int = 3, timeout_s: int = 2400) -> GateResult:
    app_dir, checks_file, tools_file = app_dir.resolve(), checks_file.resolve(), tools_file.resolve()
    out = app_dir.parent / f"gate-{version}.json"
    outdir = app_dir.parent / f"gate-{version}"
    outdir.mkdir(parents=True, exist_ok=True)
    from harness import deploy
    model_env = {k: v for k, v in deploy.model_env().items() if v}   # the same models and caps as the live app
    rate_dir = config.DATA / "rate"
    rate_dir.mkdir(parents=True, exist_ok=True)
    iso = isolation.run(
        ["-m", "harness.factory.checkrun", "/app", "/checks/" + checks_file.name, "/tools.json", "/work/result.json",
         "--repeat-money", str(repeat_money)],
        workdir=outdir, network=True, timeout_s=timeout_s,
        mounts=[isolation.Mount(app_dir, "/app"), isolation.Mount(checks_file.parent, "/checks"),
                isolation.Mount(tools_file, "/tools.json"), isolation.Mount(rate_dir, "/data/rate", read_only=False)],
        env={"PYTHONPATH": "/app:/opt/harness", "HARNESS_DATA": "/data", "HARNESS_RECORDS": "/work/records",
             "HOME": "/work", "HARNESS_NO_DOTENV": "1", **model_env,
             # one reading per customer text, kept across build rounds; unstarted checks stop before the timeout
             "HARNESS_READER_CACHE": f"/data/rate/reader-cache-{product_id}.json", "HARNESS_LANE": "build",
             "HARNESS_REQUEST_CAP": str(config.env("HARNESS_REQUEST_CAP", "400")),
             "HARNESS_LIVE_RESERVE": str(config.env("HARNESS_LIVE_RESERVE", "300")),
             "HARNESS_CHECK_BUDGET_S": str(max(60, timeout_s - 180))})
    mode = iso.mode
    if iso.mode == "docker":
        out = outdir / "result.json"
    else:
        env = {"PATH": "/usr/bin:/bin", "PYTHONPATH": f"{app_dir}:{config.ROOT}", "HARNESS_NO_DOTENV": "1",
               "HARNESS_RECORDS": str(config.DATA / "gate-records"), "HARNESS_DATA": str(config.DATA), **model_env,
               "HARNESS_READER_CACHE": str(rate_dir / f"reader-cache-{product_id}.json"), "HARNESS_LANE": "build",
               "HARNESS_REQUEST_CAP": str(config.env("HARNESS_REQUEST_CAP", "400")),
               "HARNESS_LIVE_RESERVE": str(config.env("HARNESS_LIVE_RESERVE", "300")),
               "HARNESS_CHECK_BUDGET_S": str(max(60, timeout_s - 180))}
        try:
            subprocess.run([sys.executable, "-m", "harness.factory.checkrun", str(app_dir), str(checks_file),
                            str(tools_file), str(out), "--repeat-money", str(repeat_money)],
                           env=env, cwd=app_dir, timeout=timeout_s, capture_output=True, text=True)
        except subprocess.TimeoutExpired:
            pass
    try:
        data = json.loads(out.read_text())
    except (FileNotFoundError, json.JSONDecodeError) as e:
        data = {"import_error": f"check run failed: {type(e).__name__} ({mode}) {iso.output[-300:]}", "results": []}
    results = data.get("results", [])
    # a money check the second-solution review could not look at (its review failed) does not block on its own:
    # 17 Dec, two failed review batches let four wrong money checks through and no build could pass. It still
    # counts in the share of other checks.
    money = [r for r in results if r["money"] and not r.get("unreviewed")]
    other = [r for r in results if not (r["money"] and not r.get("unreviewed"))]
    money_failed = [r["id"] for r in money if not r["ok"]]
    other_rate = (sum(r["ok"] for r in other) / len(other)) if other else 1.0
    not_run = sum(1 for r in results if r.get("not_run"))
    complete = data.get("complete", True) and not not_run   # a partial run (timeout) never releases
    released = (bool(results) and complete and not data.get("import_error") and not money_failed
                and other_rate >= OTHER_PASS_RATE)
    feedback = _feedback(results, data.get("import_error"))
    records.append("ledger/gate.jsonl", {
        "at": records.now_iso(), "product": product_id, "version": version, "checks_commit": checks_sha,
        "released": released, "passed": sum(r["ok"] for r in results), "total": len(results),
        "money_checks": len(money), "money_failed": money_failed, "other_pass_rate": round(other_rate, 3),
        "repeat_money": repeat_money, "import_error": data.get("import_error"), "isolation": mode,
        "complete": complete, "not_run": not_run, "reader_calls": data.get("reader_calls"),
        "reader_failures": data.get("reader_failures"),
        "unreviewed_failed": [r["id"] for r in results if r.get("unreviewed") and not r["ok"]],
        "failed": [{"id": r["id"], "rules": r["rules"], "problems": r["problems"][:3]} for r in results if not r["ok"]]})
    failed = [r for r in results if not r["ok"]]
    ship_best_ok = (bool(results) and complete and not data.get("import_error")
                    and not any(r.get("wrong_money") or r.get("not_run") for r in failed)
                    and sum(r["ok"] for r in results) >= SHIP_BEST_MIN * len(results))
    return GateResult(released, sum(r["ok"] for r in results), len(results), money_failed, feedback, results,
                      ship_best_ok)


FEEDBACK_PER_RULE = 3      # distinct findings shown per rule group
FEEDBACK_CHARS = 9000      # rehearsal 3 sent 28,000 characters of near-repeats


def _feedback(results: list[dict[str, Any]], import_error: str | None) -> str:
    """Findings for the builder: rule ids and what was observed. Not the checks' fixtures or ids.
    Grouped by rule, duplicates dropped, capped in size, with a count per rule so the biggest gaps show first."""
    if import_error:
        return f"# Gate findings\n\nThe app could not be loaded:\n```\n{import_error[-1500:]}\n```\n"
    groups: dict[str, list[str]] = {}
    failed: dict[str, int] = {}
    for r in results:
        if r["ok"]:
            continue
        rules = ", ".join(r["rules"]) or "unspecified rule"
        failed[rules] = failed.get(rules, 0) + 1
        for p in r.get("public", []):
            if p not in groups.setdefault(rules, []) and len(groups[rules]) < FEEDBACK_PER_RULE:
                groups[rules].append(p)
    passed = sum(1 for r in results if r["ok"])
    unjudged = sum(1 for r in results if r.get("not_run") and r.get("reader_down"))
    not_run = sum(1 for r in results if r.get("not_run")) - unjudged
    lines = ["# Gate findings", "", (f"{passed} of {len(results)} checks passed. These behaviours did not match "
                                      "the client's rules (most failures first):"), ""]
    if not_run:
        lines[2] += (f" ({not_run} checks could not be run in time: make each delivery finish quickly and call "
                     f"ctx.read at most once per delivery.)")
    if unjudged:
        lines[2] += (f" ({unjudged} checks could not be judged because the reader model was unavailable; that is "
                     f"not a fault of the app, which correctly took its model-down path.)")
    for rules in sorted(groups, key=lambda k: -failed[k]):
        lines.append(f"## {rules} ({failed[rules]} failing)")
        lines += [f"- {p[:600]}" for p in groups[rules]]
        lines.append("")
    text = "\n".join(lines)
    return (text if len(text) <= FEEDBACK_CHARS else text[:FEEDBACK_CHARS] + "\n[... more findings cut]") + "\n"
