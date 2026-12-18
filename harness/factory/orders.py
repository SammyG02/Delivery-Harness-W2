"""Orders: the stage loop from submit_order to a live, gated version.

new_product: analyse -> plan -> examine + implement -> gate (up to 3 rounds) -> release -> deploy -> live
change:      analyse -> plan_change -> (implement if new logic) + examine -> gate -> deploy beside -> switch

Every stage run is one line in ledger/stages.jsonl (product, stage, harness, models, tokens, cost, time,
outcome, commit); model-level detail is in ledger/llm-calls.jsonl, joined by product and stage.
"""
from __future__ import annotations

import asyncio
import json
import re
import shutil
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import yaml

from harness import deploy
from harness.core import config, records, store
from harness.factory import builder, discovery, examiner, explorer, gate, planner, smoke
from harness.forge import make_forge, slug
from harness.models import routing
from harness.world import World, WorldError

FORGE = make_forge()   # GitHub (the harness's App) when configured, else local git
APPHOST = {"cmd": ["{python}", "-m", "harness.apphost.server"], "kind": "built-app"}
GENERIC_RUNTIME = {"cmd": ["{python}", "-m", "harness.runtime.agent_app"], "kind": "generic-runtime"}
BUILD_ROUNDS = int(config.env("HARNESS_BUILD_ROUNDS", "3"))
# What to do when a build cannot ship: a new product's build never passes the gate, or a built app's change
# order cannot be planned, crashes or is blocked by the gate. "runtime" (default) releases the generic
# runtime with the new mold (harness code, ungated, flagged in the ledger and release notes); any other value
# keeps the old behaviour: the new product's order fails, or the change is dropped and the old version stays.
ON_GATE_FAIL = config.env("HARNESS_ON_GATE_FAIL", "runtime")
# A built app's change order (checks + build + gate) gets at most this long from its arrival. A friend's real
# Halden run (16 Dec): the change took 27 min and the run ended 14 s into its deploy. When the time is up, the
# live code ships with the change's new policy values (apps read ctx.policy at run time), disclosed as ungated.
CHANGE_CAP_S = float(config.env("HARNESS_CHANGE_CAP_S", "840"))
# The calls that tell Sim Hours a version is live (mark_build_complete, report_change_live) keep trying through a
# platform outage: a peer harness saw seven 502s and then "internal ... try again" at go-live, past a one-minute retry.
# Without this call the release does not count, so waiting is never worse than giving up.
GO_LIVE_RETRY_S = float(config.env("HARNESS_GO_LIVE_RETRY_S", "600"))
GO_LIVE_MAX_WAIT_S = 30.0
_ALREADY = ("complete", "live", "reported", "marked")
SHIP_AT_CAP_S = 120   # at the cap, the practice run of the best kept build still gets this long


# ---------------------------------------------------------------- helpers
def product_id_for(order: dict[str, Any]) -> str:
    if order.get("kind") == "change" and order.get("product_id"):
        return order["product_id"]
    return f"{slug(order.get('client_name') or 'client')}-{slug(str(order.get('run_id') or 'run'))[:12]}"


