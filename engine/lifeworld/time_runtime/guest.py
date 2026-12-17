"""Native guest lifecycle on a trusted host, independent of Harbor scheduling.

The embedding provider owns external network policy, World binding and host
budgets. This class owns only its kernel/devices/COW disk and native processes.
"""

from __future__ import annotations

import asyncio
from builtins import ExceptionGroup
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import re
import signal
import sys
import time
from typing import NotRequired, TypedDict, cast

SUPPORTED_DESKTOP_LOCALES = frozenset({"zh_CN.UTF-8", "en_US.UTF-8"})
DEFAULT_DESKTOP_LOCALE = "zh_CN.UTF-8"
DEFAULT_DESKTOP_TIMEZONE = "Asia/Shanghai"
_DESKTOP_TIMEZONE_RE = re.compile(r"^[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+)*$")


def validate_desktop_locale(value: str) -> str:
    if type(value) is not str or value not in SUPPORTED_DESKTOP_LOCALES:
        raise ValueError(f"unsupported native desktop locale: {value!r}")
    return value


def validate_desktop_timezone(value: str) -> str:
    if type(value) is not str or not _DESKTOP_TIMEZONE_RE.fullmatch(value):
        raise ValueError(f"invalid native desktop timezone: {value!r}")
    return value

from .calendar import Calendar
from .channel import ClockClient, DeviceChannel, complete_transaction
from .control import ControlServer
from .memory import GuestMemory
from .process import ProcessService


class GuestHandoff(TypedDict):
    world_start_ns: int
    world_ready_ns: int
    source_receipt: int | str
    host_bootstrap_ns: int
    world_initial_input_ns: NotRequired[int]
    initial_input_receipt: NotRequired[int | str]


@dataclass(frozen=True)
class Artifact:
    path: Path
    sha256: str

    def verify(self):
        if len(self.sha256) != 64 or any(
            c not in "0123456789abcdef" for c in self.sha256
        ):
            raise ValueError("native artifact requires its exact SHA-256")
        with self.path.open("rb") as stream:
            actual = hashlib.file_digest(stream, "sha256").hexdigest()
        if actual != self.sha256:
            raise RuntimeError(f"native artifact digest mismatch: {self.path.name}")


@dataclass(frozen=True)
class PreparedGuest:
    directory: Path
    kernel: Artifact
    rootfs: Artifact
    process_device: Artifact
    network_device: Artifact

    @classmethod
    async def prepare(
        cls, directory, *, kernel, rootfs, process_device, network_device
    ):
        # All expensive preparation completes before the World is bound.
        for artifact in (kernel, rootfs, process_device, network_device):
            await asyncio.to_thread(artifact.verify)
        directory = Path(directory)
        directory.mkdir(mode=0o700, parents=False, exist_ok=False)
        return cls(directory, kernel, rootfs, process_device, network_device)


