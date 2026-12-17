"""Private byte-stream transport for native CLIs on exec-only providers.

This process owns no conversation, tools, jobs or time authority. Native SDKs
on the controller own the protocol; the original CLI owns its children.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import ctypes
import json
import os
from pathlib import Path
import pwd
import signal
import socket

MAX_REQUEST = 32 * 1024 * 1024
READ_BYTES = 64 * 1024


class Bridge:
    def __init__(self, root: Path):
        # Keep detached native descendants owned by this bridge until close.
        # This Linux transport already relies on /proc and process groups.
        libc = ctypes.CDLL(None, use_errno=True)
        if libc.prctl(36, 1, 0, 0, 0) != 0:  # PR_SET_CHILD_SUBREAPER
            raise OSError(ctypes.get_errno(), "cannot own native descendant cleanup")
        self.root = root
        stat = root.stat()
        if stat.st_uid != os.getuid() or stat.st_mode & 0o077:
            raise RuntimeError("native transport directory is not private")
        self.config = json.loads((root / "config.json").read_text())
        self.changed = asyncio.Condition()
        self.finished = asyncio.Event()
        self.process = None
        self.output_size = 0
        self.writes = {}
        self.write_lock = asyncio.Lock()
        self.force_close = False

    async def _copy_stdout(self):
        with (self.root / "stdout.jsonl").open("wb", buffering=0) as target:
            while data := await self.process.stdout.read(READ_BYTES):
                async with self.changed:
                    target.write(data)
                    self.output_size += len(data)
                    self.changed.notify_all()
        await self.process.wait()
        async with self.changed:
            self.changed.notify_all()

    async def _request(self, request):
        operation = request["op"]
        if operation == "read":
            offset = request["offset"]
            if type(offset) is not int or not 0 <= offset <= self.output_size:
                raise ValueError("invalid native output cursor")
            async with self.changed:
                await self.changed.wait_for(
                    lambda: (
                        offset < self.output_size or self.process.returncode is not None
                    )
                )
                with (self.root / "stdout.jsonl").open("rb") as stream:
                    stream.seek(offset)
                    data = stream.read(READ_BYTES)
                return {
                    "data": base64.b64encode(data).decode(),
                    "offset": offset + len(data),
                    "eof": offset + len(data) == self.output_size
                    and self.process.returncode is not None,
                    "returncode": self.process.returncode,
                }
        if operation == "write":
            serial, data = request["serial"], request["data"]
            if type(serial) is not int or serial < 1 or not isinstance(data, str):
                raise ValueError("invalid native input")
            async with self.write_lock:
                if serial in self.writes:
                    if self.writes[serial] != data:
                        raise ValueError("native input identity changed")
                    return {"accepted": True}
                if serial != len(self.writes) + 1:
                    raise ValueError("native input sequence is discontinuous")
                self.process.stdin.write(data.encode())
                await self.process.stdin.drain()
                self.writes[serial] = data
                return {"accepted": True}
        if operation == "end_input":
            self.process.stdin.close()
            return {"accepted": True}
        if operation == "ready":
            return {"pid": self.process.pid}
        if operation == "close":
            if type(request.get("force", False)) is not bool:
                raise ValueError("invalid native close policy")
            self.force_close = request.get("force", False)
            self.finished.set()
            return {"accepted": True}
        raise ValueError("unknown native transport operation")

    async def _handle(self, reader, writer):
        try:
            request = json.loads(await reader.readline())
            result = {"ok": True, "result": await self._request(request)}
        except Exception as error:
            result = {"ok": False, "error": type(error).__name__ + ": " + str(error)}
        try:
            writer.write(json.dumps(result).encode() + b"\n")
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    def _force_stop_tree(self):
        """Freeze owned descendants before killing them, including new sessions."""
        owned = set()

        def children(pid):
            result = set()
            for path in Path(f"/proc/{pid}/task").glob("*/children"):
                try:
                    result.update(int(value) for value in path.read_text().split())
                except FileNotFoundError:
                    pass
            return result

        def freeze(pid):
            if pid in owned:
                return
            try:
                os.kill(pid, signal.SIGSTOP)
            except ProcessLookupError:
                return
            owned.add(pid)
            for child in children(pid):
                freeze(child)

        # A descendant that exits during discovery may reparent its children
        # to the subreaper. Rescan until every remaining child is frozen.
        while pending := children(os.getpid()) - owned:
            for pid in pending:
                freeze(pid)
        for pid in owned:
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        return owned

    async def run(self):
        account = pwd.getpwnam(self.config["user"])
        env = {
            "PATH": "/usr/local/bin:/usr/bin:/bin",
            "LANG": "C.UTF-8",
            "HOME": account.pw_dir,
            "USER": account.pw_name,
            "SHELL": "/bin/bash",
            "DISPLAY": ":0",
            "XAUTHORITY": account.pw_dir + "/.Xauthority",
            "XDG_RUNTIME_DIR": f"/run/user/{account.pw_uid}",
            "DBUS_SESSION_BUS_ADDRESS": f"unix:path=/run/user/{account.pw_uid}/bus",
            **self.config["env"],
        }
        argv = self.config["argv"]
        # Never put model credentials in command arguments. sudo preserves only
        # the explicitly supplied environment; it is not the controller's env.
        if account.pw_uid != os.getuid():
            argv = ["sudo", "-n", "-E", "-H", "-u", account.pw_name, "--", *argv]
        with (self.root / "stderr.txt").open("wb", buffering=0) as stderr:
            self.process = await asyncio.create_subprocess_exec(
                *argv,
                env=env,
                cwd=self.config["cwd"],
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=stderr,
                start_new_session=True,
            )
            copier = asyncio.create_task(self._copy_stdout())
            server = await asyncio.start_unix_server(
                self._handle, path=str(self.root / "control.sock"), limit=MAX_REQUEST
            )
            try:
                await self.finished.wait()
            finally:
                server.close()
                await server.wait_closed()
                stopped = self._force_stop_tree() if self.force_close else set()
                self.process.stdin.close()
                try:
                    await asyncio.wait_for(self.process.wait(), 5)
                except asyncio.TimeoutError:
                    os.killpg(self.process.pid, signal.SIGTERM)
                    try:
                        await asyncio.wait_for(self.process.wait(), 5)
                    except asyncio.TimeoutError:
                        os.killpg(self.process.pid, signal.SIGKILL)
                        await self.process.wait()
                await copier
                for pid in stopped - {self.process.pid}:
                    try:
                        await asyncio.to_thread(os.waitpid, pid, 0)
                    except ChildProcessError:
                        pass


def exchange(root: Path, encoded: str):
    request = base64.b64decode(encoded, validate=True)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as channel:
        channel.connect(str(root / "control.sock"))
        channel.sendall(request + b"\n")
        with channel.makefile("rb") as source:
            response = source.readline(MAX_REQUEST)
        if not response.endswith(b"\n"):
            raise RuntimeError("incomplete native transport response")
        print(response.decode(), end="")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("operation", choices=("serve", "exchange"))
    parser.add_argument("root", type=Path)
    parser.add_argument("request", nargs="?")
    args = parser.parse_args()
    if args.operation == "serve":
        os.umask(0o077)
        asyncio.run(Bridge(args.root).run())
    else:
        exchange(args.root, args.request)
