"""19 Dec: a Sim Hours call that fails must leave its real reason in the records. The contract check run
01a28d76 lost all 4 tickets because the app's connection to the world was refused, and Larkspur try 1
(01a28a80) hung for 1 h 45 min, but every record said only "ExceptionGroup: unhandled errors in a TaskGroup":
the HTTP status and the server's text were thrown away, so we could not show the tutors what Sim Hours said."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from harness.world import World, WorldError, describe_error


class _Refuses(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802
        self.rfile.read(int(self.headers.get("Content-Length") or 0))
        body = b"upstream gateway down"
        self.send_response(503)
        self.send_header("Content-Type", "text/plain")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        self.send_response(405)
        self.end_headers()

    do_DELETE = do_GET

    def log_message(self, *a):
        pass


@pytest.fixture
def refusing_world():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), _Refuses)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}/api/mcp"
    srv.shutdown()


def _rows(path):
    return [json.loads(line) for line in open(path)]


def test_list_tools_failure_records_http_status_and_server_text(refusing_world, tmp_path):
    log = tmp_path / "world-calls.jsonl"
    w = World(refusing_world, "secret-token", label="app:test", log_path=str(log))
    with pytest.raises(Exception):
        asyncio.run(w.list_tools())
    text = log.read_text()
    assert "503" in text and "upstream gateway down" in text
    assert "secret-token" not in text


def test_call_error_names_the_status_not_just_exception_group(refusing_world, tmp_path):
    log = tmp_path / "world-calls.jsonl"
    w = World(refusing_world, "secret-token", label="factory:test", log_path=str(log))
    w._schemas = {}
    with pytest.raises(WorldError) as e:
        asyncio.run(w.call("view", retries=0))
    assert "503" in e.value.message and "upstream gateway down" in e.value.message
    assert e.value.transient
    calls = [r for r in _rows(log) if r.get("tool") == "view"]
    assert calls and "503" in calls[-1]["error"]
    assert "secret-token" not in log.read_text()


def test_describe_error_opens_nested_exception_groups():
    inner = TimeoutError("initialize timed out after 60 s")
    err = ExceptionGroup("unhandled errors in a TaskGroup", [ExceptionGroup("unhandled errors in a TaskGroup", [inner])])
    d = describe_error(err)
    assert "TimeoutError" in d and "initialize timed out after 60 s" in d
    assert describe_error(ValueError("plain")) == "ValueError: plain"
