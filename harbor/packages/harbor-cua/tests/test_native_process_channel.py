"""Causal handoff tests at actual provider/consumer queue boundaries."""

import asyncio
import json
from types import SimpleNamespace

import pytest

from harbor_cua.native_process import (
    NativeChunk,
    NativeInputReceipt,
    NativeExitReceipt,
    NativeOutputBatch,
)
from harbor_cua.stdio_transport import RemoteStdioTransport


class Clock:
    def __init__(self):
        self.active = set()

    def operation(self, identity):
        assert identity not in self.active
        self.active.add(identity)
        clock = self

        class Operation:
            async def __aenter__(self):
                assert identity in clock.active
                return self

            async def __aexit__(self, *_):
                clock.active.remove(identity)

        return Operation()

    async def abort(self, error):
        self.failure = error


class Channel:
    pid = 7
    returncode = None

    def __init__(self, chunks):
        self.clock = Clock()
        self.chunks = iter(chunks)
        self.acks = []
        self.inputs = []
        self.closed = False
        self.batch_operations = {}
        self.returned_batches = set()

    async def receive(self):
        return next(self.chunks)

    async def receive_batch(self):
        chunk = next(self.chunks)
        if isinstance(chunk, NativeExitReceipt):
            return NativeOutputBatch((chunk,), None, None)
        lease_id = "batch-" + str(chunk.receipt)
        operation = self.clock.operation(lease_id)
        await operation.__aenter__()
        self.batch_operations[lease_id] = operation
        await self.acknowledge(chunk.receipt)
        return NativeOutputBatch(
            (chunk,), lease_id, NativeInputReceipt(chunk.world_time_ns, lease_id)
        )

    async def release_batch(self, lease_id):
        if lease_id not in self.returned_batches:
            await self.batch_operations.pop(lease_id).__aexit__(None, None, None)
            self.returned_batches.add(lease_id)

    async def acknowledge(self, receipt):
        assert self.clock.active, "device OUTPUT returned before consumer registration"
        self.acks.append(receipt)

    async def send(self, data):
        self.inputs.append((data, set(self.clock.active)))
        return NativeInputReceipt(1_790_000_000_000_000_007, len(self.inputs))

    async def end_input(self):
        return NativeInputReceipt(1_790_000_000_000_000_008, "stdin-close")

    async def wait_exit(self):
        return NativeExitReceipt(1_790_000_000_000_000_009, "exit", 0)

    async def close(self):
        self.closed = True
        return NativeExitReceipt(1_790_000_000_000_000_009, "exit", 0)


async def transport(tmp_path, chunks):
    channel = Channel(chunks)

    async def open_process(**kwargs):
        assert kwargs["log_dir"] == tmp_path / "native-streams" / "session"
        return channel

    environment = SimpleNamespace(
        default_user="user",
        evaluator_runtime_user=lambda: "control",
        trial_paths=SimpleNamespace(agent_dir=tmp_path),
        open_native_process=open_process,
    )
    value = RemoteStdioTransport(
        environment,
        argv=["claude"],
        env={},
        cwd="/home/user",
        root="/var/lib/desktop-helpers/sessions/session",
    )
    await value.prepare()
    await value.connect()
    return value, channel


@pytest.mark.asyncio
async def test_split_control_frame_keeps_ownership_until_response_is_queued(tmp_path):
    data = (
        json.dumps(
            {
                "type": "control_request",
                "request_id": "permission-1",
                "request": {"subtype": "can_use_tool"},
            }
        ).encode()
        + b"\n"
    )
    value, channel = await transport(
        tmp_path,
        [
            NativeChunk(data[:20], 1, 1_790_000_000_000_000_001),
            NativeChunk(data[20:], 2, 1_790_000_000_000_000_002),
        ],
    )
    source = value.read_messages()
    message = await anext(source)
    assert message["request_id"] == "permission-1"
    assert message.world_time_ns == 1_790_000_000_000_000_002
    assert channel.acks == [1, 2]
    await value.write(
        json.dumps(
            {
                "type": "control_response",
                "response": {"request_id": "permission-1", "subtype": "success"},
            }
        )
        + "\n"
    )
    assert channel.inputs[-1][1], "actual input must remain covered by chunk ownership"
    assert not value._control_holds
    await source.aclose()
    await value.close()
    assert not channel.clock.active


@pytest.mark.asyncio
async def test_consumer_must_take_ownership_before_frame_scope_ends(tmp_path):
    value, channel = await transport(
        tmp_path,
        [
            NativeChunk(b'{"method":"notification"}\n', 1, 1_790_000_000_000_000_003),
            NativeChunk(b"", 2, 1_790_000_000_000_000_005, eof=True, returncode=0),
        ],
    )
    source = value.read_messages()
    message = await anext(source)
    held = await value.retain_message(message, "notification-consumer")
    with pytest.raises(StopAsyncIteration):
        await anext(source)
    assert len(channel.clock.active) == 1
    with pytest.raises(RuntimeError, match="before its frame"):
        await value.retain_message(message, "late-consumer")
    await value.finish_message(held)
    await value.close()
    assert not channel.clock.active


