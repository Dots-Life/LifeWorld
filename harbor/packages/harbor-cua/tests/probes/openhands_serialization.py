"""Run with the pinned, corrected SDK interpreter before sealing the desktop."""

import json
import asyncio
from types import SimpleNamespace
from openhands.sdk import LLM
from openhands.sdk.agent.response_dispatch import ResponseDispatchMixin
from openhands.sdk.llm.message import (
    ImageContent,
    Message,
    MessageToolCall,
    TextContent,
)
from pydantic import SecretStr

capabilities = dict(
    supports_vision=True, send_reasoning_content=True, force_string_serializer=False
)
llm = LLM(
    model="openai/deepseek-flash",
    api_key=SecretStr("diagnostic-unused"),
    capability_overrides=capabilities,
)
reasoning = "Original diagnostic reasoning: 确认🙂"
url = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/l6kAAAAASUVORK5CYII="
tools = [
    MessageToolCall(id="call_" + str(i), name=name, arguments="{}", origin="completion")
    for i, name in enumerate(["screenshot", "terminal"])
]
messages = [Message(role="user", content=[TextContent(text="inspect")])]


class DispatchProbe(ResponseDispatchMixin):
    def __init__(self):
        self.actions = []

    def _get_action_event(self, tool_call, **kwargs):
        action = Message(
            role="assistant",
            content=[],
            reasoning_content=kwargs["reasoning_content"],
            tool_calls=[tool_call],
        )
        self.actions.append(action)
        return action

    def _requires_user_confirmation(self, *_):
        return False

    def _execute_actions(self, *_):
        pass

    async def _aexecute_actions(self, *_):
        pass

    def _maybe_emit_vllm_tokens(self, *_):
        pass


response = Message(
    role="assistant", content=[], reasoning_content=reasoning, tool_calls=tools
)
for mode in ("sync", "async"):
    dispatch = DispatchProbe()
    arguments = dict(
        message=response,
        llm_response=SimpleNamespace(id="diagnostic"),
        conversation=None,
        state=SimpleNamespace(security_analyzer=None),
        on_event=lambda _: None,
    )
    if mode == "sync":
        dispatch._handle_tool_calls(**arguments)
    else:
        asyncio.run(dispatch._ahandle_tool_calls(**arguments))
    assert len(dispatch.actions) == 2
    assert all(action.reasoning_content == reasoning for action in dispatch.actions)

for action in dispatch.actions:
    tool = action.tool_calls[0]
    messages += [
        action,
        Message(
            role="tool",
            name=tool.name,
            tool_call_id=tool.id,
            content=[TextContent(text="ok"), ImageContent(image_urls=[url])],
        ),
    ]
encoded = llm.format_messages_for_llm(messages)
assert all(
    m["reasoning_content"] == reasoning for m in encoded if m["role"] == "assistant"
)
assert [m["tool_call_id"] for m in encoded if m["role"] == "tool"] == [
    "call_0",
    "call_1",
]
assert all(
    any(
        c.get("type") == "image_url" and c["image_url"]["url"] == url
        for c in m["content"]
    )
    for m in encoded
    if m["role"] == "tool"
)
assert not llm._model_features().force_string_serializer
assert llm._model_features().send_reasoning_content and llm.vision_is_active()
print(
    json.dumps(
        {
            "sdk_serialization_passed": True,
            "assistant_reasoning_preserved": 2,
            "image_tool_results_preserved": 2,
            "reassembled_tool_history_preserved": True,
            "real_sdk_tool_dispatch_preserved": ["sync", "async"],
        }
    )
)
