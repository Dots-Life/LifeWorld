import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock


ROOT = Path(__file__).resolve().parents[1]
MODULE_PATH = ROOT / "harbor/scripts/dots_model_adapter.py"


def load_module():
    spec = importlib.util.spec_from_file_location(
        "lifeworld_dots_model_adapter", MODULE_PATH
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


CLICK_TOOL = {
    "type": "function",
    "function": {
        "name": "computer_click",
        "description": "Click at screen coordinates.",
        "parameters": {
            "type": "object",
            "properties": {
                "x_coordinate": {"type": "integer"},
                "y_coordinate": {"type": "integer"},
                "double": {"type": "boolean"},
            },
            "required": ["x_coordinate", "y_coordinate"],
        },
    },
}


def test_upstream_payload_uses_dots_template_without_maas_tool_parsing():
    module = load_module()

    payload = module.prepare_upstream_payload(
        {
            "model": "example-model",
            "stream": True,
            "stream_options": {"include_usage": True},
            "parallel_tool_calls": True,
            "tools": [CLICK_TOOL],
            "tool_choice": {
                "type": "function",
                "function": {"name": "computer_click"},
            },
            "messages": [{"role": "user", "content": "Click 12, 34."}],
        }
    )

    assert payload["stream"] is False
    assert "stream_options" not in payload
    assert "parallel_tool_calls" not in payload
    assert "tools" not in payload
    assert "tool_choice" not in payload
    prompt = payload["messages"][0]["content"]
    assert "# Tools" in prompt
    assert "<dots_function_call>" in prompt
    assert '"name":"computer_click"' in prompt
    assert "You must call the function named computer_click." in prompt


def test_parser_preserves_typed_dots2_arguments():
    module = load_module()

    parsed = module.parse_tool_output(
        """
<dots_function_call>
<function_calls>
<invoke name="computer_click">
<parameter name="x_coordinate">123</parameter>
<parameter name="y_coordinate">456</parameter>
<parameter name="double">true</parameter>
</invoke>
</function_calls>
</dots_function_call>
""",
        [CLICK_TOOL],
    )

    assert parsed.content is None
    assert len(parsed.tool_calls) == 1
    assert parsed.tool_calls[0]["function"]["name"] == "computer_click"
    assert json.loads(parsed.tool_calls[0]["function"]["arguments"]) == {
        "x_coordinate": 123,
        "y_coordinate": 456,
        "double": True,
    }


def test_parser_does_not_expose_unregistered_tool_calls():
    module = load_module()
    content = (
        '<dots_function_call><invoke name="world_engine_admin">'
        "</invoke></dots_function_call>"
    )

    parsed = module.parse_tool_output(content, [CLICK_TOOL])

    assert parsed.tool_calls == []
    assert parsed.content == content


def test_stream_sends_tool_name_before_nonempty_arguments():
    module = load_module()
    response = module.rewrite_upstream_response(
        {
            "id": "chatcmpl-test",
            "model": "example-model",
            "choices": [
                {
                    "index": 0,
                    "message": {
                        "role": "assistant",
                        "content": (
                            '<dots_function_call><invoke name="computer_click">'
                            '<parameter name="x_coordinate">123</parameter>'
                            '<parameter name="y_coordinate">456</parameter>'
                            "</invoke></dots_function_call>"
                        ),
                    },
                    "finish_reason": "stop",
                }
            ],
        },
        [CLICK_TOOL],
    )

    events = module.stream_events(response)
    tool_deltas = [
        event["choices"][0]["delta"]["tool_calls"][0]
        for event in events
        if event.get("choices") and event["choices"][0]["delta"].get("tool_calls")
    ]

    assert tool_deltas[0]["function"] == {
        "name": "computer_click",
        "arguments": "",
    }
    assert json.loads(tool_deltas[1]["function"]["arguments"]) == {
        "x_coordinate": 123,
        "y_coordinate": 456,
    }
    assert events[-1]["choices"][0]["finish_reason"] == "tool_calls"


def test_adapter_serializes_upstream_model_requests(monkeypatch):
    module = load_module()

    class FakeClient:
        active = 0
        max_active = 0

        def __init__(self, **_kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_args):
            return None

        async def post(self, *_args, **_kwargs):
            type(self).active += 1
            type(self).max_active = max(type(self).max_active, type(self).active)
            await asyncio.sleep(0.01)
            type(self).active -= 1
            return SimpleNamespace(
                status_code=200,
                json=lambda: {
                    "id": "chatcmpl-test",
                    "model": "example-model",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "OK"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {},
                },
            )

    monkeypatch.setattr(module.httpx, "AsyncClient", FakeClient)
    app = module.create_app(
        upstream_base_url="http://maas.example/v1",
        upstream_api_key="secret",
        max_concurrency=1,
        rate_limit_retries=0,
    )
    endpoint = next(
        route.endpoint
        for route in app.routes
        if getattr(route, "path", None) == "/v1/chat/completions"
    )
    requests = [
        SimpleNamespace(
            json=AsyncMock(
                return_value={
                    "model": "example-model",
                    "messages": [{"role": "user", "content": "Hello"}],
                }
            )
        )
        for _ in range(3)
    ]

    async def exercise():
        async with asyncio.TaskGroup() as group:
            for request in requests:
                group.create_task(endpoint(request))

    asyncio.run(exercise())

    assert FakeClient.max_active == 1
