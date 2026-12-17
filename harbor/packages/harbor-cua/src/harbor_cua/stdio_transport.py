"""The native SDK transport over Harbor's existing trusted exec connection."""

from __future__ import annotations

import asyncio
import base64
from collections.abc import AsyncIterator
import json
from pathlib import Path
import shlex
from typing import Any
from uuid import uuid4

from claude_agent_sdk import Transport
from harbor.environments.base import BaseEnvironment
from harbor_cua.native_process import NativeMessage, NativeProcessChannel
from harbor_cua.guest_paths import session_root


class _ChunkOwner:
    """One admitted clock operation, shared by its parser and actual consumers.

    References live on the controller event loop. The remote operation remains
    held until every reference is returned; borrowing never releases/reacquires
    time authority or creates a window in which fast-forward could occur.
    """

    def __init__(self, operation):
        self.operation = operation
        self.references = 1

    def retain(self):
        if self.references <= 0:
            raise RuntimeError("native chunk ownership has already ended")
        self.references += 1

    async def release(self):
        if self.references <= 0:
            raise RuntimeError("native chunk ownership returned twice")
        self.references -= 1
        if self.references == 0:
            await self.operation.__aexit__(None, None, None)


class _BatchReturn:
    """The server already admitted this lease before returning device ACKs."""

    def __init__(self, channel, lease_id):
        self.channel, self.lease_id = channel, lease_id

    async def __aexit__(self, *_):
        await self.channel.release_batch(self.lease_id)


class _MessageLease:
    def __init__(self, owners, identity):
        self.owners = owners
        self.identity = identity
        self._release_task: asyncio.Task | None = None
        for owner in owners:
            owner.retain()

    async def release(self):
        if self._release_task is None:
            self._release_task = asyncio.create_task(self._release_owners())
        cancelled = False
        while not self._release_task.done():
            try:
                await asyncio.shield(self._release_task)
            except asyncio.CancelledError:
                cancelled = True
        self._release_task.result()
        if cancelled:
            raise asyncio.CancelledError

    async def _release_owners(self):
        for owner in self.owners:
            await owner.release()


