"""Private computer process endpoint, copied alone into the guest image.

Python 3.10 standard library only. No World code, time API, credentials or
wall-clock budgets. The host owns execution deadlines and the virtio transport.
"""

import argparse
import array
import asyncio
import base64
import fcntl
import json
import os
import signal
import subprocess
import termios
import time
from pathlib import Path

MODEL_CREDENTIAL_NAMES = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "DESKTOP_MODEL_API_KEY",
        "LIFEWORLD_ACTOR_LLM_API_KEY",
        "LIFEWORLD_MODEL_API_KEY",
        "OPENAI_API_KEY",
        "OPENAI_AUTH_TOKEN",
    }
)


def process_environment(environment, *, primary):
    """Keep model credentials in the harness, never in evaluated tool processes."""
    if primary:
        return dict(environment)
    return {
        key: value
        for key, value in environment.items()
        if key not in MODEL_CREDENTIAL_NAMES
    }


if __package__:
    from .guest_session import (
        agent_census,
        begin_inspection,
        freeze_filesystem,
        freeze_users,
        launch_argv,
        retire_workspace_work,
    )
    from .guest_setup import configure
else:
    from guest_session import (
        agent_census,
        begin_inspection,
        freeze_filesystem,
        freeze_users,
        launch_argv,
        retire_workspace_work,
    )
    from guest_setup import configure


async def ready(fd, *, writing=False):
    loop = asyncio.get_running_loop()
    future = loop.create_future()

    def wake():
        if not future.done():
            future.set_result(None)

    register = loop.add_writer if writing else loop.add_reader
    remove = loop.remove_writer if writing else loop.remove_reader
    register(fd, wake)
    try:
        await future
    finally:
        remove(fd)


async def agent_exit_wait(pids):
    descriptors = {}
    try:
        for pid in pids:
            try:
                descriptors[pid] = os.pidfd_open(pid, 0)
            except ProcessLookupError:
                return {"exited": [pid]}
        loop = asyncio.get_running_loop()
        done = loop.create_future()
        for pid, fd in descriptors.items():
            loop.add_reader(
                fd, lambda pid=pid: done.done() or done.set_result(pid)
            )
        try:
            return {"exited": [await done]}
        finally:
            for fd in descriptors.values():
                loop.remove_reader(fd)
    finally:
        for fd in descriptors.values():
            os.close(fd)


async def read_some(fd):
    while True:
        try:
            return os.read(fd, 16384)
        except BlockingIOError:
            await ready(fd)


async def write_all(fd, data):
    data = memoryview(data)
    offset = 0
    while offset < len(data):
        try:
            written = os.write(fd, data[offset:])
            if written == 0:
                raise BrokenPipeError("computer channel stopped accepting bytes")
            offset += written
        except BlockingIOError:
            await ready(fd, writing=True)


