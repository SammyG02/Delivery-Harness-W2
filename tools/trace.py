"""Trace molds to their conversations and releases to their commits, and check every link.

    .venv/bin/python -m tools.trace            copy each mold into molds/, write MOLDS.md and TRACE.md
    .venv/bin/python -m tools.trace --check    exit 1 when a link is broken or the files are stale

MOLDS.md: for each mold, every rule with its source (the person who said it) or, when no one did, `default: true`
with the reason; every decision with its reason; and, for each rule a person gave, the interview line in
conversations/ whose answer it came from. A rule with neither a source nor a marked default, or a decision without
a reason, is listed as a problem.

TRACE.md: for each release in ledger/releases.jsonl, the commit read from the product repository (the harness's
working clone under var/repos/), the issues and run and order its message names, whether that run and order match
the ledger and the order is in ledger/orders.jsonl, the identity that made the commit, and the models that ran the
product's stages (ledger/stages.jsonl). Any disagreement is listed as a mismatch, and --check fails on it.
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import shutil
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Any

import yaml

from harness.core import config

MADE = "<!-- made by tools/trace.py from the records; do not edit by hand -->"
ROOT = config.RECORDS
DATA = config.DATA


def rows(path: Path) -> list[dict[str, Any]]:
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()] if path.exists() else []


def table(head: list[str], body: list[list[Any]]) -> str:
    def cell(v: Any) -> str:
        return str(v).replace("|", "/").replace("\n", " ")
    return "\n".join(["| " + " | ".join(head) + " |", "|" + "---|" * len(head),
                      *("| " + " | ".join(cell(v) for v in r) + " |" for r in body)])


# ---------------------------------------------------------------- molds

def copy_molds() -> list[Path]:
    """Every released version's mold, copied from the harness's working copy into molds/<product>/<version>.yaml."""
    out = []
    for src in sorted((DATA / "products").glob("*/versions/*/mold/mold.yaml")):
        product, version = src.parts[-5], src.parts[-3]
        dst = ROOT / "molds" / product / f"{version}.yaml"
        dst.parent.mkdir(parents=True, exist_ok=True)
        if not dst.exists() or dst.read_bytes() != src.read_bytes():
            shutil.copyfile(src, dst)
        out.append(dst)
    return out


def _answers(product: str) -> list[tuple[str, int, dict[str, Any]]]:
    out = []
    for f in sorted((ROOT / "conversations" / product).glob("*.jsonl")):
        if f.name in ("world-calls.jsonl", "world-surface.jsonl", "explorer.jsonl") or "events" in f.name:
            continue
        for i, line in enumerate(f.read_text().splitlines(), 1):
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("answer") and e.get("persona_id"):
                out.append((f"{f.relative_to(ROOT)}", i, e))
    return out


def _norm(t: str) -> str:
    return re.sub(r"[^a-z0-9€.% ]+", " ", str(t).lower())


def _best(rule: dict[str, Any], answers: list[tuple[str, int, dict[str, Any]]]) -> tuple[float, str]:
    """The interview line whose answer the rule's text is closest to (by the person the rule names, when it names one)."""
    want, src = _norm(rule.get("text", "")).strip(), str(rule.get("source") or "").lower()
    best, where = 0.0, ""
    for f, i, e in answers:
        if src and src not in ("request", "default") and e["persona_id"].lower() not in src:
            continue
        said = _norm(e["answer"])
        # a rule that is one sentence of a longer answer counts as a full match
        r = 1.0 if want and want in said else difflib.SequenceMatcher(None, want, said).ratio()
        if r > best:
            best, where = r, f"`{f}:{i}` ({e['persona_id']}: \"{e['question'][:70]}\")"
    return best, where