def _iso(t: float) -> str:
    return datetime.fromtimestamp(t, timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _ledger_stage(product_id: str, order: dict[str, Any], stage: str, t0: float, outcome: str,
                  commit: str | None = None, note: str = "") -> None:
    calls = [c for c in records.read("ledger/llm-calls.jsonl")
             if c.get("product") == product_id and c.get("stage") == stage and c.get("at", "") >= _iso(t0)]
    records.append("ledger/stages.jsonl", {
        "at": records.now_iso(), "product": product_id, "order_id": order["order_id"],
        "run_id": order.get("run_id"), "stage": stage, "harness": routing.route(stage)["harness"],
        "models": sorted({c["model"] for c in calls if c.get("outcome") == "ok"}), "llm_attempts": len(calls),
        "prompt_tokens": sum(c.get("prompt_tokens", 0) for c in calls),
        "completion_tokens": sum(c.get("completion_tokens", 0) for c in calls),
        "cost_actual_usd": round(sum(c.get("cost_actual_usd", 0) for c in calls), 8),
        "cost_reference_usd": round(sum(c.get("cost_reference_usd", 0) for c in calls), 8),
        "seconds": round(time.time() - t0, 2), "outcome": outcome, "commit": commit, "note": note})


def _key(order: dict[str, Any]) -> str:
    """The harness's own key for an order: "<run_id>/<order_id>" (Sim Hours reuses order ids across runs)."""
    return order.get("order_key") or order["order_id"]


def _set(order_id: str, state: str, stage: str, note: str = "", **extra: Any) -> None:
    store.update_order(order_id, state=state, stage=stage, note=note, **extra)


# The world's tokens expire at world.expires_at; the shift and the change order must still fit before that.
# Halden's shift is about 20 real minutes (contract guide) and rehearsal 5's took 9: 40 minutes is kept for it
# (was 60, which left too little time to build in a 2-hour window).
EXPIRY_MARGIN_S = float(config.env("HARNESS_EXPIRY_MARGIN_S", "2400"))
ROUND_S = 2400.0      # a build round's own limit
GATE_S = 300.0        # kept after a round for the gate and the release
MIN_ROUND_S = 120.0   # less than this left for a round: start none
MIN_BUILD_ROUND_S = 900.0   # the shortest build round worth starting after the checks are written
PHASE_MARGIN_S = 600.0   # kept before the order phase closes for the release itself (smoke run, deploy, mark complete)


def round_time_s(product_id: str) -> float:
    """Time a build round may take: its own limit, or less when the run's tokens leave less before the shift needs
    them (18 Dec contract check: round 2 started 4 minutes before the cut-off and could run 40 minutes past it)."""
    left = build_left_s(product_id)
    return ROUND_S if left is None else min(ROUND_S, left - GATE_S)


def time_left_s(product_id: str, now: float | None = None) -> float | None:
    """Seconds until the world's tokens expire (None if the order gave no expiry or it cannot be read)."""
    exp = ((store.get_product(product_id) or {}).get("data") or {}).get("expires_at")
    if not exp:
        return None
    try:
        t = datetime.fromisoformat(str(exp).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    return t.timestamp() - (time.time() if now is None else now)


def is_contract_check(view: Any) -> bool:
    """Sim Hours' contract check: it tests the front door and asks for a stub release ("call mark_build_complete with a
    stub release"); a build there only spends the day's requests and risks its 1-hour phase (18 Dec: score 0)."""
    scenario = (view or {}).get("scenario") if isinstance(view, dict) else None
    return isinstance(scenario, dict) and scenario.get("id") == "factory-contract-check"


def phase_ends_at(view: Any, started: str) -> str | None:
    """When Sim Hours closes the order phase (ISO, UTC): the time the order arrived plus the phase's real limit, which
    the world's view gives as run.phase.real_limit_s (contract check 3,600 s, Halden 21,600 s). The release must come
    before it: on 18 Dec the contract check closed at 07:35 while the harness built on until 08:30 (score 0)."""
    phase = ((view or {}).get("run") or {}).get("phase") if isinstance(view, dict) else None
    if not isinstance(phase, dict) or phase.get("id") != "order" or not phase.get("real_limit_s") or not started:
        return None
    try:
        t = datetime.fromisoformat(str(started).replace("Z", "+00:00"))
        if t.tzinfo is None:
            t = t.replace(tzinfo=timezone.utc)
        return datetime.fromtimestamp(t.timestamp() + float(phase["real_limit_s"]), timezone.utc).isoformat()
    except (TypeError, ValueError):
        return None


def build_left_s(product_id: str) -> float | None:
    """Seconds building may still take: until the token expiry less the time kept for the shift, or until the order
    phase closes less the time the release needs, whichever comes first. The phase limit holds only until the first
    release (the order phase is then over). None when neither is known."""
    limits = []
    left = time_left_s(product_id)
    if left is not None:
        limits.append(left - EXPIRY_MARGIN_S)
    ends = ((store.get_product(product_id) or {}).get("data") or {}).get("phase_ends_at")
    if ends and not any(v.get("commit_sha") for v in store.versions_of(product_id)):
        try:
            limits.append(datetime.fromisoformat(str(ends)).timestamp() - time.time() - PHASE_MARGIN_S)
        except ValueError:
            pass
    return min(limits) if limits else None


def time_to_build(product_id: str) -> bool:
    """A real client's app is always built while one short round and the gate still fit before the release is due.
    Releasing the general app early would skip the gate ("nothing gates a release" scores 1) and serve with what is
    close to the no-app agent; it is only the last resort when even this does not fit."""
    left = build_left_s(product_id)
    return left is None or left >= MIN_BUILD_ROUND_S + GATE_S


def examine_time_s(product_id: str) -> float | None:
    """How long writing the checks may take: what leaves a build round worth doing and the gate (18 Dec: 23 minutes on
    free models, with no limit at all)."""
    left = build_left_s(product_id)
    return None if left is None else left - MIN_BUILD_ROUND_S - GATE_S


def out_of_time(product_id: str) -> bool:
    """True when building on would leave too little time for the release or the shift: release what we have."""
    left = build_left_s(product_id)
    return left is not None and left < 0


def _next_version(product_id: str) -> str:
    released = [v for v in store.versions_of(product_id) if v.get("commit_sha")]
    return f"1.{len(released)}.0"


async def _go_live(factory: World, tool: str, args: dict[str, Any], order_id: str) -> Any:
    """`factory.call` for a go-live call, retried for up to GO_LIVE_RETRY_S on a temporary error (the world client's
    own list, plus "internal"), waiting at most GO_LIVE_MAX_WAIT_S between tries. An answer saying it is already
    done (an earlier try went through but its reply was lost) counts as success. Any other error is raised at once."""
    deadline = time.monotonic() + GO_LIVE_RETRY_S
    wait = 2.0
    tries = 0
    while True:
        tries += 1
        try:
            return await factory.call(tool, args)
        except WorldError as e:
            msg = e.message.lower()
            if "already" in msg and any(w in msg for w in _ALREADY):
                records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "go_live_already_done",
                                                       "order_id": order_id, "tool": tool, "tries": tries,
                                                       "error": e.message[:300]})
                return None
            if not (e.transient or "internal" in msg) or time.monotonic() + wait > deadline:
                raise
            records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "go_live_retry",
                                                   "order_id": order_id, "tool": tool, "tries": tries,
                                                   "wait_s": wait, "error": e.message[:300]})
            await asyncio.sleep(wait)
            wait = min(wait * 2, GO_LIVE_MAX_WAIT_S)


# The order's first world call (view) keeps trying through an outage while the run still has time: 18 Dec,
# Larkspur try 1, every call with the run's token hung (initialize timed out) and view gave up after 5 tries in
# 6 minutes; the order was marked failed with nearly 2 hours of the run left, so nothing could ever be released.
VIEW_RETRY_WAIT_S = 30.0
VIEW_GIVE_UP_LEFT_S = 900.0   # less run left than this: no interview and release could still fit
VIEW_TRIES_NO_EXPIRY = 10


async def _first_view(factory: World, order_id: str, product_id: str) -> Any:
    tries = 0
    while True:
        tries += 1
        try:
            return await factory.call("view", retries=0)
        except WorldError as e:
            left = time_left_s(product_id)
            out = (left is not None and left < VIEW_GIVE_UP_LEFT_S) or \
                (left is None and tries >= VIEW_TRIES_NO_EXPIRY)
            if not e.transient or out:
                raise
            records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "view_retry",
                                                   "order_id": order_id, "tries": tries, "run_left_s": left,
                                                   "error": e.message[:300]})
            await asyncio.sleep(VIEW_RETRY_WAIT_S)


def _factory_world(order: dict[str, Any], product_id: str) -> World:
    p = store.get_product(product_id)
    data = (p or {}).get("data") or {}
    w = order.get("world") or {}
    return World(w.get("mcp_url") or data["world_url"], w.get("factory_token") or data["factory_token"],
                 label=f"factory:{product_id}", log_path=f"conversations/{product_id}/world-calls.jsonl")


def _surface_file(product_id: str) -> Path:
    return config.DATA / "products" / product_id / "surface.json"


