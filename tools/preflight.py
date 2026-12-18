"""Pre-flight: may a graded run start? Run it before every run. It calls no model and costs nothing.

    .venv/bin/python -m tools.preflight [--need 450] [--need-usd 2.0]

Halden attempt 4 (16 Dec) scored 56 because our own request cap was used up before the first ticket; attempt 5 could
not start because the day's 20 Sim Hours runs were gone. Both numbers were there to be read. Set the same HARNESS_*
settings as the harness you are about to start. Exit code 1 when something blocks the run.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import time
from typing import Any

import httpx

from harness.core import config
from harness.models import llm, routing

RUNS_PER_DAY = 20   # Sim Hours: "your agents may start 20 runs per UTC day"


def runs_today() -> int:
    day, seen = time.strftime("%Y-%m-%d", time.gmtime()), set()
    f = config.RECORDS / "ledger" / "orders.jsonl"
    for line in f.read_text().splitlines() if f.exists() else []:
        o = json.loads(line)
        if str(o.get("received_at", "")).startswith(day) and o.get("run_id"):
            seen.add(o["run_id"])
    return len(seen)


def counts_from(agents: dict[str, Any], scenarios: dict[str, Any]) -> dict[str, Any]:
    """Sim Hours' own counts (my_agents, my_agent_scenarios): runs today against the daily limit, open runs, and the
    tries left on each assigned scenario."""
    limits, used = agents.get("limits") or {}, agents.get("used") or {}
    return {"runs_per_day": int(limits.get("runs_per_day") or RUNS_PER_DAY), "runs_today": int(used.get("runs_today") or 0),
            "open_runs": int(used.get("open_runs") or 0),
            "scenarios": {x["scenario_id"]: {"left": x.get("agent_attempts_left"), "of": x.get("agent_attempts"),
                                             "due": x.get("due_at")}
                          for x in scenarios.get("assigned") or [] if x.get("scenario_id")}}


def simhours_counts() -> dict[str, Any] | None:
    """Read the counts from Sim Hours itself (read only, with SIMHOURS_PAT), and keep each reading in
    ledger/simhours-runs.jsonl. Sim Hours never forgets a run; our own records miss a run whose order never reached us.
    None when Sim Hours cannot be read."""
    token = config.env("SIMHOURS_PAT")
    if not token:
        return None
    from harness.core import records
    from harness.world import World
    url = config.env("SIMHOURS_BASE_URL", "https://simhours.10academy.org").rstrip("/") + "/api/mcp/author"

    async def read() -> dict[str, Any]:
        w = World(url, token, label="simhours", log_path=None)
        return counts_from(await w.call("my_agents", {}, retries=1), await w.call("my_agent_scenarios", {}, retries=1))
    try:
        counts = asyncio.run(read())
    except Exception:   # noqa: BLE001 - unreachable: the caller falls back to our own records
        return None
    records.append("ledger/simhours-runs.jsonl", {"at": records.now_iso(), **counts})
    return counts


def key_status() -> dict[str, Any]:
    """OpenRouter's own view of the key (a free, read-only call). {} when it cannot be read."""
    try:
        r = httpx.get(f"{llm.OPENROUTER_BASE}/key", timeout=30,
                      headers={"Authorization": f"Bearer {config.env('OPENROUTER_API_KEY')}"})
        return r.json().get("data") or {} if r.status_code == 200 else {}
    except httpx.HTTPError:
        return {}


def check(need: int, need_usd: float) -> list[tuple[bool, str]]:
    prof = llm.profile()
    out = [(True, f"profile: {prof}")]
    ep = llm.default_endpoint()
    out.append((bool(ep.api_key), f"key for {ep.name}: {'set' if ep.api_key else 'MISSING'}"))
    left = llm.REQUEST_CAP - llm.requests_today()
    out.append((left >= need, f"our request cap: {left} of {llm.REQUEST_CAP} left today, a run needs about {need}"))
    if prof == "free":
        free = (key_status().get("free_model_daily_requests") or {}).get("remaining")
        out.append((free is not None and free >= need,
                    f"OpenRouter free requests left today: {'could not be read' if free is None else free}"))
    else:
        money = llm.PAID_FALLBACK_USD - llm._paid_update()
        out.append((money >= need_usd, f"money: ${money:.2f} of ${llm.PAID_FALLBACK_USD:.2f} left today, a run needs "
                                       f"about ${need_usd:.2f}"))
    sh = simhours_counts()
    if sh:
        n, limit = sh["runs_today"], sh["runs_per_day"]
        out.append((n < limit, f"Sim Hours runs started today (UTC day): {n} of {limit} (Sim Hours' own count)"))
        out.append((sh["open_runs"] == 0, "no Sim Hours run open" if sh["open_runs"] == 0 else
                    f"a Sim Hours run is still open ({sh['open_runs']}): only one may be open at a time"))
        for sid, c in sh["scenarios"].items():
            out.append((True, f"{sid}: {c['left']} of {c['of']} tries left" + (f", due {c['due']}" if c["due"] else "")))
    else:
        n = runs_today()
        out.append((n < RUNS_PER_DAY, f"Sim Hours runs started today: {n} of {RUNS_PER_DAY} (our own records; Sim Hours "
                                      f"could not be read)"))
    skip = config.env("HARNESS_SKIP_BUILD") == "1"
    out.append((True, "build: OFF (the general app will serve; fine for a contract check only)" if skip else "build: on"))
    out.append((True, "models: " + "; ".join(f"{s}={(routing.route(s)['models'] or ['?'])[0]}"
                                             for s in ("analyse", "examine", "implement", "runtime"))))
    dirty = subprocess.run(["git", "status", "--porcelain", "--", "harness", "routing.yaml"], cwd=config.ROOT,
                           capture_output=True, text=True).stdout.strip()
    out.append((not dirty, "code: committed" if not dirty else f"code: NOT committed: {dirty[:200]}"))
    return out


def main() -> int:
    p = argparse.ArgumentParser()
    p.add_argument("--need", type=int, default=450, help="model requests one run may use")
    p.add_argument("--need-usd", type=float, default=2.0, help="money one run may use (paid and claude profiles)")
    a = p.parse_args()
    rows = check(a.need, a.need_usd)
    for ok, text in rows:
        print("ok  " if ok else "STOP", text)
    ready = all(ok for ok, _ in rows)
    print("READY" if ready else "NOT READY: fix every STOP line first")
    return 0 if ready else 1


if __name__ == "__main__":
    raise SystemExit(main())
