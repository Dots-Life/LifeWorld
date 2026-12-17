"""Own platform components independently; restart a failed component only."""

import argparse
import asyncio
import fcntl
import json
import os
from pathlib import Path
import re
import signal
import socket
import struct
import sys
import time

LOG_BYTES = 64 * 1024 * 1024


def append_log(path, data):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.exists() and path.stat().st_size + len(data) > LOG_BYTES:
        older = path.with_name(path.name + ".1")
        if older.exists():
            older.replace(path.with_name(path.name + ".2"))
        path.replace(older)
    with path.open("ab") as stream:
        os.fchmod(stream.fileno(), 0o600)
        stream.write(data)


class Supervisor:
    def __init__(self, root, *, restart_base=0.5, restart_max=30, shutdown_timeout=30):
        self.root = Path(root)
        self.services = {}
        self.stopped = asyncio.Event()
        self.restart_base = restart_base
        self.restart_max = restart_max
        self.shutdown_timeout = shutdown_timeout
        self.server = None
        self.tasks = set()
        self.owner = None

    async def start(self):
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root.chmod(0o700)
        self.owner = (self.root / "owner.lock").open("a")
        fcntl.flock(self.owner, fcntl.LOCK_EX | fcntl.LOCK_NB)
        self.path = self.root / "control.sock"
        self.path.unlink(missing_ok=True)
        self.server = await asyncio.start_unix_server(
            self._request, self.path, limit=4 * 1024 * 1024
        )
        self.path.chmod(0o600)

    async def _request(self, reader, writer):
        try:
            peer = writer.get_extra_info("socket")
            _, uid, _ = struct.unpack(
                "3i", peer.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, 12)
            )
            if uid != os.getuid():
                raise PermissionError("service registration requires the owner UID")
            async with asyncio.timeout(15):
                spec = json.loads(await reader.readline())
            pid = await self.register(spec)
            reply = {"pid": pid}
        except Exception as error:
            reply = {"error": type(error).__name__ + ": " + str(error)}
        writer.write(json.dumps(reply).encode() + b"\n")
        await writer.drain()
        writer.close()
        await writer.wait_closed()

    async def register(self, spec):
        if self.stopped.is_set():
            raise RuntimeError("platform supervisor is stopping")
        if set(spec) != {"name", "command", "environment", "cwd", "log"}:
            raise ValueError("invalid service specification")
        name = spec["name"]
        if not isinstance(name, str) or not re.fullmatch(r"[a-z0-9_-]{1,64}", name):
            raise ValueError("invalid service name")
        if (
            not isinstance(spec["command"], list)
            or not spec["command"]
            or not all(isinstance(part, str) and part for part in spec["command"])
        ):
            raise ValueError("service command must be a nonempty argv")
        if not isinstance(spec["environment"], dict) or not all(
            isinstance(key, str) and isinstance(value, str)
            for key, value in spec["environment"].items()
        ):
            raise ValueError("invalid service environment")
        if not Path(spec["cwd"]).is_absolute() or not Path(spec["log"]).is_absolute():
            raise ValueError("service paths must be absolute")
        if name in self.services:
            existing = self.services[name]
            if existing["spec"] != spec:
                raise ValueError("registered service configuration changed")
            if (
                existing["process"] is None
                or existing["process"].returncode is not None
            ):
                raise RuntimeError("registered service is recovering")
            return existing["process"].pid
        service = {
            "spec": spec,
            "restarts": 0,
            "started_at": None,
            "exit_code": None,
            "next_start_at": None,
            "process": None,
            "pump": None,
        }
        # Reserve the name before spawning; concurrent registrations cannot
        # create two owners of the same listener or database.
        self.services[name] = service
        try:
            await self._spawn(service)
        except BaseException:
            del self.services[name]
            raise
        task = asyncio.create_task(self._watch(service), name="service:" + name)
        self.tasks.add(task)
        return service["process"].pid

    async def _spawn(self, service):
        spec = service["spec"]
        environment = {
            **spec["environment"],
            "LIFEWORLD_SERVICE_OWNER_PID": str(os.getpid()),
        }
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            str(Path(__file__).with_name("child.py")),
            *spec["command"],
            cwd=spec["cwd"],
            env=environment,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
            start_new_session=True,
        )
        service.update(
            process=process, started_at=time.time(), exit_code=None, next_start_at=None
        )

        async def pump():
            while chunk := await process.stdout.read(65536):
                await asyncio.to_thread(append_log, Path(spec["log"]), chunk)

        service["pump"] = asyncio.create_task(pump())

    async def _watch(self, service):
        while True:
            process = service["process"]
            # Process.wait() may also wait for inherited stdout held open by
            # descendants. Observe the reaped parent's returncode first, then
            # retire its process group before joining output collection.
            while process.returncode is None:
                pump = service["pump"]
                if (
                    pump.done()
                    and not pump.cancelled()
                    and pump.exception() is not None
                ):
                    service["log_error"] = type(pump.exception()).__name__
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                await asyncio.sleep(0.05)
            service["exit_code"] = process.returncode
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            await process.wait()
            try:
                await service["pump"]
            except Exception as error:
                service["log_error"] = type(error).__name__
            if self.stopped.is_set():
                return
            rapid = time.time() - service["started_at"] < 60
            failures = service.get("rapid_failures", 0) + 1 if rapid else 1
            while not self.stopped.is_set():
                service["rapid_failures"] = failures
                delay = min(
                    self.restart_max, self.restart_base * 2 ** min(failures - 1, 10)
                )
                service["next_start_at"] = time.time() + delay
                try:
                    await asyncio.wait_for(self.stopped.wait(), delay)
                    return
                except TimeoutError:
                    pass
                service["restarts"] += 1
                try:
                    await self._spawn(service)
                except Exception as error:
                    service["startup_error"] = type(error).__name__
                    failures += 1
                else:
                    service.pop("startup_error", None)
                    break

    def status(self):
        return {
            "at": time.time(),
            "supervisor_pid": os.getpid(),
            "stopping": self.stopped.is_set(),
            "services": {
                name: {
                    "pid": row["process"].pid,
                    "running": row["process"].returncode is None,
                    "restarts": row["restarts"],
                    "started_at": row["started_at"],
                    "exit_code": row["exit_code"],
                    "next_start_at": row["next_start_at"],
                    "startup_error": row.get("startup_error"),
                    "log_error": row.get("log_error"),
                }
                for name, row in self.services.items()
                if row["process"] is not None
            },
        }

    async def close(self):
        self.stopped.set()
        if self.server:
            self.server.close()
            await self.server.wait_closed()
        for service in self.services.values():
            process = service["process"]
            if process is not None and process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        pending = set(self.tasks)
        if pending:
            _, pending = await asyncio.wait(pending, timeout=self.shutdown_timeout)
        for service in self.services.values():
            process = service["process"]
            if process is not None and process.returncode is None:
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        if pending:
            await asyncio.wait(pending)
        if self.server:
            self.path.unlink(missing_ok=True)
        if self.owner:
            self.owner.close()