def _save_surface(product_id: str, brief: str, samples: dict[str, Any],
                  shapes: dict[str, Any] | None = None) -> None:
    """Kept outside the checks repository: the brief, real samples and the shared data formats."""
    f = _surface_file(product_id)
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"brief": brief, "samples": samples, "shapes": shapes if shapes is not None else samples},
                            default=str))


def _load_surface(product_id: str) -> tuple[str, dict[str, Any], dict[str, Any]]:
    f = _surface_file(product_id)
    if not f.exists():
        return "", {}, {}
    d = json.loads(f.read_text())
    return d.get("brief", ""), d.get("samples", {}), d.get("shapes") or d.get("samples", {})


def _sources(samples: dict[str, Any], shapes: dict[str, Any]) -> dict[str, str]:
    return {t: ("practice" if t in samples else "example") for t in shapes}


async def process(order_id: str) -> None:
    row = store.get_order(order_id)
    assert row is not None
    order = row["payload"]
    try:
        if order.get("kind") == "change":
            await _change(order, row["product_id"])
        else:
            await _new_product(order, row["product_id"])
    except Exception as e:
        _set(order_id, "failed", "failed", f"{type(e).__name__}: {e}"[:500])
        records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "order_failed",
                                               "order_id": order_id, "error": traceback.format_exc()[-3000:]})


# ---------------------------------------------------------------- build + gate rounds
async def _build_and_gate(order: dict[str, Any], product_id: str, mold: dict[str, Any],
                          tools: list[dict[str, Any]], issues: list[dict[str, Any]], prev_app: Path | None,
                          checks_sha: str, repo: str, repeat_money: int, rounds: int,
                          samples: dict[str, Any] | None = None, brief: str = "",
                          sample_sources: dict[str, str] | None = None, keep: dict[str, Any] | None = None
                          ) -> tuple[Path | None, dict[str, Any]]:
    """Run builder -> gate up to `rounds` times. Returns (staging dir with app/ + mold/, info) or (None, info).
    `keep` gets the best shippable build as soon as there is one, so a caller that runs out of time still has it."""
    feedback: str | None = None
    info: dict[str, Any] = {}
    # never build on a worse round: the next round starts from the best app so far and its findings (an idea
    # from a classmate's notes; a bad round must not undo a good one)
    best: tuple[int, Path, str] | None = None
    best_ship: tuple[int, Path, dict[str, Any]] | None = None   # best blocked build that only missed actions
    for rnd in range(1, rounds + 1):
        round_s = round_time_s(product_id)
        if out_of_time(product_id) or round_s < MIN_ROUND_S:
            info = {**info, "error": f"stopped before build round {rnd}: {build_left_s(product_id) or 0:.0f} s left "
                                     f"before the release is due"}
            records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "build_stopped_expiry",
                                                   "order_id": order["order_id"], "round": rnd})
            break
        t0 = time.time()
        _set(_key(order), "building", "implement", f"build round {rnd}")
        build_id, wd = builder.prepare(product_id, mold, tools, samples or {}, issues, feedback, prev_app, brief,
                                       sample_sources, examiner.practice(examiner.load(repo)))
        res = await builder.build(product_id, "implement", wd, build_id, deadline_s=round_s)
        _ledger_stage(product_id, order, "implement", t0, "finished" if res.finished else "stopped",
                      note=f"{build_id} round {rnd}: {res.steps} steps, own tests "
                           f"{'passed' if res.tests_passed else 'failed'}")
        staging = config.DATA / "products" / product_id / "staging" / build_id
        shutil.copytree(wd / "app", staging / "app", ignore=shutil.ignore_patterns("__pycache__", ".*"))
        (staging / "mold").mkdir(parents=True)
        (staging / "mold" / "mold.yaml").write_text(yaml.safe_dump(mold, sort_keys=False, allow_unicode=True))
        t1 = time.time()
        _set(_key(order), "testing", "evaluate", f"gate round {rnd}")
        g = await asyncio.to_thread(gate.run, product_id, build_id, staging, examiner.checks_path(repo),
                                    wd / "world_tools.json", checks_sha, repeat_money)
        _ledger_stage(product_id, order, "gate", t1, "released" if g.released else "blocked",
                      note=f"{build_id}: {g.passed}/{g.total} checks; money failed {g.money_failed}")
        info = {"build_id": build_id, "gate": f"{g.passed}/{g.total}", "rounds": rnd, "files": res.files}
        if g.released:
            # practice smoke run: the gated app on the client's practice systems (crashes block release)
            t2 = time.time()
            data = (store.get_product(product_id) or {}).get("data") or {}
            sm = await smoke.run(product_id, staging, data["world_url"], data["factory_token"], brief,
                                 samples or {}, mold, order.get("virtual_now", ""))
            _ledger_stage(product_id, order, "evaluate", t2, "ok" if sm["ok"] else "crashed",
                          note=f"practice smoke: {sm.get('skipped') or str(len(sm['results'])) + ' deliveries'}")
            info["smoke"] = sm.get("skipped") or f"{len(sm['results']) - sm.get('crashed', 0)}/{len(sm['results'])} ok"
            if sm["ok"]:
                return staging, info
            if best is None or g.passed >= best[0]:   # still the best start: later rounds fix the crash on it
                best = (g.passed, wd / "app", smoke.feedback(sm))
            info["best_gate"] = best[0]
            feedback, prev_app = best[2], best[1]
            continue
        if getattr(g, "ship_best_ok", False) and (best_ship is None or g.passed > best_ship[0]):
            best_ship = (g.passed, staging, dict(info))
            if keep is not None:
                keep["best_ship"] = best_ship
        if best is None or g.passed > best[0]:
            best = (g.passed, wd / "app", g.feedback)
        elif g.passed < best[0]:
            records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "build_round_regressed",
                                                   "order_id": order["order_id"], "round": rnd, "passed": g.passed,
                                                   "best": best[0]})
        info["best_gate"] = best[0]
        feedback, prev_app = best[2], best[1]
    if best_ship is not None:
        shipped = await _ship_best(order, product_id, best_ship, info, brief, samples, mold)
        if shipped:
            return shipped
    return None, info