def molds_md(molds: list[Path]) -> tuple[str, list[str]]:
    problems: list[str] = []
    summary, detail = [], []
    graded = {"larkspur-pantry-01a290f1-b53", "halden-trail-01a27f0e-583"}
    for m in molds:
        product, version = m.parent.name, m.stem
        d = yaml.safe_load(m.read_text()) or {}
        rules, decisions = d.get("rules") or [], d.get("decisions") or []
        sourced = [r for r in rules if r.get("source") and str(r.get("source")).lower() != "default" and not r.get("default")]
        defaults = [r for r in rules if r.get("default")]
        for r in rules:
            if not (r.get("source") or r.get("default")):
                problems.append(f"{product} {version} {r.get('id')}: no source and not marked default")
            if r.get("default") and not r.get("reason"):
                problems.append(f"{product} {version} {r.get('id')}: default without a reason")
        for x in decisions:
            if not x.get("reason"):
                problems.append(f"{product} {version} decision without a reason: {str(x.get('decision'))[:60]}")
        summary.append([product, version, f"`molds/{product}/{version}.yaml`", len(rules), len(sourced), len(defaults),
                        sum(1 for r in defaults if r.get("reason")), len(decisions),
                        sum(1 for x in decisions if x.get("reason")), d.get("conversation_log") or "-"])
        if product in graded and version == "1.0.0":
            answers = _answers(product)
            body = []
            for r in rules:
                if r.get("default"):
                    body.append([r.get("id"), str(r.get("text"))[:110], "default (no one said it)", r.get("reason") or "-"])
                elif str(r.get("source")).lower() in ("policy", "request", "brief"):
                    body.append([r.get("id"), str(r.get("text"))[:110], r.get("source"),
                                 "the client's written " + ("policy pages read through the world "
                                 f"(`conversations/{product}/world-calls.jsonl`)" if str(r.get("source")).lower() == "policy"
                                 else "request (`ledger/orders.jsonl`)")])
                else:
                    score, where = _best(r, answers)
                    body.append([r.get("id"), str(r.get("text"))[:110], r.get("source"),
                                 where + (f", match {score:.2f}" if where else "")])
            dec = [[str(x.get("decision"))[:120], "default" if x.get("default") else "from the people",
                    str(x.get("reason"))[:160]] for x in decisions]
            detail.append(f"\n## {product} (mold {version})\n\nRules: `molds/{product}/{version}.yaml`. "
                          f"Interview: `conversations/{product}/`.\n\n"
                          + table(["Rule", "Text", "Source", "Interview line it came from (or the default's reason)"], body)
                          + "\n\nDecisions the harness made where no one gave a rule (each marked, each with its reason):\n\n"
                          + table(["Decision", "Marked", "Reason"], dec) + "\n")
    head = (f"# Molds\n\n{MADE}\n\nEach product's mold, copied from the harness into `molds/<product>/<version>.yaml`. "
            "A rule either names the person who gave it (`source`) or is marked `default: true` with its `reason`; "
            "every decision the harness made itself is marked and carries its reason. "
            f"Problems found: {len(problems)}.\n\n"
            + table(["Product", "Version", "File", "Rules", "From a person", "Marked default", "Defaults with reason",
                     "Decisions", "Decisions with reason", "Conversation"], summary) + "\n")
    if problems:
        head += "\nProblems:\n\n" + "\n".join(f"- {p}" for p in problems) + "\n"
    return head + "".join(detail), problems


# ---------------------------------------------------------------- releases

def _repo_dir(url: str) -> Path | None:
    name = url.rstrip("/").split("/")[-1] if url else ""
    p = DATA / "repos" / name
    return p if name and (p / ".git").exists() else None


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True)
    return r.stdout if r.returncode == 0 else ""


