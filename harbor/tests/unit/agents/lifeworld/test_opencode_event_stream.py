"""A native SSE stream may remain silent for longer than its handshake budget."""

import http.client
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import threading
import time
from types import SimpleNamespace

import pytest

from harbor_cua import opencode_http_client as module


def test_idle_stream_consumes_keepalives_and_close_unblocks_reader(monkeypatch):
    accepted = threading.Event()
    release = threading.Event()
    sent = threading.Event()
    messages = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_):
            pass

        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            for _ in range(100):
                self.wfile.write(
                    b'data: {"type":"server.heartbeat","properties":{}}\n\n'
                )
            self.wfile.flush()
            accepted.set()
            release.wait(3)
            self.wfile.write(b'data: {"type":"session.idle"}\n\n')
            self.wfile.flush()
            sent.wait(3)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads = True
    server_thread = threading.Thread(target=server.serve_forever, daemon=True)
    server_thread.start()
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "fixture")
    client = module.Client()
    connection_type = http.client.HTTPConnection
    monkeypatch.setattr(
        module.http.client,
        "HTTPConnection",
        lambda *_a, **_kw: connection_type(
            "127.0.0.1", server.server_port, timeout=0.1
        ),
    )
    monkeypatch.setattr(module, "emit", messages.append)
    worker = threading.Thread(target=client.stream, daemon=True)
    worker.start()
    try:
        assert accepted.wait(2)
        time.sleep(0.2)
        assert worker.is_alive() and not messages
        release.set()
        deadline = time.monotonic() + 2
        while not messages and time.monotonic() < deadline:
            time.sleep(0.01)
        assert messages == [{"method": "event", "params": {"type": "session.idle"}}]
        client.close()
        worker.join(2)
        assert not worker.is_alive()
        assert not any(m["method"] == "transport/error" for m in messages)
    finally:
        release.set()
        sent.set()
        client.close()
        server.shutdown()
        server.server_close()


class _Output(io.StringIO):
    def __init__(self):
        super().__init__()
        self.flushes = 0

    def flush(self):
        self.flushes += 1


def _stream_output(monkeypatch, frames, *, status=200):
    class Response:
        def __init__(self):
            self.status = status

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def __iter__(self):
            return iter(frames)

    response = Response()
    connection = SimpleNamespace(
        request=lambda *args, **kwargs: None,
        sock=SimpleNamespace(settimeout=lambda value: None),
        getresponse=lambda: response,
    )
    monkeypatch.setenv("OPENCODE_SERVER_PASSWORD", "fixture")
    client = module.Client()
    monkeypatch.setattr(
        module.http.client, "HTTPConnection", lambda *a, **kw: connection
    )
    output = _Output()
    monkeypatch.setattr(module, "_OUTPUT", output)
    client.stream()
    return [json.loads(line) for line in output.getvalue().splitlines()], output.flushes


def _data(value):
    return b"data: " + json.dumps(value).encode() + b"\n\n"


def test_keepalive_storm_emits_no_frames_and_eof_still_reports_failure(monkeypatch):
    # Exercise the actual stdout writer: a downstream session filter cannot
    # prevent output acquisition/ACK costs once any such frame has been emitted.
    messages, flushes = _stream_output(
        monkeypatch,
        [_data({"type": "server.heartbeat", "properties": {}})] * 1000,
    )
    assert messages == [
        {
            "method": "transport/error",
            "params": {"message": "OpenCode native event stream ended"},
        }
    ]
    assert flushes == 1


def test_business_and_unknown_events_pass_unchanged_in_order(monkeypatch):
    events = [
        {"type": "server.connected", "properties": {}},
        {"type": "session.status", "properties": {"status": {"type": "busy"}}},
        {"type": "session.idle", "properties": {"sessionID": "ses_main"}},
        {"type": "message.updated", "properties": {"info": {"role": "user"}}},
        {
            "type": "message.part.updated",
            "properties": {"part": {"type": "tool", "state": {"status": "completed"}}},
        },
        {"type": "question.asked", "properties": {"id": "question_1"}},
        {"type": "new.event", "properties": {"text": "server.heartbeat"}},
        {"type": "server.heartbeat.changed", "properties": {}},
    ]
    frames = [b": SSE keepalive comment\n\n"]
    for event in events:
        frames.extend([_data({"type": "server.heartbeat"}), _data(event)])
    messages, flushes = _stream_output(monkeypatch, frames)
    assert messages[:-1] == [{"method": "event", "params": event} for event in events]
    assert messages[-1]["method"] == "transport/error"
    assert flushes == len(events) + 1


@pytest.mark.parametrize(
    ("frames", "status", "error"),
    [
        ([], 503, "OpenCode event subscription was rejected"),
        ([b"data: not-json\n\n"], 200, "Expecting value"),
    ],
)
def test_stream_errors_are_not_swallowed(monkeypatch, frames, status, error):
    messages, flushes = _stream_output(monkeypatch, frames, status=status)
    assert len(messages) == flushes == 1
    assert messages[0]["method"] == "transport/error"
    assert error in messages[0]["params"]["message"]