async def _ship_best(order: dict[str, Any], product_id: str, best_ship: tuple[int, Path, dict[str, Any]],
                     info: dict[str, Any], brief: str, samples: dict[str, Any] | None, mold: dict[str, Any]
                     ) -> tuple[Path, dict[str, Any]] | None:
    """No round passed the gate, but the best one only missed actions and moved no money wrongly: it serves far better
    than the generic runtime (a friend's run: 40 of 41 blocked, outcome 0 without a hand release). The practice smoke
    run still has to pass: a crash on the client's practice systems blocks it."""
    passed, staging, sinfo = best_ship
    data = (store.get_product(product_id) or {}).get("data") or {}
    try:
        sm = await smoke.run(product_id, staging, data["world_url"], data["factory_token"], brief,
                             samples or {}, mold, order.get("virtual_now", ""))
    except Exception as e:   # noqa: BLE001 - no smoke result: do not ship on a guess
        sm = {"ok": False, "error": f"{type(e).__name__}: {e}"[:200]}
    records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "ship_best_build",
                                           "order_id": order["order_id"], "gate": sinfo.get("gate"),
                                           "smoke_ok": sm.get("ok"), "smoke_error": sm.get("error")})
    if sm.get("ok"):
        return staging, {**info, **sinfo, "shipped_best": True,
                         "gate": f"{sinfo.get('gate')} (best build shipped: every failure a missed action, "
                                 f"no wrong money)"}
    return None


async def _salvage(order: dict[str, Any], product_id: str, keep: dict[str, Any], info: dict[str, Any], brief: str,
                   samples: dict[str, Any] | None, mold: dict[str, Any]) -> tuple[Path | None, dict[str, Any]]:
    """After a failure in the build loop: the best safe build of an earlier round, if it still passes the practice run,
    instead of the general app. (None, info) when there is none."""
    if keep.get("best_ship"):
        shipped = await _ship_best(order, product_id, keep["best_ship"], info, brief, samples, mold)
        if shipped:
            return shipped
    return None, info


def _runs_built_app(version_dir: Path) -> bool:
    """What a version runs is what its app.json says, not which files it holds: after a runtime fallback the
    repo still keeps the last built app's files, but the version runs the generic runtime."""
    try:
        manifest = json.loads((version_dir / "app.json").read_text())
        if isinstance(manifest, dict) and manifest.get("kind"):
            return manifest["kind"] == APPHOST["kind"]
    except (OSError, ValueError):   # missing, unreadable or not JSON: judge by the files, as before
        pass
    return (version_dir / "app" / "handlers.py").exists()


def _release(order: dict[str, Any], product_id: str, mold: dict[str, Any], app_src: Path | None,
             issue_numbers: list[int], title: str, info: dict[str, Any]) -> tuple[str, str, Path, str]:
    """Commit mold + app to the product repo and export the version directory."""
    p = store.get_product(product_id)
    assert p is not None
    repo = p["repo"]
    repo_path, repo_url = FORGE.ensure_repo(repo, f"{p['client_name']}: made by the delivery harness.")
    version = _next_version(product_id)
    (repo_path / "mold").mkdir(exist_ok=True)
    (repo_path / "mold" / "mold.yaml").write_text(yaml.safe_dump(mold, sort_keys=False, allow_unicode=True))
    if app_src is not None:
        shutil.rmtree(repo_path / "app", ignore_errors=True)
        shutil.copytree(app_src, repo_path / "app", ignore=shutil.ignore_patterns("__pycache__", ".*"))
    manifest = APPHOST if (repo_path / "app" / "handlers.py").exists() and app_src is not None else GENERIC_RUNTIME
    (repo_path / "app.json").write_text(json.dumps(manifest, indent=2) + "\n")
    refs = ", ".join(f"#{n}" for n in issue_numbers) or "none"
    sha = FORGE.commit(repo, f"{title} ({refs})\n\nRefs {refs}\nRun: {order.get('run_id')}\nOrder: {order['order_id']}\n"
                             f"Version: {version}\nBuild: {info.get('build_id', '-')}\nGate: {info.get('gate', '-')}\n"
                             f"App: {manifest['kind']}")
    for n in issue_numbers:
        FORGE.close_issue(repo, n, f"Released as {version} in {sha}")
    app_dir = FORGE.export_tree(repo, sha, config.DATA / "products" / product_id / "versions" / version)
    store.put_version(product_id, version, commit_sha=sha, app_dir=str(app_dir), state="built")
    return version, sha, app_dir, repo_url


async def _start(order: dict[str, Any], product_id: str, version: str, app_dir: Path) -> None:
    data = (store.get_product(product_id) or {})["data"]
    t0 = time.time()
    _set(_key(order), "deploying", "deploy")
    deploy.start(product_id, version, app_dir, data["world_url"], data["app_token"])
    healthy = await deploy.wait_healthy(product_id, version)
    _ledger_stage(product_id, order, "deploy", t0, "healthy" if healthy else "unhealthy", note=version)
    if not healthy:
        raise RuntimeError(f"version {version} did not become healthy")


def release_record(product_id: str, version: str, repo_url: str, sha: str, notes: str) -> dict[str, Any]:
    """The release JSON for mark_build_complete (contract guide). Over HTTPS it names where the world posts
    its webhooks (approval.decided, refund.settled) and our health endpoint; over Relay both are omitted.
    A repo_url that is not https (our local forge's file://) is left out rather than sent malformed."""
    rel: dict[str, Any] = {"product_id": product_id, "version": version, "commit_sha": sha, "notes": notes[:2000]}
    if repo_url.startswith("https://"):
        rel["repo_url"] = repo_url
    public = config.public_url()
    if config.transport() == "https" and public:
        rel["webhook_url"] = f"{public}/hooks/{product_id}"
        rel["endpoints"] = {"health": f"{public}/healthz"}
    return rel


def _record_release(order: dict[str, Any], release: dict[str, Any]) -> None:
    records.append("ledger/releases.jsonl", {"at": records.now_iso(), "order_id": order["order_id"],
                                             "run_id": order.get("run_id"), **release})


