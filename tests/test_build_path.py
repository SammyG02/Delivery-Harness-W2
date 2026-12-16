"""The fixes after rehearsal 3: planner fallback, read calls in checks, payload checks, builder guards,
try_delivery, compact gate feedback, and the fake world's brief. No model is called."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace

from harness.core import records
from harness.factory import builder, checkrun, examiner, gate, planner

MOLD = {"rules": [{"id": f"R{i}", "text": f"rule {i}"} for i in range(1, 10)],
        "event_kinds": [{"kind": "ticket.created", "payload": {"ticket_id": "the ticket"}},
                        {"kind": "schedule.daily", "payload": {}}]}
SCHEMAS = {"helpdesk_get_ticket": {"properties": {"ticket_id": {}}},
           "helpdesk_reply": {"properties": {"ticket_id": {}, "body": {}, "idempotency_key": {}}}}


def _reply(text, finish="stop"):
    return SimpleNamespace(text=text, finish_reason=finish)


def test_planner_cut_off_twice_falls_back_to_issues_from_the_rules(monkeypatch):
    async def chat(messages, purpose, **k):
        if purpose == "planner.params":
            return _reply('{"params": {"approval_limit": 250}, "untestable": []}')
        return _reply('{"issues": [{"title": "Win', "length")    # cut off, as in rehearsal 3
    monkeypatch.setattr(planner.llm, "chat", chat)
    mold, issues = asyncio.run(planner.plan("p", MOLD))
    assert [r for i in issues for r in i["rules"]] == [f"R{i}" for i in range(1, 10)]   # every rule, once
    assert len(issues) == 3 and "rule 1" in issues[0]["body"]
    assert mold["guards"]["approval_limit_param"] == "approval_limit"
    events = [e["event"] for e in records.read("ledger/events.jsonl")]
    assert events.count("planner_reply_unusable") == 2 and "planner_degraded" in events


def test_planner_uses_model_issues_when_they_arrive(monkeypatch):
    async def chat(messages, purpose, **k):
        if purpose == "planner.params":
            return _reply('{"params": {"fee": 8}}')
        return _reply(json.dumps({"issues": [{"title": "All", "body": "b", "rules": [f"R{i}" for i in range(1, 10)]}]}))
    monkeypatch.setattr(planner.llm, "chat", chat)
    _, issues = asyncio.run(planner.plan("p", MOLD))
    assert issues == [{"title": "All", "body": "b", "rules": [f"R{i}" for i in range(1, 10)]}]
    assert "planner_degraded" not in [e["event"] for e in records.read("ledger/events.jsonl")]


def test_rules_the_planner_leaves_out_get_an_issue_of_their_own(monkeypatch):
    async def chat(messages, purpose, **k):
        if purpose == "planner.params":
            return _reply('{"params": {"fee": 8}}')
        return _reply('{"issues": [{"title": "Fees", "body": "b", "rules": ["R1", "R2"]}]}')
    monkeypatch.setattr(planner.llm, "chat", chat)
    _, issues = asyncio.run(planner.plan("p", MOLD))
    assert issues[0]["title"] == "Fees"
    assert sorted(r for i in issues[1:] for r in i["rules"]) == sorted(f"R{i}" for i in range(3, 10))
    ev = [e for e in records.read("ledger/events.jsonl") if e["event"] == "planner_degraded"]
    assert ev and ev[0]["rules_added_by_harness"] == sorted(f"R{i}" for i in range(3, 10))


def test_planner_stops_when_policy_values_fail_and_treats_cut_off_as_unusable(monkeypatch):
    import pytest

    async def chat(messages, purpose, **k):     # parses, but was cut off: not trusted
        return _reply('{"params": {"fee": 8}}', "length")
    monkeypatch.setattr(planner.llm, "chat", chat)
    with pytest.raises(planner.llm.LLMError):
        asyncio.run(planner.plan("p", MOLD))
    assert [e["event"] for e in records.read("ledger/events.jsonl")].count("planner_reply_unusable") == 2


def test_expected_read_call_matches_any_call_and_changes_still_need_an_effect():
    async def handle(ctx):
        await ctx.call("helpdesk_get_ticket", {"ticket_id": "T1"})
        return ctx.result("handled", "read only")
    check = {"id": "C1", "rules": ["R1"], "fixtures": {"helpdesk_get_ticket": [{"returns": {"ticket_id": "T1"}}]},
             "steps": [{"delivery": {"kind": "ticket.created", "payload": {"ticket_id": "T1"}},
                        "expect": {"effects": [{"tool": "helpdesk_get_ticket", "args": {"ticket_id": "T1"}}]}}]}
    assert asyncio.run(checkrun.run_check(handle, check, SCHEMAS, {}))["ok"]
    check["steps"][0]["expect"]["effects"].append({"tool": "helpdesk_reply", "args": {"ticket_id": "T1"}})
    assert not asyncio.run(checkrun.run_check(handle, check, SCHEMAS, {}))["ok"]


def test_payload_fields_the_world_does_not_send_are_flagged():
    specs = examiner.payload_specs(MOLD)
    assert specs == {"ticket.created": {"ticket_id"}}          # an empty payload spec means "unknown"
    bad = {"steps": [{"delivery": {"kind": "ticket.created",
                                   "payload": {"ticket_id": "T", "order_number": "O", "amount": 5}}}]}
    probs = examiner.payload_problems(bad, specs)
    assert probs and "amount" in probs[0] and "order_number" in probs[0]
    ok = {"steps": [{"delivery": {"kind": "ticket.created", "payload": {"ticket_id": "T", "event_id": "e"}}},
                    {"delivery": {"kind": "schedule.daily", "payload": {"anything": 1}}}]}
    assert examiner.payload_problems(ok, specs) == []


def _wd(tmp_path, handlers):
    wd = tmp_path / "wd"
    (wd / "app" / "tests").mkdir(parents=True)
    (wd / "app" / "__init__.py").write_text("")
    (wd / "app" / "handlers.py").write_text(handlers)
    (wd / "mold.yaml").write_text("rules: []\n")
    (wd / "world_tools.json").write_text(json.dumps([
        {"name": "helpdesk_get_ticket", "inputSchema": SCHEMAS["helpdesk_get_ticket"],
         "sample_response": {"ticket_id": "T-S", "body": "Order HT-1"}},
        {"name": "helpdesk_reply", "inputSchema": SCHEMAS["helpdesk_reply"], "sample_response": None}]))
    return wd


def test_builder_refuses_huge_files_and_reads_only_the_library(tmp_path):
    wd = _wd(tmp_path, "")
    res = builder.BuildResult("b", wd, False, "")
    out = builder._do(wd, "write_file", {"path": "app/x.py", "content": "x" * (builder.MAX_FILE_CHARS + 1)}, res)
    assert out.startswith("REFUSED") and not (wd / "app" / "x.py").exists()
    assert "class Ctx" in builder._do(wd, "read_file", {"path": "harness/apphost/context.py"}, res)
    for bad in ("harness/apphost/../../.env", "harness/factory/examiner.py", "../.env"):
        assert builder._do(wd, "read_file", {"path": bad}, res).startswith("ERROR")


def test_builder_answers_a_repeated_read_briefly(monkeypatch, tmp_path):
    wd = _wd(tmp_path, "")
    script = [[("list_files", {})], [("list_files", {})], [("finish", {"summary": "done"})]]

    async def chat(msgs, **k):
        calls = script.pop(0)
        return SimpleNamespace(text="", tool_calls=[{"id": f"c{i}", "function": {"name": n, "arguments": json.dumps(a)}}
                                                    for i, (n, a) in enumerate(calls)])
    monkeypatch.setattr(builder.llm, "chat", chat)
    monkeypatch.setattr(builder, "run_tests", lambda wd: (True, "[isolation: test]\nok"))
    res = asyncio.run(builder.build("p", "implement", wd, "b-test"))
    assert res.finished and res.steps == 3
    lines = [json.loads(x) for x in (wd.parent / "b-test.transcript.jsonl").read_text().splitlines()]
    tool_msgs = [x["result_head"] for x in lines if x["tool"] == "list_files"]
    assert "mold.yaml" in tool_msgs[0] and tool_msgs[1].startswith("Unchanged since step 0")


def test_try_delivery_shows_every_call_and_uses_samples(tmp_path):
    wd = _wd(tmp_path, '''from harness.apphost import Ctx


async def handle(ctx: Ctx) -> dict:
    t = await ctx.call("helpdesk_get_ticket", {"ticket_id": ctx.payload["ticket_id"]})
    await ctx.call("helpdesk_reply", {"ticket_id": t["ticket_id"], "body": "Per R9"}, key=f"reply:{t['ticket_id']}")
    return ctx.result("handled", "R9")
''')
    out = json.loads(builder.try_delivery(wd, {"delivery": {"kind": "ticket.created", "payload": {"ticket_id": "T-S"}}}))
    assert out["error"] is None and out["result"]["status"] == "handled"
    assert [c["tool"] for c in out["calls"]] == ["helpdesk_get_ticket", "helpdesk_reply"]
    assert "idempotency_key" not in out["calls"][1]                      # never shown to the agent
    broken = _wd(tmp_path / "b", "def handle(:\n")
    assert "could not be imported" in json.loads(builder.try_delivery(broken, {"delivery": {}}))["error"]


def test_gate_feedback_is_grouped_deduplicated_and_capped():
    results = [{"id": f"C{i}", "ok": False, "rules": ["R9"], "public": ["same finding"] * 3} for i in range(50)]
    results += [{"id": "C-ok", "ok": True, "rules": ["R1"], "public": []},
                {"id": "C-x", "ok": False, "rules": ["R2"], "public": ["y" * 5000] * 4}]
    fb = gate._feedback(results, None)
    assert fb.count("same finding") == 1 and "## R9 (50 failing)" in fb and "1 of 52 checks passed" in fb
    assert fb.index("## R9") < fb.index("## R2") and len(fb) <= gate.FEEDBACK_CHARS + 40


def test_fake_world_serves_the_brief_in_view():
    from fakesim import world
    tok = world._who.set("factory")
    try:
        v = asyncio.run(world.world.call_tool("view", {})).structured_content
    finally:
        world._who.reset(tok)
    assert "ticket.created" in v["brief"] and '"ticket_id"' in v["brief"]
    tools = asyncio.run(world.world.list_tools())   # like the real world: the unit is in the payments tools
    assert any("minor units" in (t.description or "") for t in tools if t.name == "payments_get_order")


def test_planner_never_retries_around_the_kill_switch(monkeypatch):
    import pytest
    calls = []

    async def chat(messages, purpose, **k):
        calls.append(purpose)
        raise planner.llm.BudgetStop("kill switch is on")
    monkeypatch.setattr(planner.llm, "chat", chat)
    with pytest.raises(planner.llm.BudgetStop):
        asyncio.run(planner.plan("p", MOLD))
    assert calls == ["planner.params"]


def test_try_delivery_reports_why_a_crashed_trial_did_not_run(monkeypatch, tmp_path):
    from harness.core import isolation
    monkeypatch.setattr(isolation, "run", lambda *a, **k: isolation.Outcome(-1, "", "subprocess (no isolation)"))
    wd = _wd(tmp_path, "")
    (wd / "world_tools.json").write_text("{broken")       # the trial crashes before writing its result
    out = builder.try_delivery(wd, {"delivery": {}})
    assert out.startswith("the trial did not run") and "JSONDecodeError" in out


def test_examiner_retry_pass_asks_for_fewer_checks():
    assert examiner._how_many({"text": "notes"}, False) == "2 to 4 compact checks"
    assert examiner._how_many({"text": "send a note"}, True) == "exactly 1 short check"
    assert examiner._how_many({"text": "refund above the limit"}, True) == "exactly 2 short checks"


def test_live_world_waits_out_a_short_outage(monkeypatch):
    from harness import world as wmod
    fails = {"n": 0}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def call_tool(self, tool, args):
            fails["n"] += 1
            if fails["n"] <= 7:                         # longer than the fixed 4 retries
                raise wmod.WorldError(tool, "503 Service Unavailable", True)
            return SimpleNamespace(is_error=False, structured_content={"ok": True}, content=[])

    async def no_sleep(s):
        return None
    monkeypatch.setattr(wmod.asyncio, "sleep", no_sleep)
    short = wmod.World("http://x", "t")
    short._schemas = {}
    monkeypatch.setattr(short, "_client", lambda: FakeClient())
    import pytest
    with pytest.raises(wmod.WorldError):                # harness-side default: fixed retries only (as before)
        asyncio.run(short.call("helpdesk_get_ticket", {}))
    assert fails["n"] == 5
    fails["n"] = 0
    clock = {"t": 0.0}
    monkeypatch.setattr(wmod.time, "monotonic", lambda: clock.__setitem__("t", clock["t"] + 3) or clock["t"])
    live = wmod.World("http://x", "t", transient_window_s=150)
    live._schemas = {}
    monkeypatch.setattr(live, "_client", lambda: FakeClient())
    assert asyncio.run(live.call("helpdesk_get_ticket", {})) is not None and fails["n"] == 8


def test_runtime_guard_uses_the_approval_limit_in_force(monkeypatch, tmp_path):
    import importlib

    import yaml
    (tmp_path / "mold").mkdir()
    (tmp_path / "mold" / "mold.yaml").write_text(yaml.safe_dump({
        "guards": {"approval_limit": 250, "money_tools": ["payments_refund"], "amount_arg": "amount"},
        "policy": {"versions": [{"effective_from": None, "params": {}},
                                {"effective_from": "2026-12-14T14:00:00Z", "params": {"approval_limit": 150}}]}}))
    monkeypatch.setenv("APP_DIR", str(tmp_path))
    monkeypatch.setenv("APP_STATE_DIR", str(tmp_path))
    from harness.runtime import agent_app
    app = importlib.reload(agent_app)
    before, after = "2026-12-14T09:00:00Z", "2026-12-14T15:00:00Z"
    assert app.guard("payments_refund", {"amount": 200}, "ticket.created", {}, None, before) is None
    assert "REFUSED" in app.guard("payments_refund", {"amount": 200}, "ticket.created", {}, None, after)
    assert app.guard("payments_refund", {"amount": 150}, "ticket.created", {}, None, after) is None
    assert '"approval_limit": 150' in app.system_prompt(after) and "worksheet" in app.system_prompt(after)


def test_a_bare_tool_error_is_retried_as_temporary(monkeypatch):
    from harness import world as wmod
    n = {"calls": 0}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def call_tool(self, tool, args):
            n["calls"] += 1
            text = "Error executing tool helpdesk_get_ticket" if n["calls"] < 3 else "{}"
            return SimpleNamespace(is_error=n["calls"] < 3, structured_content=None,
                                   content=[SimpleNamespace(text=text)])

    async def no_sleep(s):
        return None
    monkeypatch.setattr(wmod.asyncio, "sleep", no_sleep)
    w = wmod.World("http://x", "t")
    w._schemas = {}
    monkeypatch.setattr(w, "_client", lambda: FakeClient())
    assert asyncio.run(w.call("helpdesk_get_ticket", {"ticket_id": "T"})) == {} and n["calls"] == 3
    assert not wmod._bare("Error executing tool helpdesk_get_ticket: no such ticket", "helpdesk_get_ticket")


def test_fake_world_errors_keep_their_message():
    from fakesim import world
    try:
        asyncio.run(world.world.call_tool("helpdesk_get_ticket", {"ticket_id": "nope"}))
    except Exception as e:
        assert "unauthorized token" in str(e)
    else:
        raise AssertionError("expected an error")


def test_runtime_keys_ignore_wording_within_a_case(monkeypatch, tmp_path):
    import importlib
    (tmp_path / "mold").mkdir()
    (tmp_path / "mold" / "mold.yaml").write_text("rules: []\n")
    monkeypatch.setenv("APP_DIR", str(tmp_path))
    monkeypatch.setenv("APP_STATE_DIR", str(tmp_path))
    from harness.runtime import agent_app
    app = importlib.reload(agent_app)
    scope = "ticket_id:T-E9|ticket.created|"
    a = {"order_number": "HT-1", "line_id": "1", "amount": 43.43, "reason": "R12 kit part refund"}
    b = {**a, "reason": "Refund per R12 and R5 (label fee)"}
    assert app.idem_key("payments_refund", a, scope) == app.idem_key("payments_refund", b, scope)   # no double refund
    assert app.idem_key("payments_refund", a, scope) != app.idem_key("payments_refund", {**a, "amount": 10}, scope)
    assert app.idem_key("helpdesk_reply", {"ticket_id": "T-E9", "body": "Per R12 ..."}, scope) == \
        app.idem_key("helpdesk_reply", {"ticket_id": "T-E9", "body": "Per R7 ..."}, scope)            # one reply
    assert app.idem_key("helpdesk_reply", {"ticket_id": "T-E9", "body": "x y"}, scope) != \
        app.idem_key("helpdesk_reply", {"ticket_id": "T-E9", "body": "x y"}, "ticket_id:T-E9|approval.decided|ap-1")
    assert app.idem_key("teamchat_post", {"text": "one message"}) != app.idem_key("teamchat_post", {"text": "another"})


def test_parse_json_ignores_stray_text_after_the_object():
    from harness.models import llm
    assert llm.parse_json('{"checks": [1]} {"extra": true}') == {"checks": [1]}
    assert llm.parse_json('```json\n{"a": 1}\n```') == {"a": 1}


def _runtime(monkeypatch, tmp_path, mold):
    import importlib

    import yaml
    (tmp_path / "mold").mkdir(exist_ok=True)
    (tmp_path / "mold" / "mold.yaml").write_text(yaml.safe_dump(mold))
    monkeypatch.setenv("APP_DIR", str(tmp_path))
    monkeypatch.setenv("APP_STATE_DIR", str(tmp_path))
    from harness.runtime import agent_app
    return importlib.reload(agent_app)


def test_runtime_sees_what_the_built_app_did_and_refuses_to_repeat_money(monkeypatch, tmp_path):
    from harness.apphost.state import State
    built = State(tmp_path / "app_state.sqlite3")      # the earlier built version's memory
    built.put("effect:p:refund:T-E1:1", {"tool": "payments_refund", "version": "1.0.0", "result": {},
                                          "args": {"order_number": "HT-1001", "line_id": "1", "amount": 172,
                                                   "idempotency_key": "p:refund:T-E1:1"}})
    app = _runtime(monkeypatch, tmp_path, {"guards": {"money_tools": ["payments_refund"], "approval_limit": 250}})
    done = app.built_app_effects("ticket_id:T-E1")
    assert done == [{"tool": "payments_refund", "by": "1.0.0",
                     "args": {"order_number": "HT-1001", "line_id": "1", "amount": 172}}]
    assert app.built_app_effects("ticket_id:T-E2") == []
    again = {"order_number": "HT-1001", "line_id": "1", "amount": 172.0, "reason": "Refund per R1, reworded"}
    assert "already done" in app.repeated_money("payments_refund", again, done)
    assert app.repeated_money("payments_refund", {**again, "line_id": "2"}, done) is None
    assert app.repeated_money("helpdesk_reply", {"ticket_id": "T-E1"}, done) is None   # not money


def test_change_path_reads_what_a_version_runs_from_app_json(tmp_path):
    from harness.factory import orders
    v = tmp_path / "v"
    (v / "app").mkdir(parents=True)
    (v / "app" / "handlers.py").write_text("")                # old built files kept in the repo
    (v / "app.json").write_text(json.dumps(orders.GENERIC_RUNTIME))
    assert not orders._runs_built_app(v)                      # but this version runs the runtime
    (v / "app.json").write_text(json.dumps(orders.APPHOST))
    assert orders._runs_built_app(v)
    (v / "app.json").unlink()
    assert orders._runs_built_app(v)                          # older versions without app.json


def _built_app_live(monkeypatch, tmp_path, name):
    """A product whose live version 1.0.0 is a built app, with a real local repo and records."""
    import uuid

    import yaml

    from harness.core import store
    from harness.factory import orders
    from harness.forge import LocalForge
    pid = f"{name}-{uuid.uuid4().hex[:6]}"
    forge = LocalForge(tmp_path / "repos")
    monkeypatch.setattr(orders, "FORGE", forge)
    repo = f"{pid}-repo"
    forge.ensure_repo(repo)
    live = tmp_path / "live"
    (live / "app").mkdir(parents=True)
    (live / "app" / "handlers.py").write_text("async def handle(ctx):\n    return ctx.result('handled', 'x')\n")
    (live / "mold").mkdir()
    (live / "mold" / "mold.yaml").write_text(yaml.safe_dump({"rules": [{"id": "R10", "text": "limit 250"}],
                                                            "guards": {"approval_limit": 250}, "mold_version": 1}))
    (live / "app.json").write_text(json.dumps(orders.APPHOST))
    store.upsert_product(pid, "Client", "run-1", repo, {"world_url": "http://w", "factory_token": "f",
                                                         "app_token": "a"})
    store.put_version(pid, "1.0.0", port=1, app_dir=str(live), commit_sha="s")
    store.set_live(pid, "1.0.0")
    order = {"order_id": f"chg-{pid}", "run_id": "run-1", "kind": "change", "virtual_now": "2026-12-14T14:00:00Z",
             "request_text": "From now on the approval limit is $150."}
    store.insert_order(order, pid)
    reported = []

    class Factory:
        async def list_tools(self):
            return []

        async def call(self, tool, args):
            reported.append((tool, args))
            return {"ok": True}
    monkeypatch.setattr(orders, "_factory_world", lambda o, p: Factory())

    async def start(order, product_id, version, app_dir):
        return None

    async def switch(product_id, version):
        return "1.0.0"
    monkeypatch.setattr(orders, "_start", start)
    monkeypatch.setattr(orders.deploy, "switch", switch)

    async def write_checks(*a, **k):
        return [], "sha"
    monkeypatch.setattr(orders.examiner, "write_checks", write_checks)
    monkeypatch.setattr(orders.examiner, "load", lambda repo: [])
    return orders, store, pid, order, reported


def test_change_that_cannot_be_planned_goes_live_on_the_runtime(monkeypatch, tmp_path):
    orders, store, pid, order, reported = _built_app_live(monkeypatch, tmp_path, "cp")

    async def plan_change(*a, **k):
        raise RuntimeError("model down")
    monkeypatch.setattr(orders.planner, "plan_change", plan_change)
    asyncio.run(orders._change(order, pid))
    v = store.get_version(pid, "1.1.0")
    assert json.loads((Path(v["app_dir"]) / "app.json").read_text())["kind"] == "generic-runtime"
    assert "150" in (Path(v["app_dir"]) / "mold" / "mold.yaml").read_text()       # the change text is in the mold
    assert reported and reported[0][0] == "report_change_live" and reported[0][1]["version"] == "1.1.0"
    ev = [e for e in records.read("ledger/events.jsonl") if e["event"] == "change_on_runtime_fallback"]
    assert ev and "could not be planned" in ev[0]["reason"]
    rel = records.read("ledger/releases.jsonl")[-1]
    assert "not gated: generic runtime fallback" in rel["notes"]


def test_change_blocked_by_the_gate_goes_live_on_the_runtime(monkeypatch, tmp_path):
    orders, store, pid, order, reported = _built_app_live(monkeypatch, tmp_path, "cg")

    async def plan_change(product_id, mold, text, effective):
        return {"kind": "logic", "params": {"approval_limit": 150}, "new_params": {}, "rules_changed": ["R10"],
                "issue": {"title": "Lower the limit", "body": "limit 150"}, "effective_from": effective}

    async def build_and_gate(*a, **k):
        return None, {"gate": "3/9", "build_id": "b-x"}
    monkeypatch.setattr(orders.planner, "plan_change", plan_change)
    monkeypatch.setattr(orders, "_build_and_gate", build_and_gate)
    asyncio.run(orders._change(order, pid))
    v = store.get_version(pid, "1.1.0")
    assert json.loads((Path(v["app_dir"]) / "app.json").read_text())["kind"] == "generic-runtime"
    assert reported[0][0] == "report_change_live"
    ev = [e for e in records.read("ledger/events.jsonl") if e["event"] == "change_on_runtime_fallback"]
    assert ev and "3/9" in ev[0]["reason"]
    monkeypatch.setattr(orders, "ON_GATE_FAIL", "keep")            # the old behaviour is still available
    order2 = {**order, "order_id": order["order_id"] + "-2"}
    store.set_live(pid, "1.0.0")
    store.insert_order(order2, pid)
    import pytest
    with pytest.raises(RuntimeError, match="old version stays live"):
        asyncio.run(orders._change(order2, pid))


def test_built_app_matching_is_exact_and_approvals_carry_over(monkeypatch, tmp_path):
    from harness.apphost.state import State
    built = State(tmp_path / "app_state.sqlite3")
    built.put("effect:p:refund:T-10:1", {"tool": "payments_refund", "version": "1.0.0", "result": {},
                                          "args": {"order_number": "HT-10", "line_id": "1", "amount": 50,
                                                   "idempotency_key": "p:refund:T-10:1"}})
    built.put("approval:ap-1", {"amount": 300.0, "context": {"ticket_id": "T-12"}, "key": "refund:T-12:1"})
    app = _runtime(monkeypatch, tmp_path, {"guards": {"money_tools": ["payments_refund"], "approval_limit": 250}})
    assert app.built_app_effects("ticket_id:T-1") == []                  # T-1 never matches T-10
    assert len(app.built_app_effects("ticket_id:T-10")) == 1
    assert app._find_approval_ctx({"approval_id": "ap-10"}) is None      # ap-1 never matches ap-10
    ctx = app._find_approval_ctx({"approval_id": "ap-1", "decision": "approved"})
    assert ctx["amount"] == 300.0 and ctx["payload"] == {"ticket_id": "T-12"}
    approved = {"approval_id": "ap-1", "decision": "approved"}
    assert app.guard("payments_refund", {"amount": 300}, "approval.decided", approved, ctx) is None
    assert "more than the approved" in app.guard("payments_refund", {"amount": 400}, "approval.decided",
                                                 approved, ctx)
    assert "cannot be matched" in app.guard("payments_refund", {"amount": 400}, "approval.decided",
                                            {"approval_id": "ap-x", "decision": "approved"}, None)


def test_repeat_guard_compares_shared_ids_and_refuses_when_memory_is_unreadable(monkeypatch, tmp_path):
    app = _runtime(monkeypatch, tmp_path, {"guards": {"money_tools": ["payments_refund"]}})
    done = [{"tool": "payments_refund", "by": "1.0.0",
             "args": {"order_number": "HT-1", "line_id": "1", "amount": 172, "reason_code": "damaged"}}]
    assert app.repeated_money("payments_refund", {"order_number": "HT-1", "line_id": "1", "amount": 180}, done)
    assert app.repeated_money("payments_refund", {"order_number": "HT-1", "line_id": "2", "amount": 5}, done) is None
    assert "cannot be read" in app.repeated_money("payments_refund", {"order_number": "HT-1"}, app.UNREADABLE)
    (tmp_path / "app_state.sqlite3").write_text("not a database")
    assert app.built_app_effects("ticket_id:T-1") is app.UNREADABLE


def test_a_crashed_gate_on_a_values_change_still_ships_the_change(monkeypatch, tmp_path):
    orders, _store, pid, order, reported = _built_app_live(monkeypatch, tmp_path, "cv")

    async def plan_change(product_id, mold, text, effective):
        return {"kind": "params", "params": {"approval_limit": 150}, "new_params": {}, "rules_changed": ["R10"],
                "issue": {"title": "Lower the limit", "body": "limit 150"}, "effective_from": effective}

    def boom(*a, **k):
        raise OSError("checks file missing")
    monkeypatch.setattr(orders.planner, "plan_change", plan_change)
    monkeypatch.setattr(orders.gate, "run", boom)
    asyncio.run(orders._change(order, pid))
    assert reported[0][0] == "report_change_live"
    events = [e["event"] for e in records.read("ledger/events.jsonl")]
    assert "change_gate_failed" in events and "change_on_runtime_fallback" in events
    for bad in ("null", "[]", "{"):
        (tmp_path / "live" / "app.json").write_text(bad)
        assert orders._runs_built_app(tmp_path / "live")              # malformed app.json: judged by files


def test_a_slow_change_ships_the_live_code_with_new_values_at_the_time_cap(monkeypatch, tmp_path):
    """A friend's real Halden run: the change took 27 min and missed the run. At the cap, the live built code goes
    out with the change's new policy values (built app kept, not the generic runtime)."""
    orders, store, pid, order, reported = _built_app_live(monkeypatch, tmp_path, "ct")

    async def plan_change(product_id, mold, text, effective):
        return {"kind": "logic", "params": {"approval_limit": 150}, "new_params": {}, "rules_changed": ["R10"],
                "issue": {"title": "Lower the limit", "body": "limit 150"}, "effective_from": effective}

    async def slow_build(*a, **k):
        await asyncio.sleep(30)
        return None, {}
    monkeypatch.setattr(orders.planner, "plan_change", plan_change)
    monkeypatch.setattr(orders, "_build_and_gate", slow_build)
    monkeypatch.setattr(orders, "CHANGE_CAP_S", 0.5)
    asyncio.run(orders._change(order, pid))
    v = store.get_version(pid, "1.1.0")
    assert json.loads((Path(v["app_dir"]) / "app.json").read_text())["kind"] == orders.APPHOST["kind"]
    assert "150" in (Path(v["app_dir"]) / "mold" / "mold.yaml").read_text()
    assert reported[0][0] == "report_change_live"
    assert [e for e in records.read("ledger/events.jsonl") if e["event"] == "change_time_cap"]
