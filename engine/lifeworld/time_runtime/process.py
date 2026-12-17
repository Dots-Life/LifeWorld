"""Host-owned process multiplexing over actual guest virtio queue receipts."""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from heapq import nsmallest
from pathlib import Path
import signal
from uuid import uuid4

from .channel import DeviceChannel, Kind, Receipt, complete_transaction


@dataclass(frozen=True)
class Chunk:
    data: bytes
    receipt: int
    world_time_ns: int
    eof: bool = False
    returncode: int | None = None


@dataclass(frozen=True)
class ExitReceipt:
    world_time_ns: int
    receipt: int
    returncode: int
    finalization_world_time_ns: int | None = None
    kind: str = "exit"


def world_iso(timestamp):
    seconds, nanoseconds = divmod(timestamp, 1_000_000_000)
    return (
        datetime.fromtimestamp(seconds, timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
        + f".{nanoseconds:09d}+00:00"
    )


class ProcessChannel:
    def __init__(
        self, service, identity, log_dir, *, episode_primary=False, fresh_world=True
    ):
        self.service, self.identity = service, identity
        self.clock = service.device.clock
        self.pid = None
        self.returncode = None
        self.outputs = asyncio.Queue()
        self.exit = asyncio.get_running_loop().create_future()
        self.failure = None
        self.receipts = set()
        self.eof = set()
        self.log_dir = log_dir
        self.lines = 0
        self.logs = {}
        self.input_lock = asyncio.Lock()
        self.input_ended = False
        self.closed = False
        self.episode_primary = episode_primary
        self.fresh_world = fresh_world
        self.finalization = None
        if log_dir is not None:
            log_dir.mkdir(parents=True, exist_ok=False)
            for stream, name in (
                ("stdout", "stdout.jsonl"),
                ("stderr", "stderr.txt"),
                ("timing", "stdout.timing.jsonl"),
            ):
                self.logs[stream] = (log_dir / name).open("xb", buffering=0)

    def record(self, stream, data, output):
        if not self.logs:
            return
        self.logs[stream].write(data)
        if stream != "stdout":
            return
        # A line becomes observable in the chunk containing its newline. The
        # raw stream is already persisted; retaining/copying unfinished lines
        # here adds quadratic work for large SDK messages without any evidence.
        for _ in range(data.count(b"\n")):
            self.lines += 1
            self.logs["timing"].write(
                json.dumps(
                    {
                        "line": self.lines,
                        "world_time": world_iso(output.world_time_ns),
                        "host_observed_at": datetime.now(timezone.utc).isoformat(),
                        "source_id": f"native:{self.identity}:stdout:{output.receipt}:{self.lines}",
                    },
                    separators=(",", ":"),
                ).encode()
                + b"\n"
            )

    async def send(self, data):
        if type(data) is not bytes or not data:
            raise ValueError("process input requires nonempty bytes")
        return await complete_transaction(self._send(data))

    async def _send(self, data):
        async with self.input_lock:
            if self.input_ended:
                raise RuntimeError("process input has already ended")
            _, receipt = await self.service.request(
                "stdin",
                {
                    "process": self.identity,
                    "data": base64.b64encode(data).decode(),
                },
                fresh_world=self.fresh_world,
            )
            return receipt

    async def receive(self):
        if self.episode_primary or not self.outputs.empty():
            value = await self.outputs.get()
        else:
            waiting = asyncio.create_task(self.outputs.get())
            try:
                done, _ = await asyncio.wait(
                    (waiting, self.service.terminal_signal),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if waiting not in done:
                    raise EpisodeEndedError("Computer session has ended")
                value = waiting.result()
            finally:
                if not waiting.done():
                    waiting.cancel()
                    await asyncio.gather(waiting, return_exceptions=True)
        if value is None:
            self.outputs.put_nowait(None)
            raise RuntimeError("native process channel failed") from self.failure
        return value

    async def acknowledge(self, receipt):
        if receipt not in self.receipts:
            raise ValueError("output receipt does not belong to this process")
        self.receipts.remove(receipt)
        await self.service.device.acknowledge(receipt)

    async def end_input(self):
        return await complete_transaction(self._end_input())

    async def wait_exit(self):
        if not self.episode_primary and not self.exit.done():
            done, _ = await asyncio.wait(
                (self.exit, self.service.terminal_signal),
                return_when=asyncio.FIRST_COMPLETED,
            )
            if self.exit not in done:
                raise EpisodeEndedError("Computer session has ended")
        return await asyncio.shield(self.exit)

    async def _end_input(self):
        async with self.input_lock:
            if self.input_ended:
                raise RuntimeError("process input has already ended")
            _, receipt = await self.service.request(
                "end_input",
                {"process": self.identity},
                fresh_world=self.fresh_world,
            )
            self.input_ended = True
            return receipt

    async def close(self, *, force=False):
        """Stop an owned process and retain its native exit/reap receipt."""
        if type(force) is not bool:
            raise ValueError("native force-close requires an explicit boolean")
        return await complete_transaction(self._close(force=force))

    async def _close(self, *, force):
        async with self.clock.operation(
            "process-close:" + uuid4().hex,
            # Killing/reaping is lifecycle work, not a new business input.
            # A fresh World admission can await an Actor before SIGKILL is even
            # sent. Primary finalization still owns its separate fresh cut.
            fresh_world=False,
        ):
            if not self.exit.done():
                if self.service.terminal and not self.service.inspection:
                    self.closed = True
                    for receipt in tuple(self.receipts):
                        await self.acknowledge(receipt)
                    raise EpisodeEndedError("Computer session has ended")
                try:
                    # A final main-session result cannot grant the CLI a TERM
                    # cleanup turn in which to restart model/background work.
                    # The private endpoint freezes the primary's user cgroup
                    # before the kill; actual exit seals the filesystem and
                    # drains output through normal receipts.
                    await self.service.request(
                        "signal",
                        {
                            "process": self.identity,
                            "signal": signal.SIGKILL if force else signal.SIGTERM,
                        },
                        fresh_world=False,
                    )
                except EpisodeEndedError:
                    if not self.episode_primary or not self.exit.done():
                        raise
                    # Primary exit can precede the signal RPC's reply. Its
                    # complete freeze/exit receipt is already authoritative.
                try:
                    async with asyncio.timeout(5):
                        await asyncio.shield(self.exit)
                except TimeoutError:
                    if force:
                        raise
                    await self.service.request(
                        "signal",
                        {
                            "process": self.identity,
                            "signal": signal.SIGKILL,
                        },
                        fresh_world=False,
                    )
                    async with asyncio.timeout(5):
                        await asyncio.shield(self.exit)
            return await self._retire_exited()

    async def _retire_exited(self):
        result = self.exit.result()
        self.closed = True
        # Exit is authoritative. Keep the retirement RUN owner while returning
        # existing receipts, without requesting a fresh business World cut.
        for receipt in tuple(self.receipts):
            await self.acknowledge(receipt)
        return result

    def close_logs(self):
        for stream in self.logs.values():
            stream.close()
        self.logs.clear()


class EpisodeEndedError(RuntimeError):
    """A terminal native episode cannot execute more guest work."""


class ProcessService:
    def __init__(self, device: DeviceChannel):
        self.device = device
        self.pending = {}
        self.retired_requests = set()
        self.processes = {}
        self.ready = asyncio.get_running_loop().create_future()
        self.failure = None
        self.primary_id = None
        self.terminal = False
        self.inspection = False
        self.terminal_signal = asyncio.get_running_loop().create_future()
        self.snapshot = None
        self.closing = False
        self.workspace_episode = 0
        self.lifecycle = "evaluation"
        self.workspace_exit = None
        self.on_workspace_exit = None
        self.reader = asyncio.create_task(self._read())

    def output_ownership(self):
        """Bounded private metadata; observing an owner never consumes it."""
        owners = []
        total = 0
        for process in self.processes.values():
            total += len(process.receipts)
            for receipt in nsmallest(64 - len(owners), process.receipts):
                owners.append(
                    {
                        "receipt": receipt,
                        "process_id": process.identity,
                        "log_id": process.log_dir.name if process.log_dir else None,
                        "pid": process.pid,
                        "closed": process.closed,
                        "exited": process.returncode is not None,
                        "eof": sorted(process.eof),
                    }
                )
        return {
            "owners": owners,
            "total_receipts": total,
            "truncated": total > len(owners),
        }

    async def agent_census(self):
        """Read-only guest census of the agent cgroups (I-17).

        ``fresh_world=False``: the census neither reads nor advances the
        World, so it never waits for or forces a World settlement.
        """
        result, receipt = await self.request("agent_census", {}, fresh_world=False)
        if type(result) is not dict or type(result.get("complete")) is not bool:
            raise RuntimeError("native agent census returned an invalid record")
        return {**result, "world_time_ns": receipt.world_time_ns}

    async def agent_exit_wait(self, pids):
        """Resolve when one of these agent processes exits (I-17)."""
        result, receipt = await self.request(
            "agent_exit_wait", {"pids": list(pids)}, fresh_world=False
        )
        return {**result, "world_time_ns": receipt.world_time_ns}

    async def begin_inspection(self):
        if not self.terminal or self.inspection or self.snapshot is None:
            raise RuntimeError("inspection requires one frozen episode")
        primary = self.processes[self.primary_id]
        # The immutable disk copy already exists. Retire terminal clock ownership
        # before asking the guest to execute the handoff; retaining it prevents
        # the guest from running the very command needed to leave finalization.
        if primary.finalization is not None:
            await self.device.clock.transition(
                "finish", "episode-finalization:" + primary.identity
            )
        result, _ = await self.request("inspection", {})
        if result != {"inspection": True, "previous_work_reaped": True}:
            raise RuntimeError("inspection handoff omitted its reap receipt")
        self.inspection = True
        for process in self.processes.values():
            if not process.episode_primary:
                await asyncio.wait_for(asyncio.shield(process.exit), 10)
            for receipt in tuple(process.receipts):
                await process.acknowledge(receipt)
            process.closed = True
        self.terminal_signal = asyncio.get_running_loop().create_future()
        return result

    async def abort_workspace_setup(self):
        if (
            self.lifecycle != "workspace"
            or self.primary_id is not None
            or self.terminal
        ):
            raise RuntimeError(
                "workspace setup retirement requires no primary execution"
            )
        result, _ = await self.request("workspace_abort_setup", {})
        if (
            type(result) is not dict
            or set(result) != {"kind", "work_reaped_ns"}
            or result["kind"] != "workspace_execution"
            or type(result["work_reaped_ns"]) is not int
            or result["work_reaped_ns"] <= 0
        ):
            raise RuntimeError("workspace setup lacks its actual process reap receipt")
        if self.on_workspace_exit is None:
            raise RuntimeError("workspace exit has no time eligibility owner")
        self.workspace_exit = result
        self.terminal = True
        await self.on_workspace_exit()
        self.terminal_signal.set_result(result)

    async def next_workspace_episode(self):
        """Retire one execution without freezing or replacing the computer."""
        if (
            self.lifecycle != "workspace"
            or not self.terminal
            or self.inspection
            or self.workspace_exit is None
        ):
            raise RuntimeError("workspace handoff requires one reaped execution")
        primary = (
            self.processes[self.primary_id] if self.primary_id is not None else None
        )
        if primary is not None and primary.finalization is not None:
            await self.device.clock.transition(
                "finish", "episode-finalization:" + primary.identity
            )
        episode = self.workspace_episode + 1
        result, _ = await self.request("workspace_next", {"episode": episode})
        if result != {"episode": episode, "previous_work_reaped": True}:
            raise RuntimeError("workspace handoff omitted its execution reap receipt")
        for process in self.processes.values():
            if process.closed:
                continue
            if not process.episode_primary:
                await asyncio.wait_for(asyncio.shield(process.exit), 10)
            for receipt in tuple(process.receipts):
                await process.acknowledge(receipt)
            process.closed = True
            process.close_logs()
        self.workspace_episode = episode
        self.primary_id = None
        self.terminal = False
        self.snapshot = None
        self.workspace_exit = None
        self.terminal_signal = asyncio.get_running_loop().create_future()
        return result

    async def open(
        self,
        *,
        argv,
        env,
        cwd,
        process_user,
        log_dir=None,
        episode_primary=False,
        unrestricted_work=False,
        fresh_world=True,
    ):
        if type(episode_primary) is not bool:
            raise ValueError(
                "native primary-process ownership must be explicit boolean"
            )
        if type(unrestricted_work) is not bool:
            raise ValueError("controller work mode must be an explicit boolean")
        if type(fresh_world) is not bool:
            raise ValueError("native process freshness must be an explicit boolean")
        if episode_primary:
            # The evaluated harness is always an ordinary work process. Setup
            # probes may use controller work, but privilege must not leak into
            # the process that owns the scored episode.
            unrestricted_work = False
        if process_user not in (None, "user", "1000"):
            raise ValueError("native processes must use the evaluated guest account")
        await asyncio.shield(self.ready)
        if (self.terminal and not self.inspection) or self.closing:
            raise EpisodeEndedError(
                "native episode ended; guest execution is unavailable"
            )
        identity = uuid4().hex
        if episode_primary:
            if self.primary_id is not None:
                raise RuntimeError("native episode already owns its primary process")
            self.primary_id = identity
        process = ProcessChannel(
            self,
            identity,
            Path(log_dir) if log_dir else None,
            episode_primary=episode_primary,
            # The primary starts before bootstrap completes, but all of its
            # later inputs are ordinary evaluated work and must see a fresh cut.
            fresh_world=True if episode_primary else fresh_world,
        )
        self.processes[identity] = process
        try:
            result, _ = await self.request(
                "spawn",
                {
                    "argv": argv,
                    "env": env,
                    "cwd": cwd,
                    "episode_primary": episode_primary,
                    "unrestricted_work": unrestricted_work,
                },
                identity=identity,
                fresh_world=fresh_world,
            )
        except asyncio.CancelledError:
            await complete_transaction(process.close())
            raise
        if (
            set(result) != {"process", "pid"}
            or result["process"] != identity
            or type(result["pid"]) is not int
        ):
            raise RuntimeError("native spawn returned an invalid process lifetime")
        process.pid = result["pid"]
        return process

    async def request(self, method, params, *, identity=None, fresh_world=True):
        return await complete_transaction(
            self._request(method, params, identity=identity, fresh_world=fresh_world)
        )

    async def _request(self, method, params, *, identity=None, fresh_world=True):
        identity = identity or uuid4().hex
        if (
            self.terminal
            and not self.inspection
            and method not in {"inspection", "workspace_next"}
        ):
            raise EpisodeEndedError("Computer session has ended")
        if self.failure is not None:
            raise RuntimeError("native process service has failed") from self.failure
        async with self.device.clock.operation(
            "process-rpc:" + identity, fresh_world=fresh_world
        ):
            future = asyncio.get_running_loop().create_future()
            if identity in self.pending:
                raise ValueError("duplicate native request lifetime")
            self.pending[identity] = future
            await self.device.send(
                json.dumps(
                    {
                        "id": identity,
                        "method": method,
                        "params": params,
                    },
                    separators=(",", ":"),
                ).encode()
                + b"\n",
                fresh_world=fresh_world,
            )
        # INPUT_QUEUED is the device's in-band IRQ acknowledgement: the
        # request is now guest-owned. A stdin RPC can itself wait on pipe
        # capacity while its reader sleeps, so waiting for the reply must not
        # remain a runnable host operation. Kernel/device waits own that gap.
        if identity != self.primary_id and method not in {
            "inspection",
            "workspace_next",
        }:
            done, _ = await asyncio.wait(
                (future, self.terminal_signal), return_when=asyncio.FIRST_COMPLETED
            )
            if future not in done:
                self.pending.pop(identity, None)
                self.retired_requests.add(identity)
                future.cancel()
                raise EpisodeEndedError("Computer session has ended")
        value, output = await asyncio.shield(future)
        # The native device retains output ownership from its first reply
        # byte until ACK. Acquire the consumer's owner before returning that
        # receipt, including error replies and caller cancellation.
        async with self.device.clock.operation(
            "process-reply:" + identity, fresh_world=fresh_world
        ):
            await self.device.acknowledge(output.receipt)
            if value["ok"] is not True:
                raise RuntimeError(
                    "native process operation rejected: " + value["error"]
                )
            return value["result"], Receipt(output.world_time_ns, output.receipt)

    async def _route(self, output):
        if output.kind == Kind.READY:
            await self.device.acknowledge(output.receipt)
            return
        value = json.loads(output.data)
        if type(value) is not dict or type(value.get("kind")) is not str:
            raise RuntimeError("invalid native process record")
        kind = value["kind"]
        if kind == "ready":
            if self.ready.done() or value != {
                "kind": "ready",
                "uid": 1000,
                "gid": 1000,
                "home": "/home/user",
            }:
                raise RuntimeError("unexpected native guest account identity")
            self.ready.set_result(Receipt(output.world_time_ns, output.receipt))
            await self.device.acknowledge(output.receipt)
        elif kind == "reply":
            if value.get("id") in self.retired_requests:
                self.retired_requests.remove(value["id"])
                await self.device.acknowledge(output.receipt)
                return
            future = self.pending.get(value.get("id"))
            if future is None or type(value.get("ok")) is not bool:
                raise RuntimeError("reply has no owning native request")
            expected = {"kind", "id", "ok", "result" if value["ok"] else "error"}
            if set(value) != expected:
                raise RuntimeError("invalid native reply shape")
            # Keep the actual output operation until its RPC owner consumes it.
            # Invalid replies must leave the pending owner visible so the
            # reader's failure path can resolve it instead of stranding it.
            del self.pending[value["id"]]
            future.set_result((value, output))
        else:
            process = self.processes.get(value.get("process"))
            if process is None:
                raise RuntimeError("native event has no owning process")
            if kind in {"stdout", "stderr"}:
                if set(value) != {"kind", "process", "data"} or kind in process.eof:
                    raise RuntimeError("invalid native output lifecycle")
                data = base64.b64decode(value["data"], validate=True)
                process.record(kind, data, output)
                if kind == "stdout" and not process.closed:
                    process.receipts.add(output.receipt)
                    process.outputs.put_nowait(
                        Chunk(data, output.receipt, output.world_time_ns)
                    )
                else:
                    await self.device.acknowledge(output.receipt)
            elif kind in {"stdout_eof", "stderr_eof"}:
                stream = kind.removesuffix("_eof")
                if set(value) != {"kind", "process"} or stream in process.eof:
                    raise RuntimeError("duplicate native output end")
                process.eof.add(stream)
                if stream == "stdout" and not process.closed:
                    process.receipts.add(output.receipt)
                    process.outputs.put_nowait(
                        Chunk(
                            b"",
                            output.receipt,
                            output.world_time_ns,
                            eof=True,
                            returncode=process.returncode,
                        )
                    )
                else:
                    await self.device.acknowledge(output.receipt)
            elif kind == "exit":
                if (
                    set(value) != {"kind", "process", "returncode", "snapshot"}
                    or type(value["returncode"]) is not int
                    or process.exit.done()
                ):
                    raise RuntimeError("invalid native process exit")
                process.returncode = value["returncode"]
                snapshot = value["snapshot"]
                if process.episode_primary and self.lifecycle == "workspace":
                    if (
                        type(snapshot) is not dict
                        or set(snapshot)
                        != {"kind", "observed_exit_ns", "work_reaped_ns"}
                        or snapshot["kind"] != "workspace_execution"
                        or type(snapshot["observed_exit_ns"]) is not int
                        or type(snapshot["work_reaped_ns"]) is not int
                        or not self.device.clock.epoch_ns
                        <= snapshot["observed_exit_ns"]
                        <= snapshot["work_reaped_ns"]
                        <= output.world_time_ns
                    ):
                        raise RuntimeError(
                            "workspace exit lacks its actual process reap receipt"
                        )
                elif process.episode_primary:
                    if (
                        type(snapshot) is not dict
                        or set(snapshot)
                        != {
                            "observed_exit_ns",
                            "users_frozen_ns",
                            "filesystem_frozen_ns",
                        }
                        or any(type(stamp) is not int for stamp in snapshot.values())
                        or not self.device.clock.epoch_ns
                        <= min(
                            snapshot["observed_exit_ns"], snapshot["users_frozen_ns"]
                        )
                        <= max(
                            snapshot["observed_exit_ns"], snapshot["users_frozen_ns"]
                        )
                        <= snapshot["filesystem_frozen_ns"]
                        <= output.world_time_ns
                    ):
                        error = RuntimeError(
                            "primary exit lacks a complete kernel filesystem freeze"
                        )
                        error.add_note(
                            f"exit receipt {output.receipt} at {output.world_time_ns}; "
                            f"kernel freeze timestamps: {snapshot!r}"
                        )
                        raise error
                elif snapshot is not None:
                    raise RuntimeError("non-primary process cannot freeze the session")
                if process.episode_primary and self.lifecycle == "workspace":
                    if self.on_workspace_exit is None:
                        raise RuntimeError(
                            "workspace exit has no time eligibility owner"
                        )
                    self.terminal = True
                    self.workspace_exit = dict(snapshot)
                    await self.on_workspace_exit()
                    self.terminal_signal.set_result(
                        {**snapshot, "receipt": output.receipt}
                    )
                elif process.episode_primary:
                    self.terminal = True
                    # Registered before spawn, so even immediate failure exits
                    # transfer the output owner to terminal ownership. Keep it
                    # through evidence/verifier capture until provider teardown.
                    process.finalization = await self.device.clock.transition(
                        "begin_io", "episode-finalization:" + process.identity
                    )
                    # Output ownership prevents jumps but permits paced time
                    # until the atomic finalization admission. These are two
                    # actual cuts, which may straddle a World second.
                    if process.finalization.world_time_ns < output.world_time_ns:
                        raise RuntimeError(
                            "primary finalization precedes its native exit receipt"
                        )
                    self.snapshot = {
                        **snapshot,
                        "receipt_world_time_ns": output.world_time_ns,
                        "receipt": output.receipt,
                        "finalization_world_time_ns": process.finalization.world_time_ns,
                    }
                    self.terminal_signal.set_result(self.snapshot)
                exited = ExitReceipt(
                    output.world_time_ns,
                    output.receipt,
                    process.returncode,
                    process.finalization.world_time_ns
                    if process.finalization
                    else None,
                )
                process.exit.set_result(exited)
                process.outputs.put_nowait(exited)
                await self.device.acknowledge(output.receipt)
            else:
                raise RuntimeError("unknown native process event")

    async def _read(self):
        try:
            while True:
                output = await self.device.receive()
                async with self.device.clock.operation(
                    # Routing an existing native receipt observes no World
                    # state. Business input and primary finalization acquire
                    # their own fresh admissions at the consuming boundary.
                    "process-route:" + str(output.receipt), fresh_world=False
                ):
                    try:
                        await self._route(output)
                    except Exception as error:
                        self.failure = error
                        logging.getLogger(__name__).exception(
                            "Native process routing failed at receipt %s",
                            output.receipt,
                        )
                        try:
                            await self.device.clock.abort(error)
                        except Exception:
                            pass  # Preserve the protocol error, not teardown I/O.
                        raise
        except BaseException as error:
            if self.failure is None:
                self.failure = error
                if not self.closing:
                    logging.getLogger(__name__).exception(
                        "Native process service failed"
                    )
            for future in [self.ready, *self.pending.values()]:
                if not future.done():
                    if self.closing:
                        future.cancel()
                    else:
                        future.set_exception(
                            RuntimeError("native process service ended")
                        )
            for process in self.processes.values():
                process.failure = self.failure
                process.outputs.put_nowait(None)
                if not process.exit.done():
                    if self.closing:
                        process.exit.cancel()
                    else:
                        unavailable = RuntimeError("native exit receipt unavailable")
                        unavailable.__cause__ = self.failure
                        process.exit.set_exception(unavailable)
            if isinstance(error, asyncio.CancelledError):
                raise

    async def close(self):
        self.closing = True
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)
        for process in self.processes.values():
            process.close_logs()