# ---------------------------------------------------------------- new product
def unwrap_view(view: Any) -> Any:
    """The real Sim Hours view answers {"data": {personas, scenario: {instruction_md}, run, components, ...}}.
    Read at the top level, it showed no people and no brief: the contract check on 16 Dec asked 0 questions.
    Unwrapped, discovery finds `personas`, and the explorer reads `scenario` (the brief) as before."""
    from harness.world import unwrap_envelope   # the world client opens the envelope already; this is a backstop
    data, _err = unwrap_envelope(view)
    if isinstance(data, dict) and set(data) == {"data"} and isinstance(data["data"], dict):
        data = data["data"]   # a bare {"data": {...}} without ok/error
    return data if isinstance(data, dict) else view


def post_change_notice(product_id: str, order: dict[str, Any]) -> None:
    """The moment a change order arrives, every running version of the product can read it (the state dir all
    versions share). Real contract check, 16 Dec: the switch to the changed version took ~37 s, so the old
    version refunded twice under the old rule, and a delivery already in progress finished on it too. The
    generic runtime reads these notices before every step; the normal plan, release and switch follow."""
    from harness import deploy
    f = deploy.state_dir(product_id) / "change-notices.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    notices = json.loads(f.read_text()) if f.exists() else []
    if not any(n.get("order_id") == order["order_id"] for n in notices):
        notices.append({"order_id": order["order_id"], "virtual_now": order.get("virtual_now"),
                        "text": order.get("request_text", ""), "received_at": records.now_iso()})
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps(notices, indent=1))
        tmp.replace(f)


async def compile_change_rules(product_id: str, order: dict[str, Any]) -> None:
    """Turn a change order that adds an action ("post every refund in #approvals too") into code rules the apps
    run after each matching call (harness/apphost/change_rules.py). One fast model call, checked against the
    world's real tools; a change with no added action gives no rule. Runs the moment the order arrives."""
    from harness import deploy
    from harness.apphost import change_rules
    from harness.models import llm
    t0 = time.time()
    try:
        data = (store.get_product(product_id) or {}).get("data") or {}
        world = World(data.get("world_url") or "", data.get("factory_token") or "", label=f"rules:{product_id}")
        tools = await world.list_tools()
        schemas = {t["name"]: t["inputSchema"] or {} for t in tools}
        listing = [{"name": t["name"], "description": (t.get("description") or "")[:160],
                    "args": sorted(k for k in ((t["inputSchema"] or {}).get("properties") or {}) if k != "idempotency_key")}
                   for t in tools if "idempotency_key" in ((t["inputSchema"] or {}).get("properties") or {})]
        prompt = f"""A client sent this change order for its software: "{order.get('request_text', '')}"

Does it ask that, from now on, whenever the app performs one action it must ALSO perform another action (for
example "post every refund in #approvals too")? If yes, write each as:
{{"when_tool": "<the action that triggers it>", "then_tool": "<the extra action>", "then_args": {{...}}}}
then_args are the extra action's arguments: fixed values, and you may use {{placeholders}} naming arguments of
the triggering call (for example {{amount}}, {{order_id}}, {{ticket_id}}). Channel names without "#".
Use only these actions: {json.dumps(listing)[:6000]}
If the change adds no extra action (it only changes values, windows or limits), reply {{"rules": []}}.
Reply with JSON only: {{"rules": [...]}}"""
        rules: Any = None
        last: Exception | None = None
        # 16 Dec: the fast reader once wrote broken JSON; try it twice, then the stronger analyse models
        for models in (routing.route("reader")["models"], routing.route("reader")["models"],
                       routing.route("analyse")["models"]):
            try:
                r = await llm.chat([{"role": "user", "content": prompt}], purpose="planner.change_rules",
                                   product=product_id, stage="plan", max_tokens=1500, timeout_s=60, models=models)
                rules = (llm.parse_json(r.text) or {}).get("rules") or []
                break
            except Exception as e:   # noqa: BLE001 - broken JSON or a slow model: next attempt
                last = e
        if rules is None:
            raise last or RuntimeError("no change rules")
        state = deploy.state_dir(product_id)
        kept = [x for x in change_rules.load(state) if x.get("order_id") != order["order_id"]]
        for i, rule in enumerate(rules if isinstance(rules, list) else []):
            if not isinstance(rule, dict):
                continue
            problem = change_rules.validate(rule, schemas)
            if problem:
                records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "change_rule_rejected",
                                                       "order_id": order["order_id"], "rule": rule, "why": problem})
                continue
            kept.append({**rule, "id": f"{order['order_id']}-{i}", "order_id": order["order_id"],
                         "effective_from": order.get("virtual_now") or "",
                         "since_real": order.get("received_at") or "", "created_at": records.now_iso()})
        change_rules.save(state, kept)
        records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "change_rules_compiled",
                                               "order_id": order["order_id"], "product": product_id,
                                               "rules": [x for x in kept if x.get("order_id") == order["order_id"]],
                                               "seconds": round(time.time() - t0, 1)})
    except Exception as e:   # never block the change itself: the notice and the normal path still apply
        records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "change_rules_failed",
                                               "order_id": order.get("order_id"), "error": f"{type(e).__name__}: {e}"[:300]})


_DOC_TITLE = re.compile(r"(?:tool\s+)?[a-z_]*?(?:polic|doc|handbook|faq|guide|manual|knowledge|article|page|rule)", re.I)


def what_was_said(conv: Any, request_text: str, brief: str) -> str:
    """What the client's people and documents really said: the interview's answers, the order's own words and the
    pages of policy-like documents (policy_read, docs_*, handbook_*, faq_*). Not the world's description of itself
    ("approvals arrive as approval.decided"), which proves no approval rule."""
    docs = [part for part in brief.split("## ") if _DOC_TITLE.match(part.split("\n", 1)[0])]
    return "\n".join([*(str(e.get("answer") or "") for e in conv.log), request_text or "", *docs])


def needs_change_rules(row: dict[str, Any]) -> bool:
    """A change order whose added actions were never compiled (the harness stopped while it ran): resume it too."""
    order = row.get("payload") or {}
    if order.get("kind") != "change":
        return False
    return not any(e.get("event") == "change_rules_compiled" and e.get("order_id") == order.get("order_id")
                   and e.get("product") == row.get("product_id") for e in records.read("ledger/events.jsonl"))


