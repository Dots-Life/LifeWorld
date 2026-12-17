"""A long mutation survives idle HTTP timeouts and executes exactly once."""

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.request import Request, urlopen

import pytest

from lifeworld.server import long_response


@pytest.mark.parametrize("fails", [False, True])
def test_long_json_response_survives_idle_timeout_without_repeating(monkeypatch, fails):
    monkeypatch.setattr(long_response, "HEARTBEAT_SECONDS", 0.01)
    calls = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        disable_nagle_algorithm = True

        def log_message(self, *args):
            pass

        def do_POST(self):
            def operation():
                calls.append(1)
                time.sleep(0.25)
                if fails:
                    raise RuntimeError("owned settlement failure")
                return {
                    "relative_ns": 86400_000_000_000,
                    "world_time": "2026-09-02T08:00:00+08:00",
                }

            long_response.stream_json_response(self, operation)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    try:
        request = Request(f"http://127.0.0.1:{server.server_port}/native-time/settle", data=b"{}")
        with urlopen(request, timeout=0.1) as response:
            assert response.headers["X-Accel-Buffering"] == "no"
            assert response.headers["Transfer-Encoding"] == "chunked"
            result = json.load(response)
        assert calls == [1]
        if fails:
            assert result == {
                "error": "owned settlement failure",
                "code": "world_operation_failed",
            }
        else:
            assert result["relative_ns"] == 86400_000_000_000
    finally:
        server.shutdown()
        server.server_close()
        worker.join()
