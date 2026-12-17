"""The final encoded body owns admission; in-flight measurements are not an LRU."""

import asyncio
import json

import httpx
import pytest


def test_active_provider_sizes_survive_more_than_256_concurrent_calls():
    from lifeworld.model_service.callback import ProviderBodies

    sizes = ProviderBodies()
    for index in range(300):
        sizes.record_size(
            str(index),
            len(json.dumps({"message": "x" * index}, separators=(",", ":")).encode()),
        )
    for index in range(300):
        assert sizes.pop(str(index)) == len(
            json.dumps({"message": "x" * index}, separators=(",", ":")).encode()
        )
    assert not sizes._sizes


@pytest.mark.asyncio
async def test_agent_anthropic_stream_uses_buffered_response_admission(monkeypatch):
    from lifeworld.model_service import provider_transport as module
    from lifeworld.model_service import provider_stream

    sentinel = object()
    calls = []

    class Gate:
        def __init__(self, record_response):
            self.record_response = record_response

        async def send(self, transport, request, *, identity, call_id):
            calls.append((transport, request, identity, call_id))
            return sentinel

    async def record_response(*args, **kwargs):
        return None

    identity = {"trial": "trial", "principal": "agent", "model": "model"}
    module._attempt.set((identity, "call", None, lambda *args: None, record_response))
    monkeypatch.setattr(provider_stream, "ParticipantResponseGate", Gate)
    request = httpx.Request(
        "POST",
        "https://fixture.invalid/v1/messages",
        json={"stream": True, "messages": []},
    )
    result = await module.ProviderTransport().respond(object(), request)
    assert result is sentinel
    assert calls[0][2:] == (identity, "call")


@pytest.mark.asyncio
async def test_exact_wire_boundary_and_concurrent_owners():
    from lifeworld.model_service.provider_transport import ProviderTransport

    transport = ProviderTransport()
    records = []

    async def record(identity, call_id, size, digest, limit):
        records.append((identity, call_id, size, digest, limit))

    async def send(index):
        # Deliberate Unicode escaping and spaces: compact UTF-8 is smaller.
        body = json.dumps({"message": "汉字" * index}).encode()
        limit = len(body) - (index % 2)
        transport.bind(
            identity=str(index), call_id=str(index), limit=limit, record=record
        )
        await asyncio.sleep(0)
        request = httpx.Request(
            "POST", "https://fixture.invalid/messages", content=body
        )
        if index % 2:
            response = await transport.admit(request)
            assert response.status_code == 413
        else:
            await transport.admit(request)
        assert request.content == body

    try:
        async with asyncio.TaskGroup() as group:
            for index in range(300):
                group.create_task(send(index))
        assert len(records) == 300
        assert all(
            identity == call_id
            and size == len(json.dumps({"message": "汉字" * int(identity)}).encode())
            for identity, call_id, size, _digest, _limit in records
        )
    finally:
        await transport.client.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,size,converted",
    [(400, 129, True), (413, 129, True), (400, 128, False), (401, 129, False)],
)
async def test_upstream_normalization_retains_measured_lower_bound(
    monkeypatch, status, size, converted
):
    from types import SimpleNamespace
    from lifeworld.model_service import callback

    monkeypatch.setattr(callback, "_request_limits", lambda: {"model": 128})
    callback.provider_bodies.record_size("normalization", size)
    result = await callback.ModelDump().async_post_call_failure_hook(
        {"litellm_call_id": "normalization", "model": "model"},
        SimpleNamespace(status_code=status),
        SimpleNamespace(metadata={}),
    )
    assert (result is not None) is converted
    if converted:
        assert result.status_code == 413
    assert callback.provider_bodies.pop("normalization") is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "path,stream,proven,status,expected",
    [
        ("/v1/responses", True, True, 413, 200),
        ("/v1/responses", True, False, 413, 413),
        ("/v1/responses", False, True, 413, 413),
        ("/v1/responses", True, True, 429, 429),
        ("/v1/chat/completions", True, True, 413, 413),
    ],
)
async def test_responses_capacity_boundary_preserves_unrelated_errors(
    monkeypatch, tmp_path, path, stream, proven, status, expected
):
    from lifeworld.model_service import capacity

    captured = []
    journal = []
    monkeypatch.setattr(capacity, "state_root", lambda: tmp_path)
    monkeypatch.setattr(
        capacity, "append_event", lambda *args, **kwargs: journal.append(kwargs)
    )

    async def send(message):
        captured.append(message)

    async def app(scope, receive, send):
        state = capacity.capacity_request.get()
        if state is not None:
            state.update(
                stream=stream,
                identity={
                    "trial": "t",
                    "principal": "agent",
                    "model": "m",
                    "request_id": "abc",
                },
            )
            if proven:
                state["rejection"] = (200, 100)
        await send({"type": "http.response.start", "status": status, "headers": []})
        await send({"type": "http.response.body", "body": b"original failure"})

    await capacity.ResponsesCapacityErrors(app)(
        {"type": "http", "path": path}, None, send
    )
    assert captured[0]["status"] == expected
    if expected == 200:
        assert len(journal) == 1 and journal[0]["original_http_status"] == 413
        assert b"context_length_exceeded" in captured[1]["body"]
        assert b"200 bytes > 100 bytes" in captured[1]["body"]
    else:
        assert not journal and captured[1]["body"] == b"original failure"
