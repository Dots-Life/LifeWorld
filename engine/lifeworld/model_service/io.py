"""Bounded, ordered disk work for LiteLLM's mixed sync/async callback API.

Async callers wait for bounded admission and durability. Each request stays on
one FIFO lane; independent requests can write concurrently. The HTTP admission
limit reserves room for both synchronous provider callbacks and an awaited
write per request. A real disk failure still faults the service.
"""

from __future__ import annotations

import asyncio
import hashlib
import threading
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor
from typing import TypeVar

T = TypeVar("T")


async def finish_io(future: Future[T]) -> T:
    """Finish admitted work before propagating cancellation, including recancel."""
    pending = asyncio.wrap_future(future)
    cancelled = False
    while not pending.done():
        try:
            await asyncio.shield(pending)
        except asyncio.CancelledError:
            cancelled = True
    # Retrieve errors even if the request was cancelled. A failed durable write
    # must remain visible, rather than becoming an unobserved future exception.
    result = pending.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


class DumpWriter:
    def __init__(self, capacity: int = 1536, workers: int = 32):
        if capacity < 1 or workers < 1:
            raise ValueError("dump capacity and workers must be positive")
        self.request_limit = max(1, capacity // 3)
        self._async_slots = asyncio.Semaphore(self.request_limit)
        self._executors = [
            ThreadPoolExecutor(max_workers=1, thread_name_prefix=f"model-dump-{n}")
            for n in range(workers)
        ]
        self._slots = threading.BoundedSemaphore(capacity)
        self._lock = threading.Lock()
        self._failure: BaseException | None = None

    def _check(self) -> None:
        if self._failure is not None:
            raise RuntimeError("model dump writer is faulted") from self._failure

    def check_health(self) -> None:
        with self._lock:
            self._check()

    def submit(
        self, operation: Callable[..., T], *args, ordering_key=None, **kwargs
    ) -> Future[T]:
        with self._lock:
            self._check()
            if not self._slots.acquire(blocking=False):
                self._failure = RuntimeError("model dump write capacity exhausted")
                self._check()
            try:
                lane = int.from_bytes(
                    hashlib.sha256(str(ordering_key).encode()).digest()[:4]
                ) % len(self._executors)
                future = self._executors[lane].submit(
                    self._write, operation, args, kwargs
                )
            except BaseException:
                self._slots.release()
                raise
        future.add_done_callback(lambda _: self._slots.release())
        return future

    def _write(self, operation, args, kwargs):
        try:
            return operation(*args, **kwargs)
        except BaseException as error:
            with self._lock:
                self._failure = error
            raise

    async def run(
        self, operation: Callable[..., T], *args, ordering_key=None, **kwargs
    ) -> T:
        async with self._async_slots:
            result = await finish_io(
                self.submit(operation, *args, ordering_key=ordering_key, **kwargs)
            )
            with self._lock:
                self._check()
            return result

    def close(self) -> None:
        for executor in self._executors:
            executor.shutdown(wait=True)


dump_writer = DumpWriter()
