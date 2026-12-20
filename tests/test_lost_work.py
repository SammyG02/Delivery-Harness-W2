"""18 Dec: deliveries or changes that could be lost. One test per bug; each failed before its fix."""
from pathlib import Path

from harness import hooks


def test_two_different_updates_on_one_ticket_are_two_events():
    a = hooks.event_id("ticket.updated", {"ticket_id": "TK-1", "message": "It arrived broken"})
    b = hooks.event_id("ticket.updated", {"ticket_id": "TK-1", "message": "Here is a photo"})
    again = hooks.event_id("ticket.updated", {"message": "It arrived broken", "ticket_id": "TK-1"})
    assert a != b and a == again                                 # a retry of the same update is still one event
    assert hooks.event_id("approval.decided", {"approval_id": "ap-7", "decision": "approved"}) == "approval.decided:ap-7"
    assert hooks.event_id("ticket.created", {"ticket_id": "TK-1", "subject": "x"}) == "ticket.created:TK-1"
    assert hooks.event_id("signoff.decided", {"signoff_id": "S-1"}) == "signoff.decided:S-1"


def test_a_big_mold_keeps_its_changes_in_the_prompt(monkeypatch, tmp_path):
    from test_bug_sweep import app as _app_fixture
    app = _app_fixture.__wrapped__(monkeypatch, tmp_path)
    mold = {"rules": [{"id": "R1", "text": "refund within 30 days"}],
            "conversation_log": [{"q": "question " * 40, "a": "answer " * 40} for _ in range(60)],
            "policy": {"versions": [{"effective_from": "2026-12-15", "params": {"approval_limit": 150}}]},
            "changes": [{"order_id": "chg-1", "change_text": "From now on post every refund in #approvals."}]}
    monkeypatch.setattr(app, "MOLD", mold)
    prompt = app.system_prompt("2026-12-16T10:00:00Z")
    assert "post every refund in #approvals" in prompt and "approval_limit: 150" in prompt
    assert "refund within 30 days" in prompt
    assert len(prompt) < 40000                                    # still cut: the interview log gives way first


def test_a_caller_that_goes_away_does_not_cancel_the_work():
    """A relay reconnect ends its loop and cancels what it was awaiting; the delivery itself must go on, or its
    retry waits forever for a result that never comes."""
    import asyncio
    import time

    from harness.core import engine
    done = []

    async def work():
        await asyncio.sleep(0.3)
        done.append(True)

    async def caller():
        t = asyncio.ensure_future(engine.run(work()))
        await asyncio.sleep(0.05)
        t.cancel()                                  # the relay's loop goes away
    asyncio.run(caller())
    time.sleep(0.6)
    assert done == [True]


def test_a_broken_model_reply_tries_the_next_model(monkeypatch, tmp_path):
    import asyncio

    from test_halden_lessons import _fake_openrouter
    ok = {"choices": [{"message": {"content": "hi"}, "finish_reason": "stop"}], "usage": {}}
    llm, ep, sent = _fake_openrouter(monkeypatch, tmp_path, [(200, None), (200, {"choices": [{}]}), (200, ok)])
    real_post = llm.httpx.AsyncClient.post

    async def post(self, url, json=None, **k):
        r = await real_post(self, url, json=json, **k)
        if r._body is None:                                       # a 200 whose body is not JSON at all
            r.json = lambda: (_ for _ in ()).throw(ValueError("Expecting value"))
        return r
    monkeypatch.setattr(llm.httpx.AsyncClient, "post", post)
    r = asyncio.run(llm.chat([{"role": "user", "content": "x"}], purpose="runtime.deliver", endpoint=ep,
                             models=["m-a:free", "m-b:free", "m-c:free"], timeout_s=30))
    assert r.text == "hi" and [s["model"] for s in sent] == ["m-a:free", "m-b:free", "m-c:free"]


