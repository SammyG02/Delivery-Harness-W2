"""Trial of the stage loop on an existing mold, without Sim Hours: plan -> examine -> implement -> gate.

Usage: python -m tools.stage_trial <mold.yaml> --world http://127.0.0.1:8200/mcp [--rules R1,R5] [--rounds 2]
Records go to HARNESS_RECORDS / HARNESS_DATA (point them at var/trial/...). Prints each stage's outcome.
"""
from __future__ import annotations

import argparse
import asyncio
import time

import yaml

from harness.core import records
from harness.factory import builder, examiner, gate, planner
from harness.world import World


async def main_async(a: argparse.Namespace) -> None:
    product = "trial"
    mold = yaml.safe_load(open(a.mold))
    tools = await World(a.world, "fac-token").list_tools()
    t = time.time()
    mold, issues = await planner.plan(product, mold)
    print(f"plan: {time.time() - t:.0f}s, params={mold['policy']['versions'][0]['params']}")
    print(f"      issues={[i['title'] for i in issues]}")
    focus = [r.strip() for r in a.rules.split(",")] if a.rules else None
    if focus:
        issues = [i for i in issues if set(i.get("rules") or []) & set(focus)] or issues[:1]
        mold_rules = [r for r in mold.get("rules", []) if r.get("id") in focus]
        print(f"      focus rules {focus}: {len(mold_rules)} in mold, issues kept: {[i['title'] for i in issues]}")
    issues = [{"number": n + 1, **i} for n, i in enumerate(issues)]
    t = time.time()
    checks, sha = await examiner.write_checks(product, "trial", mold, "", tools, {}, focus_rules=focus)
    print(f"examine: {time.time() - t:.0f}s, {len(checks)} checks, rules covered "
          f"{sorted({r for c in checks for r in c.get('rules', [])})}")
    feedback, prev = None, None
    for rnd in range(1, a.rounds + 1):
        t = time.time()
        bid, wd = builder.prepare(product, mold, tools, {}, issues, feedback, prev)
        res = await builder.build(product, "implement", wd, bid, deadline_s=a.build_deadline)
        print(f"build {rnd}: {time.time() - t:.0f}s, steps={res.steps}, finished={res.finished}, "
              f"own tests passed={res.tests_passed}, files={list(res.files)}")
        stage = wd.parent / f"{bid}-stage"
        import shutil
        shutil.copytree(wd / "app", stage / "app")
        (stage / "mold").mkdir(parents=True)
        (stage / "mold" / "mold.yaml").write_text(yaml.safe_dump(mold, sort_keys=False))
        t = time.time()
        g = gate.run(product, bid, stage, examiner.checks_path("trial"), wd / "world_tools.json", sha, 1)
        print(f"gate {rnd}: {time.time() - t:.0f}s, released={g.released}, {g.passed}/{g.total}, "
              f"money_failed={g.money_failed}")
        print("   " + g.feedback.replace("\n", "\n   ")[:1500])
        if g.released:
            break
        feedback, prev = g.feedback, wd / "app"
    print(f"workdir: {wd}")
    records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "stage_trial_done"})


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("mold")
    p.add_argument("--world", default="http://127.0.0.1:8200/mcp")
    p.add_argument("--rules", default="")
    p.add_argument("--rounds", type=int, default=2)
    p.add_argument("--build-deadline", type=float, default=1500)
    asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    main()
