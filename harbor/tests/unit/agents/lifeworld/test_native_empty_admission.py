"""Real native adapters must preserve input admission on an empty result."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

from harbor_cua.claude_session import ClaudeNativeSession
from harbor_cua.codex_server import CodexAppServerSession
from harbor_cua.native_user_input import NativeUserInput
from harbor_cua.opencode import OpenCodeServerSession
from harbor_cua.openhands import OpenHandsConversationSession


def native_session(harness, text, root):
    env = SimpleNamespace()
    if harness == "claude":
        from claude_agent_sdk import ResultMessage

        identity = str(uuid4())

        async def receive():
            yield ResultMessage(
                subtype="success",
                duration_ms=1,
                duration_api_ms=1,
                is_error=False,
                num_turns=1,
                session_id=identity,
                uuid="result",
                result=text,
            )

        agent = SimpleNamespace(
            _native_session_id=identity,
            _native_results=[],
            logs_dir=root,
            _confirm_native_identity=AsyncMock(),
            _native_transport=SimpleNamespace(result_world_time_ns=lambda _: 0),
            _native_client=SimpleNamespace(receive_messages=receive),
        )
        return ClaudeNativeSession(agent, env)
    if harness == "codex":
        session = CodexAppServerSession(
            None, environment=env, model="fixture", provider="fixture", cwd=str(root)
        )
        session.session_id = str(uuid4())
        session.owned_turns.add("result")
        events = [
            {
                "method": "item/completed",
                "params": {
                    "turnId": "result",
                    "item": {
                        "id": "public-message",
                        "type": "agentMessage",
                        "text": text,
                        "phase": "final_answer",
                    },
                },
            },
            {
                "method": "turn/completed",
                "params": {"turn": {"id": "result", "status": "completed"}},
            },
        ]
    elif harness == "opencode":
        session = OpenCodeServerSession(
            None, environment=env, argv=[], cwd=str(root), model="fixture", user="user"
        )
        session.session_id = "ses_fixture"
        session.final_text_ends_episode = True
        session.accepted_inputs.add("input")
        session.text["result"] = {"part": text}
        events = [
            {
                "method": "event",
                "params": {
                    "type": "message.updated",
                    "properties": {
                        "info": {
                            "id": "result",
                            "role": "assistant",
                            "sessionID": session.session_id,
                            "parentID": "input",
                            "finish": "stop",
                        }
                    },
                },
            },
            {
                "method": "event",
                "params": {
                    "type": "session.status",
                    "properties": {
                        "sessionID": session.session_id,
                        "status": {"type": "idle"},
                    },
                },
            },
        ]
    else:
        session = OpenHandsConversationSession(None, environment=env, parameters={})
        session.accepted_inputs["input"] = "sender"
        events = [
            {
                "method": "conversation/completed",
                "params": {
                    "input_id": "input",
                    "input_ids": ["input"],
                    "status": "finished",
                    "message": text,
                },
            }
        ]
    session.rpc = SimpleNamespace(event=AsyncMock(side_effect=events))
    return session


@pytest.mark.parametrize("harness", ["claude", "codex", "opencode", "openhands"])
@pytest.mark.parametrize("text", ["", " \n ", "Complete."])
async def test_only_nonempty_native_delivery_seals_life_input(tmp_path, harness, text):
    session = native_session(harness, text, tmp_path)
    inbox = NativeUserInput(
        environment=SimpleNamespace(),
        session_id=session.session_id,
        submit=AsyncMock(),
        path=tmp_path / "input.jsonl",
        final_result_ends_episode=True,
    )
    session.inbox = inbox
    result = await session.execute_turn(None)
    assert result.message == text
    assert inbox.closed is bool(text.strip())
    inbox.submit.assert_not_awaited()
    assert not inbox.path.exists()


@pytest.mark.parametrize(
    "case",
    ["no_message", "empty", "whitespace", "commentary", "tool_after_text", "delivery"],
)
async def test_codex_notification_only_seals_a_real_delivery(tmp_path, case):
    session = CodexAppServerSession(
        None,
        environment=SimpleNamespace(),
        model="fixture",
        provider="fixture",
        cwd=str(tmp_path),
    )
    session.session_id = "main"
    session.owned_threads.add("main")
    inbox = NativeUserInput(
        environment=SimpleNamespace(),
        session_id="main",
        submit=AsyncMock(),
        path=tmp_path / "input.jsonl",
        final_result_ends_episode=True,
    )
    session.inbox = inbox

    async def notify(method, **params):
        await session._notification(
            {
                "method": method,
                "params": {"threadId": "main", "turnId": "turn", **params},
            },
            AsyncMock(),
        )

    await notify("turn/started", turn={"id": "turn"})
    if case != "no_message":
        await notify(
            "item/completed",
            item={
                "id": "public-message",
                "type": "agentMessage",
                "phase": "commentary" if case == "commentary" else "final_answer",
                "text": ""
                if case == "empty"
                else " \n "
                if case == "whitespace"
                else "Complete.",
            },
        )
    if case == "tool_after_text":
        await notify("item/started", item={"type": "commandExecution"})
    await notify("turn/completed", turn={"id": "turn", "status": "completed"})
    assert inbox.closed is (case == "delivery")
    assert session.turn_id is None
    assert not session._turn_has_final_text