async def run(args):
    supervisor = Supervisor(args.root)
    await supervisor.start()
    loop = asyncio.get_running_loop()
    for signum in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(signum, supervisor.stopped.set)
    environment = {
        **os.environ,
        "LIFEWORLD_PLATFORM_SERVICE_SOCKET": str(supervisor.path),
    }
    bootstrap = None
    try:
        bootstrap = await asyncio.create_subprocess_exec(
            *args.bootstrap, env=environment, start_new_session=True
        )
        bootstrap_wait = asyncio.create_task(bootstrap.wait())
        stopping = asyncio.create_task(supervisor.stopped.wait())
        done, _ = await asyncio.wait(
            {bootstrap_wait, stopping}, return_when=asyncio.FIRST_COMPLETED
        )
        if stopping in done:
            return
        stopping.cancel()
        if bootstrap_wait.result() != 0:
            raise RuntimeError("platform bootstrap failed; refusing partial readiness")
        while not supervisor.stopped.is_set():
            pending = supervisor.root / "status.pending"
            pending.write_text(json.dumps(supervisor.status()) + "\n")
            pending.replace(supervisor.root / "status.json")
            try:
                await asyncio.wait_for(supervisor.stopped.wait(), 1)
            except TimeoutError:
                pass
    finally:
        if bootstrap is not None and bootstrap.returncode is None:
            os.killpg(bootstrap.pid, signal.SIGTERM)
            try:
                await asyncio.wait_for(bootstrap.wait(), 10)
            except TimeoutError:
                os.killpg(bootstrap.pid, signal.SIGKILL)
                await bootstrap.wait()
        await supervisor.close()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("bootstrap", nargs=argparse.REMAINDER)
    args = parser.parse_args()
    if args.bootstrap[:1] == ["--"]:
        args.bootstrap = args.bootstrap[1:]
    if not args.bootstrap:
        parser.error("a bootstrap command is required")
    asyncio.run(run(args))


if __name__ == "__main__":
    main()
