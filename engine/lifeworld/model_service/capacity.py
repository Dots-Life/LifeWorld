"""Responses-native capacity errors for byte admission before provider execution.

Codex's native compactor reduces history only for context_length_exceeded. The
message preserves the actual byte limit; no token count or model result is
invented. Other protocols and unrelated errors retain their HTTP status.
"""

from contextvars import ContextVar
import json
import time

from .dump import append_event, state_root
from .io import dump_writer

capacity_request = ContextVar("model_capacity_request", default=None)


class ResponsesCapacityErrors:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["path"] not in {
            "/v1/responses",
            "/responses",
        }:
            return await self.app(scope, receive, send)
        state = {}
        token = capacity_request.set(state)
        rejected = False

        async def output(message):
            nonlocal rejected
            if message["type"] == "http.response.start":
                rejected = (
                    message["status"] == 413
                    and state.get("stream")
                    and "rejection" in state
                )
                if rejected:
                    identity = state["identity"]
                    size, limit = state["rejection"]
                    event = {
                        "type": "response.failed",
                        "sequence_number": 0,
                        "response": {
                            "id": identity["request_id"],
                            "object": "response",
                            "created_at": int(time.time()),
                            "status": "failed",
                            "output": [],
                            "usage": None,
                            "error": {
                                "code": "context_length_exceeded",
                                "message": f"Input exceeds the provider request capacity: {size} bytes > {limit} bytes. Reduce the input context.",
                            },
                        },
                    }
                    await dump_writer.run(
                        append_event,
                        state_root(),
                        {k: identity[k] for k in ("trial", "principal", "model")},
                        identity["request_id"],
                        "protocol_error",
                        original_http_status=413,
                        event=event,
                        provider_request_bytes=size,
                        max_request_bytes=limit,
                        ordering_key=identity["request_id"],
                    )
                    data = (
                        "event: response.failed\ndata: " + json.dumps(event) + "\n\n"
                    ).encode()
                    await send(
                        {
                            "type": "http.response.start",
                            "status": 200,
                            "headers": [
                                (b"content-type", b"text/event-stream"),
                                (b"cache-control", b"no-store"),
                                (b"content-length", str(len(data)).encode()),
                            ],
                        }
                    )
                    await send({"type": "http.response.body", "body": data})
                    return
            if not rejected:
                await send(message)

        try:
            await self.app(scope, receive, output)
        finally:
            capacity_request.reset(token)
