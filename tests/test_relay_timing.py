"""19 Dec: a change order took 23.6 s to acknowledge and expired (contract check 01a28dec), and two orders that
morning took 14.7 s and 9 s. Our records could not say whether the harness or the reply trip was slow. Each
reply now records both: handle_s (the harness) and reply_s (the trip back through the relay)."""
import asyncio

from harness import relay


class SlowReply:
    async def call(self, tool, args, **_):
        if tool == "endpoint_reply":
            await asyncio.sleep(0.3)
            return {"status": "accepted"}
        return {}


def test_each_reply_records_handling_and_reply_time(monkeypatch):
    rows = []
    monkeypatch.setattr(relay.records, "append", lambda path, row: rows.append((path, row)))
    r = relay.Relay("k", url="http://unused")
    r.world = SlowReply()
    relay._replied.clear()
    asyncio.run(r._one({"message_id": "m-t", "kind": "health"}))
    reply = [row for path, row in rows if path.endswith("relay-replies.jsonl")][-1]
    assert reply["handle_s"] < 0.3 <= reply["reply_s"] < 2
