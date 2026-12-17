"""Provider-owned native process channel and its causal byte receipts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol


@dataclass(frozen=True)
class NativeChunk:
    data: bytes
    receipt: Any
    world_time_ns: int
    eof: bool = False
    returncode: int | None = None


@dataclass(frozen=True)
class NativeInputReceipt:
    world_time_ns: int
    receipt: Any


@dataclass(frozen=True)
class NativeExitReceipt:
    world_time_ns: int
    receipt: Any
    returncode: int
    kind: str = "exit"
    finalization_world_time_ns: int | None = None


@dataclass(frozen=True)
class NativeOutputBatch:
    outputs: tuple[NativeChunk | NativeExitReceipt, ...]
    lease_id: str | None
    admission: NativeInputReceipt | None


class NativeProcessChannel(Protocol):
    pid: int
    returncode: int | None
    clock: Any

    async def send(self, data: bytes) -> NativeInputReceipt:
        """Return after all bytes enter the actual guest input device queue."""
        ...

    async def receive(self) -> NativeChunk | NativeExitReceipt:
        """Return a chunk while its device-owned operation remains held."""
        ...

    async def acknowledge(self, receipt: Any) -> None:
        """Return one output operation after its consumer has taken ownership."""
        ...

    async def end_input(self) -> NativeInputReceipt: ...

    async def receive_batch(self) -> NativeOutputBatch:
        """Claim bounded output after device owners transfer to a host lease."""
        ...

    async def release_batch(self, lease_id: str) -> None:
        """Return the non-atomic lease when all parser/consumer references end."""
        ...

    async def wait_exit(self) -> NativeExitReceipt: ...

    async def close(self, *, force: bool = False) -> NativeExitReceipt:
        """Reap the process; force forbids a graceful phase that starts new work."""
        ...


class NativeMessage(dict):
    """A normal native JSON object with a controller-only processing lifetime."""

    def __init__(self, value, *, transport, world_time_ns: int):
        super().__init__(value)
        self.transport = transport
        self.world_time_ns = world_time_ns
        self.processing = True
        self._chunk_owners: tuple[Any, ...] = ()
