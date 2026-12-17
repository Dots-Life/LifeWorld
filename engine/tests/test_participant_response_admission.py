"""Fault injection at the actual HTTP response/tool-publication boundary."""

import asyncio
import base64
import json

import httpx
import pytest

from lifeworld.model_service.provider_stream import (
    ParticipantResponseGate,
    ResponsePolicy,
)


def wire(*events):
    return b"".join(
        ("data: " + json.dumps(event) + "\n\n").encode() for event in events
    )


START = {"type": "message_start", "message": {"id": "fixture", "content": []}}
TOOL = {
    "type": "content_block_start",
    "index": 0,
    "content_block": {"type": "tool_use", "id": "call-new", "name": "pay", "input": {}},
}
PREFIX = wire(
    START,
    TOOL,
    {
        "type": "content_block_delta",
        "index": 0,
        "delta": {"type": "input_json_delta", "partial_json": '{"amount":5}'},
    },
)
COMPLETE = PREFIX + wire(
    {"type": "content_block_stop", "index": 0},
    {"type": "message_delta", "delta": {"stop_reason": "tool_use"}},
    {"type": "message_stop"},
)


class Stream(httpx.AsyncByteStream):
    def __init__(self, content, *, pause=None):
        self.content, self.pause, self.closed = content, pause, False

    async def __aiter__(self):
        yield self.content
        if self.pause:
            await self.pause.wait()

    async def aclose(self):
        self.closed = True


class Transport:
    def __init__(self, *streams):
        self.streams, self.requests = list(streams), []

    async def handle_async_request(self, request):
        self.requests.append(request.content)
        return httpx.Response(
            200,
            headers={
                "content-type": "text/event-stream",
                "x-request-id": str(len(self.requests)),
                "set-cookie": "secret",
            },
            stream=self.streams[len(self.requests) - 1],
        )


def setup_gate(**policy):
    records = []

    async def record(identity, kind, **data):
        records.append({"kind": kind, **data})

    return ParticipantResponseGate(
        record, policy=ResponsePolicy(retry_delay_sec=0, **policy)
    ), records


def request():
    # A tool committed in the preceding model request is already in history.
    return httpx.Request(
        "POST",
        "https://provider.invalid/anthropic/v1/messages",
        json={
            "stream": True,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "prior-payment",
                            "content": "paid once",
                        }
                    ],
                }
            ],
        },
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "partial", [PREFIX, PREFIX + b'data: {"type":', PREFIX + b'data: {"text":"\xe7']
)
async def test_incomplete_tool_response_is_not_published_or_executed_twice(partial):
    gate, records = setup_gate(memory_bytes=1)
    transport = Transport(Stream(partial), Stream(COMPLETE))
    incoming = request()
    response = await gate.send(
        transport, incoming, identity={"principal": "actor:default"}, call_id="call"
    )
    assert response.status_code == 200
    published = await response.aread()
    assert published == COMPLETE
    assert published.count(b'"id": "call-new"') == 1
    assert transport.requests == [incoming.content, incoming.content]
    assert all(stream.closed for stream in transport.streams)
    starts = [row for row in records if row["kind"] == "provider_response_start"]
    assert starts[0]["request_sha256"] == starts[1]["request_sha256"]
    closes = [row for row in records if row["kind"] == "provider_response_closed"]
    assert [row["delivery"] for row in closes] == ["rejected", "admitted"]
    assert closes[0]["error"]["category"] == "upstream_premature_eof"
    for start, expected in zip(starts, [partial, COMPLETE]):
        assert (
            b"".join(
                base64.b64decode(row["data"])
                for row in records
                if row["kind"] == "provider_response_bytes"
                and row["attempt_id"] == start["attempt_id"]
            )
            == expected
        )
    assert all("set-cookie" not in row.get("headers", {}) for row in records)


@pytest.mark.asyncio
async def test_agent_thinking_only_eof_is_retried_before_visibility():
    thinking_prefix = wire(
        START,
        {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "thinking", "thinking": "", "signature": ""},
        },
        {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "thinking_delta", "thinking": "Exit"},
        },
    )
    gate, records = setup_gate(memory_bytes=1)
    transport = Transport(Stream(thinking_prefix), Stream(COMPLETE))
    response = await gate.send(
        transport,
        request(),
        identity={"principal": "agent"},
        call_id="agent-call",
    )
    assert response.status_code == 200
    assert await response.aread() == COMPLETE
    assert len(transport.requests) == 2
    closes = [row for row in records if row["kind"] == "provider_response_closed"]
    assert [row["delivery"] for row in closes] == ["rejected", "admitted"]
    assert closes[0]["error"]["category"] == "upstream_premature_eof"


@pytest.mark.asyncio
async def test_no_response_or_tool_prefix_is_visible_before_terminal():
    gate, _ = setup_gate()
    release = asyncio.Event()
    stream = Stream(COMPLETE, pause=release)
    pending = asyncio.create_task(
        gate.send(Transport(stream), request(), identity={}, call_id="call")
    )
    await asyncio.sleep(0.01)
    assert not pending.done()
    release.set()
    response = await pending
    assert await response.aread() == COMPLETE


