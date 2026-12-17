"""Own a local native Codex server and relay JSONL over its Unix WebSocket.

The Unix listener lets ordinary ``codex queue`` clients reach the same server
as the controller. This module only owns process lifetime; it never schedules
messages, interprets RPC, or starts a turn.
"""

from __future__ import annotations

import os
from pathlib import Path
import queue
import signal
import socket
import subprocess
import sys
import threading
import time

from websockets.sync.client import unix_connect


def _stop(process: subprocess.Popen) -> None:
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _ready(server: subprocess.Popen, path: Path, timeout: float = 30) -> None:
    deadline = time.monotonic() + timeout
    while True:
        if server.poll() is not None:
            raise RuntimeError(
                f"Codex local server exited before readiness: {server.returncode}"
            )
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
            try:
                probe.connect(str(path))
                return
            except (FileNotFoundError, ConnectionRefusedError):
                pass
        if time.monotonic() >= deadline:
            raise TimeoutError("Codex local server socket did not become ready")
        time.sleep(0.05)


def run(binary: str) -> int:
    # Pinned Codex's default local endpoint. Never attach to somebody else's
    # daemon: the server must successfully bind before we connect.
    path = Path(os.environ["CODEX_HOME"]) / "app-server-control/app-server-control.sock"
    if path.exists():
        raise RuntimeError(f"Codex local endpoint already exists: {path}")
    finished: queue.Queue[tuple[str, int]] = queue.Queue()
    closing = threading.Event()
    previous_handlers = {}
    server = None
    connection = None
    socket_identity = None
    try:
        for sig in (signal.SIGTERM, signal.SIGINT):
            previous_handlers[sig] = signal.signal(
                sig, lambda number, _frame: finished.put(("signal", number))
            )
        server = subprocess.Popen(
            [binary, "app-server", "--listen", "unix://"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
        )
        _ready(server, path)
        stat = path.stat()
        socket_identity = (stat.st_dev, stat.st_ino)
        connection = unix_connect(
            str(path),
            uri="ws://localhost/",
            open_timeout=10,
            close_timeout=3,
            ping_interval=None,
            max_size=None,
            compression=None,
        )

        def send() -> None:
            try:
                for line in sys.stdin:
                    if not line.endswith("\n"):
                        raise RuntimeError("incomplete native JSONL input")
                    connection.send(line[:-1])
                finished.put(("stdin", 0))
            except Exception as error:
                print(f"Codex local input transport failed: {error}", file=sys.stderr)
                finished.put(("stdin", 1))

        def receive() -> None:
            try:
                for message in connection:
                    if not isinstance(message, str) or "\n" in message:
                        raise RuntimeError("native server returned a non-JSONL frame")
                    sys.stdout.write(message + "\n")
                    sys.stdout.flush()
            except Exception as error:
                if not closing.is_set():
                    print(
                        f"Codex local output transport failed: {error}", file=sys.stderr
                    )
            finished.put(("socket", 1))

        threading.Thread(target=send, daemon=True).start()
        threading.Thread(target=receive, daemon=True).start()
        threading.Thread(
            target=lambda: finished.put(("server", server.wait())), daemon=True
        ).start()
        name, code = finished.get()
        if name == "signal":
            return 128 + code
        return code if name == "stdin" else code or 1
    finally:
        closing.set()
        try:
            if connection is not None:
                connection.close()
        finally:
            try:
                if server is not None:
                    _stop(server)
                if socket_identity is not None and path.exists():
                    stat = path.stat()
                    if (stat.st_dev, stat.st_ino) == socket_identity:
                        path.unlink()
            finally:
                for sig, handler in previous_handlers.items():
                    signal.signal(sig, handler)


if __name__ == "__main__":
    raise SystemExit(run(sys.argv[1]))