@pytest.mark.asyncio
async def test_result_continuation_remains_owned_after_parser_moves_on(tmp_path):
    value, channel = await transport(
        tmp_path,
        [
            NativeChunk(
                b'{"type":"result","uuid":"result-1"}\n', 1, 1_790_000_000_000_000_004
            ),
            NativeChunk(b"", 2, 1_790_000_000_000_000_005, eof=True, returncode=0),
        ],
    )
    source = value.read_messages()
    await anext(source)
    with pytest.raises(StopAsyncIteration):
        await anext(source)
    assert channel.clock.active, "the consumer still owns the completed result"
    await value.release_result("result-1")
    await value.close()
    assert not channel.clock.active


@pytest.mark.asyncio
async def test_only_first_task_submission_releases_bootstrap_with_its_receipt(tmp_path):
    value, channel = await transport(tmp_path, [])
    handoffs = []

    async def complete(process, receipt):
        assert process is channel
        handoffs.append(receipt)

    value.environment.complete_native_bootstrap = complete
    await value.write('{"method":"initialize"}\n')
    assert not handoffs
    await value.write('{"method":"turn/start","params":{"text":"task"}}\n')
    expected = value.input_receipt()
    # Another task must never substitute its caller's latest receipt.
    with pytest.raises(RuntimeError, match="no queue receipt"):
        await asyncio.create_task(value.initial_input_sent())
    await value.initial_input_sent()
    assert handoffs == [expected] and expected.receipt == 2
    await value.write('{"method":"turn/start","params":{"text":"followup"}}\n')
    await value.initial_input_sent()
    assert handoffs == [expected]
    await value.close()


@pytest.mark.asyncio
async def test_failed_initial_input_handoff_cannot_be_reported_as_complete(tmp_path):
    value, channel = await transport(tmp_path, [])

    async def fail(_channel, _receipt):
        raise RuntimeError("provider rejected input")

    value.environment.complete_native_bootstrap = fail
    await value.write('{"method":"turn/start"}\n')
    with pytest.raises(RuntimeError, match="provider rejected input"):
        await value.initial_input_sent()
    assert not value._initial_input_completed
    await value.close()


@pytest.mark.asyncio
async def test_fragmented_unicode_messages_keep_bytes_and_completion_timestamps(
    tmp_path,
):
    records = [{"text": "王宁🙂" * 4096}, {"text": "下一条消息"}, {"text": ""}]
    raw = (
        b"\n".join(json.dumps(row, ensure_ascii=False).encode() for row in records)
        + b"\n"
    )
    epoch = 1_790_000_000_000_000_000
    size = 347
    chunks = [
        NativeChunk(raw[offset : offset + size], index, epoch + index)
        for index, offset in enumerate(range(0, len(raw), size), 1)
    ]
    chunks.append(NativeChunk(b"", len(chunks) + 1, epoch + len(chunks) + 1, eof=True))
    value, channel = await transport(tmp_path, chunks)
    messages = [message async for message in value.read_messages()]
    assert messages == records
    newlines = [index for index, byte in enumerate(raw) if byte == 10]
    assert [message.world_time_ns for message in messages] == [
        epoch + offset // size + 1 for offset in newlines
    ]
    assert channel.acks == list(range(1, len(chunks) + 1))
    await value.close()
    assert not channel.clock.active


@pytest.mark.asyncio
async def test_many_consumers_share_admission_without_releasing_an_early_frame(
    tmp_path,
):
    rows = [{"method": "event", "n": i} for i in range(1000)]
    data = b"".join(json.dumps(row).encode() + b"\n" for row in rows)
    value, channel = await transport(
        tmp_path,
        [
            NativeChunk(data, 1, 1790000000000000001),
            NativeChunk(b"", 2, 1790000000000000002, eof=True),
        ],
    )
    leases = []
    async for message in value.read_messages():
        leases.append(await value.retain_message(message, str(message["n"])))
        assert len(channel.clock.active) == 1
    # All 1000 actual consumers still own their work after the parser's EOF.
    assert len(channel.clock.active) == 1
    for lease in leases[:-1]:
        await value.finish_message(lease)
        assert len(channel.clock.active) == 1
    await value.finish_message(leases[-1])
    assert not channel.clock.active
    with pytest.raises(RuntimeError, match="already been returned"):
        await value.finish_message(leases[-1])
    await value.close()


@pytest.mark.asyncio
async def test_cancelled_consumer_return_and_close_share_one_release(tmp_path):
    value, channel = await transport(
        tmp_path,
        [
            NativeChunk(b'{"method":', 1, 1790000000000000001),
            NativeChunk(b'"event"}\n', 2, 1790000000000000002),
            NativeChunk(b"", 3, 1790000000000000003, eof=True),
        ],
    )
    source = value.read_messages()
    message = await anext(source)
    lease = await value.retain_message(message, "consumer")
    with pytest.raises(StopAsyncIteration):
        await anext(source)
    entered, proceed = asyncio.Event(), asyncio.Event()
    original = lease.owners[0].operation

    class SlowReturn:
        async def __aexit__(self, *args):
            entered.set()
            await proceed.wait()
            await original.__aexit__(*args)

    lease.owners[0].operation = SlowReturn()
    returning = asyncio.create_task(value.finish_message(lease))
    await entered.wait()
    returning.cancel()
    closing = asyncio.create_task(value.close())
    await asyncio.sleep(0)
    assert len(channel.clock.active) == 1
    assert not closing.done() and not returning.done()
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await returning
    await closing
    assert not channel.clock.active and not value._retained
