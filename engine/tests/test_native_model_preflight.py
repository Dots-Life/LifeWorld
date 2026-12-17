import importlib.util
import json
from pathlib import Path

import httpx
import pytest


@pytest.fixture
def preflight():
    path = (
        Path(__file__).resolve().parents[1]
        / "harbor/scripts/preflight_model_catalog.py"
    )
    spec = importlib.util.spec_from_file_location("native_preflight", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "endpoint,choice,tool_event,terminal",
    [
        (
            "/v1/responses",
            "auto",
            {"type": "response.output_item.added", "item": {"type": "function_call"}},
            {"type": "response.completed"},
        ),
        (
            "/v1/messages",
            {"type": "auto"},
            {"type": "content_block_start", "content_block": {"type": "tool_use"}},
            {"type": "message_stop"},
        ),
        (
            "/v1/chat/completions",
            "auto",
            {"choices": [{"delta": {"tool_calls": [{"index": 0}]}}]},
            "[DONE]",
        ),
    ],
)
@pytest.mark.parametrize("mode", ["complete", "missing_tool", "missing_terminal"])
@pytest.mark.asyncio
async def test_native_tool_choice_requires_tool_and_complete_stream(
    preflight, endpoint, choice, tool_event, terminal, mode
):
    def respond(request):
        body = json.loads(request.content)
        assert body["tool_choice"] == choice
        assert body["stream"] is True
        events = [{}]
        if endpoint == "/v1/responses":
            assert body["reasoning"] == {"effort": "medium"}
            # Responses deltas are strings; Messages input deltas are objects.
            events.append({"type": "response.output_text.delta", "delta": "OK"})
            events.append({"type": "response.created", "delta": None})
        if mode != "missing_tool":
            events.append(tool_event)
        if mode != "missing_terminal":
            events.append(terminal)
        return httpx.Response(
            200,
            text="".join(
                "data: "
                + (event if isinstance(event, str) else json.dumps(event))
                + "\n\n"
                for event in events
            ),
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        result = await preflight.probe(
            client, "http://service", "fixture", "model", endpoint
        )
    assert result["ok"] is (mode == "complete")


@pytest.mark.asyncio
async def test_keepalives_cannot_extend_the_probe_deadline(preflight, monkeypatch):
    import asyncio
    import time

    class KeepAlive(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            while True:
                yield b": keep-alive\n\n"
                await asyncio.sleep(0.003)

        async def aclose(self):
            self.closed = True

    stream = KeepAlive()
    monkeypatch.setattr(preflight, "PROBE_TIMEOUT_SECONDS", 0.05)
    started = time.monotonic()
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, stream=stream))
    ) as client:
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(
                preflight.probe(
                    client, "http://service", "fixture", "model", "/v1/messages"
                ),
                0.5,
            )
    assert time.monotonic() - started < 0.4
    assert stream.closed


@pytest.mark.asyncio
async def test_unavailable_model_does_not_hide_a_healthy_model(
    preflight, monkeypatch, tmp_path
):
    async def probe(client, url, token, model, endpoint, **kwargs):
        if model == "busy":
            raise TimeoutError("only keepalives")
        return {"ok": True, "status_code": 200, "events": 3}

    monkeypatch.setattr(preflight, "probe", probe)
    rows = [
        {
            "model_name": name,
            "litellm_params": {"model": "openai/" + name},
            "model_info": {"supported_endpoints": ["/v1/chat/completions"]},
        }
        for name in ["busy", "ready"]
    ]
    await preflight.inspect_catalog(tmp_path, "http://service", rows)
    result = json.loads((tmp_path / "availability.json").read_text())
    assert result["busy"]["protocols"] == [] and result["busy"]["unavailable_reason"]
    assert (
        result["ready"]["protocols"] == ["openai"]
        and result["ready"]["unavailable_reason"] is None
    )