def test_a_change_survives_the_request_cap_running_out_while_its_checks_are_written(monkeypatch, tmp_path):
    import asyncio

    import yaml
    from test_build_path import _built_app_live
    orders, store, pid, order, _ = _built_app_live(monkeypatch, tmp_path, "capchk")

    async def plan_change(*a, **k):
        return {"kind": "logic", "params": {}, "new_params": {}, "rules_changed": [], "issue": {"title": "t", "body": "b"}}

    async def out_of_requests(*a, **k):
        from harness.models import llm
        raise llm.BudgetStop("request cap reached")
    monkeypatch.setattr(orders.planner, "plan_change", plan_change)
    monkeypatch.setattr(orders.examiner, "write_checks", out_of_requests)
    monkeypatch.setattr(orders, "_build_and_gate", out_of_requests)
    asyncio.run(orders._change(order, pid))
    v = store.get_version(pid, "1.1.0")
    assert v, "the change was lost"
    mold = yaml.safe_load((Path(v["app_dir"]) / "mold" / "mold.yaml").read_text())
    assert mold["changes"][-1]["order_id"] == order["order_id"]


def test_a_retry_after_a_harness_crash_runs_at_once(tmp_path):
    import time

    from harness.core.webhook_ids import WebhookIds
    before = WebhookIds(tmp_path / "ids.sqlite3")
    assert before.begin("wh-1", b"body") == "new"               # the harness crashes while this runs
    assert before.begin("wh-1", b"body") == "running"           # in the same process: still running
    time.sleep(0.01)
    after = WebhookIds(tmp_path / "ids.sqlite3")                # the harness has restarted
    assert after.begin("wh-1", b"body") == "new"                # no one is running it: the retry runs it
    assert after.begin("wh-1", b"body") == "running"


def test_a_failed_first_copy_is_not_the_answer_for_its_duplicate(monkeypatch):
    import asyncio

    import httpx
    from test_traffic import setup

    from harness import traffic
    pid = setup("dup-fail")

    async def post(port, body):
        await asyncio.sleep(0.1)
        if body["request_id"] == "r1":
            raise httpx.ConnectError("down")             # the first copy fails
        return {"status": "handled", "summary": "ok"}
    monkeypatch.setattr(traffic, "_post", post)
    ev = {"event_id": "ticket.updated:TK-1:abc"}

    async def both():
        first = asyncio.ensure_future(traffic.deliver(pid, "r1", "ticket.updated", "", ev))
        await asyncio.sleep(0.02)
        second = await traffic.deliver(pid, "r2", "ticket.updated", "", ev)   # arrives while the first runs
        return await first, second
    first, second = asyncio.run(both())
    assert first["status"] == "rejected" and second["status"] == "handled"
    assert asyncio.run(traffic.deliver(pid, "r2", "ticket.updated", "", ev))["status"] == "handled"


def test_the_backup_approval_check_tries_again_after_a_failed_try(tmp_path):
    from harness.apphost import approval_poll
    from harness.apphost.state import State
    state = State(tmp_path / "s.sqlite3")
    assert approval_poll.claim(state, "ap-1", now=1000)
    assert not approval_poll.claim(state, "ap-1", now=1010)              # someone is on it right now
    assert approval_poll.claim(state, "ap-1", now=1000 + approval_poll.RETRY_S + 1)   # that try failed: again


def test_one_broken_product_does_not_stop_the_others_coming_back(monkeypatch):
    import asyncio

    from harness import deploy
    products = [{"product_id": p, "live_version": "1.0.0", "data": {"world_url": "u", "app_token": "t"}}
                for p in ("broken", "fine")]
    monkeypatch.setattr(deploy.store, "all_products", lambda: products)
    monkeypatch.setattr(deploy.store, "get_version", lambda p, v: {"port": 1, "app_dir": f"/nowhere/{p}"})
    started = []

    def start(pid, ver, app_dir, world_url, token):
        if pid == "broken":
            raise FileNotFoundError(app_dir)
        started.append(pid)

    async def wait_healthy(pid, ver):
        return True
    monkeypatch.setattr(deploy, "start", start)
    monkeypatch.setattr(deploy, "wait_healthy", wait_healthy)
    asyncio.run(deploy.restore())
    assert started == ["fine"]


