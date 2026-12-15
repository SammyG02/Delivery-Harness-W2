"""The fixes after rehearsal 3: planner fallback, read calls in checks, payload checks, builder guards,
try_delivery, compact gate feedback, and the fake world's brief. No model is called."""
import asyncio
import json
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


def test_fake_world_serves_a_brief_resource():
    from fakesim import world
    res = asyncio.run(world.world.list_resources())
    assert any(str(r.uri) == "simhours://brief" for r in res)
    text = str(asyncio.run(world.world.read_resource("simhours://brief")))
    assert "ticket.created" in text and '"ticket_id"' in text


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