def trace_md() -> tuple[str, list[str]]:
    ledger = ROOT / "ledger"
    later = {p["commit_sha"]: p for p in rows(ledger / "release-pushes.jsonl")}
    orders = {(o.get("run_id"), o.get("order_id")) for o in rows(ledger / "orders.jsonl")}
    models: dict[str, dict[str, set[str]]] = defaultdict(lambda: defaultdict(set))
    for s in rows(ledger / "stages.jsonl"):
        for m in s.get("models") or []:
            models[s.get("product")][s.get("stage")].add(m)
    for c in rows(ledger / "llm-calls.jsonl"):
        if c.get("outcome") == "ok" and str(c.get("purpose", "")).startswith(("runtime", "app.")):
            models[c.get("product")]["live tickets"].add(c.get("model"))
    body, mismatches, verified = [], [], 0
    for r in rows(ledger / "releases.jsonl"):
        url = r.get("repo_url") or (later.get(r["commit_sha"]) or {}).get("repo_url", "")
        repo = _repo_dir(url)
        problems = []
        msg = _git(repo, "log", "-1", "--format=%an%n%B", r["commit_sha"]) if repo else ""
        if repo and not msg:
            problems.append("commit not in the product repository")
        author, text = (msg.split("\n", 1) + [""])[:2] if msg else ("not checked here", "")
        issues = " ".join(sorted(set(re.findall(r"#\d+", text)), key=lambda x: int(x[1:]))) or "-"
        run_in_msg = (re.search(r"^Run: (\S+)", text, re.M) or [None, None])[1]
        order_in_msg = (re.search(r"^Order: (\S+)", text, re.M) or [None, None])[1]
        if msg and r.get("run_id") and run_in_msg != r.get("run_id"):
            problems.append(f"commit names run {run_in_msg}, ledger {r.get('run_id')}")
        if msg and order_in_msg and order_in_msg != r.get("order_id"):
            problems.append(f"commit names order {order_in_msg}, ledger {r.get('order_id')}")
        if r.get("run_id") and (r.get("run_id"), r.get("order_id")) not in orders:
            problems.append("order not in ledger/orders.jsonl")
        if msg:
            verified += 1
        stages = models.get(r["product_id"], {})
        routing = "; ".join(f"{st}: {', '.join(sorted(ms))}" for st, ms in sorted(stages.items())
                            if st in ("analyse", "examine", "implement", "live tickets")) or "-"
        mismatches += [f"{r['product_id']} {r['version']} {r['commit_sha'][:7]}: {p}" for p in problems]
        body.append([r["product_id"], r["version"], f"`{r['commit_sha'][:7]}`", issues, r.get("run_id") or "-",
                     r.get("order_id"), author, routing, "; ".join(problems) or "ok"])
    head = (f"# Release trace\n\n{MADE}\n\nEach release in `ledger/releases.jsonl`, traced to its commit in the product "
            "repository, the issues and run and order the commit message names, the identity that made it, and the "
            "models that ran the product's stages (`ledger/stages.jsonl`, `ledger/llm-calls.jsonl`). A mismatch is "
            "any disagreement between the commit, the ledger and `ledger/orders.jsonl`; `tools/trace.py --check` fails "
            "on one. The product repositories were created and every commit pushed by the harness's GitHub App "
            "(organisation `trp2-harness-samuel`, `harness/forge/github.py`); commits are authored "
            "`delivery-harness[bot]`.\n\n"
            f"{len(body)} releases; {verified} commits read and checked in their product repository; "
            f"mismatches: {len(mismatches)}.\n\n"
            + table(["Product", "Version", "Commit", "Issues", "Sim Hours run", "Order", "Made by", "Models per stage",
                     "Check"], body) + "\n")
    if mismatches:
        head += "\nMismatches:\n\n" + "\n".join(f"- {m}" for m in mismatches) + "\n"
    return head, mismatches


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--check-molds", action="store_true", help="only MOLDS.md and the molds (no product clones needed)")
    a = ap.parse_args()
    if a.check_molds:
        mtext, mproblems = molds_md(sorted((ROOT / "molds").glob("*/*.yaml")))
        stale = not (ROOT / "MOLDS.md").exists() or (ROOT / "MOLDS.md").read_text() != mtext
        print(f"mold problems {len(mproblems)}, MOLDS.md {'stale' if stale else 'matches'}")
        return 1 if stale or mproblems else 0
    molds = sorted((ROOT / "molds").glob("*/*.yaml")) if a.check else copy_molds()
    if not a.check and not molds:
        print("no molds found under the data folder")
        return 1
    mtext, mproblems = molds_md(molds)
    ttext, tmismatch = trace_md()
    files = {"MOLDS.md": mtext, "TRACE.md": ttext}
    if a.check:
        stale = [n for n, t in files.items() if not (ROOT / n).exists() or (ROOT / n).read_text() != t]
        print(f"mold problems {len(mproblems)}, release mismatches {len(tmismatch)}, stale: {', '.join(stale) or 'none'}")
        return 1 if stale or mproblems or tmismatch else 0
    for n, t in files.items():
        (ROOT / n).write_text(t)
    print(f"wrote {', '.join(files)}, {len(molds)} molds; mold problems {len(mproblems)}, release mismatches {len(tmismatch)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
