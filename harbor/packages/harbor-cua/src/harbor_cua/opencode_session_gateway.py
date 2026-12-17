"""A local OpenCode HTTP endpoint for resuming the registered conversation.

The native server's administrator credential stays in the trusted stdio client.
This endpoint implements the existing CLI's text-only ``run --attach -s`` flow;
it is not a proxy for OpenCode's configuration or process-management APIs.
"""

from __future__ import annotations

import http.server
import json
import queue
import re
import socket
import threading
import urllib.error
import urllib.parse

MAX_BODY = 1024 * 1024
MAX_SUBSCRIBERS = 8
MAX_EVENTS = 256


class Rejected(Exception):
    def __init__(self, status=403, message="Unsupported session operation"):
        self.status = status
        self.message = message


class SessionGateway:
    def __init__(self, request, directory, address=("127.0.0.1", 18431)):
        self.request = request
        self.directory = directory
        self.session_id = None
        self.owned_sessions = set()
        self.permissions = {}
        self.subscribers = set()
        self.lock = threading.Lock()
        self.closed = False
        gateway = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):
                pass

            def setup(self):
                super().setup()
                self.connection.settimeout(30)

            def reply(self, status, value):
                data = json.dumps(value, ensure_ascii=False).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)

            def handle_operation(self):
                try:
                    path = gateway.validate_target(self.path)
                    if self.command == "GET" and path == "/event":
                        with gateway.lock:
                            if len(gateway.subscribers) >= MAX_SUBSCRIBERS:
                                raise Rejected(429, "Too many event subscriptions")
                            events = queue.Queue(MAX_EVENTS)
                            gateway.subscribers.add(events)
                        try:
                            self.send_response(200)
                            self.send_header("Content-Type", "text/event-stream")
                            self.send_header("Cache-Control", "no-cache")
                            self.send_header("Connection", "close")
                            self.end_headers()
                            self.wfile.flush()
                            while (event := events.get()) is not None:
                                self.wfile.write(b"data: " + event + b"\n\n")
                                self.wfile.flush()
                        finally:
                            with gateway.lock:
                                gateway.subscribers.discard(events)
                        return
                    body = None
                    if self.command == "POST":
                        lengths = self.headers.get_all("Content-Length", [])
                        if (
                            self.headers.get("Transfer-Encoding") is not None
                            or len(lengths) != 1
                            or not lengths[0].isdecimal()
                        ):
                            raise Rejected(400, "A single Content-Length is required")
                        length = int(lengths[0])
                        if length > MAX_BODY:
                            raise Rejected(413, "Message is too large")
                        if self.headers.get_content_type() != "application/json":
                            raise Rejected(415, "JSON is required")
                        raw = self.rfile.read(length)
                        if len(raw) != length:
                            raise Rejected(400, "Incomplete JSON body")
                        try:
                            body = json.loads(raw)
                        except (ValueError, UnicodeError):
                            raise Rejected(400, "Invalid JSON body") from None
                    result = gateway.dispatch(self.command, path, body)
                    self.reply(200, result)
                except Rejected as error:
                    self.reply(error.status, {"error": error.message})
                except (BrokenPipeError, ConnectionResetError, TimeoutError):
                    return
                except Exception:
                    # Native errors can contain provider configuration. Never
                    # relay an administrative response or exception verbatim.
                    self.reply(502, {"error": "Native session request failed"})

            do_GET = handle_operation
            do_POST = handle_operation
            do_PATCH = handle_operation
            do_PUT = handle_operation
            do_DELETE = handle_operation
            do_HEAD = handle_operation
            do_OPTIONS = handle_operation

        self.server = http.server.ThreadingHTTPServer(address, Handler)
        self.thread = threading.Thread(target=self._serve, daemon=True)

    def _serve(self):
        # serve_forever() polls every 500 ms even when idle. Blocking indefinitely
        # here avoids periodic wakeups while the service has no requests.
        while not self.closed:
            self.server.handle_request()

    def start(self):
        self.thread.start()

    def register(self, session_id):
        if not isinstance(session_id, str) or not re.fullmatch(
            r"ses_[A-Za-z0-9]+", session_id
        ):
            raise ValueError("Invalid native OpenCode session identity")
        with self.lock:
            if self.session_id is not None:
                raise RuntimeError("OpenCode session endpoint already registered")
            metadata = self.request("GET", "/session/" + session_id)
            if (
                metadata.get("id") != session_id
                or metadata.get("directory") != self.directory
            ):
                raise ValueError("OpenCode session directory or identity changed")
            config = self.request("GET", "/config")
            if config.get("share") != "disabled":
                raise ValueError("OpenCode session sharing must be disabled")
            self.owned_sessions.add(session_id)
            self.session_id = session_id
        return {"session_id": session_id}

    def validate_target(self, target):
        if (
            self.session_id is None
            or self.closed
            or not target.startswith("/")
            or target.startswith("//")
            or "#" in target
            or re.search(r"%(?![0-9a-fA-F]{2})", target)
        ):
            raise Rejected()
        parsed = urllib.parse.urlsplit(target)
        if parsed.scheme or parsed.netloc or "%" in parsed.path or "\\" in parsed.path:
            raise Rejected()
        try:
            # An absent query is valid. The guest's Python 3.10 strict parser
            # otherwise treats the empty string as a malformed query field.
            query = (
                urllib.parse.parse_qsl(
                    parsed.query,
                    keep_blank_values=True,
                    strict_parsing=True,
                    errors="strict",
                )
                if parsed.query
                else []
            )
        except (ValueError, UnicodeError):
            raise Rejected() from None
        if query and query != [("directory", self.directory)]:
            raise Rejected()
        return parsed.path

    def dispatch(self, method, path, body=None):
        if self.session_id is None or self.closed:
            raise Rejected()
        session_path = "/session/" + self.session_id
        if method == "GET":
            if path == "/config":
                # Config.get() expands model secrets; expose only the share
                # setting verified at registration, which run --attach reads.
                return {"share": "disabled"}
            if path == "/path":
                return {"directory": self.directory}
            if path == session_path:
                metadata = self.request("GET", path)
                if (
                    metadata.get("id") != self.session_id
                    or metadata.get("directory") != self.directory
                ):
                    raise Rejected()
                return {key: metadata[key] for key in ("id", "title", "directory")}
        if method == "POST" and path == session_path + "/message":
            if not isinstance(body, dict) or set(body) != {"parts"}:
                raise Rejected()
            parts = body["parts"]
            if not isinstance(parts, list) or not 1 <= len(parts) <= 32:
                raise Rejected()
            if any(
                not isinstance(part, dict)
                or set(part) != {"type", "text"}
                or part["type"] != "text"
                or not isinstance(part["text"], str)
                or not part["text"].strip()
                for part in parts
            ):
                raise Rejected()
            # Pass the native prompt unchanged; the server retains its model,
            # agent and permissions. No host-generated continuation is added.
            return self.request("POST", path, body)
        permission = re.fullmatch(r"/permission/([A-Za-z0-9_]+)/reply", path)
        if method == "POST" and permission and body == {"reply": "reject"}:
            request_id = permission[1]
            with self.lock:
                if request_id not in self.permissions:
                    raise Rejected()
            result = self.request("POST", path, body)
            with self.lock:
                self.permissions.pop(request_id, None)
            return result
        raise Rejected()

    def publish(self, event):
        if not isinstance(event, dict):
            return
        kind = event.get("type")
        with self.lock:
            if self.session_id is None or self.closed:
                return
            if kind in {"server.connected", "server.heartbeat"}:
                public = {"type": kind, "properties": {}}
            else:
                props = event.get("properties") or {}
                info = props.get("info") or {}
                part = props.get("part") or {}
                if (
                    kind == "session.created"
                    and info.get("parentID") in self.owned_sessions
                    and isinstance(info.get("id"), str)
                ):
                    self.owned_sessions.add(info["id"])
                sessions = {
                    value
                    for value in (
                        props.get("sessionID"),
                        info.get("sessionID"),
                        part.get("sessionID"),
                        info.get("id") if kind == "session.created" else None,
                    )
                    if value is not None
                }
                if not sessions or not sessions <= self.owned_sessions:
                    return
                if kind not in {
                    "session.created",
                    "session.status",
                    "session.error",
                    "message.updated",
                    "message.part.updated",
                    "message.part.delta",
                    "permission.asked",
                    "permission.replied",
                }:
                    return
                if kind == "permission.asked":
                    self.permissions[props["id"]] = props["sessionID"]
                elif kind == "permission.replied":
                    self.permissions.pop(props["requestID"], None)
                public = event
            encoded = json.dumps(public, ensure_ascii=False).encode()
            for subscriber in tuple(self.subscribers):
                try:
                    subscriber.put_nowait(encoded)
                except queue.Full:
                    self._disconnect(subscriber)

    def _disconnect(self, subscriber):
        self.subscribers.discard(subscriber)
        while True:
            try:
                subscriber.get_nowait()
            except queue.Empty:
                break
        subscriber.put_nowait(None)

    def close(self):
        with self.lock:
            self.closed = True
            for subscriber in tuple(self.subscribers):
                self._disconnect(subscriber)
        if self.thread.is_alive():
            # Wake the listener once during shutdown instead of installing a
            # recurring polling deadline for the lifetime of the conversation.
            with socket.create_connection(
                ("127.0.0.1", self.server.server_port), timeout=5
            ):
                pass
            self.thread.join(timeout=5)
        self.server.server_close()
