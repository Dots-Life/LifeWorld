"""Native protocol acceptance and continuation, without a World or Trial."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
import pytest
from harbor_cua.codex_server import CodexAppServerSession
from harbor_cua.native_conversation import NativeTurnResult, run_native_conversation
from harbor_cua.native_rpc import NativeProtocolError, NativeRequestRejected
from harbor_cua.native_user_input import NativeUserInput
from harbor_cua.opencode import OpenCodeServerSession
from harbor_cua.openhands import OpenHandsConversationSession


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True])
@pytest.mark.parametrize("mismatch", [False, True])
async def test_claude_actual_init_binds_session_once(tmp_path, resumed, mismatch):
    from types import MethodType
    from claude_agent_sdk import ResultMessage, SystemMessage
    from harbor_cua.claude_session import ClaudeNativeSession
    from harbor_cua.claude_sdk import CuaClaudeSDK

    saved = str(uuid4())
    actual = str(uuid4()) if mismatch else saved
    environment = SimpleNamespace(native_session_started=AsyncMock())

    async def receive():
        yield SystemMessage(subtype="init", data={"session_id": actual})
        yield ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id=actual,
            uuid="main-result",
            result="Complete.",
        )

    agent = SimpleNamespace(
        _native_session_id=saved,
        _resume_session_id=saved if resumed else None,
        _native_identity_confirmed=False,
        _native_client=SimpleNamespace(receive_messages=receive),
        _native_transport=SimpleNamespace(result_world_time_ns=lambda _: 0),
        _native_results=[],
        logs_dir=tmp_path,
    )
    agent._confirm_native_identity = MethodType(
        CuaClaudeSDK._confirm_native_identity, agent
    )
    session = ClaudeNativeSession(agent, environment)
    activity = []
    if mismatch:
        with pytest.raises(RuntimeError, match="changed session identity"):
            await session.execute_turn(None, on_activity=lambda: activity.append(True))
        environment.native_session_started.assert_not_awaited()
    else:
        assert (
            await session.execute_turn(None, on_activity=lambda: activity.append(True))
        ).session_id == saved
        environment.native_session_started.assert_awaited_once_with(
            "claude-code", saved, resumed=resumed
        )
        assert activity == [True]


@pytest.mark.asyncio
async def test_claude_scheduled_init_stops_fast_forward_before_first_result(tmp_path):
    from claude_agent_sdk import SystemMessage
    from harbor_cua.claude_session import ClaudeNativeSession

    async def receive():
        yield SystemMessage(
            subtype="init",
            data={"session_id": "session", "uuid": "scheduled-init"},
        )

    agent = SimpleNamespace(
        _native_session_id="session",
        _native_client=SimpleNamespace(receive_messages=receive),
        _native_transport=SimpleNamespace(
            result_world_time_ns=lambda _: 0,
            message_world_time_ns=lambda _: 17,
        ),
        _confirm_native_identity=AsyncMock(),
        _native_results=[],
        logs_dir=tmp_path,
    )
    session = ClaudeNativeSession(agent, SimpleNamespace())
    activity = []
    with pytest.raises(Exception, match="ended without a final result"):
        await session.execute_turn(None, on_activity=lambda: activity.append(True))
    assert activity == [True]
    audit = json.loads(
        (tmp_path / "native-scheduled-tasks.jsonl").read_text().splitlines()[0]
    )
    assert audit["state"] == "NATIVE_CLI_INIT"
    assert audit["world_time_ns"] == 17


async def retain_echo():
    async def release():
        return None

    return release


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True])
async def test_claude_participant_uses_the_selected_native_identity(resumed):
    from unittest.mock import patch
    from claude_agent_sdk import ClaudeAgentOptions
    from harbor_cua.participant import ClaudeParticipantSession

    identity = str(uuid4())
    options = ClaudeAgentOptions(
        session_id=None if resumed else identity,
        resume=identity if resumed else None,
    )
    received = []

    async def query(stream, *, session_id):
        assert session_id == identity
        async for message in stream:
            received.append(message)

    with patch(
        "harbor_cua.participant.ClaudeSDKClient",
        return_value=SimpleNamespace(query=query),
    ):
        participant = ClaudeParticipantSession(options)
        await participant.submit("Continue", "message-id")
    assert received[0]["session_id"] == identity
    assert received[0]["uuid"] == "message-id"


@pytest.mark.asyncio
@pytest.mark.parametrize("inflight", [False, True])
async def test_codex_terminal_notification_seals_admission_before_event_consumer(
    tmp_path, inflight
):
    session = CodexAppServerSession(
        None,
        environment=SimpleNamespace(),
        model="fixture",
        provider="gateway",
        cwd="/tmp",
    )
    session.session_id = "owned"
    session.owned_threads.add("owned")
    session.turn_id = "turn-1"
    inbox = NativeUserInput(
        environment=SimpleNamespace(),
        session_id="owned",
        submit=session.submit,
        path=tmp_path / "input.jsonl",
        final_result_ends_episode=True,
    )
    session.inbox = inbox
    await session._notification(
        {
            "method": "item/completed",
            "params": {
                "threadId": "owned",
                "turnId": "turn-1",
                "item": {
                    "id": "visible-message",
                    "type": "agentMessage",
                    "phase": "final_answer",
                    "text": "Complete.",
                },
            },
        },
        retain_echo,
    )
    terminal = {
        "method": "turn/completed",
        "params": {
            "threadId": "owned",
            "turn": {"id": "turn-1", "status": "completed"},
        },
    }

    async def request(method, _):
        assert inflight and method == "turn/steer"
        await session._notification(terminal, retain_echo)
        raise NativeRequestRejected("turn completed before steer")

    session.rpc = SimpleNamespace(
        request=AsyncMock(side_effect=request), finish_current=AsyncMock()
    )
    if not inflight:
        await session._notification(terminal, retain_echo)
    await session.submit("later input", "late-id")
    assert inbox.closed and session.turn_id is None
    assert session.rpc.request.await_count == int(inflight)
    assert not inbox.receipts and not inbox.path.exists()


@pytest.mark.asyncio
async def test_codex_context_recovery_does_not_seal_the_work_episode(tmp_path):
    session = CodexAppServerSession(
        None,
        environment=SimpleNamespace(),
        model="fixture",
        provider="gateway",
        cwd="/tmp",
    )
    session.session_id = "owned"
    session.owned_threads.add("owned")
    session.inbox = NativeUserInput(
        environment=SimpleNamespace(),
        session_id="owned",
        submit=None,
        path=tmp_path / "input.jsonl",
        final_result_ends_episode=True,
    )
    session.recovery_ready.clear()
    await session._notification(
        {
            "method": "turn/completed",
            "params": {
                "threadId": "owned",
                "turn": {"id": "compact", "status": "completed"},
            },
        },
        retain_echo,
    )
    assert not session.inbox.closed


@pytest.mark.asyncio
async def test_codex_native_wait_reports_activity_before_turn_completion(tmp_path):
    session = CodexAppServerSession(
        None,
        environment=SimpleNamespace(),
        model="fixture",
        provider="gateway",
        cwd="/tmp",
    )
    session.session_id = str(uuid4())
    session.owned_threads.add(session.session_id)
    session.rpc = SimpleNamespace(
        event=AsyncMock(
            side_effect=[
                {
                    "method": "turn/started",
                    "params": {
                        "threadId": session.session_id,
                        "turn": {"id": "native-turn"},
                    },
                },
                {
                    "method": "item/completed",
                    "params": {
                        "threadId": session.session_id,
                        "turnId": "native-turn",
                        "item": {
                            "id": "public-message",
                            "type": "agentMessage",
                            "phase": "final_answer",
                            "text": "[DONE]",
                        },
                    },
                },
                {
                    "method": "turn/completed",
                    "params": {
                        "threadId": session.session_id,
                        "turn": {"id": "native-turn", "status": "completed"},
                    },
                },
            ]
        )
    )
    activity = []

    result = await session.execute_turn(None, on_activity=lambda: activity.append(True))

    assert result.message == "[DONE]"
    assert activity == [True]


@pytest.mark.asyncio
async def test_codex_receipt_uses_server_item_id_not_client_correlation(tmp_path):
    session = CodexAppServerSession(
        None,
        environment=SimpleNamespace(),
        model="fixture",
        provider="gateway",
        cwd="/tmp",
    )
    session.session_id = str(uuid4())
    session.owned_threads.add(session.session_id)
    session.turn_id = "turn-1"
    session.rpc = SimpleNamespace(
        request=AsyncMock(return_value={"turnId": "turn-1"}), finish_current=AsyncMock()
    )
    inbox = NativeUserInput(
        environment=SimpleNamespace(),
        session_id=session.session_id,
        submit=session.submit,
        path=tmp_path / "receipts",
        native_message_id_factory=session.message_id,
    )
    session.inbox = inbox
    inbox.active.set()
    delivery = asyncio.create_task(
        inbox.submit_message(
            {"message_id": "notice", "sequence": 1, "text": "Use Friday"}
        )
    )
    await asyncio.sleep(0)
    client_id = session.rpc.request.call_args.args[1]["clientUserMessageId"]
    assert not delivery.done()
    await session._notification(
        {
            "method": "item/completed",
            "params": {
                "threadId": session.session_id,
                "item": {
                    "type": "userMessage",
                    "clientId": client_id,
                    "id": "server-created-item",
                    "content": [{"type": "text", "text": "Use Friday"}],
                },
            },
        },
        retain_echo,
    )
    assert (await delivery)["native_message_id"] == "server-created-item"
    assert await inbox.finish_turn(has_final_text=True)


@pytest.mark.asyncio
async def test_codex_native_question_keeps_native_question_and_session_identity():
    answer = AsyncMock(return_value="Friday")
    session = CodexAppServerSession(
        None,
        environment=SimpleNamespace(answer_user_question=answer),
        model="fixture",
        provider="gateway",
        cwd="/tmp",
    )
    session.session_id = str(uuid4())
    session.owned_threads.add(session.session_id)
    response = await session._server_request(
        "item/tool/requestUserInput",
        {
            "threadId": session.session_id,
            "itemId": "question-1",
            "questions": [{"id": "date", "question": "Which date?", "options": None}],
        },
    )
    assert response == {"answers": {"date": {"answers": ["Friday"]}}}
    answer.assert_awaited_once_with("Which date?")
    with pytest.raises(NativeProtocolError, match="another thread"):
        await session._server_request(
            "item/tool/requestUserInput", {"threadId": "unowned"}
        )


@pytest.mark.asyncio
async def test_codex_native_child_thread_is_owned_without_replacing_root_input():
    session = CodexAppServerSession(
        None,
        environment=SimpleNamespace(),
        model="fixture",
        provider="gateway",
        cwd="/tmp",
    )
    session.session_id = str(uuid4())
    session.owned_threads.add(session.session_id)
    await session._notification(
        {
            "method": "thread/started",
            "params": {"thread": {"id": "child", "parentThreadId": session.session_id}},
        },
        retain_echo,
    )
    await session._notification(
        {
            "method": "item/completed",
            "params": {
                "threadId": "child",
                "item": {
                    "id": "public-message",
                    "type": "agentMessage",
                    "text": "Child done",
                },
            },
        },
        retain_echo,
    )
    assert session.owned_threads == {session.session_id, "child"}
    with pytest.raises(NativeProtocolError, match="another thread"):
        await session._notification(
            {"method": "item/completed", "params": {"threadId": "unowned"}}, retain_echo
        )


@pytest.mark.asyncio
async def test_opencode_async_http_acceptance_does_not_open_input_before_echo():
    session = OpenCodeServerSession(
        None,
        environment=SimpleNamespace(),
        argv=[],
        cwd="/tmp",
        model="fixture",
        user="user",
    )
    session.session_id = "ses_fixture"
    session.owned_sessions.add(session.session_id)
    events = asyncio.Queue()
    session.rpc = SimpleNamespace(
        request=AsyncMock(return_value=None),
        event=events.get,
        finish_current=AsyncMock(),
    )
    inbox = SimpleNamespace(
        active=asyncio.Event(),
        pending={},
        observe_echo=lambda *args, **kwargs: None,
        finish_turn=AsyncMock(return_value=True),
    )
    session.inbox = inbox
    running = asyncio.create_task(session.execute_turn("Initial request"))
    await asyncio.sleep(0)
    assert not inbox.active.is_set() and (not running.done())
    part_id = session.initial_echo[0]
    await session._notification(
        {
            "method": "event",
            "params": {
                "type": "message.updated",
                "properties": {"info": {"id": "msg_initial", "role": "user"}},
            },
        },
        retain_echo,
    )
    await session._notification(
        {
            "method": "event",
            "params": {
                "type": "message.part.updated",
                "properties": {
                    "part": {
                        "id": part_id,
                        "messageID": "msg_initial",
                        "sessionID": session.session_id,
                        "type": "text",
                        "text": "Initial request",
                    }
                },
            },
        },
        retain_echo,
    )
    await asyncio.sleep(0)
    assert inbox.active.is_set()
    session.text["msg_final"] = {"part": "Done"}
    await events.put(
        {
            "method": "event",
            "params": {
                "type": "message.updated",
                "properties": {
                    "info": {
                        "id": "msg_final",
                        "sessionID": session.session_id,
                        "parentID": "msg_initial",
                        "role": "assistant",
                        "finish": "stop",
                    }
                },
            },
        }
    )
    await events.put(
        {
            "method": "event",
            "params": {
                "type": "session.status",
                "properties": {
                    "sessionID": session.session_id,
                    "status": {"type": "idle"},
                },
            },
        }
    )
    assert (await running).message == "Done"


@pytest.mark.asyncio
async def test_opencode_native_wait_reports_activity_before_completion():
    session = OpenCodeServerSession(
        None,
        environment=SimpleNamespace(),
        argv=[],
        cwd="/tmp",
        model="fixture",
        user="user",
    )
    session.session_id = "ses_native"
    session.owned_sessions.add(session.session_id)
    session.final_text_ends_episode = True
    session.accepted_inputs.add("native-user-message")
    session.text["native-final"] = {"part": "[DONE]"}
    session.rpc = SimpleNamespace(
        event=AsyncMock(
            side_effect=[
                {
                    "method": "event",
                    "params": {
                        "type": "message.part.updated",
                        "properties": {
                            "part": {
                                "id": "native-part",
                                "messageID": "native-user-message",
                                "sessionID": session.session_id,
                                "type": "text",
                                "text": "Continue",
                            }
                        },
                    },
                },
                {
                    "method": "event",
                    "params": {
                        "type": "message.updated",
                        "properties": {
                            "info": {
                                "id": "native-final",
                                "sessionID": session.session_id,
                                "parentID": "native-user-message",
                                "role": "assistant",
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
        )
    )
    activity = []

    result = await session.execute_turn(None, on_activity=lambda: activity.append(True))

    assert result.message == "[DONE]"
    assert activity == [True]


@pytest.mark.asyncio
async def test_openhands_uses_native_message_event_identity(tmp_path):
    session = OpenHandsConversationSession(None, parameters={})
    session.rpc = SimpleNamespace(
        request=AsyncMock(return_value={"input_id": "sdk-event"}),
        finish_current=AsyncMock(),
    )
    inbox = NativeUserInput(
        environment=SimpleNamespace(),
        session_id=session.session_id,
        submit=session.submit,
        path=tmp_path / "receipts",
        native_message_id_factory=session.message_id,
    )
    session.inbox = inbox
    inbox.active.set()
    delivery = asyncio.create_task(
        inbox.submit_message(
            {"message_id": "notice", "sequence": 1, "text": "Use Friday"}
        )
    )
    await asyncio.sleep(0)
    sender = session.rpc.request.call_args.args[1]["sender"]
    assert not delivery.done()
    await session._notification(
        {
            "method": "event",
            "params": {
                "event": {
                    "kind": "MessageEvent",
                    "source": "user",
                    "sender": sender,
                    "id": "sdk-event",
                    "llm_message": {
                        "content": [{"type": "text", "text": "Use Friday"}]
                    },
                }
            },
        },
        retain_echo,
    )
    assert (await delivery)["native_message_id"] == "sdk-event"


@pytest.mark.asyncio
async def test_natural_turns_keep_one_native_session_and_only_user_ends_it(tmp_path):
    calls = []

    async def execute(text):
        calls.append(text)
        return NativeTurnResult(
            "native-session", str(len(calls)), "Done " + str(len(calls))
        )

    session = SimpleNamespace(
        start=AsyncMock(),
        close=AsyncMock(),
        session_id="native-session",
        execute_turn=execute,
    )
    env = SimpleNamespace(
        user_simulator_enabled=lambda: True,
        resolve_user_turn=AsyncMock(side_effect=["Please continue", None]),
    )
    result = await run_native_conversation(session, env, "Begin", logs_dir=tmp_path)
    assert calls == ["Begin", "Please continue"] and result.message == "Done 2"
    session.start.assert_awaited_once()
    session.close.assert_awaited_once()
    assert env.resolve_user_turn.await_count == 2


@pytest.mark.asyncio
async def test_missing_native_receipt_port_closes_the_started_session(tmp_path):
    session = SimpleNamespace(
        start=AsyncMock(), close=AsyncMock(), session_id="native-session"
    )
    with pytest.raises(TypeError, match="source and receipt"):
        await run_native_conversation(
            session,
            SimpleNamespace(pending_user_messages=AsyncMock()),
            "Begin",
            logs_dir=tmp_path,
        )
    session.close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", [False, True])
async def test_codex_resume_uses_saved_identity_and_rejects_replacement(mismatch):
    saved = str(uuid4())
    session = CodexAppServerSession(
        None,
        environment=SimpleNamespace(),
        model="fixture",
        provider="gateway",
        cwd="/home/user/Documents",
        resume_session_id=saved,
    )

    async def request(method, params):
        if method == "initialize":
            return {}
        assert method == "thread/resume" and params["threadId"] == saved
        assert (
            "allowProviderModelFallback" not in params
            and params["excludeTurns"] is True
        )
        return {"thread": {"id": str(uuid4()) if mismatch else saved}}

    session.rpc = SimpleNamespace(
        connect=AsyncMock(),
        request=AsyncMock(side_effect=request),
        send=AsyncMock(),
        close=AsyncMock(),
    )
    if mismatch:
        with pytest.raises(NativeProtocolError, match="different conversation"):
            await session.start()
        session.rpc.close.assert_awaited_once()
    else:
        await session.start()
        assert session.session_id == saved


@pytest.mark.asyncio
@pytest.mark.parametrize("mismatch", [False, True])
async def test_openhands_resume_requires_same_persistent_conversation(mismatch):
    saved = str(uuid4())
    session = OpenHandsConversationSession(
        None,
        environment=SimpleNamespace(persistent_workspace=True),
        parameters={},
        resume_session_id=saved,
    )

    async def request(method, params):
        assert (
            method == "initialize"
            and params["session_id"] == saved
            and params["resume"] is True
            and params["persistent_workspace"] is True
        )
        return {"session_id": str(uuid4()) if mismatch else saved}

    session.rpc = SimpleNamespace(
        connect=AsyncMock(), request=AsyncMock(side_effect=request)
    )
    if mismatch:
        with pytest.raises(NativeProtocolError, match="identity"):
            await session.start()
    else:
        await session.start()
        assert session.session_id == saved


@pytest.mark.asyncio
async def test_openhands_native_wait_reports_activity_before_completion():
    session = OpenHandsConversationSession(
        None,
        environment=SimpleNamespace(),
        parameters={},
    )
    session.session_id = str(uuid4())
    session.accepted_inputs["native-input"] = "native-sender"
    session.rpc = SimpleNamespace(
        event=AsyncMock(
            side_effect=[
                {
                    "method": "event",
                    "params": {
                        "event": {
                            "kind": "MessageEvent",
                            "source": "user",
                            "id": "native-user",
                        }
                    },
                },
                {
                    "method": "conversation/completed",
                    "params": {
                        "input_id": "native-input",
                        "input_ids": ["native-input"],
                        "status": "finished",
                        "message": "[DONE]",
                    },
                },
            ]
        )
    )
    activity = []

    result = await session.execute_turn(None, on_activity=lambda: activity.append(True))

    assert result.message == "[DONE]"
    assert activity == [True]
