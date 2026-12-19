"""19 Dec, from a friend's graded Larkspur run (01a28d57, score 66):
1. During a Sim Hours 502 window their change interview got 5 answers instead of several rounds. Ours gave a question
   about 15 s of retries, then logged it unanswered: it counted against the person's cap and was never asked again.
2. Larkspur's team chat takes channel names without '#' ("accounts", "office-orders"); "#accounts" fails with
   channel_unknown. People write "#accounts", so an app posting what they said would fail."""
import asyncio

import pytest

from harness.factory import discovery
from harness.world import World, WorldError


class FlakyWorld:
    """ask_person fails with a transient error `fails` times, then answers."""

    def __init__(self, fails: int, transient: bool = True):
        self.fails, self.transient, self.calls = fails, transient, 0

    async def call(self, tool, args=None, **kw):
        self.calls += 1
        if self.calls <= self.fails:
            raise WorldError(tool, "HTTP 502 Bad Gateway", self.transient)
        return {"persona_id": args["persona_id"], "reply": "Skips close at the packing cutoff."}


@pytest.fixture
def conv(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(discovery, "ASK_RETRY_WAIT_S", 0.01)
    return lambda world: discovery.Conversation(world, "lark-test", "order-1")


def test_a_question_lost_to_a_502_window_is_asked_again(conv):
    c = conv(FlakyWorld(fails=3))
    answer = asyncio.run(c.ask("sam", "When do skips close?", 1))
    assert answer == "Skips close at the packing cutoff."
    assert len(c.log) == 1 and c.log[0]["error"] is None


def test_a_real_refusal_is_not_retried(conv):
    w = FlakyWorld(fails=5, transient=False)
    c = conv(w)
    assert asyncio.run(c.ask("sam", "When do skips close?", 1)) == ""
    assert w.calls == 1 and c.log[0]["error"]


def test_a_question_that_failed_does_not_block_asking_it_again(conv, monkeypatch):
    monkeypatch.setattr(discovery, "ASK_RETRY_S", 0.0)       # give up at once: the outage outlasted the retries
    c = conv(FlakyWorld(fails=99))
    asyncio.run(c.ask("sam", "When do skips close?", 1))
    assert c.log[0]["error"]
    again = discovery.accept([{"persona_id": "sam", "question": "When do skips close?"}], c, {"sam"}, 5, 1)
    assert again == [{"persona_id": "sam", "question": "When do skips close?"}]


class ChannelWorld(World):
    def __init__(self):
        super().__init__("http://unused", "t")
        self.sent = []

    async def _call(self, tool, args=None, *, retries=4, context=None):
        self.sent.append(dict(args or {}))
        if str((args or {}).get("channel", "")).startswith("#"):
            raise WorldError(tool, "teamchat_post: channel_unknown", False)
        return {"ok": True}


def test_a_channel_written_with_a_hash_is_retried_without_it():
    w = ChannelWorld()
    assert asyncio.run(w.call("teamchat_post", {"channel": "#accounts", "text": "hi", "idempotency_key": "k1"})) == {"ok": True}
    assert [a["channel"] for a in w.sent] == ["#accounts", "accounts"]
    assert w.sent[1]["idempotency_key"] == "k1"


def test_other_errors_and_plain_channels_are_left_alone():
    w = ChannelWorld()
    assert asyncio.run(w.call("teamchat_post", {"channel": "accounts", "text": "hi"})) == {"ok": True}
    assert len(w.sent) == 1

    class Refuses(ChannelWorld):
        async def _call(self, tool, args=None, **kw):
            self.sent.append(dict(args or {}))
            raise WorldError(tool, "teamchat_post: text_too_long", False)

    r = Refuses()
    with pytest.raises(WorldError):
        asyncio.run(r.call("teamchat_post", {"channel": "#accounts", "text": "x"}))
    assert len(r.sent) == 1
