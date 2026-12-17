"""Judge transport retries and cancellation retain one owned network scope."""

import asyncio
import json
import urllib.error
import urllib.request

import httpx
import pytest

from harbor.environments.lifeworld.judge_transport import OwnedJudgeTransport
from harbor.utils.evidence_executor import verifier_io


async def call(transport, attempts, timeout=3):
    return await verifier_io(
        transport.read_response,
        urllib.request.Request(
            "http://fixture.invalid/v1/responses",
            data=b"{}",
            headers={"Authorization": "Bearer fixture"},
        ),
        timeout,
        attempts,
        on_cancel=transport.cancel,
    )


@pytest.mark.parametrize("status, expected", [(503, 2), (401, 1)])
async def test_transient_retries_and_permanent_errors_remain_distinct(status, expected):
    seen = []

    async def handler(request):
        seen.append(request)
        return httpx.Response(
            status if len(seen) == 1 else 200,
            content=b'{"ok": true}',
            headers={"x-request-id": f"fixture-{len(seen)}"},
        )

    attempts = []
    async with OwnedJudgeTransport() as transport:
        await transport._client.aclose()
        transport._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        if status == 401:
            with pytest.raises(urllib.error.HTTPError) as error:
                await call(transport, attempts)
            assert error.value.code == status
        else:
            assert json.loads(await call(transport, attempts)) == {"ok": True}
    assert len(seen) == expected
    assert len(attempts) == expected
    assert attempts[0]["status"] == status
    assert attempts[-1]["request_id"] == f"fixture-{expected}"
    assert all(r.headers["authorization"] == "Bearer fixture" for r in seen)


async def test_transient_429_retries_with_exponential_backoff_beyond_three_attempts(monkeypatch):
    seen = []
    sleeps = []

    async def fake_sleep(delay):
        sleeps.append(delay)

    monkeypatch.setattr(asyncio, "sleep", fake_sleep)

    async def handler(request):
        seen.append(request)
        if len(seen) <= 4:
            return httpx.Response(429, content=b'{"error": {"type": "tpm_limit"}}')
        return httpx.Response(200, content=b'{"ok": true}')

    attempts = []
    async with OwnedJudgeTransport() as transport:
        await transport._client.aclose()
        transport._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        assert json.loads(await call(transport, attempts, timeout=120)) == {"ok": True}
    assert len(seen) == 5
    assert [a["status"] for a in attempts] == [429, 429, 429, 429, 200]
    assert sleeps == [1, 2, 4, 8]


async def test_cancellation_aborts_retry_backoff_and_later_submissions():
    entered = asyncio.Event()
    seen = []

    async def handler(request):
        seen.append(request)
        entered.set()
        return httpx.Response(503)

    attempts = []
    async with OwnedJudgeTransport() as transport:
        await transport._client.aclose()
        transport._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        operation = asyncio.create_task(call(transport, attempts))
        await entered.wait()
        await asyncio.sleep(0)
        operation.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(operation, 0.5)
        with pytest.raises(asyncio.CancelledError):
            await call(transport, attempts)
        assert not transport._active
    assert len(seen) == 1


async def test_total_deadline_closes_network_before_reporting_timeout():
    closed = asyncio.Event()

    async def handler(request):
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    attempts = []
    async with OwnedJudgeTransport() as transport:
        await transport._client.aclose()
        transport._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with pytest.raises(TimeoutError):
            await call(transport, attempts, timeout=0.03)
        assert closed.is_set()
        assert not transport._active
    assert len(attempts) == 1
    assert attempts[0]["error"] == "CancelledError"


async def test_deadline_receipt_owns_request_even_before_response_headers(tmp_path):
    from harbor.environments.lifeworld.model_gateway import _judge_terminations

    seen = []
    joined = asyncio.Event()

    async def handler(request):
        seen.append(request.headers["x-lifeworld-judge-call-id"])
        try:
            await asyncio.Event().wait()
        finally:
            joined.set()

    path = tmp_path / "judge-terminations.json"
    attempts = []
    async with OwnedJudgeTransport(
        termination_path=path, trial="fixture", model="fixture"
    ) as transport:
        await transport._client.aclose()
        transport._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        with pytest.raises(TimeoutError):
            await call(transport, attempts, timeout=0.03)
    assert joined.is_set()
    receipt = _judge_terminations("fixture", path)
    assert len(receipt) == 1
    assert (
        receipt[0]["controller_call_id"] == seen[0] == attempts[0]["controller_call_id"]
    )
    assert receipt[0]["request_id"] == ""
    assert receipt[0]["reason"] == "judge_deadline"
    assert receipt[0]["controller_joined_at"] >= receipt[0]["requested_at"]


