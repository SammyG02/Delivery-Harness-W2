"""Write RELEASES.md and RESULTS.md from the records. Every figure comes from ledger/ or deliveries/; none by hand.

    .venv/bin/python -m tools.report            write both files
    .venv/bin/python -m tools.report --check    exit 1 when the files do not match the records any more

"Reference cost" is what the same tokens cost at the models' paid prices; "paid" is what was really charged.
"""
from __future__ import annotations

import argparse
import json
import statistics
from collections import defaultdict
from pathlib import Path
from typing import Any

from harness.core import config

MADE = "<!-- made by tools/report.py from the records; do not edit by hand -->"


def rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()] if path.exists() else []


def table(head: list[str], body: list[list[Any]]) -> str:
    def cell(v: Any) -> str:
        return str(v).replace("|", "/").replace("\n", " ")
    return "\n".join(["| " + " | ".join(head) + " |", "|" + "---|" * len(head),
                      *("| " + " | ".join(cell(v) for v in r) + " |" for r in body)])


def releases_md(ledger: Path) -> str:
    # commits released while only the local forge was on, pushed afterwards (ledger/release-pushes.jsonl)
    later = {p["commit_sha"]: p for p in rows(ledger / "release-pushes.jsonl")} if (ledger / "release-pushes.jsonl").exists() else {}

    def repo(r: dict[str, Any]) -> str:
        if r.get("repo_url"):
            return r["repo_url"]
        p = later.get(r["commit_sha"])
        return f"{p['repo_url']} (branch {p['branch']}, pushed after the run)" if p else "local only (not pushed)"
    body = [[r["product_id"], r["version"], f"`{r['commit_sha']}`", r["at"], r["run_id"] or "-", r["order_id"],
             repo(r), r["notes"]] for r in rows(ledger / "releases.jsonl")]
    return (f"# Releases\n\n{MADE}\n\nSource: `ledger/releases.jsonl`. {len(body)} releases.\n\n" + table(
        ["Product", "Version", "Commit", "Time (UTC)", "Sim Hours run", "Order", "Repository", "Notes"], body) + "\n")


def _p95(v: list[float]) -> float:
    return sorted(v)[max(0, -(-95 * len(v) // 100) - 1)]


def _usd(v: float) -> str:
    return f"{v:.4f}"


def results_md(ledger: Path, deliveries: Path) -> str:
    stages, calls = rows(ledger / "stages.jsonl"), rows(ledger / "llm-calls.jsonl")
    kinds = {(o["run_id"], o["order_id"]): o["kind"] for o in rows(ledger / "orders.jsonl")}
    per_stage: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    per_order: dict[tuple[str, str, str], list[dict[str, Any]]] = defaultdict(list)
    for s in stages:
        per_stage[s["product"], s["stage"]].append(s)
        per_order[s["product"], s["run_id"], s["order_id"]].append(s)

    def total(rs: list[dict[str, Any]], k: str) -> float:
        return sum(float(r.get(k) or 0) for r in rs)

    def line(rs: list[dict[str, Any]]) -> list[Any]:
        return [len(rs), f"{total(rs, 'seconds'):.0f}", int(total(rs, "prompt_tokens") + total(rs, "completion_tokens")),
                _usd(total(rs, "cost_reference_usd")), _usd(total(rs, "cost_actual_usd"))]
    money = ["Reference cost (USD)", "Paid (USD)"]
    out = [f"# Results\n\n{MADE}\n\n\"Reference cost\" is what the same tokens cost at the models' paid prices; "
           "\"paid\" is what was charged.\n\n## Per stage\n\nSource: `ledger/stages.jsonl`.\n",
           table(["Product", "Stage", "Times run", "Seconds", "Tokens", *money],
                 [[p, st, *line(rs)] for (p, st), rs in per_stage.items()]),
           "\n\n## Per accepted change\n\nEvery stage of a change order, added up. Source: `ledger/stages.jsonl`, "
           "`ledger/orders.jsonl`.\n",
           table(["Product", "Order", "Stages", "Seconds", "Tokens", *money],
                 [[p, o, *line(rs)] for (p, run, o), rs in per_order.items() if kinds.get((run, o)) == "change"])]
    live: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for c in calls:
        if str(c.get("stage") or "").startswith("runtime") or str(c.get("purpose") or "").startswith(("runtime", "reader")):
            live[c["product"]].append(c)
    body, tot = [], 0
    for f in sorted(deliveries.glob("*.jsonl")):
        by: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for d in rows(f):
            if d.get("event") or d.get("repeat"):   # a late finish of one already counted, or a repeated request
                continue
            if d.get("request_id") and d.get("product_id") and "served_by_version" in d:
                by[d["product_id"]].append(d)
        for p, ds in by.items():
            times = [float(d["latency_s"]) for d in ds if d.get("latency_s") is not None]
            versions = sorted({str(d["served_by_version"]) for d in ds})
            ref, paid = total(live.get(p, []), "cost_reference_usd"), total(live.get(p, []), "cost_actual_usd")
            tot += len(ds)
            body.append([f.stem, p, len(ds), ", ".join(versions), f"{statistics.median(times):.1f}" if times else "-",
                         f"{_p95(times):.1f}" if times else "-", _usd(ref / len(ds)), _usd(paid / len(ds))])
    out += [f"\n\n## Per delivery\n\n{tot} deliveries. Cost is the live app's model calls divided by its deliveries. "
            "Source: `deliveries/<run>.jsonl`, `ledger/llm-calls.jsonl`.\n",
            table(["Sim Hours run", "Product", "Deliveries", "Versions that served", "Median seconds", "95% within",
                   "Reference cost each", "Paid each"], body),
            "\n\n## Routing changes\n\nSource: `ledger/routing.jsonl`.\n",
            table(["Time (UTC)", "Stage", "From", "To", "Reason", "Evidence and effect"],
                  [[r["at"], r["stage"], ", ".join(r.get("from") or []) or "-", ", ".join(r["to"]), r["reason"],
                    r["evidence"]] for r in rows(ledger / "routing.jsonl")]), "\n"]
    return "\n".join(out).rstrip() + "\n"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    a = ap.parse_args()
    root = config.RECORDS
    files = {"RELEASES.md": releases_md(root / "ledger"),
             "RESULTS.md": results_md(root / "ledger", root / "deliveries")}
    stale = [n for n, t in files.items() if not (root / n).exists() or (root / n).read_text() != t]
    if a.check:
        print("stale: " + ", ".join(stale) if stale else "reports match the records")
        return 1 if stale else 0
    for n, t in files.items():
        (root / n).write_text(t)
    print(f"wrote {', '.join(files)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
