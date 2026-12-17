"""Bounded wire batching; cancellation retains every received, unpublished byte."""

import asyncio
from contextlib import suppress
import time


class UpstreamStreamCancelledError(RuntimeError):
    category = "upstream_stream_cancelled"


class StreamBatches:
    def __init__(self, response, *, max_bytes=65536, max_delay=0.05):
        self.response = response
        self.max_bytes, self.max_delay = max_bytes, max_delay
        self.pending = []
        self.size = 0
        self.started = 0

    def take(self):
        count = 1
        first = self.pending[0]
        if isinstance(first, (bytes, str)):
            while count < len(self.pending) and type(self.pending[count]) is type(
                first
            ):
                count += 1
        chunks, self.pending = self.pending[:count], self.pending[count:]
        self.size = sum(
            len(c)
            if isinstance(c, bytes)
            else len(c.encode())
            if isinstance(c, str)
            else 0
            for c in self.pending
        )
        if len(chunks) == 1:
            return chunks[0]
        return (b"" if isinstance(first, bytes) else "").join(chunks)

    def _append(self, chunk):
        if not self.pending:
            self.started = time.monotonic()
        self.pending.append(chunk)
        self.size += (
            len(chunk)
            if isinstance(chunk, bytes)
            else len(chunk.encode())
            if isinstance(chunk, str)
            else 0
        )

    async def __aiter__(self):
        queue = asyncio.Queue(maxsize=1)
        slot = asyncio.Semaphore(1)
        finished = object()
        failure = None

        async def receive():
            nonlocal failure
            iterator = self.response.__aiter__()
            try:
                while True:
                    # Reserve before reading: cancellation cannot lose a chunk
                    # between receiving it and inserting it in the owned queue.
                    await slot.acquire()
                    try:
                        chunk = await anext(iterator)
                    except StopAsyncIteration:
                        queue.put_nowait(finished)
                        return
                    queue.put_nowait(chunk)
            except asyncio.CancelledError as error:
                # A provider iterator may itself terminate with cancellation.
                # Wake the consumer too; otherwise it waits for a queue item
                # forever and the shared dump hook cannot seal stream_closed.
                task = asyncio.current_task()
                caller_cancelled = task is not None and task.cancelling() > 0
                failure = (
                    error
                    if caller_cancelled
                    else UpstreamStreamCancelledError(
                        "upstream iterator cancelled without a protocol terminal"
                    )
                )
                if not caller_cancelled:
                    failure.__cause__ = error
                if queue.empty():
                    queue.put_nowait(finished)
                if caller_cancelled:
                    raise
            except BaseException as error:
                failure = error
                queue.put_nowait(finished)
            finally:
                close = getattr(iterator, "aclose", None)
                if close is not None:
                    await close()

        producer = asyncio.create_task(receive())
        first = True
        try:
            while True:
                try:
                    if self.pending:
                        remaining = max(
                            0, self.max_delay - (time.monotonic() - self.started)
                        )
                        if remaining == 0:
                            yield self.take()
                            continue
                        chunk = await asyncio.wait_for(queue.get(), remaining)
                    else:
                        chunk = await queue.get()
                except TimeoutError:
                    yield self.take()
                    continue
                slot.release()
                if chunk is finished:
                    if self.pending:
                        yield self.take()
                    if failure is not None:
                        raise failure
                    return
                wire = isinstance(chunk, (bytes, str))
                if self.pending and (
                    not wire or type(chunk) is not type(self.pending[0])
                ):
                    # Keep this newly received chunk owned across the yield.
                    old = self.take()
                    self._append(chunk)
                    yield old
                else:
                    self._append(chunk)
                if first or not wire or self.size >= self.max_bytes:
                    first = False
                    yield self.take()
        finally:
            producer.cancel()
            with suppress(asyncio.CancelledError):
                await producer
            # Wire adapters have a stable bytes/str type. Preserve the one
            # unread fragment too; callers drain this on cancelled delivery.
            if not queue.empty():
                chunk = queue.get_nowait()
                if chunk is not finished:
                    self._append(chunk)
