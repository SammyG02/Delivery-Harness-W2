import asyncio
import json
import re
from types import SimpleNamespace

from harness.core import config
from harness.factory import examiner
from harness.factory.checkrun import _matches, _num_eq
from harness.models import llm


def test_format_problems_catch_ticket_status_and_strip_keys():
    good = {"steps": [{"expect": {"delivery_status": ["handled"],
                                  "effects": [{"tool": "x", "args": {"a": 1, "idempotency_key": "K"}}]}}]}
    assert examiner.format_problems(good) == []
    assert "idempotency_key" not in good["steps"][0]["expect"]["effects"][0]["args"]
    legacy = {"steps": [{"expect": {"status": ["solved"]}}]}        # the mistake rehearsal #2 showed
    probs = examiner.format_problems(legacy)
    assert probs and "delivery_status" in legacy["steps"][0]["expect"]


def test_matching_numbers_ids_and_text_fragments():
    assert _num_eq(172, "172.00") and not _num_eq(172, 172.01)
    assert _num_eq("ORD-1", "ord-1") and not _num_eq("ORD-10", "ORD-1")          # ids: exact
    assert _num_eq("Per R9, please send your order number. Halden Trail Support", "R9")   # text: fragment
    assert not _num_eq("Per R9, please send it.", "Per R5 the label is free")
    eff = {"tool": "helpdesk_reply", "args": {"ticket_id": "T1", "body": "Refund of $172.00 under R1, R5."}}
    assert _matches(eff, {"tool": "helpdesk_reply", "args": {"ticket_id": "T1", "body": "R1", "idempotency_key": "Z"}})


def test_examiner_parallel_retry_set_aside_and_untestable(monkeypatch, tmp_path):
    monkeypatch.setattr(config, "DATA", tmp_path)
    monkeypatch.setattr(examiner, "CHECKS_FORGE", examiner.LocalForge(tmp_path / "checks"))
    calls = []

    async def chat(messages, purpose, **k):
        assert purpose == "examiner.checks"   # no tools that change anything: nothing to review
        rid = re.search(r'"id": "(R\d+)"', messages[-1]["content"]).group(1)
        calls.append(rid)
        if rid == "R2":   # always the wrong kind of status: rejected, retried, then set aside
            chk = {"id": f"C-{rid}", "rules": [rid], "steps": [{"delivery": {}, "expect": {"status": ["solved"]}}]}
        else:
            chk = {"id": f"C-{rid}", "rules": [rid], "steps": [{"delivery": {}, "expect": {"delivery_status": ["handled"]}}]}
        await asyncio.sleep(0.01)
        return SimpleNamespace(text=json.dumps({"checks": [chk]}))
    monkeypatch.setattr(llm, "chat", chat)
    mold = {"mold_version": 1,
            "rules": [{"id": "R1", "text": "refund within 30 days"}, {"id": "R2", "text": "close tickets"},
                      {"id": "R3", "text": "weekly metrics report"}, {"id": "R4", "text": "approval above $250"}],
            "untestable_rules": [{"id": "R3", "reason": "weekly report"}, {"id": "R4", "reason": "wrongly listed"}]}
    checks, sha = asyncio.run(examiner.write_checks("p", "repo", mold, "", [], {}))
    ids = [c["id"] for c in checks]
    assert "R3" not in calls                                  # untestable, no money words: skipped
    assert calls.count("R4") == 1                             # money rule: never skipped
    assert calls.count("R2") == 2                             # rejected once, retried once
    assert ids == ["C-R1", "C-R4", "C-R2"]                    # deterministic: first pass in rule order, then retry
    assert checks[-1].get("set_aside")                        # still wrong after the retry: set aside
    cov = (tmp_path / "checks" / "repo-checks" / "COVERAGE.md").read_text()
    assert "C-R2" in cov and "weekly report" in cov
