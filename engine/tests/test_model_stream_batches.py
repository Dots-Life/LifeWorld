import asyncio
import pytest
from lifeworld.model_service.stream_batches import StreamBatches


@pytest.mark.asyncio
async def test_batching_preserves_wire_and_first_fragment():
    chunks = [b"first\n"] + [b"data: a\n\n"] * 1000

    async def response():
        for chunk in chunks:
            yield chunk

    batch = StreamBatches(response())
    output = [chunk async for chunk in batch]
    assert output[0] == chunks[0]
    assert b"".join(output) == b"".join(chunks)
    assert len(output) < 20


@pytest.mark.asyncio
async def test_cancelled_buffer_remains_owned_for_evidence():
    entered = asyncio.Event()

    async def response():
        yield b"first"
        yield b"owned but not delivered"
        entered.set()
        await asyncio.Event().wait()

    batches = StreamBatches(response())
    iterator = batches.__aiter__()
    assert await anext(iterator) == b"first"
    pending = asyncio.create_task(anext(iterator))
    await entered.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert batches.take() == b"owned but not delivered"
    await iterator.aclose()


@pytest.mark.asyncio
async def test_small_pending_batch_flushes_while_upstream_stalls():
    release = asyncio.Event()

    async def response():
        yield b"first"
        yield b"partial"
        await release.wait()

    iterator = StreamBatches(response(), max_delay=0.02).__aiter__()
    assert await anext(iterator) == b"first"
    assert await asyncio.wait_for(anext(iterator), 0.3) == b"partial"
    release.set()
    with pytest.raises(StopAsyncIteration):
        await anext(iterator)
    await iterator.aclose()


@pytest.mark.asyncio
async def test_mixed_boundaries_and_upstream_error_are_preserved():
    failure = ValueError("original provider error")

    async def response():
        for value in (b"first", b"bytes", "text", {"event": "object"}, "tail"):
            yield value
        raise failure

    output = []
    with pytest.raises(ValueError) as caught:
        async for chunk in StreamBatches(response()):
            output.append(chunk)
    assert caught.value is failure
    assert output == [b"first", b"bytes", "text", {"event": "object"}, "tail"]
