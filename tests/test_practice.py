"""Practice cases: the builder sees a few solved cases; the gate never counts them, and no hidden check leaks."""
import json

from harness.core import config
from harness.factory import builder, examiner


def c(cid, rule, **k):
    return {"id": cid, "rules": [rule], "steps": [{"delivery": {"kind": "ticket.created"}, "expect": {}}], "fixtures": {}, "working": "w", **k}


def test_one_practice_case_per_rule_that_keeps_a_hidden_check():
    checks = [c("a1", "R1"), c("a2", "R1"), c("b1", "R2"), c("d1", "R3", set_aside=["x"]), c("d2", "R3")]
    examiner.mark_practice(checks)
    assert [x["id"] for x in checks if x.get("practice")] == ["a1"]      # R2 and R3 have one usable check: hidden
    checks += [c("e1", "R5"), c("e2", "R5")]
    examiner.mark_practice(checks)                                       # after a change: nothing hidden is opened
    assert [x["id"] for x in checks if x.get("practice")] == ["a1"]
    shown = examiner.practice(checks)
    assert len(shown) == 1 and "id" not in shown[0] and shown[0]["case"] == 1
    checks[0]["superseded_by"] = "change-1"
    assert examiner.practice(checks) == []


def test_the_builder_gets_the_practice_cases_and_the_gate_skips_them(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA", tmp_path)
    _, wd = builder.prepare("p", {"rules": []}, [], {}, [], None, None, practice=[{"title": "open case"}])
    assert "open case" in builder.first_message(wd)[0]
    _, wd = builder.prepare("p", {"rules": []}, [], {}, [], None, None)
    assert not (wd / "PRACTICE.json").exists()

    import subprocess
    import sys
    stage = tmp_path / "stage"
    (stage / "app").mkdir(parents=True)
    (stage / "mold").mkdir()
    (stage / "app" / "__init__.py").write_text("")
    (stage / "app" / "handlers.py").write_text(builder.STUB)
    (stage / "mold" / "mold.yaml").write_text("rules: []")
    (tmp_path / "checks.json").write_text(json.dumps([c("open", "R1", practice=True), c("hidden", "R1")]))
    (tmp_path / "tools.json").write_text("[]")
    subprocess.run([sys.executable, "-m", "harness.factory.checkrun", str(stage), str(tmp_path / "checks.json"),
                    str(tmp_path / "tools.json"), str(tmp_path / "out.json")], cwd=config.ROOT, check=True)
    out = json.loads((tmp_path / "out.json").read_text())
    assert [r["id"] for r in out["results"]] == ["hidden"] and out["complete"]


TOOLS = [{"name": "get_order", "inputSchema": {"properties": {"order_id": {}}}},
         {"name": "pay_refund", "inputSchema": {"properties": {"amount": {}, "idempotency_key": {}}}},
         {"name": "send_reply", "inputSchema": {"properties": {"text": {}, "idempotency_key": {}}}}]
CASE = {"case": 1, "title": "jacket", "working": "18000 - 800", "rules": ["R1"],
        "fixtures": {"get_order": [{"returns": {"order": {"paid": 18000}}}]},
        "steps": [{"delivery": {"kind": "ticket.created", "payload": {"order_id": "O"}}, "expect": {"effects": [
            {"tool": "pay_refund", "args": {"amount": 17200}}, {"tool": "send_reply", "args": {"text": "R1"}}]}}]}
APP = '''async def handle(ctx):
    facts = await ctx.read("text", {{}})
    order = await ctx.call("get_order", {{"order_id": "O"}})
    if facts["unused"]:
        await ctx.call("pay_refund", {{"amount": order["order"]["paid"] - {fee}}}, key="refund:O")
        await ctx.call("send_reply", {{"text": "{reply}"}}, key="reply:O")
    return ctx.result("handled", "ok")
'''


def test_try_practice_judges_like_the_gate(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA", tmp_path)
    good = "We refunded $172.00 to your card under R1, after the $8 label."

    def trial(fee, reply, **args):
        _, wd = builder.prepare("p", {"rules": []}, TOOLS, {}, [], None, None, practice=[CASE])
        (wd / "app" / "handlers.py").write_text(APP.format(fee=fee, reply=reply))
        out = builder._do(wd, "try_practice", {"case": 1, "reader_returns_json": '{"unused": true}', **args}, None)
        return json.loads(out) if out.startswith("{") else out
    assert trial(800, good)["passed"] is True
    wrong = trial(0, good)
    assert wrong["passed"] is False and "17200" in wrong["problems"][0] and wrong["working"] == "18000 - 800"
    assert "tells the customer nothing" in trial(800, "R1 Support")["problems"][0]
    assert "no practice case 7" in trial(800, good, case=7)["error"]
    assert trial(800, good, reader_returns_json="{oops").startswith("NOT RUN")
