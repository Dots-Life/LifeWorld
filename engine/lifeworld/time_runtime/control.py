"""Private native-runner admission socket; never mounted in the Agent guest."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
import socket
import struct

from .calendar import Calendar


class ControlServer:
    def __init__(self, clock: Calendar, path: Path, *, owner_uid: int):
        if type(owner_uid) is not int or owner_uid < 0:
            raise ValueError("native control socket requires a trusted host UID")
        self.clock, self.path, self.owner_uid = clock, Path(path), owner_uid
        self._server = None
        self._connections = {}
        self._closing = False

    async def start(self):
        self.path.parent.mkdir(mode=0o700, parents=False, exist_ok=False)
        self._server = await asyncio.start_unix_server(
            self._serve, path=str(self.path), limit=4096
        )
        self.path.chmod(0o600)

    async def _serve(self, reader, writer):
        operations = {}
        task = asyncio.current_task()
        self._connections[task] = writer
        try:
            if self._closing:
                return
            credentials = writer.get_extra_info("socket").getsockopt(
                socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")
            )
            _, uid, _ = struct.unpack("3i", credentials)
            if uid != self.owner_uid:
                raise PermissionError("unregistered native execution owner")
            while line := await reader.readline():
                if self._closing:
                    return
                request = json.loads(line)
                if type(request) is not dict or set(request) not in (
                    {"operation", "identity"},
                    {"operation", "identity", "fresh_world"},
                ):
                    raise ValueError("invalid native admission request")
                fresh_world = request.get("fresh_world", True)
                if type(fresh_world) is not bool:
                    raise ValueError("invalid native admission freshness")
                if "fresh_world" in request and request["operation"] not in {
                    "begin",
                    "begin_io",
                }:
                    raise ValueError("finish cannot change native admission freshness")
                identity = request["identity"]
                if (
                    type(identity) is not str
                    or not identity
                    or identity.strip() != identity
                    or len(identity) > 256
                ):
                    raise ValueError("invalid native operation lifetime")
                identity.encode("utf-8")
                if request["operation"] in {"begin", "begin_io"}:
                    operation = self.clock.operation(
                        identity,
                        atomic=request["operation"] == "begin_io",
                        fresh_world=fresh_world,
                    )
                    operations[identity] = operation
                    await operation.__aenter__()
                    at_ns = operation.admitted_at_ns
                elif request["operation"] == "finish" and identity in operations:
                    await operations[identity].__aexit__(None, None, None)
                    del operations[identity]
                    at_ns = self.clock.now_ns
                elif request["operation"] == "abort":
                    self.clock.fail(
                        RuntimeError(
                            "native execution owner reported a protocol failure"
                        )
                    )
                    at_ns = self.clock.now_ns
                else:
                    raise ValueError("unknown native admission transition")
                writer.write(json.dumps({"ok": True, "at_ns": at_ns}).encode() + b"\n")
                await writer.drain()
        except (ValueError, PermissionError, RuntimeError, ConnectionError) as error:
            # Error text is owned by the trusted controller, never an Agent tool.
            if not self._closing:
                writer.write(
                    json.dumps({"ok": False, "error": str(error)}).encode() + b"\n"
                )
                try:
                    await writer.drain()
                except ConnectionError:
                    pass
        finally:
            if operations and not self._closing:
                self.clock.fail(
                    RuntimeError(
                        "native owner disconnected before returning its operation"
                    )
                )
            writer.close()
            try:
                await writer.wait_closed()
            except ConnectionError:
                pass
            self._connections.pop(task, None)

    async def close(self):
        self._closing = True
        if self._server is not None:
            self._server.close()
        # Stop time before cancelling any outstanding native admission wait.
        await self.clock.close()
        tasks = tuple(self._connections)
        for task, writer in tuple(self._connections.items()):
            writer.close()
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        if self._server is not None:
            # Python 3.13 waits for accepted connections here, not just for
            # the listening socket. Close owned transports before joining it.
            await self._server.wait_closed()
        self.path.unlink(missing_ok=True)
