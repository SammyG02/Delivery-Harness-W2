from harness.core.webhook_ids import WebhookIds


def test_repeat_is_replayed_not_rerun(tmp_path):
    w = WebhookIds(tmp_path / "ids.sqlite3")
    assert w.begin("msg_1", b"body") == "new"
    assert w.begin("msg_1", b"body") == "running"
    w.finish("msg_1", 200, [(b"content-type", b"application/json")], b'{"r":1}')
    assert w.begin("msg_1", b"body") == "done"
    assert w.stored("msg_1") == (200, [(b"content-type", b"application/json")], b'{"r":1}')


def test_same_id_different_body_is_tampering(tmp_path):
    w = WebhookIds(tmp_path / "ids.sqlite3")
    w.begin("msg_1", b"body")
    assert w.begin("msg_1", b"other body") == "different_body"


def test_crashed_first_call_can_be_retried(tmp_path):
    w = WebhookIds(tmp_path / "ids.sqlite3")
    w.begin("msg_1", b"body")
    w.abandon("msg_1")
    assert w.begin("msg_1", b"body") == "new"


def test_waiter_stops_when_first_attempt_is_released(tmp_path):
    import asyncio
    import time
    w = WebhookIds(tmp_path / "ids.sqlite3")
    w.begin("msg_1", b"body")
    w.abandon("msg_1")
    t0 = time.monotonic()
    assert asyncio.run(w.wait_stored("msg_1", timeout_s=10)) is None
    assert time.monotonic() - t0 < 2
