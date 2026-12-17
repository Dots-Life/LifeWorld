"""Standard-stream transport for the native OpenCode HTTP and SSE API.

The desktop service runs separately from its standard-stream client.
Server authentication is scoped to this local desktop session.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import pwd
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request

if __package__:
    from harbor_cua.opencode_session_gateway import SessionGateway
else:
    # The sealed guest installs these two scripts beside each other, without
    # installing the controller's harbor_cua package.
    from opencode_session_gateway import SessionGateway  # ty: ignore[unresolved-import]

_OUTPUT = sys.stdout
_LOCK = threading.Lock()


def emit(value):
    with _LOCK:
        _OUTPUT.write(json.dumps(value, ensure_ascii=False) + "\n")
        _OUTPUT.flush()


class Client:
    def __init__(self):
        self.process = None
        self.response = None
        self.event_connection = None
        self.event_socket = None
        self.gateway = None
        self.closed = False
        self.base_url = "http://127.0.0.1:18432"
        self.directory = ""
        self.headers = {
            "Authorization": "Basic "
            + base64.b64encode(
                ("opencode:" + os.environ["OPENCODE_SERVER_PASSWORD"]).encode()
            ).decode()
        }
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def request(self, method, path, body=None):
        request = urllib.request.Request(
            self.base_url + path + self.directory,
            data=json.dumps(body).encode() if body is not None else None,
            headers={**self.headers, "Content-Type": "application/json"},
            method=method,
        )
        # Native prompt responses last until the model and tools finish. The
        # controller owns that deadline and close() terminates the server.
        timeout = (
            None
            if method == "POST" and path.endswith("/message")
            else 3
            if path == "/global/health"
            else 120
        )
        with self.opener.open(request, timeout=timeout) as response:
            content = response.read()
            return json.loads(content) if content else None

    def stream(self):
        try:
            connection = http.client.HTTPConnection("127.0.0.1", 18432, timeout=120)
            self.event_connection = connection
            connection.request("GET", "/event" + self.directory, headers=self.headers)
            # Retain the socket before getresponse() can detach it for a
            # Connection: close response. shutdown unblocks the SSE reader.
            self.event_socket = connection.sock
            with connection.getresponse() as response:
                if response.status != 200:
                    raise RuntimeError("OpenCode event subscription was rejected")
                # The handshake has a deadline; an established event stream can
                # be silent while a model or tool runs. The controller owns the
                # episode deadline, and close() interrupts this blocking socket.
                self.event_socket.settimeout(None)
                self.response = response
                for raw in response:
                    if self.closed:
                        return
                    if raw.startswith(b"data:"):
                        event = json.loads(raw[5:])
                        if self.gateway is not None:
                            self.gateway.publish(event)
                        # This native protocol keepalive has no session activity.
                        # Consume it before stdout: every emitted frame acquires
                        # output ownership until the controller handles it.
                        # Preserve all other types, including unfamiliar events.
                        if (
                            isinstance(event, dict)
                            and event.get("type") == "server.heartbeat"
                        ):
                            continue
                        emit({"method": "event", "params": event})
            if not self.closed:
                raise RuntimeError("OpenCode native event stream ended")
        except Exception as error:
            if not self.closed:
                emit({"method": "transport/error", "params": {"message": str(error)}})

    def connect(self, params):
        if self.process is not None:
            raise RuntimeError("OpenCode transport already connected")
        for port in (18431, 18432):
            with socket.socket() as probe:
                probe.settimeout(1)
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    raise RuntimeError(
                        "the native OpenCode control port is already occupied"
                    )
        account = pwd.getpwnam(params["user"])
        argv = params["argv"]
        if account.pw_uid != os.getuid():
            argv = ["sudo", "-n", "-E", "-H", "-u", account.pw_name, "--", *argv]
        env = {**os.environ, "HOME": account.pw_dir, "USER": account.pw_name}
        self.process = subprocess.Popen(
            argv,
            cwd=params["cwd"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=sys.stderr,
            start_new_session=True,
        )
        self.directory = "?directory=" + urllib.parse.quote(params["cwd"], safe="")
        deadline = time.monotonic() + 60
        last_error = None
        while True:
            if self.process.poll() is not None:
                raise RuntimeError("OpenCode native server exited during startup")
            try:
                health = self.request("GET", "/global/health")
                if health.get("healthy"):
                    break
                last_error = str(health)
            except OSError as error:
                last_error = str(error)
            if time.monotonic() >= deadline:
                raise TimeoutError(
                    "OpenCode native server did not become ready: " + str(last_error)
                )
            time.sleep(0.05)
        self.gateway = SessionGateway(self.request, params["cwd"])
        self.gateway.start()
        threading.Thread(target=self.stream, daemon=True).start()
        return {"pid": self.process.pid}

    def register_session(self, params):
        if self.gateway is None:
            raise RuntimeError("OpenCode transport is not connected")
        return self.gateway.register(params["session_id"])

    def close(self):
        self.closed = True
        if self.gateway is not None:
            self.gateway.close()
        if self.event_socket is not None:
            try:
                self.event_socket.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
        if self.event_connection is not None:
            self.event_connection.close()
        if self.process is not None:
            try:
                os.killpg(self.process.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
            try:
                self.process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.killpg(self.process.pid, signal.SIGKILL)
                self.process.wait(timeout=5)


def main():
    sys.stdout = sys.stderr
    client = Client()
    try:
        for raw in sys.stdin:
            request = json.loads(raw)
            try:
                if request["method"] == "connect":
                    result = client.connect(request["params"])
                elif request["method"] == "request":
                    result = client.request(**request["params"])
                elif request["method"] == "register_session":
                    result = client.register_session(request["params"])
                else:
                    raise ValueError("unsupported native HTTP transport operation")
                emit({"id": request["id"], "result": result})
            except Exception as error:
                emit(
                    {
                        "id": request["id"],
                        "error": {"code": -32000, "message": str(error)},
                    }
                )
    finally:
        client.close()


if __name__ == "__main__":
    main()
