"""17 Dec: 112 of 120 build steps were the same empty trial. Empty trials are named, repeats are not run."""
import asyncio
import json
from types import SimpleNamespace

from harness.core import config
from harness.factory import builder
from harness.models import llm

GOOD = {"kind": "ticket.created", "virtual_now": "2026-12-14T14:00:00Z", "payload_json": '{"ticket_id": "T-1"}',
        "fixtures_json": "", "reader_returns_json": '{"defect": true}'}


def test_trial_spec_parses_json_text_and_names_what_is_missing():
    spec = builder.trial_spec(GOOD)
    assert spec["delivery"]["payload"] == {"ticket_id": "T-1"} and spec["reader_returns"] == {"defect": True}
    assert spec["fixtures"] == {}
    for bad in ({}, {"delivery": {}}, {**GOOD, "payload_json": "{}"}, {**GOOD, "fixtures_json": "{oops"},
                {**GOOD, "payload_json": "[1]"}):
        assert builder.trial_spec(bad).startswith("NOT RUN")


def _build(monkeypatch, tmp_path, script):
    monkeypatch.setattr(config, "DATA", tmp_path)
    ran, steps = [], iter(script)
    monkeypatch.setattr(builder, "try_delivery", lambda wd, spec: ran.append(spec) or "result")
    monkeypatch.setattr(builder, "run_tests", lambda wd: (True, "ok"))

    async def chat(messages, **k):
        name, args = next(steps)
        return SimpleNamespace(text="", tool_calls=[{"id": "c", "type": "function", "function": {
            "name": name, "arguments": json.dumps(args)}}])
    monkeypatch.setattr(llm, "chat", chat)
    bid, wd = builder.prepare("p", {"rules": []}, [], {}, [], None, None)
    return asyncio.run(builder.build("p", "implement", wd, bid)), ran


def test_the_same_trial_on_unchanged_code_stops_the_round(monkeypatch, tmp_path):
    res, ran = _build(monkeypatch, tmp_path, [("try_delivery", GOOD)] * 60)
    assert len(ran) == 1 and res.steps == 1 + builder.MAX_IDLE and "repeated" in res.summary


def test_the_same_trial_runs_again_after_a_change(monkeypatch, tmp_path):
    write = ("write_file", {"path": "app/handlers.py", "content": "from harness.apphost import Ctx\n\n\nasync def handle(ctx: Ctx) -> dict:\n    return ctx.result(\"handled\", \"ok\")\n"})
    res, ran = _build(monkeypatch, tmp_path, [("try_delivery", GOOD), write, ("try_delivery", GOOD),
                                              ("finish", {"summary": "done"})])
    assert len(ran) == 2 and res.finished
