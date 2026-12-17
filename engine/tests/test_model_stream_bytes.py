"""Wire-chunk invariance and explicit terminal failure of the real dump hook."""

import asyncio
import base64
from types import SimpleNamespace

import pytest

from lifeworld.model_service.callback import ModelDump, StreamEvents


WIRE = (
    'data: {"type":"content_block_delta","delta":{"text":"确认🙂"}}\r\n\r\n'
    'data: {"type":"message_stop"}\r\n\r\n'
).encode()


def test_utf8_and_sse_invariant_at_every_byte_boundary():
    expected = [
        {"type": "content_block_delta", "delta": {"text": "确认🙂"}},
        {"type": "message_stop"},
    ]
    for split in range(len(WIRE) + 1):
        parser = StreamEvents()
        actual = []
        for part in (WIRE[:split], WIRE[split:]):
            actual.extend(parser.feed(parser.decode(part)))
        parser.finish()
        assert actual == expected
    parser = StreamEvents()
    actual = []
    for value in WIRE:
        actual.extend(parser.feed(parser.decode(bytes([value]))))
    parser.finish()
    assert actual == expected


@pytest.mark.parametrize(
    "suffix,error",
    [
        (b"\xe7", UnicodeDecodeError),
        (b"\xff", UnicodeDecodeError),
        (b"data: {", ValueError),
    ],
)
def test_bad_encoding_and_incomplete_frame_fail(suffix, error):
    parser = StreamEvents()
    with pytest.raises(error):
        parser.feed(parser.decode(suffix))
        parser.finish()


def run_hook(monkeypatch, chunks, *, cancel=False, fail_evidence=False):
    records = []

    async def record(identity, kind, **data):
        if fail_evidence and kind == "stream_bytes":
            raise OSError("diagnostic write failure")
        records.append({"kind": kind, **data})

    monkeypatch.setattr("lifeworld.model_service.callback._record_async", record)

    async def upstream():
        for chunk in chunks:
            yield chunk
        if cancel:
            raise asyncio.CancelledError()

    async def consume():
        return [
            chunk
            async for chunk in ModelDump().async_post_call_streaming_iterator_hook(
                SimpleNamespace(metadata={}), upstream(), {}
            )
        ]

    return records, consume


def test_hook_preserves_wire_and_decoded_evidence(monkeypatch):
    chunks = [WIRE[i : i + 1] for i in range(len(WIRE))]
    records, consume = run_hook(monkeypatch, chunks)
    assert b"".join(asyncio.run(consume())) == b"".join(chunks)
    assert (
        b"".join(
            base64.b64decode(row["data"])
            for row in records
            if row["kind"] == "stream_bytes"
        )
        == WIRE
    )
    assert (
        "".join(row["event"] for row in records if row["kind"] == "stream")
        == WIRE.decode()
    )
    assert records[-1]["delivery"] == "complete"
    assert records[-1]["terminal"] and records[-1]["parse_complete"]


@pytest.mark.parametrize(
    "chunks,cancel,fail_evidence,exception,category",
    [
        (
            [WIRE.split(b'data: {"type":"message_stop"}')[0]],
            False,
            False,
            ValueError,
            "upstream_premature_eof",
        ),
        (
            [b"\xe7"],
            False,
            False,
            UnicodeDecodeError,
            "invalid_stream_encoding_or_frame",
        ),
        ([b"data: "], True, False, RuntimeError, "upstream_stream_cancelled"),
        ([WIRE], False, True, OSError, "evidence_write_failed"),
    ],
)
def test_stream_faults_are_owned(
    monkeypatch, chunks, cancel, fail_evidence, exception, category
):
    records, consume = run_hook(
        monkeypatch, chunks, cancel=cancel, fail_evidence=fail_evidence
    )
    with pytest.raises(exception):
        asyncio.run(consume())
    assert records[-1]["error"]["category"] == category
    assert records[-1]["delivery"] == "failed"


def test_anyio_disconnect_keeps_cancelled_stream_terminal_receipt(monkeypatch):
    import anyio

    records = []

    async def record(identity, kind, **data):
        # Every write remains a cancellation checkpoint, as in DumpWriter.
        await anyio.sleep(0)
        records.append({"kind": kind, **data})

    monkeypatch.setattr("lifeworld.model_service.callback._record_async", record)

    async def upstream():
        yield b'data: {"type":"content_block_delta","delta":{"text":"partial"}}\n\n'
        await anyio.sleep_forever()

    async def scenario():
        with anyio.CancelScope() as scope:
            stream = ModelDump().async_post_call_streaming_iterator_hook(
                SimpleNamespace(metadata={}), upstream(), {}
            )
            assert await anext(stream)
            scope.cancel()
            await anext(stream)
        assert records[-1]["kind"] == "stream_closed"
        assert records[-1]["delivery"] == "cancelled"
        assert records[-1]["terminal"] is False
        assert records[-1]["error"]["category"] == "client_cancelled"

    anyio.run(scenario)


@pytest.mark.asyncio
async def test_repeated_asyncio_cancel_waits_for_stream_terminal_write(monkeypatch):
    entered, release = asyncio.Event(), asyncio.Event()
    records = []

    async def record(identity, kind, **data):
        if kind == "stream_closed":
            entered.set()
            await release.wait()
        records.append({"kind": kind, **data})

    monkeypatch.setattr("lifeworld.model_service.callback._record_async", record)

    reading = asyncio.Event()

    async def upstream():
        yield b'data: {"type":"content_block_delta","delta":{"text":"partial"}}\n\n'
        reading.set()
        await asyncio.Event().wait()

    async def consume():
        async for _ in ModelDump().async_post_call_streaming_iterator_hook(
            SimpleNamespace(metadata={}), upstream(), {}
        ):
            pass

    task = asyncio.create_task(consume())
    await asyncio.wait_for(reading.wait(), 1)
    task.cancel()
    await asyncio.wait_for(entered.wait(), 1)
    for _ in range(2):
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert records[-1]["kind"] == "stream_closed"
    assert records[-1]["delivery"] == "cancelled"


@pytest.mark.asyncio
async def test_stream_cleanup_timeout_does_not_join_a_stuck_durable_write(monkeypatch):
    from concurrent.futures import Future
    from lifeworld.model_service import callback
    from lifeworld.model_service.io import finish_io

    write = Future()
    entered = asyncio.Event()
    rows = []

    async def record(identity, kind, **data):
        if kind == "stream_closed":
            entered.set()
            await finish_io(write)
        rows.append({"kind": kind, **data})

    monkeypatch.setattr(callback, "_record_async", record)
    monkeypatch.setattr(callback, "STREAM_CLEANUP_TIMEOUT_SEC", 0.03)

    async def upstream():
        yield WIRE

    async def consume():
        return [
            chunk
            async for chunk in ModelDump().async_post_call_streaming_iterator_hook(
                SimpleNamespace(metadata={}), upstream(), {}
            )
        ]

    task = asyncio.create_task(consume())
    await asyncio.wait_for(entered.wait(), 1)
    done, _ = await asyncio.wait({task}, timeout=0.3)
    assert task in done
    with pytest.raises(TimeoutError, match="evidence cleanup"):
        task.result()
    retained = set(callback._detached_stream_cleanups)
    assert len(retained) == 1
    assert not any(row["kind"] == "stream_closed" for row in rows)
    write.set_result(None)
    await asyncio.wait(retained, timeout=1)
    await asyncio.sleep(0)
    assert not callback._detached_stream_cleanups