class RemoteStdioTransport(Transport):
    """Preserve one CLI process, with replayable output and no protocol proxy.

    stdin/stdout are native SDK messages. This class never infers readiness for
    simulated-time advancement from output, polling or process inspection.
    """

    def __init__(
        self,
        environment: BaseEnvironment,
        *,
        argv: list[str],
        env: dict[str, str],
        cwd: str,
        root: str | None = None,
        process_user: str | None = None,
    ) -> None:
        self.environment = environment
        self.root = root or session_root(str(uuid4()))
        self.script = self.root + "/stdio_bridge.py"
        self.config = {
            "argv": argv,
            "env": env,
            "cwd": cwd,
            "user": str(process_user or environment.default_user or "root"),
        }
        self.owner = environment.evaluator_runtime_user()
        self._job: asyncio.Task | None = None
        self._ready = False
        self._prepared = False
        self._serial = 0
        self._write_lock = asyncio.Lock()
        self.native_pid: int | None = None
        self._native_factory = getattr(environment, "open_native_process", None)
        self._channel: NativeProcessChannel | None = None
        self._retained = set()
        self._control_holds = {}
        self._result_holds = {}
        self._expected_user_echoes = set()
        self._user_echo_holds = {}
        self._result_world_times = {}
        self._message_world_times = {}
        self.exit_receipt = None
        self.stdin_close_receipt = None
        self._input_receipts = {}
        self._initial_input_completed = False
        self._aborted = False
        self._native_reader_started = False
        self._abandoned_owners = []
        self.force_close_on_exit = False

    async def _exchange(self, request: dict, *, timeout: int = 60) -> dict:
        encoded = base64.b64encode(json.dumps(request).encode()).decode()
        result = await self.environment.exec_capture_output(
            "python3 "
            + shlex.quote(self.script)
            + " exchange "
            + shlex.quote(self.root)
            + " "
            + shlex.quote(encoded),
            user=self.owner,
            timeout_sec=timeout,
        )
        if result.return_code != 0:
            raise RuntimeError("native transport exchange failed")
        response = json.loads(result.stdout or "")
        if response.get("ok") is not True:
            raise RuntimeError(
                "native transport rejected operation: " + str(response.get("error"))
            )
        return response["result"]

    async def prepare(self) -> None:
        """Stage transport before the environment seals its setup privileges."""
        if self._prepared:
            raise RuntimeError("native transport was already prepared")
        if callable(self._native_factory):
            self._prepared = True
            return
        result = await self.environment.exec(
            "install -d -m 0700 -o "
            + shlex.quote(str(self.owner))
            + " "
            + shlex.quote(self.root),
            user="root",
            timeout_sec=30,
        )
        if result.return_code:
            raise RuntimeError("cannot create private native transport")
        for target, data in (
            (self.script, Path(__file__).with_name("stdio_bridge.py").read_bytes()),
            (self.root + "/config.json", json.dumps(self.config).encode()),
        ):
            # Setup happens before any evaluated process starts. Each first
            # write is owner-private; no persona-owned staging file is used.
            for offset in range(0, len(data), 16384):
                encoded = base64.b64encode(data[offset : offset + 16384]).decode()
                script = (
                    "import os,base64; "
                    f"fd=os.open({target!r},os.O_WRONLY|os.O_CREAT|"
                    + ("os.O_EXCL" if offset == 0 else "os.O_APPEND")
                    + f",0o600); os.write(fd,base64.b64decode({encoded!r})); os.close(fd)"
                )
                result = await self.environment.exec(
                    "python3 -c " + shlex.quote(script),
                    user=self.owner,
                    timeout_sec=30,
                )
                if result.return_code:
                    raise RuntimeError("cannot stage private native transport")
        self._prepared = True

    async def connect(self) -> None:
        if not self._prepared or self._job is not None or self._channel is not None:
            raise RuntimeError("native transport requires a prepared, unused session")
        if callable(self._native_factory):
            self._channel = await self._native_factory(
                argv=self.config["argv"],
                env=self.config["env"],
                cwd=self.config["cwd"],
                process_user=self.config["user"],
                log_dir=self.environment.trial_paths.agent_dir
                / "native-streams"
                / Path(self.root).name,
                episode_primary=True,
            )
            self.native_pid = self._channel.pid
            self._ready = True
            return
        self._job = asyncio.create_task(
            self.environment.exec(
                "python3 "
                + shlex.quote(self.script)
                + " serve "
                + shlex.quote(self.root),
                user=self.owner,
                timeout_sec=30 * 86400,
            )
        )
        try:
            # This is transport startup readiness, never time-advance authority.
            async with asyncio.timeout(30):
                while True:
                    if self._job.done():
                        await self._job
                        raise RuntimeError("native transport exited during startup")
                    exists = await self.environment.exec(
                        "test -S " + shlex.quote(self.root + "/control.sock"),
                        user=self.owner,
                        timeout_sec=10,
                    )
                    if exists.return_code == 0:
                        result = await self._exchange({"op": "ready"})
                        self.native_pid = result["pid"]
                        self._ready = True
                        return
                    await asyncio.sleep(0.05)
        except BaseException:
            await self.close()
            raise

    async def write(self, data: str) -> None:
        async with self._write_lock:
            if not self._ready:
                raise RuntimeError("native transport is not connected")
            if self._channel is not None:
                messages = [json.loads(line) for line in data.splitlines()]
                for message in messages:
                    if message.get("type") == "user" and isinstance(
                        message.get("uuid"), str
                    ):
                        self._expected_user_echoes.add(message["uuid"])
                receipt = await self._channel.send(data.encode())
                if receipt is None or type(receipt.world_time_ns) is not int:
                    raise RuntimeError(
                        "native input queue omitted its World timestamp receipt"
                    )
                self._input_receipts[asyncio.current_task()] = receipt
                # Only the actual input-device queue receipt completes a
                # native SDK control request's host processing lifetime.
                for message in messages:
                    if message.get("type") == "control_response":
                        identity = message.get("response", {}).get("request_id")
                        handle = self._control_holds.pop(identity, None)
                        if handle is None:
                            raise RuntimeError(
                                "native control response has no owned request"
                            )
                        await self.finish_message(handle)
                return
            for offset in range(0, len(data), 16384):
                self._serial += 1
                response = await self._exchange(
                    {
                        "op": "write",
                        "serial": self._serial,
                        "data": data[offset : offset + 16384],
                    }
                )
                if response != {"accepted": True}:
                    raise RuntimeError("native transport did not accept input")

    async def read_messages(self) -> AsyncIterator[dict[str, Any]]:
        if self._channel is not None:
            source = self._read_native_messages()
            try:
                async for value in source:
                    yield value
            finally:
                await source.aclose()
            return
        cursor = 0
        pending = b""
        while self._ready:
            response = await self._exchange(
                {"op": "read", "offset": cursor}, timeout=30 * 86400
            )
            data = base64.b64decode(response["data"], validate=True)
            if response["offset"] != cursor + len(data):
                raise RuntimeError("native output cursor is discontinuous")
            cursor = response["offset"]
            pending += data
            while b"\n" in pending:
                line, pending = pending.split(b"\n", 1)
                if not line.strip():
                    continue
                value = json.loads(line)
                if not isinstance(value, dict):
                    raise RuntimeError("native output is not a JSON object")
                yield value
            if len(pending) > 32 * 1024 * 1024:
                raise RuntimeError("native output message exceeds transport limit")
            if response["eof"]:
                if pending:
                    raise RuntimeError("native output ended inside a message")
                if response["returncode"] != 0:
                    raise RuntimeError("native CLI exited unsuccessfully")
                return

    async def retain_message(self, message, identity):
        """Transfer an in-flight native frame to an actual runtime consumer."""
        if self._channel is None:
            return None
        if (
            not isinstance(message, NativeMessage)
            or message.transport is not self
            or not message.processing
        ):
            raise RuntimeError(
                "native input ownership must transfer before its frame is released"
            )
        owners = getattr(message, "_chunk_owners", ())
        if not owners:
            raise RuntimeError("native frame has no admitted chunk ownership")
        handle = _MessageLease(owners, identity)
        self._retained.add(handle)
        return handle

    async def finish_message(self, handle):
        if handle is None:
            return
        if handle not in self._retained:
            raise RuntimeError("native message operation has already been returned")
        try:
            await handle.release()
        finally:
            if handle._release_task is not None and handle._release_task.done():
                self._retained.discard(handle)

    async def release_result(self, identity):
        if self._channel is None:
            return
        handle = self._result_holds.pop(identity, None)
        if handle is None:
            raise RuntimeError("native result has no owned host continuation")
        await self.finish_message(handle)

    def take_user_echo(self, identity):
        """Transfer an already-admitted native input echo to its receipt owner."""
        if self._channel is None:
            return None
        handle = self._user_echo_holds.pop(identity, None)
        if handle is None:
            raise RuntimeError("native user echo has no admitted processing lifetime")
        return handle

    def result_world_time_ns(self, identity):
        if self._channel is None:
            return None
        if identity not in self._result_world_times:
            raise RuntimeError("native result omitted its source World timestamp")
        return self._result_world_times[identity]

    def message_world_time_ns(self, identity):
        """Return the admitting World cut for a complete native JSONL event."""

        if self._channel is None:
            return None
        return self._message_world_times.get(identity)

    @staticmethod
    def _needs_schedule_world_time(value):
        event_type = value.get("type")
        if event_type == "system":
            return value.get("subtype") == "init"
        if event_type == "result":
            return value.get("origin") is not None
        if event_type == "assistant":
            return any(
                isinstance(block, dict)
                and block.get("type") == "tool_use"
                and block.get("name")
                in {"CronCreate", "CronDelete", "CronList", "ScheduleWakeup"}
                for block in value.get("message", {}).get("content", ())
            )
        if event_type == "user":
            return value.get("origin") is not None or any(
                isinstance(block, dict) and block.get("type") == "tool_result"
                for block in value.get("message", {}).get("content", ())
            )
        return False

    def input_receipt(self):
        """The current consumer's last actual queued input, never a later clock read."""
        if self._channel is None:
            return None
        receipt = self._input_receipts.get(asyncio.current_task())
        if receipt is None:
            raise RuntimeError("native input has no queue receipt")
        return receipt

    async def initial_input_sent(self):
        """Hand the provider the first task input's actual device receipt.

        The native profile calls this at submission, never at SDK initialize,
        thread creation or readiness. Other controller tasks cannot supply the
        current caller's receipt.
        """
        if self._channel is None or self._initial_input_completed:
            return
        complete = getattr(self.environment, "complete_native_bootstrap", None)
        if not callable(complete):
            raise RuntimeError("native provider omitted its initial input handoff")
        await complete(self._channel, self.input_receipt())
        self._initial_input_completed = True

    async def _owned_native_chunks(self):
        assert self._channel is not None
        while self._ready:
            batch = await self._channel.receive_batch()
            owner = None
            if batch.lease_id is not None:
                if (
                    batch.admission is None
                    or type(batch.admission.world_time_ns) is not int
                ):
                    raise RuntimeError("native batch omitted its admitted host lease")
                owner = _ChunkOwner(_BatchReturn(self._channel, batch.lease_id))
            state = {"completed": 0}
            try:
                for chunk in batch.outputs:
                    yield chunk, owner, state
            finally:
                if owner is not None:
                    if not self._aborted and state["completed"] == len(batch.outputs):
                        await owner.release()
                    else:
                        # A cancelled parser cannot silently discard a batch's
                        # suffix and release time authority. Its retained raw
                        # batch stays owned until actual process termination.
                        self._abandoned_owners.append(owner)

    async def _read_native_messages(self):
        assert self._channel is not None
        if self._native_reader_started:
            raise RuntimeError(
                "native output parser cannot restart after consuming bytes"
            )
        self._native_reader_started = True
        pending = bytearray()
        partial_holds = []
        chunks = self._owned_native_chunks()
        try:
            async for chunk, batch_owner, batch_state in chunks:
                if type(chunk.world_time_ns) is not int or chunk.world_time_ns < 0:
                    raise RuntimeError(
                        "native OUTPUT omitted its authorized World timestamp"
                    )
                if getattr(chunk, "kind", None) == "exit":
                    self.exit_receipt = chunk
                    if pending:
                        raise RuntimeError(
                            "native root exited inside an unfinished JSON frame"
                        )
                    if self._ready and chunk.returncode != 0:
                        raise RuntimeError("native process exited unsuccessfully")
                    # This ends the native root's protocol, not a claim that
                    # every descendant has closed the physical stdout pipe.
                    batch_state["completed"] += 1
                    return
                if batch_owner is None:
                    raise RuntimeError(
                        "native bytes arrived without transferred ownership"
                    )
                if batch_owner not in partial_holds:
                    batch_owner.retain()
                    partial_holds.append(batch_owner)
                    # The already-admitted new lease takes over the parser's
                    # unpublished suffix. Release only these parser references;
                    # published control/result/consumer leases retain their own.
                    # This keeps arbitrary pipe fragmentation bounded without
                    # an ownership gap or changing bytes/completion timestamps.
                    while len(partial_holds) > 1:
                        await partial_holds.pop(0).release()
                offset = 0
                while offset < len(chunk.data):
                    end = chunk.data.find(b"\n", offset)
                    boundary = len(chunk.data) if end < 0 else end
                    if len(pending) + boundary - offset > 32 * 1024 * 1024:
                        raise RuntimeError(
                            "native output message exceeds transport limit"
                        )
                    pending.extend(chunk.data[offset:boundary])
                    if end < 0:
                        break
                    line = pending
                    pending = bytearray()
                    offset = end + 1
                    if not line.strip():
                        continue
                    value = json.loads(line)
                    if not isinstance(value, dict):
                        raise RuntimeError("native output is not a JSON object")
                    # A complete native JSONL event becomes visible at the
                    # OUTPUT cut containing its final newline. Earlier fragment
                    # arrival is not the time of a complete tool/message event.
                    message = NativeMessage(
                        value, transport=self, world_time_ns=chunk.world_time_ns
                    )
                    identity = value.get("uuid")
                    if (
                        isinstance(identity, str)
                        and identity
                        and self._needs_schedule_world_time(value)
                    ):
                        self._message_world_times[identity] = chunk.world_time_ns
                    message._chunk_owners = tuple(partial_holds)
                    if value.get("type") == "control_request":
                        identity = value.get("request_id")
                        if (
                            not isinstance(identity, str)
                            or not identity
                            or identity in self._control_holds
                        ):
                            raise RuntimeError(
                                "native control request identity is invalid"
                            )
                        self._control_holds[identity] = await self.retain_message(
                            message, "control:" + identity
                        )
                    elif value.get("type") == "result":
                        identity = value.get("uuid")
                        if (
                            not isinstance(identity, str)
                            or not identity
                            or identity in self._result_holds
                        ):
                            raise RuntimeError("native result identity is invalid")
                        self._result_holds[identity] = await self.retain_message(
                            message, "result:" + identity
                        )
                        self._result_world_times[identity] = chunk.world_time_ns
                    elif (
                        value.get("type") == "user"
                        and value.get("uuid") in self._expected_user_echoes
                    ):
                        identity = value["uuid"]
                        self._expected_user_echoes.remove(identity)
                        self._user_echo_holds[identity] = await self.retain_message(
                            message, "input-echo:" + identity
                        )
                    try:
                        yield message
                    finally:
                        message.processing = False
                if not pending:
                    while partial_holds:
                        await partial_holds.pop(0).release()
                batch_state["completed"] += 1
                if chunk.eof:
                    if pending:
                        raise RuntimeError(
                            "native process ended without a complete successful stream"
                        )
                    if self._ready:
                        exit_receipt = await self._channel.wait_exit()
                        self.exit_receipt = exit_receipt
                        if self._ready and exit_receipt.returncode != 0:
                            raise RuntimeError("native process exited unsuccessfully")
                    return
        except BaseException as error:
            if not isinstance(error, (GeneratorExit, asyncio.CancelledError)):
                self._aborted = True
                await self._channel.clock.abort(error)
            raise
        finally:
            await chunks.aclose()
            if not self._aborted:
                if pending:
                    self._abandoned_owners.extend(partial_holds)
                else:
                    while partial_holds:
                        await partial_holds.pop(0).release()

    async def end_input(self) -> None:
        if self._ready:
            if self._channel is not None:
                self.stdin_close_receipt = await self._channel.end_input()
            else:
                await self._exchange({"op": "end_input"})

    def is_ready(self) -> bool:
        return self._ready

    async def close(self, *, force: bool = False) -> None:
        force = force or self.force_close_on_exit
        self._ready = False
        if self._channel is not None:
            if self._aborted:
                # A failed native owner must not be turned into normal finish.
                # The environment's fail-stop teardown owns the whole guest.
                return
            self.exit_receipt = (
                await self._channel.close(force=True)
                if force
                else await self._channel.close()
            )
            if (
                self.exit_receipt is None
                or type(self.exit_receipt.world_time_ns) is not int
            ):
                raise RuntimeError("native exit omitted its World timestamp receipt")
            for handle in tuple(self._retained):
                await self.finish_message(handle)
            while self._abandoned_owners:
                await self._abandoned_owners.pop(0).release()
            self._control_holds.clear()
            self._result_holds.clear()
            self._user_echo_holds.clear()
            return
        if self._job is None:
            return
        try:
            if not self._job.done():
                await self._exchange(
                    {"op": "close", **({"force": True} if force else {})}, timeout=10
                )
            result = await asyncio.wait_for(asyncio.shield(self._job), 20)
            if result.return_code:
                raise RuntimeError("native transport failed while closing")
        finally:
            if not self._job.done():
                self._job.cancel()
                try:
                    await self._job
                except asyncio.CancelledError:
                    pass
