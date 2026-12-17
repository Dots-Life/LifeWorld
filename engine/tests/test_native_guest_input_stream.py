"""Control records retain byte boundaries without repeatedly copying a large input."""

import asyncio
import fcntl
import json
import os
from unittest.mock import patch

import pytest

from lifeworld.time_runtime import guest_process


async def decode(chunks):
    source = iter([*chunks, b""])
    received = []
    endpoint = object.__new__(guest_process.ProcessEndpoint)
    endpoint.fd = -1
    endpoint.dispatch = lambda value: value
    endpoint.task = received.append

    async def read(_):
        return next(source)

    with patch.object(guest_process, "read_some", read):
        await endpoint.read_requests()
    return received


@pytest.mark.asyncio
async def test_fragmented_unicode_and_multiple_records():
    values = [{"text": "王宁\n地址"}, {"method": "stdin", "data": "x" * 700_000}]
    data = b"".join(json.dumps(v, ensure_ascii=False).encode() + b"\n" for v in values)
    assert await decode([data[:11], data[11:17], data[17:43], data[43:]]) == values


@pytest.mark.asyncio
async def test_record_limit_applies_to_each_record_and_incomplete_input_fails():
    encoded = json.dumps("x" * (16 * 1024 * 1024 - 2)).encode()
    values = await decode([encoded, b"\n{}\n"])
    assert len(values[0]) == 16 * 1024 * 1024 - 2 and values[1] == {}
    with pytest.raises(ValueError, match="transport limit"):
        await decode([encoded, b" "])
    with pytest.raises(ValueError, match="inside a record"):
        await decode([b'{"unfinished":'])


@pytest.mark.asyncio
async def test_partial_writes_preserve_utf8_and_backpressure():
    output = bytearray()
    blocked = []
    attempts = 0

    def write(fd, data):
        nonlocal attempts
        assert fd == 41
        attempts += 1
        if attempts % 3 == 0:
            raise BlockingIOError()
        output.extend(data[:2])
        return min(2, len(data))

    async def ready(fd, *, writing):
        blocked.append((fd, writing))

    data = ("王宁\n" * 10).encode()
    with (
        patch.object(guest_process.os, "write", write),
        patch.object(guest_process, "ready", ready),
    ):
        await guest_process.write_all(41, data)
    assert bytes(output) == data and blocked and all(x == (41, True) for x in blocked)


@pytest.mark.asyncio
async def test_real_pipe_stdin_waits_for_reader_after_transport_can_handoff():
    read_fd, write_fd = os.pipe2(os.O_NONBLOCK | os.O_CLOEXEC)
    writing = None
    try:
        capacity = fcntl.fcntl(write_fd, fcntl.F_GETPIPE_SZ)
        data = b"x" * (capacity * 2 + 1)
        writing = asyncio.create_task(guest_process.write_all(write_fd, data))
        await asyncio.sleep(0)
        assert not writing.done()
        received = bytearray()
        async with asyncio.timeout(2):
            while len(received) < len(data):
                received.extend(await guest_process.read_some(read_fd))
            await writing
        assert received == data
    finally:
        if writing is not None:
            writing.cancel()
            await asyncio.gather(writing, return_exceptions=True)
        os.close(read_fd)
        os.close(write_fd)