@pytest.mark.parametrize(
    "usage_choices",
    [
        [],
        [
            {
                "index": 0,
                "delta": {
                    "content": None,
                    "role": None,
                    "tool_calls": None,
                    "function_call": None,
                },
                "finish_reason": None,
            }
        ],
    ],
)
async def test_streaming_judge_keeps_generation_alive_and_joins_tool_arguments(
    monkeypatch,
    usage_choices,
):
    from harbor.environments.lifeworld import judge_transport

    monkeypatch.setattr(judge_transport, "READ_IDLE_TIMEOUT_SEC", 0.08)
    seen = []

    async def serve(reader, writer):
        headers = await reader.readuntil(b"\r\n\r\n")
        size = int(
            next(
                line.split(b":", 1)[1]
                for line in headers.splitlines()
                if line.lower().startswith(b"content-length:")
            )
        )
        seen.append(json.loads(await reader.readexactly(size)))
        writer.write(
            b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nConnection: close\r\n\r\n"
        )
        frames = [
            {"role": "assistant", "reasoning_content": "evaluating"},
            {"reasoning_content": " evidence"},
            {
                "tool_calls": [
                    {
                        "index": 0,
                        "id": "rubric-call",
                        "type": "function",
                        "function": {"name": "submit_rubric", "arguments": '{"score":'},
                    }
                ]
            },
            {"tool_calls": [{"index": 0, "function": {"arguments": "1}"}}]},
        ]
        try:
            for delta in frames:
                event = {
                    "id": "judge-one",
                    "model": "fixture",
                    "choices": [{"index": 0, "delta": delta, "finish_reason": None}],
                }
                writer.write(("data: " + json.dumps(event) + "\n\n").encode())
                await writer.drain()
                await asyncio.sleep(0.04)
            writer.write(
                b'data: {"id":"judge-one","model":"fixture","choices":[{"index":0,"delta":{},"finish_reason":"tool_calls"}]}\n\n'
            )
            usage = {"choices": usage_choices, "usage": {"completion_tokens": 20}}
            writer.write(
                ("data: " + json.dumps(usage) + "\n\ndata: [DONE]\n\n").encode()
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    server = await asyncio.start_server(serve, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    attempts = []
    try:
        async with OwnedJudgeTransport() as transport:
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                data=b'{"stream":true}',
                headers={"Content-Type": "application/json"},
            )
            raw = await verifier_io(
                transport.read_response,
                request,
                2,
                attempts,
                on_cancel=transport.cancel,
            )
        payload = json.loads(raw)
        message = payload["choices"][0]["message"]
        assert message["tool_calls"][0]["function"]["arguments"] == '{"score":1}'
        assert message["reasoning_content"] == "evaluating evidence"
        assert payload["usage"]["completion_tokens"] == 20
        assert len(seen) == len(attempts) == 1
        assert attempts[0]["elapsed_sec"] > 0.08
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.parametrize("terminal", [b"", b"data: [DONE]\n\n"])
async def test_partial_judge_stream_is_not_a_completion(terminal):
    async def handler(request):
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=b'data: {"choices":[{"index":0,"delta":{"content":"partial"},"finish_reason":null}]}\n\n'
            + terminal,
        )

    async with OwnedJudgeTransport() as transport:
        await transport._client.aclose()
        transport._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        request = urllib.request.Request(
            "http://fixture.invalid/v1/chat/completions", data=b'{"stream":true}'
        )
        attempts = []
        with pytest.raises(TimeoutError):
            await verifier_io(
                transport.read_response,
                request,
                2,
                attempts,
                on_cancel=transport.cancel,
            )
        assert len(attempts) == 2
        assert all(row["error"] == "IncompleteJudgeStream" for row in attempts)


async def test_usage_trailer_cannot_smuggle_output_after_completion():
    async def handler(request):
        return httpx.Response(
            200,
            headers={"Content-Type": "text/event-stream"},
            content=(
                b'data: {"choices":[{"index":0,"delta":{"content":"complete"},"finish_reason":"stop"}]}\n\n'
                b'data: {"choices":[{"index":0,"delta":{"content":"extra"},"finish_reason":null}],"usage":{"completion_tokens":20}}\n\n'
                b"data: [DONE]\n\n"
            ),
        )

    async with OwnedJudgeTransport() as transport:
        await transport._client.aclose()
        transport._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        request = urllib.request.Request(
            "http://fixture.invalid/v1/chat/completions", data=b'{"stream":true}'
        )
        with pytest.raises(
            urllib.error.URLError, match="Invalid Judge completion stream"
        ):
            await verifier_io(
                transport.read_response, request, 2, [], on_cancel=transport.cancel
            )