def world_is_real(url: str | None) -> bool:
    """Sim Hours' Check contract sends a synthetic world.mcp_url; background work must not call it (contract
    guide: guard on mcp_url.startswith("https://")). Plain http is allowed only for our local fake world."""
    u = (url or "").strip().lower()
    return u.startswith("https://") or u.startswith(("http://127.0.0.1", "http://localhost"))


def register_product(order: dict[str, Any], product_id: str) -> None:
    """Called at submit_order time, so a change order that follows at once always finds its product."""
    w = order.get("world") or {}
    if store.get_product(product_id):
        return
    store.upsert_product(product_id, order.get("client_name", ""), order.get("run_id", ""),
                         slug(order.get("client_name") or product_id),
                         {"world_url": w.get("mcp_url"), "app_token": w.get("app_token"),
                          "factory_token": w.get("factory_token"), "expires_at": w.get("expires_at"),
                          "webhook_secret": w.get("webhook_secret"), "inbound_url": w.get("inbound_url"),
                          "model_gateway": order.get("model_gateway")})


async def _new_product(order: dict[str, Any], product_id: str) -> None:
    repo = slug(order.get("client_name") or product_id)
    register_product(order, product_id)
    factory = _factory_world(order, product_id)

    # analyse
    t0 = time.time()
    _set(_key(order), "discovering", "analyse")
    view = unwrap_view(await _first_view(factory, order["order_id"], product_id))
    ends = phase_ends_at(view, order.get("received_at") or records.now_iso())
    if ends:   # every stage works to it (build_left_s)
        store.update_product_data(product_id, phase_ends_at=ends)
        records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "order_phase_limit",
                                               "order_id": order["order_id"], "product": product_id,
                                               "phase_ends_at": ends})
    tools = await factory.list_tools()
    # what the world offers, kept as evidence and for the builder/examiner (shapes, schemas, the scenario brief)
    resources = await factory.list_resources()
    records.append(f"conversations/{product_id}/world-surface.jsonl", {
        "at": records.now_iso(), "order_id": order["order_id"], "view": view, "tools": tools,
        "resources": resources})
    brief = await explorer.read_brief(factory, product_id, view, tools)
    left = build_left_s(product_id)   # the interview gets at most a third of the time left for building
    cap = None if left is None else max(60.0, left / 3)
    mold, conv = await discovery.discover(factory, product_id, order["order_id"], order.get("request_text", ""),
                                          order.get("client_name", ""), view, tools, brief, time_cap_s=cap)
    samples = await explorer.sample(factory, product_id, tools, brief, view, conv.transcript())
    _save_surface(product_id, brief, samples)
    mold = discovery.settle_money(mold, brief, samples, tools)   # does the world count money in cents? (in code)
    # no limit named: every money move waits for approval. What people really answered and the policy pages are
    # the evidence a stated limit is checked against (never the model's own attribution)
    heard = what_was_said(conv, order.get("request_text", ""), brief)
    mold = discovery.settle_approvals(mold, tools, heard)
    # the world's own value wins; the mold's (written by a model) is only a fallback
    deadline = (view.get("delivery_deadline_s") if isinstance(view, dict) else None) or mold.get("delivery_deadline_s")
    if deadline:
        store.update_product_data(product_id, delivery_deadline_s=deadline)
    _ledger_stage(product_id, order, "analyse", t0, "ok",
                  note=f"{len(conv.log)} questions; brief {len(brief)} chars; samples from {sorted(samples)}")

    issues: list[dict[str, Any]] = []
    staging: Path | None = None
    info: dict[str, Any] = {}
    keep: dict[str, Any] = {}       # the best safe build so far, kept even if a later round fails
    shapes: dict[str, Any] = {}
    try:
        if is_contract_check(view):   # the check asks for a stub release: no plan, checks or build
            raise RuntimeError("build skipped: Sim Hours' contract check asks for a stub release")
        if config.env("HARNESS_SKIP_BUILD") == "1":
            # test runs (Sim Hours' factory-contract-check): the whole contract path runs, but no plan, checks or
            # build, so a 5-minute check does not spend an hour and hundreds of the day's model requests
            raise RuntimeError("build skipped on purpose for this run (HARNESS_SKIP_BUILD=1)")
        if not time_to_build(product_id):   # too little time to build: go live on the generic runtime at once
            raise RuntimeError(f"{build_left_s(product_id) or 0:.0f} s left before the release is due: no time to build")
        # plan: policy values as data + issues
        t0 = time.time()
        _set(_key(order), "building", "plan")
        mold, plan_issues = await planner.plan(product_id, mold)
        await asyncio.to_thread(FORGE.ensure_repo, repo)
        issues = [{"number": await asyncio.to_thread(FORGE.create_issue, repo, i["title"],
                                                     i.get("body", "") + f"\n\nRules: {i.get('rules')}"),
                   "title": i["title"], "body": i.get("body", "")} for i in plan_issues]
        _ledger_stage(product_id, order, "plan", t0, "ok", note=f"{len(issues)} issues")

        # examine (holdout checks) — before the build, so the checks cannot follow the code
        t0 = time.time()
        _set(_key(order), "building", "examine")
        base = await examiner.write_base_fixtures(product_id, repo, mold, tools, samples)
        # one data format per read tool, shared by the builder and the shape check (real sample, else example)
        shapes = examiner.data_shapes(samples, base)
        _save_surface(product_id, brief, samples, shapes)
        try:
            checks, checks_sha = await asyncio.wait_for(
                examiner.write_checks(product_id, repo, mold, conv.transcript(), tools, shapes, brief=brief),
                timeout=examine_time_s(product_id))
        except asyncio.TimeoutError:   # no time left to build on them: the general app is released in time
            raise RuntimeError("the checks were not written in time for a build round before the release is due")
        _ledger_stage(product_id, order, "examine", t0, "ok" if checks else "no checks",
                      commit=checks_sha, note=f"{len(checks)} checks")

        # implement + gate
        staging, info = await _build_and_gate(order, product_id, mold, tools, issues, None, checks_sha, repo,
                                              repeat_money=3, rounds=BUILD_ROUNDS, samples=shapes, brief=brief,
                                              sample_sources=_sources(samples, shapes), keep=keep)
    except Exception as e:   # a model outage must not keep the run from reaching the shift
        info = {"error": f"{type(e).__name__}: {e}"[:300]}
        records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "build_pipeline_failed",
                                               "order_id": order["order_id"], "error": traceback.format_exc()[-3000:]})
        staging, info = await _salvage(order, product_id, keep, info, brief, shapes, mold)
    if staging is None and ON_GATE_FAIL != "runtime":
        raise RuntimeError(f"no build passed the gate ({info.get('gate') or info.get('error')})")
    title = "Initial release" if staging else \
        f"Initial release on the generic runtime (no gated build: {info.get('gate') or info.get('error')})"
    version, sha, app_dir, repo_url = await asyncio.to_thread(  # git + GitHub off the shared loop (16 Dec)
        _release, order, product_id, mold, staging / "app" if staging else None,
                                               [i["number"] for i in issues], title, info)
    await _start(order, product_id, version, app_dir)
    await deploy.switch(product_id, version)
    release = release_record(product_id, version, repo_url, sha,
                             f"{'built app' if staging else 'generic runtime fallback'}; "
                             f"gate {info.get('gate') or info.get('error')}; "
                             f"{len(conv.log)} questions; mold v{mold.get('mold_version')}")
    await _go_live(factory, "mark_build_complete", {"order_id": order["order_id"], "release": release},
                   order["order_id"])
    _record_release(order, release)
    _set(_key(order), "live", "live", "build complete; shift may start", release=release)


