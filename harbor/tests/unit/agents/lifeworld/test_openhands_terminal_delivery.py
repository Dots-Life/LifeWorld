"""A completed main-session marker wins before a later SDK run is coalesced."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor_cua.explicit_turn import ExplicitTurnProtocol
from harbor_cua.openhands import OpenHandsConversationSession


def final_event(text="Delivered.\n[DONE]"):
    return {
        "kind": "MessageEvent",
        "source": "agent",
        "sender": None,
        "id": "answer",
        "parent_id": "input",
        "llm_response_id": "model-reply",
        "llm_message": {
            "role": "assistant",
            "tool_calls": None,
            "content": [{"type": "text", "text": text}],
        },
    }


def session_with(events):
    session = OpenHandsConversationSession(None, parameters={})
    session.turn_protocol = ExplicitTurnProtocol
    session.accepted_inputs["input"] = "sender"
    session.rpc = SimpleNamespace(event=AsyncMock(side_effect=events))
    return session


async def test_main_done_is_returned_before_later_input_or_combined_completion():
    event = final_event()
    session = session_with(
        [
            {"method": "event", "params": {"event": event}},
            {"method": "conversation/failed", "params": {}},
        ]
    )
    result = await session.execute_turn(None)
    assert result.turn_id == "answer" and result.message.endswith("[DONE]")
    assert await session.execute_turn("too late") is result
    assert session.rpc.event.await_count == 1


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "StreamingTokenEvent"},
        {"source": "user"},
        {"sender": "child-agent"},
        {"parent_id": "other-conversation"},
        {"llm_response_id": None},
        {
            "llm_message": {
                "role": "assistant",
                "content": [],
                "reasoning_content": "[DONE]",
            }
        },
        {
            "llm_message": {
                "role": "assistant",
                "tool_calls": [{"id": "tool"}],
                "content": [{"type": "text", "text": "[DONE]"}],
            }
        },
    ],
)
async def test_nonfinal_or_unowned_markers_do_not_terminate(change):
    event = {**deepcopy(final_event()), **change}
    session = session_with(
        [
            {"method": "event", "params": {"event": event}},
            {
                "method": "conversation/completed",
                "params": {
                    "input_id": "input",
                    "input_ids": ["input"],
                    "status": "finished",
                    "message": "Still working",
                },
            },
        ]
    )
    assert (await session.execute_turn(None)).message == "Still working"
    assert session.terminal_result is None
