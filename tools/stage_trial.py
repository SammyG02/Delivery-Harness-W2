"""Trial of the stage loop on an existing mold, without Sim Hours: plan -> examine -> implement -> gate.

Usage: python -m tools.stage_trial <mold.yaml> --world http://127.0.0.1:8200/mcp [--rules R1,R5] [--rounds 2]
   or: python -m tools.stage_trial <mold.yaml> --tools bench/halden_tools.json --surface <product>/surface.json
       (a real run's recorded tool list, brief and samples: no world needed)
Each round also runs --examples (solved cases from the client), when given: the truth the gate is judged against.
Records go to HARNESS_RECORDS / HARNESS_DATA (point them at var/trial/...). Prints each stage's outcome.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

import yaml

from harness.core import records
from harness.factory import builder, examiner, gate, planner
from harness.world import World


async def main_async(a: argparse.Namespace) -> None:
    product = "trial"
    mold = yaml.safe_load(open(a.mold))
    tools = json.loads(Path(a.tools).read_text()) if a.tools else await World(a.world, "fac-token").list_tools()
    surface = json.loads(Path(a.surface).read_text()) if a.surface else {}
    brief, samples = surface.get("brief") or "", surface.get("samples") or {}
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
    base = await examiner.write_base_fixtures(product, "trial", mold, tools, samples)
    shapes = examiner.data_shapes(samples, base)
    checks, sha = await examiner.write_checks(product, "trial", mold, "", tools, shapes, focus_rules=focus, brief=brief)
    usable = [c for c in checks if not c.get("set_aside")]
    print(f"examine: {time.time() - t:.0f}s, {len(usable)} usable checks, {len(checks) - len(usable)} set aside, "
          f"{sum(1 for c in usable if c.get('practice'))} of them open practice, "
          f"rules covered {sorted({r for c in usable for r in c.get('rules', [])})}", flush=True)
    if a.examine_only:
        return
    feedback, prev = None, None
    for rnd in range(1, a.rounds + 1):
        t = time.time()
        bid, wd = builder.prepare(product, mold, tools, shapes, issues, feedback, prev, brief=brief,
                                  sample_sources={k: "practice" if k in samples else "example" for k in shapes},
                                  practice=examiner.practice(checks))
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
        if a.examples:
            from tools import bench_app
            truth = await asyncio.to_thread(bench_app.run, wd, Path(a.examples).resolve())
            print(f"client's solved examples: {sum(r['ok'] for r in truth)}/{len(truth)}; "
                  f"failed: {[(r['id'], [p[:300] for p in r['problems'][:2]]) for r in truth if not r['ok']]}", flush=True)
        if g.released:
            break
        feedback, prev = g.feedback, wd / "app"
    print(f"workdir: {wd}")
    records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "stage_trial_done"})


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("mold")
    p.add_argument("--world", default="http://127.0.0.1:8200/mcp")
    p.add_argument("--tools", default="", help="a recorded tool list (JSON) instead of a live world")
    p.add_argument("--surface", default="", help="a product's surface.json: brief and sample responses")
    p.add_argument("--examples", default="", help="solved cases (check format) to run on every build")
    p.add_argument("--examine-only", action="store_true")
    p.add_argument("--rules", default="")
    p.add_argument("--rounds", type=int, default=2)
    p.add_argument("--build-deadline", type=float, default=1500)
    asyncio.run(main_async(p.parse_args()))


if __name__ == "__main__":
    main()
