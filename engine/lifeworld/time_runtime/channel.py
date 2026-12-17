"""Trusted host byte channel and causal device queue receipts."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import IntEnum
import json
from pathlib import Path
import struct
from uuid import uuid4

FRAME = struct.Struct("=IIQQ")
MAX_FRAME = 16 * 1024 * 1024


async def complete_transaction(coroutine):
    """Caller cancellation cannot abandon an already admitted native write."""
    task = asyncio.ensure_future(coroutine)
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


class Kind(IntEnum):
    DATA = 1
    ACK_OUTPUT = 2
    INPUT_QUEUED = 3
    OUTPUT = 4
    READY = 5
    OUTPUT_RETURNED = 6
    CONNECTED = 7


@dataclass(frozen=True)
class Receipt:
    world_time_ns: int
    receipt: int | str


@dataclass(frozen=True)
class DeviceOutput:
    kind: Kind
    data: bytes
    receipt: int
    world_time_ns: int


class ClockClient:
    def __init__(self, reader, writer, *, epoch_ns, world_resolution_ns):
        self.reader, self.writer = reader, writer
        self.epoch_ns = epoch_ns
        self.world_resolution_ns = world_resolution_ns
        self.lock = asyncio.Lock()

    @classmethod
    async def connect(cls, path: Path, *, epoch_ns: int, world_resolution_ns: int):
        if type(world_resolution_ns) is not int or world_resolution_ns < 1:
            raise ValueError("native clock requires authoritative World resolution")
        reader, writer = await asyncio.open_unix_connection(path)
        return cls(
            reader, writer, epoch_ns=epoch_ns, world_resolution_ns=world_resolution_ns
        )

    async def transition(self, operation, identity, *, fresh_world=True):
        if type(fresh_world) is not bool:
            raise ValueError("native admission freshness must be an explicit boolean")
        request = {"operation": operation, "identity": identity}
        if operation in {"begin", "begin_io"}:
            request["fresh_world"] = fresh_world
        async with self.lock:
            self.writer.write(json.dumps(request).encode() + b"\n")
            await self.writer.drain()
            raw = await self.reader.readline()
            if not raw:
                raise RuntimeError("native time admission connection ended")
            value = json.loads(raw)
            if (
                type(value) is not dict
                or set(value) != {"ok", "at_ns"}
                or value["ok"] is not True
                or type(value["at_ns"]) is not int
                or value["at_ns"] < 0
            ):
                raise RuntimeError("native time owner rejected admission")
            return Receipt(self.epoch_ns + value["at_ns"], identity)

    @asynccontextmanager
    async def operation(self, identity, *, atomic=False, fresh_world=True):
        admission = asyncio.create_task(
            self.transition(
                "begin_io" if atomic else "begin",
                identity,
                fresh_world=fresh_world,
            )
        )
        try:
            receipt = await asyncio.shield(admission)
        except asyncio.CancelledError:
            try:
                await complete_transaction(admission)
            finally:
                if (
                    admission.done()
                    and not admission.cancelled()
                    and admission.exception() is None
                ):
                    await complete_transaction(self.transition("finish", identity))
            raise
        try:
            yield receipt
        finally:
            await complete_transaction(self.transition("finish", identity))

    async def close(self):
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except ConnectionError:
            # The provider is already tearing down this transport. A peer loss
            # must not prevent it from closing the remaining owned resources.
            pass

    async def abort(self, error):
        try:
            await complete_transaction(
                self.transition("abort", "native-abort:" + uuid4().hex)
            )
        finally:
            await self.close()


class DeviceChannel:
    def __init__(self, reader, writer, *, clock: ClockClient):
        self.reader, self.writer, self.clock = reader, writer, clock
        self.outputs = asyncio.Queue()
        self.pending_inputs = {}
        self.pending_returns = {}
        self.unacknowledged = set()
        self.sequence = 0
        self.write_lock = asyncio.Lock()
        self.send_lock = asyncio.Lock()
        self.connected = asyncio.get_running_loop().create_future()
        self.failure = None
        self._closing = False
        self.last_world_ns = clock.epoch_ns
        self.reader_task = asyncio.create_task(self._read())

    @classmethod
    async def connect(cls, path: Path, *, clock: ClockClient):
        reader, writer = await asyncio.open_unix_connection(path)
        channel = cls(reader, writer, clock=clock)
        try:
            await asyncio.shield(channel.connected)
        except BaseException:
            await channel.close()
            raise
        return channel

    async def _write(self, kind, sequence, data=b""):
        async with self.write_lock:
            self.writer.write(FRAME.pack(kind, len(data), sequence, 0) + data)
            await self.writer.drain()

    async def _read(self):
        try:
            while True:
                header = await self.reader.readexactly(FRAME.size)
                kind, length, sequence, timestamp = FRAME.unpack(header)
                kind = Kind(kind)
                if length > MAX_FRAME or timestamp < self.last_world_ns:
                    raise RuntimeError(
                        "native device frame violates size or causal time"
                    )
                self.last_world_ns = timestamp
                data = await self.reader.readexactly(length)
                if kind == Kind.CONNECTED:
                    if self.connected.done() or sequence or data:
                        raise RuntimeError(
                            "duplicate or malformed native device connection"
                        )
                    self.connected.set_result(
                        Receipt(timestamp, "native-device-connected")
                    )
                elif kind in {Kind.OUTPUT, Kind.READY}:
                    if sequence in self.unacknowledged:
                        raise RuntimeError("native output receipt was reused")
                    self.unacknowledged.add(sequence)
                    self.outputs.put_nowait(
                        DeviceOutput(kind, data, sequence, timestamp)
                    )
                elif kind == Kind.INPUT_QUEUED:
                    future = self.pending_inputs.pop(sequence, None)
                    if future is None or data:
                        raise RuntimeError("unknown native input receipt")
                    future.set_result(Receipt(timestamp, sequence))
                elif kind == Kind.OUTPUT_RETURNED:
                    future = self.pending_returns.pop(sequence, None)
                    if future is None or data:
                        raise RuntimeError("unknown native output return")
                    future.set_result(Receipt(timestamp, sequence))
                else:
                    raise RuntimeError("unexpected native device frame direction")
        except BaseException as error:
            self.failure = error
            if not self._closing and not isinstance(error, asyncio.CancelledError):
                try:
                    await self.clock.abort(error)
                except (ConnectionError, RuntimeError):
                    pass  # A disconnected private owner already fails closed.
            for future in [
                self.connected,
                *self.pending_inputs.values(),
                *self.pending_returns.values(),
            ]:
                if not future.done():
                    future.set_exception(RuntimeError("native device disconnected"))
            self.outputs.put_nowait(None)
            if isinstance(error, asyncio.CancelledError):
                raise

    async def send(self, data: bytes, *, fresh_world: bool = True):
        if not data or not isinstance(data, bytes):
            raise ValueError("native input must contain bytes")
        if type(fresh_world) is not bool:
            raise ValueError("native input freshness must be an explicit boolean")
        return await complete_transaction(self._send(data, fresh_world=fresh_world))

    async def _send(self, data, *, fresh_world=True):
        async with self.send_lock:
            async with self.clock.operation(
                "native-input:" + uuid4().hex, fresh_world=fresh_world
            ):
                last = None
                for offset in range(0, len(data), 65536):
                    self.sequence += 1
                    future = asyncio.get_running_loop().create_future()
                    self.pending_inputs[self.sequence] = future
                    await self._write(
                        Kind.DATA, self.sequence, data[offset : offset + 65536]
                    )
                    last = await future
                return last

    async def receive(self):
        value = await self.outputs.get()
        if value is None:
            self.outputs.put_nowait(None)
            raise RuntimeError(
                "native output ended without a lifecycle receipt"
            ) from self.failure
        return value

    async def acknowledge(self, receipt: int):
        if receipt not in self.unacknowledged or receipt in self.pending_returns:
            raise ValueError(
                "native output receipt is not owned or was already returned"
            )
        future = asyncio.get_running_loop().create_future()
        self.pending_returns[receipt] = future
        return await complete_transaction(self._acknowledge(receipt, future))

    async def _acknowledge(self, receipt, future):
        await self._write(Kind.ACK_OUTPUT, receipt)
        result = await future
        self.unacknowledged.remove(receipt)
        return result

    async def close(self):
        self._closing = True
        self.writer.close()
        try:
            await self.writer.wait_closed()
        except ConnectionError:
            pass
        finally:
            await self.reader_task
