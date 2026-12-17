"""Explicit local Anthropic-wire fixture for native CLI integration tests only."""

import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import threading


class FixtureModel:
    def __init__(self, responses):
        self.calls = []
        self.request_bytes = []
        self.errors = []
        fixture = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_):
                pass

            def do_POST(self):
                wire = self.rfile.read(int(self.headers["Content-Length"]))
                request = json.loads(wire)
                if self.path.startswith("/v1/messages/count_tokens"):
                    body = b'{"input_tokens":100}'
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                index = len(fixture.calls)
                fixture.calls.append(request)
                fixture.request_bytes.append(len(wire))
                try:
                    reason, block = (
                        responses(index, request)
                        if callable(responses)
                        else responses[index]
                    )
                except Exception as error:
                    fixture.errors.append(str(error))
                    self.send_error(400, "explicit fixture rejected the model request")
                    return
                if reason == "http_error":
                    body = json.dumps(block["body"]).encode()
                    self.send_response(block["status"])
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.send_header("Connection", "close")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                message = {
                    "id": f"fixture-message-{index}",
                    "type": "message",
                    "role": "assistant",
                    "model": request["model"],
                    "content": [],
                    "stop_reason": None,
                    "stop_sequence": None,
                    "usage": {"input_tokens": 100, "output_tokens": 1},
                }
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                self.end_headers()
                events = [("message_start", {"message": message})]
                for position, item in enumerate(
                    block if isinstance(block, list) else [block]
                ):
                    if item["type"] == "tool_use":
                        events += [
                            (
                                "content_block_start",
                                {
                                    "index": position,
                                    "content_block": {**item, "input": {}},
                                },
                            ),
                            (
                                "content_block_delta",
                                {
                                    "index": position,
                                    "delta": {
                                        "type": "input_json_delta",
                                        "partial_json": json.dumps(item["input"]),
                                    },
                                },
                            ),
                        ]
                    else:
                        events += [
                            (
                                "content_block_start",
                                {
                                    "index": position,
                                    "content_block": {"type": "text", "text": ""},
                                },
                            ),
                            (
                                "content_block_delta",
                                {
                                    "index": position,
                                    "delta": {
                                        "type": "text_delta",
                                        "text": item["text"],
                                    },
                                },
                            ),
                        ]
                    events.append(("content_block_stop", {"index": position}))
                events += [
                    (
                        "message_delta",
                        {
                            "delta": {"stop_reason": reason, "stop_sequence": None},
                            "usage": {"output_tokens": 20},
                        },
                    ),
                    ("message_stop", {}),
                ]
                for name, data in events:
                    self.wfile.write(
                        (
                            "event: "
                            + name
                            + "\ndata: "
                            + json.dumps({"type": name, **data})
                            + "\n\n"
                        ).encode()
                    )
                self.wfile.flush()

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join()
