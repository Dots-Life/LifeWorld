"""Keep one long privileged operation alive without resubmitting its mutation."""

from __future__ import annotations

import json
import queue
import threading
from collections.abc import Callable
from typing import Any

from lifeworld.actors.model import ActorModelError

HEARTBEAT_SECONDS = 15.0


def stream_json_response(handler: Any, operation: Callable[[], dict[str, Any]]) -> None:
    """JSON whitespace keeps idle transports alive; only the final object is data.

    A disconnected caller does not cancel or repeat an already submitted world
    operation. Errors after headers are sent are explicit JSON errors, never a
    success-shaped result. Only the privileged listener uses this transport.
    """
    completed: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)

    def run() -> None:
        try:
            result = operation()
        except ActorModelError as error:
            result = {"error": str(error), "failure": error.failure()}
        except Exception as error:  # noqa: BLE001 — report the owned operation failure
            result = {
                "error": str(error),
                "code": getattr(error, "code", "world_operation_failed"),
            }
        completed.put(result)

    threading.Thread(target=run, daemon=True).start()
    handler.send_response(200)
    handler.send_header("Content-Type", "application/json; charset=utf-8")
    handler.send_header("X-Accel-Buffering", "no")
    handler.send_header("Transfer-Encoding", "chunked")
    if handler.close_connection:
        handler.send_header("Connection", "close")
    handler.end_headers()

    def write_chunk(data: bytes) -> None:
        handler.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
        handler.wfile.flush()

    try:
        while True:
            write_chunk(b" ")
            try:
                result = completed.get(timeout=HEARTBEAT_SECONDS)
                break
            except queue.Empty:
                continue
        write_chunk(json.dumps(result, ensure_ascii=False).encode("utf-8"))
        handler.wfile.write(b"0\r\n\r\n")
        handler.wfile.flush()
    except (BrokenPipeError, ConnectionResetError):
        # The operation retains ownership and completes once even if its caller
        # went away. A transport disconnect is not an Engine programmer fault.
        handler.close_connection = True
        return