def test_the_relay_ignores_an_extra_field_in_a_call():
    import asyncio

    from harness import relay
    out, err = asyncio.run(relay.handle({"kind": "call", "tool": "describe", "arguments": {"trace_id": "t-1"}}))
    assert err is None and out
    out, err = asyncio.run(relay.handle({"kind": "call", "tool": "order_status",
                                         "arguments": {"order_id": "nope", "trace_id": "t-1"}}))
    assert err is None
    _, err = asyncio.run(relay.handle({"kind": "call", "tool": "order_status", "arguments": {"trace_id": "t-1"}}))
    assert err == {"code": "bad_arguments"}                        # a missing required field is still refused


def test_the_container_can_write_its_default_folders():
    """Without a work folder set, the harness writes under /opt/harness (var/ and the records): the user it runs as
    must own that folder, or it stops at once with permission denied."""
    lines = (Path(__file__).parent.parent / "docker" / "Dockerfile").read_text().splitlines()
    user_at = next(i for i, x in enumerate(lines) if x.startswith("USER harness"))
    owns = [x for x in lines[:user_at] if "chown" in x and "/opt/harness" in x]
    assert owns, "the harness user cannot write /opt/harness"


def test_an_app_started_before_a_restart_is_really_stopped(monkeypatch):
    import os
    import subprocess
    import sys
    import time
    import uuid

    from harness import deploy
    from harness.core import store
    pid_name = f"rs-{uuid.uuid4().hex[:6]}"

    def run(product, version):
        env = {**os.environ, "APP_PRODUCT_ID": product, "APP_VERSION": version}
        return subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], env=env,
                                start_new_session=True)
    old, other = run(pid_name, "1.0.0"), run("someone-else", "1.0.0")
    try:
        store.put_version(pid_name, "1.0.0", pid=old.pid, state="draining")
        store.put_version(pid_name, "0.9.0", pid=other.pid, state="draining")   # its id now belongs to another
        monkeypatch.setattr(deploy, "_procs", {})                 # the harness restarted: no handles left
        deploy.stop(pid_name, "1.0.0", reason="drained")
        deploy.stop(pid_name, "0.9.0", reason="drained")
        for _ in range(50):
            if old.poll() is not None:
                break
            time.sleep(0.1)
        assert old.poll() is not None, "still running"
        assert other.poll() is None                               # never kill a process that is not this version
    finally:
        for p in (old, other):
            if p.poll() is None:
                p.kill()


def test_a_build_round_stops_in_time_for_the_shift(monkeypatch, tmp_path):
    """18 Dec contract check: round 2 started 4 minutes before the cut-off and could build for 40 minutes, into the
    time kept for the shift; the run's tokens would expire before the release. A round now gets only the time left."""
    import asyncio
    from types import SimpleNamespace

    from harness.factory import gate
    from harness.factory import orders as o
    asked = []

    def prepare(pid, mold, tools, samples, issues, feedback, prev_app, *a):
        wd = tmp_path / f"w{len(asked)}"
        (wd / "app").mkdir(parents=True)
        return f"b{len(asked)}", wd

    async def build(product_id, stage, wd, build_id, deadline_s=2400):
        asked.append(deadline_s)
        return SimpleNamespace(finished=True, steps=1, tests_passed=True, files={})
    monkeypatch.setattr(o.builder, "prepare", prepare)
    monkeypatch.setattr(o.builder, "build", build)
    monkeypatch.setattr(o.store, "get_product", lambda pid: {"data": {"world_url": "u", "factory_token": "t"}})
    monkeypatch.setattr(gate, "run", lambda *a, **k: SimpleNamespace(released=False, passed=1, total=9,
                                                                    money_failed=[], feedback="f", ship_best_ok=False))
    monkeypatch.setattr(o, "time_left_s", lambda pid, now=None: o.EXPIRY_MARGIN_S + o.GATE_S + 900)
    asyncio.run(o._build_and_gate({"order_id": "o1"}, "p1", {}, [], [], None, "sha", "repo", repeat_money=1, rounds=1))
    assert asked and asked[0] <= 900 + 1                         # not the full 40 minutes
    asked.clear()
    monkeypatch.setattr(o, "time_left_s", lambda pid, now=None: o.EXPIRY_MARGIN_S + o.GATE_S + 30)
    asyncio.run(o._build_and_gate({"order_id": "o1"}, "p1", {}, [], [], None, "sha", "repo", repeat_money=1, rounds=1))
    assert asked == []                                           # too little time for a round: none is started