# ---------------------------------------------------------------- change order
async def _change(order: dict[str, Any], product_id: str) -> None:
    p = store.get_product(product_id)
    if p is None:
        raise RuntimeError(f"change for unknown product {product_id}")
    factory = _factory_world(order, product_id)
    live = store.get_version(product_id, p["live_version"])
    assert live is not None
    live_dir = Path(live["app_dir"])
    old_mold = yaml.safe_load((live_dir / "mold" / "mold.yaml").read_text())
    tools = await factory.list_tools()
    brief, samples, shapes = _load_surface(product_id)
    effective = order.get("virtual_now") or ""
    change_end = time.monotonic() + CHANGE_CAP_S

    def change_left() -> float:
        return max(1.0, change_end - time.monotonic())
    timed_out = False

    # analyse + plan: a structured diff, never a rewrite of the whole mold
    t0 = time.time()
    _set(_key(order), "discovering", "analyse")
    records.append(f"conversations/{product_id}/{order['order_id']}.jsonl", {
        "at": records.now_iso(), "order_id": order["order_id"], "round": 0, "persona_id": "change_order",
        "question": None, "answer": order.get("request_text"), "virtual_now": effective})
    live_app = live_dir / "app" if _runs_built_app(live_dir) else None
    fallback = ""   # why a built app's change is shipped on the generic runtime instead (empty: it is not)
    try:
        try:
            change = await planner.plan_change(product_id, old_mold, order.get("request_text", ""), effective)
        except Exception:   # one retry: a model hiccup must not lose the change
            change = await planner.plan_change(product_id, old_mold, order.get("request_text", ""), effective)
    except Exception as e:
        if live_app is not None:
            if ON_GATE_FAIL != "runtime":
                raise      # a built app needs a planned change; the old version stays live
            # no plan means no new policy values: the code guards keep the old values and the runtime follows
            # the change text in the mold. Said in the release notes, never hidden.
            fallback, live_app = (f"change could not be planned ({type(e).__name__}); new values are not in the "
                                  f"code guards, the runtime follows the change text"), None
        # never silent: on 16 Dec this was lost three times and nobody knew the plan was empty
        records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "change_plan_failed",
                                               "order_id": order["order_id"], "product": product_id,
                                               "error": f"{type(e).__name__}: {e}"[:300]})
        # the generic runtime reads the change text from the mold, so no plan is needed to apply it
        change = {"kind": "logic", "params": {}, "new_params": {}, "rules_changed": [],
                  "issue": {"title": f"Change order {order['order_id']}", "body": order.get("request_text", "")}}
    change = planner.settle_change(old_mold, change, order.get("request_text", ""))   # the approval limit, in code
    mold = planner.add_policy_version(old_mold, {**(change.get("params") or {}), **(change.get("new_params") or {})},
                                      effective, f"change:{order['order_id']}")
    mold.setdefault("changes", []).append({"order_id": order["order_id"], "effective_from": effective,
                                           "change_text": order.get("request_text"), "kind": change["kind"],
                                           "rules_changed": change.get("rules_changed"),
                                           "what_the_code_must_do": (change.get("issue") or {}).get("body")})
    mold["mold_version"] = int(old_mold.get("mold_version", 1)) + 1
    issue = (change.get("issue") or {})
    number = await asyncio.to_thread(FORGE.create_issue, p["repo"], issue.get("title") or f"Change order {order['order_id']}",
                                f"{order.get('request_text')}\n\n{issue.get('body', '')}\nEffective from {effective}.")
    _ledger_stage(product_id, order, "plan", t0, "plan failed" if fallback else change["kind"],
                  note=f"rules {change.get('rules_changed')}" + (f"; {fallback}" if fallback else ""))

    # examine: add checks for the changed rules (cases opened after the change); the generic runtime is not gated
    t0 = time.time()
    _set(_key(order), "building", "examine")
    existing, superseded = examiner.supersede(examiner.load(p["repo"]), effective, order["order_id"])
    checks, checks_sha = existing, ""
    if live_app is not None:
        try:
            checks, checks_sha = await asyncio.wait_for(examiner.write_checks(
                product_id, p["repo"], mold, f"Change order (effective {effective}): {order.get('request_text')}",
                tools, shapes, focus_rules=change.get("rules_changed") or None, existing=existing, brief=brief),
                timeout=change_left())
        except asyncio.TimeoutError:
            timed_out = True
        except Exception as e:   # out of requests, or the models are down: the change goes on with the old checks
            records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "change_checks_failed",
                                                   "order_id": order["order_id"], "product": product_id,
                                                   "error": f"{type(e).__name__}: {e}"[:300]})
    _ledger_stage(product_id, order, "examine", t0, "ok", commit=checks_sha,
                  note=f"{len(checks)} checks; {superseded} older checks dated after the change set aside")

    issues = [{"number": number, "title": issue.get("title", "change"), "body": issue.get("body", "")}]
    if live_app is None:   # generic runtime: it reads the mold, so the new mold is the whole change
        staging, info = None, {"build_id": "mold-only (generic runtime)", "gate": "not gated (generic runtime)"}
    elif timed_out:
        staging, info = None, {}
    elif change["kind"] == "logic":
        keep: dict[str, Any] = {}
        try:
            staging, info = await asyncio.wait_for(
                _build_and_gate(order, product_id, mold, tools, issues, live_app, checks_sha, p["repo"],
                                repeat_money=1, rounds=2, samples=shapes, brief=brief,
                                sample_sources=_sources(samples, shapes), keep=keep), timeout=change_left())
        except asyncio.TimeoutError:
            staging, info, timed_out = None, {}, True
            if keep.get("best_ship"):   # out of time, but an almost-passing build with the new logic exists
                try:
                    shipped = await asyncio.wait_for(_ship_best(order, product_id, keep["best_ship"], {}, brief,
                                                                shapes, mold), timeout=SHIP_AT_CAP_S)
                except Exception:   # noqa: BLE001 - incl. its own timeout: the capped path below applies
                    shipped = None
                if shipped:
                    (staging, info), timed_out = shipped, False
        except Exception as e:   # a model outage during the build must not lose the change either
            staging, info = None, {"error": f"{type(e).__name__}: {e}"[:300]}
            records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "change_build_failed",
                                                   "order_id": order["order_id"],
                                                   "error": traceback.format_exc()[-3000:]})
    else:   # values only: same code, new policy version, still through the gate
        staging = config.DATA / "products" / product_id / "staging" / f"params-{order['order_id']}"
        shutil.rmtree(staging, ignore_errors=True)
        shutil.copytree(live_app, staging / "app")
        (staging / "mold").mkdir(parents=True)
        (staging / "mold" / "mold.yaml").write_text(yaml.safe_dump(mold, sort_keys=False, allow_unicode=True))
        tools_file = staging / "world_tools.json"
        tools_file.write_text(json.dumps(tools, default=str))
        t1 = time.time()
        try:
            g = await asyncio.wait_for(asyncio.to_thread(gate.run, product_id, f"params-{order['order_id']}",
                                                         staging, examiner.checks_path(p["repo"]), tools_file,
                                                         checks_sha, 1), timeout=change_left())
            _ledger_stage(product_id, order, "gate", t1, "released" if g.released else "blocked",
                          note=f"params change: {g.passed}/{g.total} checks")
            info = {"gate": f"{g.passed}/{g.total}", "build_id": "params-only"}
            staging = staging if g.released else None
        except asyncio.TimeoutError:
            staging, info, timed_out = None, {}, True
        except Exception as e:   # a crashed gate must not lose the change: the fallback below applies
            staging, info = None, {"error": f"{type(e).__name__}: {e}"[:300], "build_id": "params-only"}
            records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "change_gate_failed",
                                                   "order_id": order["order_id"],
                                                   "error": traceback.format_exc()[-3000:]})
    if timed_out and live_app is not None:
        # out of time: the live code with the change's new policy values, ungated (disclosed). Extra logic the
        # change asked for is not in it; the values (windows, limits, percentages) are.
        staging = config.DATA / "products" / product_id / "staging" / f"capped-{order['order_id']}"
        shutil.rmtree(staging, ignore_errors=True)
        shutil.copytree(live_app, staging / "app")
        (staging / "mold").mkdir(parents=True)
        (staging / "mold" / "mold.yaml").write_text(yaml.safe_dump(mold, sort_keys=False, allow_unicode=True))
        info = {"build_id": "params-only (change time cap)",
                "gate": f"not gated: change time cap ({CHANGE_CAP_S:.0f} s) reached; live code with the new values"}
        records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "change_time_cap",
                                               "order_id": order["order_id"], "product": product_id})
    if staging is None and live_app is not None:
        why = f"change blocked by the gate ({info.get('gate') or info.get('error')})"
        if ON_GATE_FAIL != "runtime":
            raise RuntimeError(f"{why}; the old version stays live")
        # A missed change order is a sure loss on the run; the generic runtime applies the new mold at once,
        # with the code guards (keys, approval limit in force), but without the gate. Disclosed everywhere.
        fallback = why
    if fallback:
        info = {**info, "build_id": "generic runtime (fallback)",
                "gate": f"not gated: generic runtime fallback; {fallback}"}
        records.append("ledger/events.jsonl", {"at": records.now_iso(), "event": "change_on_runtime_fallback",
                                               "order_id": order["order_id"], "product": product_id,
                                               "reason": fallback})

    if staging is not None and not timed_out and change["kind"] == "logic":
        mold["changes"][-1]["in_the_app"] = True   # rebuilt for this change: its own code does the added action
    version, sha, app_dir, repo_url = await asyncio.to_thread(  # git + GitHub off the shared loop (16 Dec)
        _release, order, product_id, mold, staging / "app" if staging else None,
                                               [number], f"Change order {order['order_id']}"
                                               + (" on the generic runtime (fallback)" if fallback else ""), info)
    await _start(order, product_id, version, app_dir)          # new version beside the old one
    t0 = time.time()
    old = await deploy.switch(product_id, version)
    release = release_record(product_id, version, repo_url, sha,
                             f"change {order['order_id']} ({change['kind']}); replaced {old}; gate {info.get('gate')}")
    live_report = {"order_id": order["order_id"], "version": version, "commit_sha": sha}
    if release.get("endpoints"):
        live_report["endpoints"] = release["endpoints"]
    await _go_live(factory, "report_change_live", live_report, order["order_id"])
    _ledger_stage(product_id, order, "switch", t0, "ok", commit=sha, note=f"{old} -> {version}")
    _record_release(order, release)
    _set(_key(order), "live", "live", f"change live as {version}", release=release)
