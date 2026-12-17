from unittest.mock import AsyncMock

import pytest

from harbor.environments.cua import cua_client as cua_client_module
from harbor.environments.cua.cua_client import CuaClient, CuaTransportError


async def test_run_command_does_not_replay_an_ambiguous_transport_failure():
    client = CuaClient("http://cua.invalid:5000")
    post_once = AsyncMock(side_effect=CuaTransportError("ReadTimeout"))
    client._post_once = post_once

    with pytest.raises(CuaTransportError, match="after 1 attempts"):
        await client.run_command("agent --run", timeout_sec=60)

    assert post_once.await_count == 1


async def test_idempotent_run_command_can_retry_transport_failure(monkeypatch):
    client = CuaClient("http://cua.invalid:5000")
    post_once = AsyncMock(
        side_effect=[
            CuaTransportError("ReadTimeout"),
            {"success": True, "stdout": "ok", "stderr": "", "return_code": 0},
        ]
    )
    client._post_once = post_once
    monkeypatch.setattr(cua_client_module.asyncio, "sleep", AsyncMock())

    result = await client.run_command(
        "mkdir -p /tmp/x", timeout_sec=60, retry_transport=True
    )

    assert result.stdout == "ok"
    assert post_once.await_count == 2


async def test_complete_sse_event_returns_before_stream_closes():
    import asyncio
    import httpx

    class OpenStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            yield b'data: {"success": true}\n\n'
            await asyncio.Event().wait()

    response = httpx.Response(200, stream=OpenStream())
    result = await asyncio.wait_for(CuaClient._read_first_event(response), timeout=0.2)
    assert result == {"success": True}


async def test_large_sse_event_split_across_small_chunks():
    import json
    import httpx

    expected = {"image_data": "x" * (2 * 1024 * 1024)}
    payload = b": keepalive\n" + b"data: " + json.dumps(expected).encode() + b"\r\n"

    class ChunkedStream(httpx.AsyncByteStream):
        async def __aiter__(self):
            for start in range(0, len(payload), 137):
                yield payload[start : start + 137]

    assert (
        await CuaClient._read_first_event(httpx.Response(200, stream=ChunkedStream()))
        == expected
    )
