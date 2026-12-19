"""19 Dec, Larkspur try 2: after Sim Hours said run_ended, the app paused the token for 120 s and then the
waiting tickets called again (233 calls in 7 minutes after the run closed). Sim Hours asked everyone to stop all
calls once a run ends. Also: errors were trimmed at 500 characters, which cut off the grade Sim Hours sends
with run_ended."""
import asyncio
import json
from types import SimpleNamespace

import pytest

from harness import world as W
from harness.world import World, WorldError


class Ended:
    def __init__(self, box):
        self.box = box

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def call_tool(self, tool, args):
        self.box["n"] += 1
        axes = [{"axis": f"axis_{i}", "detail": "x" * 80, "score_bp": 5000} for i in range(10)]
        text = json.dumps({"data": None, "error": {"code": "run_ended", "message": "the run has ended"},
                           "grade": {"axes": axes}})
        return SimpleNamespace(is_error=True, content=[SimpleNamespace(text=text)], structured_content={"result": None})


def test_run_ended_stops_the_token_for_good(monkeypatch, tmp_path):
    box = {"n": 0}
    clock = {"t": 1000.0}
    monkeypatch.setattr(W.time, "monotonic", lambda: clock["t"])
    w = World("http://unused", "t", label="app:test", log_path=str(tmp_path / "w.jsonl"))
    w._schemas = {}
    w._client = lambda: Ended(box)
    with pytest.raises(WorldError):
        asyncio.run(w.call("helpdesk_get_ticket", {"ticket_id": "X"}, retries=0))
    clock["t"] += 3600     # an hour later: still never called again
    with pytest.raises(WorldError):
        asyncio.run(w.call("helpdesk_get_ticket", {"ticket_id": "X"}, retries=0))
    assert box["n"] == 1


def test_the_grade_sent_with_run_ended_is_kept_whole(tmp_path):
    box = {"n": 0}
    log = tmp_path / "w.jsonl"
    w = World("http://unused", "t", label="app:test", log_path=str(log))
    w._schemas = {}
    w._client = lambda: Ended(box)
    with pytest.raises(WorldError):
        asyncio.run(w.call("helpdesk_get_ticket", {"ticket_id": "X"}, retries=0))
    assert "axis_9" in log.read_text()