@pytest.mark.asyncio
async def test_retry_budget_exhaustion_returns_failure_without_partial_content():
    gate, records = setup_gate(attempts=2)
    transport = Transport(Stream(PREFIX), Stream(PREFIX))
    response = await gate.send(transport, request(), identity={}, call_id="call")
    assert response.status_code == 502
    assert response.json()["error"]["message"] == "upstream_premature_eof"
    assert b"call-new" not in response.content
    assert len(transport.requests) == 2
    assert all(s.closed for s in transport.streams)
    assert len([r for r in records if r["kind"] == "provider_response_closed"]) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body,category",
    [
        (PREFIX + wire({"type": "message_stop"}), "invalid_provider_message_order"),
        (b"data: broken\n\n", "invalid_provider_stream_frame"),
        (b"data: \xff\n\n", "invalid_provider_stream_frame"),
    ],
)
async def test_invalid_protocol_is_not_repaired_or_retried(body, category):
    gate, _ = setup_gate()
    transport = Transport(Stream(body))
    response = await gate.send(transport, request(), identity={}, call_id="call")
    assert response.status_code == 502
    assert response.json()["error"]["message"] == category
    assert len(transport.requests) == 1


@pytest.mark.asyncio
async def test_cancel_closes_upstream_without_retry():
    gate, records = setup_gate()
    stream = Stream(PREFIX, pause=asyncio.Event())
    transport = Transport(stream)
    pending = asyncio.create_task(
        gate.send(transport, request(), identity={}, call_id="call")
    )
    await asyncio.sleep(0.01)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert stream.closed and len(transport.requests) == 1
    assert records[-1]["error"]["category"] == "client_cancelled"


@pytest.mark.asyncio
async def test_deadline_closes_upstream_and_reports_failure():
    gate, records = setup_gate(timeout_sec=0.02)
    stream = Stream(PREFIX, pause=asyncio.Event())
    response = await gate.send(
        Transport(stream), request(), identity={}, call_id="call"
    )
    assert response.status_code == 502 and stream.closed
    assert records[-1]["error"]["category"] == "provider_response_deadline"


@pytest.mark.asyncio
async def test_spool_size_is_bounded_and_limit_failure_not_retried():
    gate, _ = setup_gate(max_bytes=10, memory_bytes=1)
    stream = Stream(COMPLETE)
    transport = Transport(stream)
    response = await gate.send(transport, request(), identity={}, call_id="call")
    assert response.status_code == 502 and stream.closed
    assert response.json()["error"]["message"] == "provider_response_limit_exceeded"
    assert len(transport.requests) == 1


@pytest.mark.asyncio
async def test_evidence_failure_never_releases_accepted_spool(monkeypatch):
    import tempfile
    from lifeworld.model_service import provider_stream

    spools = []
    original = tempfile.SpooledTemporaryFile

    def spool(**kwargs):
        result = original(**kwargs)
        spools.append(result)
        return result

    monkeypatch.setattr(provider_stream.tempfile, "SpooledTemporaryFile", spool)

    async def fail_closed(identity, kind, **data):
        if kind == "provider_response_closed":
            raise OSError("evidence publication failed")

    stream = Stream(COMPLETE)
    with pytest.raises(OSError, match="publication"):
        await ParticipantResponseGate(fail_closed).send(
            Transport(stream), request(), identity={}, call_id="call"
        )
    assert stream.closed and spools[0].closed


@pytest.mark.asyncio
async def test_http_errors_preserve_status_and_body_and_are_not_gate_retries():
    class RejectedTransport:
        def __init__(self):
            self.calls = 0

        async def handle_async_request(self, request):
            self.calls += 1
            return httpx.Response(429, json={"error": "provider rate limit"})

    gate, _ = setup_gate()
    transport = RejectedTransport()
    response = await gate.send(transport, request(), identity={}, call_id="call")
    assert response.status_code == 429
    assert response.json() == {"error": "provider rate limit"}
    assert transport.calls == 1


@pytest.mark.asyncio
async def test_cancellation_joins_spool_write_before_closing(monkeypatch):
    import tempfile
    import threading
    from lifeworld.model_service import provider_stream

    entered, release = threading.Event(), threading.Event()
    original = tempfile.SpooledTemporaryFile
    spools = []

    class SlowSpool:
        def __init__(self, **kwargs):
            self.file = original(**kwargs)
            spools.append(self)

        def write(self, chunk):
            entered.set()
            assert release.wait(5)
            assert not self.file.closed
            return self.file.write(chunk)

        def close(self):
            self.file.close()

    monkeypatch.setattr(provider_stream.tempfile, "SpooledTemporaryFile", SlowSpool)
    gate, _ = setup_gate()
    pending = asyncio.create_task(
        gate.send(Transport(Stream(COMPLETE)), request(), identity={}, call_id="call")
    )
    assert await asyncio.to_thread(entered.wait, 3)
    pending.cancel()
    await asyncio.sleep(0.01)
    assert not pending.done() and not spools[0].file.closed
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await pending
    assert spools[0].file.closed