class ProcessEndpoint:
    def __init__(self, fd, *, uid, gid, home):
        if uid <= 0 or gid <= 0 or not Path(home).is_absolute():
            raise ValueError("the evaluated account must be an unprivileged guest user")
        self.fd, self.uid, self.gid, self.home = fd, uid, gid, home
        self.processes = {}
        self.requests = set()
        self.tasks = set()
        self.input_locks = {}
        self.output_locks = {}
        self.failure = None
        self.output_lock = asyncio.Lock()
        self.primary = None
        self.users_frozen_ns = None
        self.terminal = False
        self.inspection = False
        self.configured = False
        self.product_shell_access = False
        self.workspace = False
        self.episode = 0
        self.workspace_exit = None

    async def emit(self, value):
        data = (
            json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
            + b"\n"
        )
        async with self.output_lock:
            await write_all(self.fd, data)

    def task(self, coroutine):
        task = asyncio.create_task(coroutine)
        self.tasks.add(task)

        def completed(task):
            self.tasks.discard(task)
            if not task.cancelled():
                error = task.exception()
                if error is not None and not self.failure.done():
                    self.failure.set_result(error)

        task.add_done_callback(completed)
        return task

    async def output(self, identity, stream, pipe):
        fd = pipe.fileno()
        os.set_blocking(fd, False)
        try:
            while True:
                async with self.output_locks[identity][stream]:
                    try:
                        data = os.read(fd, 16384)
                    except BlockingIOError:
                        data = None
                    if data == b"":
                        await self.emit({"kind": stream + "_eof", "process": identity})
                        return
                    if data:
                        await self.emit_data(identity, stream, data)
                if data is None:
                    await ready(fd)
        finally:
            pipe.close()

    async def emit_data(self, identity, stream, data):
        await self.emit(
            {
                "kind": stream,
                "process": identity,
                "data": base64.b64encode(data).decode(),
            }
        )

    async def drain_at_exit(self, identity, stream, pipe):
        async with self.output_locks[identity][stream]:
            if pipe.closed:
                return
            available = array.array("i", [0])
            fcntl.ioctl(pipe.fileno(), termios.FIONREAD, available, True)
            remaining = available[0]
            # Drain the actual pipe queue present at exit. Descendants may
            # retain/write the pipe; neither future bytes nor EOF are awaited.
            while remaining:
                data = os.read(pipe.fileno(), min(remaining, 16384))
                if not data:
                    raise RuntimeError("native output queue disappeared while owned")
                remaining -= len(data)
                await self.emit_data(identity, stream, data)

    async def exited(self, identity, process, pidfd):
        try:
            await ready(pidfd)
            code = process.poll()  # The owning runner reaps its real child.
            if code is None:
                raise RuntimeError("native exit descriptor has no child exit state")
            observed_exit_ns = time.time_ns()
            snapshot = None
            if identity == self.primary:
                self.terminal = True
                if self.workspace:
                    snapshot = retire_workspace_work()
                    self.workspace_exit = dict(snapshot)
                else:
                    snapshot = freeze_filesystem(users_frozen_ns=self.users_frozen_ns)
                snapshot["observed_exit_ns"] = observed_exit_ns
            async with self.input_locks[identity]:
                process.stdin.close()
            await self.drain_at_exit(identity, "stdout", process.stdout)
            await self.drain_at_exit(identity, "stderr", process.stderr)
            await self.emit(
                {
                    "kind": "exit",
                    "process": identity,
                    "returncode": code,
                    "snapshot": snapshot,
                }
            )
        finally:
            os.close(pidfd)

    async def dispatch(self, request):
        identity = request.get("id") if type(request) is dict else None
        try:
            if type(request) is not dict or set(request) != {"id", "method", "params"}:
                raise ValueError("invalid computer request")
            if (
                type(identity) is not str
                or not identity
                or len(identity) > 256
                or identity in self.requests
            ):
                raise ValueError("computer request identity is missing or reused")
            identity.encode("utf-8")
            self.requests.add(identity)
            params = request["params"]
            if type(params) is not dict:
                raise ValueError("computer request parameters must be an object")
            method = request["method"]
            if method == "configure":
                if self.primary is not None or self.configured or self.terminal:
                    raise ValueError("computer setup is already sealed")
                if params.get("lifecycle") not in {"evaluation", "workspace"}:
                    raise ValueError("computer lifecycle must be explicitly configured")
                product_shell_access = params.get("product_shell_access", False)
                if type(product_shell_access) is not bool:
                    raise ValueError("product shell access must be a boolean")
                self.configured = True
                self.product_shell_access = product_shell_access
                self.workspace = params["lifecycle"] == "workspace"
                result = configure(
                    {
                        k: v
                        for k, v in params.items()
                        if k not in {"lifecycle", "product_shell_access"}
                    }
                )
            elif method == "workspace_abort_setup":
                if not self.workspace or not self.configured or self.primary is not None or self.terminal or params:
                    raise ValueError("workspace setup retirement requires no primary execution")
                # Setup commands can leave descendants even if no harness was
                # admitted. Require the same real work-cgroup reap as completion.
                self.terminal = True
                self.workspace_exit = retire_workspace_work()
                result = dict(self.workspace_exit)
            elif method == "workspace_next":
                if (
                    not self.workspace
                    or not self.terminal
                    or self.inspection
                    or set(params) != {"episode"}
                    or type(params["episode"]) is not int
                    or params["episode"] != self.episode + 1
                ):
                    raise ValueError(
                        "workspace handoff requires the next ended execution"
                    )
                if self.workspace_exit is None:
                    raise ValueError("workspace execution lacks its reap receipt")
                result = {"previous_work_reaped": True}
                self.episode = params["episode"]
                self.primary = None
                self.users_frozen_ns = None
                self.terminal = False
                self.workspace_exit = None
                result["episode"] = self.episode
            elif method == "agent_exit_wait":
                # I-17: resolve when any listed agent process exits. Waiting
                # on pidfds is a controlled guest wait source; it never keeps
                # the guest runnable or blocks a time jump.
                pids = params.get("pids")
                if set(params) != {"pids"} or type(pids) is not list or not all(
                    type(pid) is int and pid > 0 for pid in pids
                ) or not pids or len(pids) > 256:
                    raise ValueError("agent exit wait requires 1-256 pids")
                if not self.configured or self.terminal:
                    raise ValueError("agent exit wait requires a live episode")
                result = await agent_exit_wait(pids)
            elif method == "agent_census":
                # I-17: read-only; valid only while the episode is live.
                if params or not self.configured or self.terminal:
                    raise ValueError("agent census requires a live episode")
                result = agent_census()
            elif method == "inspection":
                if params or not self.terminal or self.inspection:
                    raise ValueError("inspection requires one ended episode")
                result = begin_inspection()
                self.inspection = True
            elif method == "spawn":
                if set(params) - {"unrestricted_work"} != {
                    "argv",
                    "env",
                    "cwd",
                    "episode_primary",
                }:
                    raise ValueError(
                        "spawn requires argv, env, cwd and primary ownership"
                    )
                if self.terminal and not self.inspection:
                    raise ValueError("computer session has ended")
                primary = params["episode_primary"]
                if type(primary) is not bool or (primary and self.primary is not None):
                    raise ValueError("invalid primary process ownership")
                unrestricted_work = params.get("unrestricted_work", False)
                if type(unrestricted_work) is not bool:
                    raise ValueError("unrestricted_work must be an explicit boolean")
                if primary:
                    unrestricted_work = False
                argv, env, cwd = params["argv"], params["env"], params["cwd"]
                if (
                    type(argv) is not list
                    or not argv
                    or any(type(arg) is not str or "\x00" in arg for arg in argv)
                ):
                    raise ValueError("invalid process argument vector")
                if type(env) is not dict or any(
                    type(k) is not str or type(v) is not str for k, v in env.items()
                ):
                    raise ValueError("invalid process environment")
                if type(cwd) is not str or not Path(cwd).is_absolute():
                    raise ValueError("process working directory must be absolute")
                environment = {
                    "HOME": self.home,
                    "USER": "user",
                    "LOGNAME": "user",
                    "PATH": "/usr/local/bin:/usr/bin:/bin",
                    "LANG": "C.UTF-8",
                    "DISPLAY": ":0",
                    "XDG_RUNTIME_DIR": "/run/user/1000",
                    "DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus",
                    "XAUTHORITY": self.home + "/.Xauthority",
                }
                environment.update(env)
                environment = process_environment(environment, primary=primary)
                # Do not inherit the privileged init/service environment.
                controlled_work = not primary and not unrestricted_work
                process = subprocess.Popen(  # noqa: ASYNC220 - owns long-lived process
                    launch_argv(
                        argv,
                        self.uid,
                        self.gid,
                        work=True,
                        work_cli=controlled_work
                        and not self.product_shell_access,
                        unrestricted_work=(
                            self.product_shell_access or unrestricted_work
                        ),
                    ),
                    cwd=cwd,
                    env=environment,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    bufsize=0,
                    user=0,
                    group=0,
                    extra_groups=(),
                    start_new_session=True,
                )
                # No other watcher reaps this child before pidfd_open. Even a
                # fast-exiting child remains a zombie with the same lifetime.
                try:
                    pidfd = os.pidfd_open(process.pid, 0)
                except BaseException:
                    process.kill()
                    process.wait()
                    for pipe in (process.stdin, process.stdout, process.stderr):
                        pipe.close()
                    raise
                self.processes[identity] = process
                if primary:
                    self.primary = identity
                self.input_locks[identity] = asyncio.Lock()
                self.output_locks[identity] = {
                    "stdout": asyncio.Lock(),
                    "stderr": asyncio.Lock(),
                }
                os.set_blocking(process.stdin.fileno(), False)
                self.task(self.output(identity, "stdout", process.stdout))
                self.task(self.output(identity, "stderr", process.stderr))
                self.task(self.exited(identity, process, pidfd))
                result = {"process": identity, "pid": process.pid}
            else:
                process_id = params.get("process")
                if process_id not in self.processes:
                    raise ValueError("unknown native process lifetime")
                process = self.processes[process_id]
                if method == "stdin" and set(params) == {"process", "data"}:
                    data = base64.b64decode(params["data"], validate=True)
                    async with self.input_locks[process_id]:
                        await write_all(process.stdin.fileno(), data)
                    result = {"written": len(data)}
                elif method == "end_input" and set(params) == {"process"}:
                    async with self.input_locks[process_id]:
                        process.stdin.close()
                    result = {"closed": True}
                elif method == "signal" and set(params) == {"process", "signal"}:
                    sig = params["signal"]
                    if type(sig) is not int or not 0 < sig < signal.NSIG:
                        raise ValueError("invalid process signal")
                    if process.poll() is not None:
                        result = {"signalled": False}
                    else:
                        if sig == signal.SIGKILL and process_id == self.primary:
                            # The endpoint runs outside this root-owned cgroup.
                            # Freeze detached descendants as well as the main
                            # process before a fatal signal can run any cleanup.
                            # SIGKILL wakes frozen tasks directly into exit, not
                            # user handlers; never thaw the ended user session.
                            if not self.workspace and self.users_frozen_ns is None:
                                self.users_frozen_ns = freeze_users()
                            self.terminal = True
                        try:
                            os.killpg(process.pid, sig)
                            result = {"signalled": True}
                        except ProcessLookupError:
                            if process.poll() is None:
                                raise
                            result = {"signalled": False}
                else:
                    raise ValueError("invalid native process operation")
            await self.emit(
                {"kind": "reply", "id": identity, "ok": True, "result": result}
            )
        except (ValueError, TypeError, OSError) as error:
            await self.emit(
                {"kind": "reply", "id": identity, "ok": False, "error": str(error)}
            )

    async def read_requests(self):
        pending = bytearray()
        while data := await read_some(self.fd):
            offset = 0
            while offset < len(data):
                end = data.find(b"\n", offset)
                boundary = len(data) if end < 0 else end
                if len(pending) + boundary - offset > 16 * 1024 * 1024:
                    raise ValueError(
                        "computer control record exceeds its transport limit"
                    )
                pending.extend(data[offset:boundary])
                if end < 0:
                    break
                self.task(self.dispatch(json.loads(pending)))
                pending.clear()
                offset = end + 1
        if pending:
            raise ValueError("computer control stream ended inside a record")

    async def run(self):
        self.failure = asyncio.get_running_loop().create_future()
        await self.emit(
            {"kind": "ready", "uid": self.uid, "gid": self.gid, "home": self.home}
        )
        reader = asyncio.create_task(self.read_requests())
        try:
            done, _ = await asyncio.wait(
                (reader, self.failure), return_when=asyncio.FIRST_COMPLETED
            )
            if self.failure in done:
                raise self.failure.result()
            await reader
        finally:
            reader.cancel()
            for process in self.processes.values():
                if process.returncode is None:
                    try:
                        os.killpg(process.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
            for task in tuple(self.tasks):
                task.cancel()
            await asyncio.gather(reader, *tuple(self.tasks), return_exceptions=True)
            for process in self.processes.values():
                process.wait()
                for pipe in (process.stdin, process.stdout, process.stderr):
                    pipe.close()


def port_path(name):
    matches = [
        entry.parent.name
        for entry in Path("/sys/class/virtio-ports").glob("*/name")
        if entry.read_text().strip() == name
    ]
    if len(matches) != 1:
        raise RuntimeError("the configured computer control device is unavailable")
    return Path("/dev") / matches[0]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port-name", default="computer-control")
    parser.add_argument("--uid", type=int, default=1000)
    parser.add_argument("--gid", type=int, default=1000)
    parser.add_argument("--home", default="/home/user")
    args = parser.parse_args()
    path = port_path(args.port_name)
    os.chmod(path, 0o600)
    descriptor = os.open(path, os.O_RDWR | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        asyncio.run(
            ProcessEndpoint(
                descriptor, uid=args.uid, gid=args.gid, home=args.home
            ).run()
        )
    finally:
        os.close(descriptor)


if __name__ == "__main__":
    main()