class NativeGuest:
    def __init__(self, prepared: PreparedGuest, calendar: Calendar, *, network=None):
        if calendar.roles != {1: "kernel", 2: "device", 3: "device"}:
            raise ValueError("native guest requires kernel, network and process owners")
        self.prepared, self.calendar = prepared, calendar
        # The formal provider installs this boundary before binding the World.
        # Direct construction without it is only a low-level engineering probe.
        self.network = network
        self.gateways = None
        self.directory = prepared.directory
        self.memory = GuestMemory(self.directory)
        self.control = ControlServer(
            calendar, self.directory / "control/control.sock", owner_uid=os.getuid()
        )
        self.server = None
        self.connections = set()
        self.children = []
        self._owner_receipts = {}
        self.child_logs = []
        self.watchers = []
        self.clock = self.device = self.processes = None
        self.failure = asyncio.get_running_loop().create_future()
        self.closing = False
        self._close_task = None
        self.handoff: GuestHandoff | None = None
        self._handoff_operation = None

    async def _connected(self, reader, writer):
        task = asyncio.current_task()
        self.connections.add(task)
        try:
            await self.calendar.serve(reader, writer)
        except Exception as error:
            if not self.closing and not self.failure.done():
                self.failure.set_result(error)
        finally:
            self.connections.discard(task)

    async def _spawn(self, name, *argv, ready_deadline=None):
        # A cancellation may request teardown during process creation. Join
        # creation and registration so no launched owner is abandoned.
        return await complete_transaction(
            self._spawn_owned(name, *argv, ready_deadline=ready_deadline)
        )

    async def _spawn_owned(self, name, *argv, ready_deadline=None):
        if name == "network" and self.network is not None:
            argv = self.network.wrap(argv)
        log = (self.directory / f"{name}.log").open("xb", buffering=0)
        os.fchmod(log.fileno(), 0o600)
        self.child_logs.append(log)
        receipt = self.directory / f"{name}-owner.json"
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            str(Path(__file__).with_name("process_owner.py")),
            "--receipt",
            str(receipt),
            "--parent-pid",
            str(os.getpid()),
            "--",
            *map(str, argv),
            # UML registers its console input with host epoll. A pipe remains
            # pollable and idle; /dev/null (including UML's null channel) fails
            # EPOLL_CTL_ADD with EPERM. Keep the writer until kernel teardown.
            stdin=asyncio.subprocess.PIPE
            if name == "kernel"
            else asyncio.subprocess.DEVNULL,
            stdout=log,
            stderr=asyncio.subprocess.STDOUT,
            env={
                **os.environ,
                "TMPDIR": str(self.memory.path if name == "kernel" else self.directory),
            },
            start_new_session=True,
        )
        self.children.append(child)
        self._owner_receipts[child.pid] = receipt

        async def exited():
            code = await child.wait()
            if not self.closing:
                error = RuntimeError(
                    f"native {name} exited unexpectedly with status {code}"
                )
                self.calendar.fail(error)
                if not self.failure.done():
                    self.failure.set_result(error)

        self.watchers.append(asyncio.create_task(exited()))
        # Device owners share the existing absolute bootstrap budget. Import
        # and filesystem delays must not invent a second, shorter deadline.
        deadline = (
            ready_deadline
            if ready_deadline is not None
            else asyncio.get_running_loop().time() + 10
        )
        async with asyncio.timeout_at(deadline):
            while not receipt.with_suffix(".ready").exists():
                if child.returncode is not None:
                    raise RuntimeError(
                        f"native {name} process owner failed to initialize"
                    )
                await asyncio.sleep(0.01)
        return child

    async def start(
        self,
        *,
        memory_mb=4096,
        bootstrap_timeout=60,
        desktop_locale=DEFAULT_DESKTOP_LOCALE,
        desktop_timezone=DEFAULT_DESKTOP_TIMEZONE,
    ):
        if memory_mb < 1024 or bootstrap_timeout <= 0:
            raise ValueError("invalid native guest resources")
        desktop_locale = validate_desktop_locale(desktop_locale)
        desktop_timezone = validate_desktop_timezone(desktop_timezone)
        started = time.monotonic_ns()
        stage = "control_listeners"
        bootstrap_deadline = asyncio.get_running_loop().time() + bootstrap_timeout
        try:
            async with asyncio.timeout_at(bootstrap_deadline):
                await self.control.start()
                self.server = await asyncio.start_unix_server(
                    self._connected, path=self.directory / "calendar.sock"
                )
                async with self.calendar.operation(
                    "native-guest:bootstrap", fresh_world=False
                ):
                    stage = "device_start"
                    await self._spawn(
                        "network",
                        self.prepared.network_device.path,
                        self.directory / "calendar.sock",
                        self.directory / "network.sock",
                        self.control.path,
                        ready_deadline=bootstrap_deadline,
                    )
                    await self._spawn(
                        "process",
                        self.prepared.process_device.path,
                        self.directory / "calendar.sock",
                        self.directory / "process.sock",
                        self.control.path,
                        self.directory / "host.sock",
                        ready_deadline=bootstrap_deadline,
                    )
                    while (
                        not (self.directory / "host.sock").exists()
                        or not (self.directory / "network.sock").exists()
                    ):
                        if self.failure.done():
                            raise self.failure.result()
                        await asyncio.sleep(0.01)
                    stage = "device_connect"
                    self.clock = await ClockClient.connect(
                        self.control.path,
                        epoch_ns=self.calendar.epoch_ns,
                        world_resolution_ns=self.calendar.world_resolution_ns,
                    )
                    self.device = await DeviceChannel.connect(
                        self.directory / "host.sock", clock=self.clock
                    )
                    self.processes = ProcessService(self.device)
                    stage = "memory_backing"
                    await self.memory.start(memory_mb)
                    stage = "kernel_start"
                    await self._spawn(
                        "kernel",
                        self.prepared.kernel.path,
                        f"ubda={self.directory}/disk.cow,{self.prepared.rootfs.path}",
                        "root=/dev/ubda",
                        "rw",
                        "init=/sbin/init",
                        f"mem={memory_mb}M",
                        "con0=fd:0,fd:1",
                        "printk.time=1",
                        "ttdiag=1",
                        "con=none",
                        "ssl=none",
                        f"time-travel=ext-cpu:1:{self.directory}/calendar.sock",
                        f"virtio_uml.device={self.directory}/network.sock:1",
                        f"virtio_uml.device={self.directory}/process.sock:3",
                        "umid=computer",
                        f"uml_dir={self.directory}/uml",
                        f"locale={desktop_locale}",
                        f"timezone={desktop_timezone}",
                        ready_deadline=bootstrap_deadline,
                    )
                    ready = asyncio.ensure_future(asyncio.shield(self.processes.ready))
                    stage = "guest_process_ready"
                    try:
                        done, _ = await asyncio.wait(
                            (ready, self.failure), return_when=asyncio.FIRST_COMPLETED
                        )
                        if self.failure in done:
                            raise self.failure.result()
                        receipt = ready.result()
                    finally:
                        if not ready.done():
                            ready.cancel()
                    self.handoff = {
                        "world_start_ns": self.calendar.epoch_ns,
                        "world_ready_ns": receipt.world_time_ns,
                        "source_receipt": receipt.receipt,
                        "host_bootstrap_ns": time.monotonic_ns() - started,
                    }
                    # Transfer bootstrap ownership to the provider's initial
                    # input step before returning ready. An idle desktop must
                    # not advance days before the evaluated process starts.
                    stage = "initial_input_handoff"
                    self._handoff_operation = self.calendar.operation(
                        "native-guest:initial-input", fresh_world=False
                    )
                    await self._handoff_operation.__aenter__()
            return self
        except BaseException as error:
            failed_after_ns = time.monotonic_ns() - started
            bootstrap_expired = (
                asyncio.get_running_loop().time() >= bootstrap_deadline
            )
            # Capture while the failed startup still owns its processes and
            # clock. The factory cannot return a guest object on this path.
            try:
                evidence = {
                    "stage": stage,
                    "error": type(error).__name__,
                    "message": str(error),
                    "host_elapsed_ns": failed_after_ns,
                    "host_budget_sec": bootstrap_timeout,
                    "clock": self.calendar.diagnostics(),
                    "children": [
                        {"pid": child.pid, "returncode": child.returncode}
                        for child in self.children
                    ],
                }
                evidence["host"] = {}
                for name in (
                    "loadavg",
                    "meminfo",
                    "pressure/cpu",
                    "pressure/memory",
                    "pressure/io",
                ):
                    path = Path("/proc") / name
                    if path.is_file():
                        evidence["host"][name] = path.read_text()[:16384]
                (self.directory / "startup-failure.json").write_text(
                    json.dumps(evidence, indent=2) + "\n"
                )
            except Exception as diagnostic_error:
                error.add_note(
                    f"Startup evidence failed: {type(diagnostic_error).__name__}"
                )
            try:
                await self.close()
            except Exception as close_error:
                error.add_note(f"Startup cleanup failed: {type(close_error).__name__}")
            if isinstance(error, TimeoutError):
                if bootstrap_expired:
                    message = (
                        f"native guest startup exceeded {bootstrap_timeout:g}s host budget "
                        f"at {stage}; see startup-failure.json"
                    )
                else:
                    elapsed = failed_after_ns / 1e9
                    message = (
                        f"native guest startup dependency timed out after {elapsed:.3f}s "
                        f"at {stage}: {error}; see startup-failure.json"
                    )
                raise TimeoutError(message) from error
            raise

    async def complete_bootstrap(self, input_receipt):
        if self.calendar.deadline_ns is not None and not self.calendar.deadline_supported:
            raise RuntimeError("native kernel has no world deadline capability")
        self.calendar.require_business_open()
        # start() publishes the handoff and its operation together. The cast
        # expresses that existing lifecycle invariant without inventing defaults.
        handoff = cast(GuestHandoff, self.handoff)
        if (
            self._handoff_operation is None
            or input_receipt.world_time_ns < handoff["world_ready_ns"]
        ):
            raise RuntimeError(
                "native bootstrap requires its actual initial input receipt"
            )
        handoff["world_initial_input_ns"] = input_receipt.world_time_ns
        handoff["initial_input_receipt"] = input_receipt.receipt
        await self._handoff_operation.__aexit__(None, None, None)
        self._handoff_operation = None

    def process_output_ownership(self):
        if self.processes is None:
            raise RuntimeError("native process service has not started")
        return self.processes.output_ownership()

    async def open_native_process(
        self,
        argv,
        env,
        cwd,
        process_user=None,
        log_dir=None,
        *,
        episode_primary=False,
        unrestricted_work=False,
    ):
        if self.processes is None or self.closing:
            raise RuntimeError("native guest is not available")
        return await self.processes.open(
            argv=argv,
            env=env,
            cwd=cwd,
            process_user=process_user,
            log_dir=log_dir,
            episode_primary=episode_primary,
            unrestricted_work=unrestricted_work,
            # Bootstrap owns the only not-yet-committed World interval. Native
            # process setup must be admitted inside that cut instead of waiting
            # for settlement that can only finish after the Agent is started.
            fresh_world=getattr(self, "_handoff_operation", None) is None,
        )

    async def close(self):
        if self._close_task is None:
            self._close_task = asyncio.create_task(self._close())
        await complete_transaction(self._close_task)

    async def _close(self):
        self.closing = True
        errors = []

        async def cleanup(operation):
            try:
                await operation
            except Exception as error:
                errors.append(error)

        # Provider teardown is an explicit terminal state. Stop grants before
        # removing any owner, then reap each complete process tree. The UML
        # launcher exiting does not mean its userspace RAM mappings are gone.
        self.control._closing = True
        await cleanup(self.calendar.close())
        if self.processes:
            await cleanup(self.processes.close())
        # Retire the host reader before terminating its device process. An EOF
        # caused by our own teardown must not race an unretired reader into
        # reporting an unexpected protocol failure to the closed Calendar.
        if self.device:
            await cleanup(self.device.close())
        for child in self.children:
            if child.returncode is None:
                try:
                    os.kill(child.pid, signal.SIGTERM)
                except ProcessLookupError:
                    pass
        trees_reaped = True
        if self.watchers:
            done, pending = await asyncio.wait(self.watchers, timeout=35)
            await asyncio.gather(*done, return_exceptions=True)
            if pending:
                trees_reaped = False
                errors.append(
                    TimeoutError("native process owners did not finish teardown")
                )
                # Do not SIGKILL the subreaper and orphan its mapped children.
                # The provider keeps RAM owned and reports cleanup failure.
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        for child in self.children:
            if getattr(child, "stdin", None) is not None:
                child.stdin.close()
            try:
                receipt = self._owner_receipts[child.pid]
                ownership = json.loads(receipt.read_text())
                if ownership.get("complete") is not True:
                    raise RuntimeError(f"incomplete process tree cleanup: {ownership}")
            except Exception as error:
                trees_reaped = False
                error.add_note(
                    f"native owner {child.pid} did not confirm complete reaping"
                )
                errors.append(error)
        # RAM mappings must outlive every UML child, while disk.cow and logs
        # remain available after teardown for evidence collection.
        if trees_reaped:
            await cleanup(self.memory.close())
        if self.clock:
            await cleanup(self.clock.close())
        for task in tuple(self.connections):
            task.cancel()
        await asyncio.gather(*tuple(self.connections), return_exceptions=True)
        await cleanup(self.control.close())
        if self.server:
            self.server.close()
            await cleanup(self.server.wait_closed())
        for log in self.child_logs:
            log.close()
        if self.gateways is not None:
            await cleanup(self.gateways.close())
        if self.network is not None:
            await cleanup(self.network.evidence(self.directory / "network-policy.json"))
            await cleanup(self.network.close())
        if errors:
            raise ExceptionGroup("native guest cleanup failed", errors)
