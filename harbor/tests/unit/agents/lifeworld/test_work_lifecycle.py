"""Life ends on native main-session delivery, independently of Actor replies."""

from types import SimpleNamespace
from unittest.mock import AsyncMock
import asyncio
import json

import pytest

from harbor.agents.installed.base import AgentAPIError
from harbor.models.trial.outcome import EvaluatorFaultError, TrialStatus
from harbor_cua.explicit_turn import ExplicitTurnProtocol
from harbor_cua.native_conversation import NativeTurnResult, run_native_conversation
from harbor_cua.native_final import NativeFinalTextProtocol
from harbor_cua.native_rpc import NativeProtocolError
from harbor_cua.explicit_turn import with_completion_request


def delivered(protocol, text="Begin"):
    """First message as delivered: explicit-turn appends the user's completion
    rule to the end of the first message (v3.6 F-9)."""
    rule = getattr(protocol, "completion_request", None)
    return with_completion_request(text) if isinstance(rule, str) else text


@pytest.mark.parametrize(
    "close_error", [TimeoutError(), RuntimeError("transport closed")]
)
@pytest.mark.parametrize("protocol", [ExplicitTurnProtocol, NativeFinalTextProtocol])
async def test_completed_session_cleanup_is_retryable_infrastructure(
    tmp_path, close_error, protocol
):

    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(side_effect=close_error),
        execute_turn=AsyncMock(
            return_value=NativeTurnResult("session", "turn", "[DONE]")
        ),
    )
    env = SimpleNamespace(record_agent_termination=AsyncMock())
    with pytest.raises(EvaluatorFaultError) as caught:
        await run_native_conversation(
            session, env, "Begin", logs_dir=tmp_path, turn_protocol=protocol
        )
    env.record_agent_termination.assert_awaited_once_with("DONE")
    failure = caught.value.failure
    assert failure.status == TrialStatus.EVALUATOR_FAULTED
    assert failure.retryable
    assert failure.phase == "post_agent_environment"
    assert failure.code == (
        "native_session_close_timeout"
        if isinstance(close_error, TimeoutError)
        else "native_session_close_failed"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "text",
    [
        "The application draft is ready.",
        "I cannot complete the request.",
        "I will return later.",
        "Which day works for you?",
    ],
)
async def test_any_native_final_text_ends_without_actor_vote_or_host_resume(
    tmp_path, text
):
    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=AsyncMock(return_value=NativeTurnResult("session", "turn", text)),
    )
    env = SimpleNamespace(
        record_agent_termination=AsyncMock(),
        user_simulator_enabled=lambda: True,
        resolve_user_turn=AsyncMock(
            side_effect=AssertionError("no Actor completion vote")
        ),
    )
    result = await run_native_conversation(
        session,
        env,
        "Begin",
        logs_dir=tmp_path,
        turn_protocol=NativeFinalTextProtocol,
    )
    assert result.message == text
    session.execute_turn.assert_awaited_once_with("Begin")
    env.resolve_user_turn.assert_not_awaited()
    env.record_agent_termination.assert_awaited_once_with("DONE")
    session.close.assert_awaited_once()
    assert session.system_instructions == NativeFinalTextProtocol.instructions


@pytest.mark.asyncio
async def test_terminal_result_is_fenced_before_session_cleanup(tmp_path):
    events = []

    async def commit(action, message):
        events.append(("commit", action, message))

    async def close(*, force=False):
        del force
        events.append(("close",))

    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=close,
        execute_turn=AsyncMock(
            return_value=NativeTurnResult("session", "turn", "Verified\n[DONE]")
        ),
    )
    env = SimpleNamespace(record_agent_termination_with_message=commit)

    result = await run_native_conversation(
        session,
        env,
        "Begin",
        logs_dir=tmp_path,
        turn_protocol=ExplicitTurnProtocol,
    )

    assert result.message.endswith("[DONE]")
    assert events == [("commit", "DONE", result.message), ("close",)]


@pytest.mark.asyncio
async def test_plain_text_is_delivered_and_an_immediate_user_reply_resumes_session(
    tmp_path,
):
    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=AsyncMock(
            side_effect=[
                NativeTurnResult(
                    "session", "turn-1", "The application draft is ready."
                ),
                NativeTurnResult("session", "turn-2", "[DONE]"),
            ]
        ),
    )
    env = SimpleNamespace(
        record_agent_termination=AsyncMock(),
        user_simulator_enabled=lambda: True,
        resolve_user_turn=AsyncMock(return_value="Please continue."),
        fast_forward_idle_world=AsyncMock(
            side_effect=AssertionError("an immediate reply must not fast-forward")
        ),
    )

    result = await run_native_conversation(
        session,
        env,
        "Begin",
        logs_dir=tmp_path,
        turn_protocol=ExplicitTurnProtocol,
    )

    assert result.message == "[DONE]"
    assert session.execute_turn.await_args_list[0].args == (delivered(ExplicitTurnProtocol),)
    assert session.execute_turn.await_args_list[1].args == ("Please continue.",)
    env.resolve_user_turn.assert_awaited_once_with("The application draft is ready.")
    env.fast_forward_idle_world.assert_not_awaited()
    env.record_agent_termination.assert_awaited_once_with("DONE")
    assert session.system_instructions == ExplicitTurnProtocol.instructions


@pytest.mark.asyncio
async def test_silent_delivery_fast_forwards_and_only_a_native_event_resumes(
    tmp_path,
):
    sleep_cancelled = asyncio.Event()

    async def execute_turn(text, *, on_activity=None):
        if text is not None and text.startswith("Begin"):
            return NativeTurnResult("session", "turn-1", "The receipt is pending.")
        assert text is None
        await asyncio.sleep(0)
        on_activity()
        await asyncio.wait_for(sleep_cancelled.wait(), timeout=1)
        return NativeTurnResult("session", "turn-2", "[DONE]")

    async def fast_forward():
        try:
            await asyncio.Event().wait()
        finally:
            sleep_cancelled.set()

    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=AsyncMock(side_effect=execute_turn),
    )
    env = SimpleNamespace(
        record_agent_termination=AsyncMock(),
        user_simulator_enabled=lambda: True,
        resolve_user_turn=AsyncMock(return_value=None),
        fast_forward_idle_world=fast_forward,
    )

    result = await run_native_conversation(
        session,
        env,
        "Begin",
        logs_dir=tmp_path,
        turn_protocol=ExplicitTurnProtocol,
    )

    assert result.message == "[DONE]"
    assert [call.args for call in session.execute_turn.await_args_list] == [
        (delivered(ExplicitTurnProtocol),),
        (None,),
    ]
    assert sleep_cancelled.is_set()
    env.record_agent_termination.assert_awaited_once_with("DONE")


@pytest.mark.asyncio
async def test_silent_delivery_without_a_native_event_remains_dormant(tmp_path):
    never = asyncio.Event()

    async def execute_turn(text, *, on_activity=None):
        if text is not None and text.startswith("Begin"):
            return NativeTurnResult("session", "turn-1", "Waiting for the result.")
        del on_activity
        await never.wait()
        raise AssertionError("no platform-produced message may start a turn")

    async def fast_forward():
        await never.wait()

    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=AsyncMock(side_effect=execute_turn),
    )
    env = SimpleNamespace(
        record_agent_termination=AsyncMock(),
        user_simulator_enabled=lambda: True,
        resolve_user_turn=AsyncMock(return_value=None),
        fast_forward_idle_world=fast_forward,
    )

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(
            run_native_conversation(
                session,
                env,
                "Begin",
                logs_dir=tmp_path,
                turn_protocol=ExplicitTurnProtocol,
            ),
            timeout=0.1,
        )

    assert [call.args for call in session.execute_turn.await_args_list] == [
        (delivered(ExplicitTurnProtocol),),
        (None,),
    ]
    env.record_agent_termination.assert_not_awaited()


@pytest.mark.asyncio
async def test_adapter_session_can_leave_transport_lifecycle_to_its_agent(tmp_path):
    session = SimpleNamespace(
        session_id="session",
        execute_turn=AsyncMock(
            return_value=NativeTurnResult("session", "turn-1", "[DONE]")
        ),
    )
    env = SimpleNamespace(record_agent_termination=AsyncMock())

    result = await run_native_conversation(
        session,
        env,
        "Begin",
        logs_dir=tmp_path,
        turn_protocol=ExplicitTurnProtocol,
    )

    assert result.message == "[DONE]"
    env.record_agent_termination.assert_awaited_once_with("DONE")


@pytest.mark.asyncio
async def test_prose_question_is_an_ordinary_delivery_with_no_platform_reply(
    tmp_path,
):
    """v3.6 I-21: no control text is injected as if the user had replied."""
    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=AsyncMock(
            side_effect=[
                NativeTurnResult("session", "turn-1", "Which account should I use?"),
                NativeTurnResult("session", "turn-2", "[DONE]"),
            ]
        ),
    )
    env = SimpleNamespace(
        record_agent_termination=AsyncMock(),
        user_simulator_enabled=lambda: True,
        resolve_user_turn=AsyncMock(return_value="My own account."),
    )

    result = await run_native_conversation(
        session,
        env,
        "Begin",
        logs_dir=tmp_path,
        turn_protocol=ExplicitTurnProtocol,
    )

    assert result.message == "[DONE]"
    env.resolve_user_turn.assert_awaited_once_with("Which account should I use?")
    assert session.execute_turn.await_args_list[1].args == ("My own account.",)
    env.record_agent_termination.assert_awaited_once_with("DONE")


@pytest.mark.asyncio
async def test_native_event_can_deliver_another_phase_without_platform_continuation(
    tmp_path,
):
    async def fast_forward():
        await asyncio.Event().wait()

    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=AsyncMock(
            side_effect=[
                NativeTurnResult("session", "turn-1", "I will check later."),
                NativeTurnResult("session", "turn-2", "[DONE]"),
            ]
        ),
    )
    env = SimpleNamespace(
        record_agent_termination=AsyncMock(),
        user_simulator_enabled=lambda: True,
        resolve_user_turn=AsyncMock(return_value=None),
        fast_forward_idle_world=fast_forward,
    )

    result = await run_native_conversation(
        session,
        env,
        "Begin",
        logs_dir=tmp_path,
        turn_protocol=ExplicitTurnProtocol,
    )

    assert result.message == "[DONE]"
    assert session.execute_turn.await_count == 2
    assert session.execute_turn.await_args_list[1].args == (None,)
    env.resolve_user_turn.assert_awaited_once_with("I will check later.")
    env.record_agent_termination.assert_awaited_once_with("DONE")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", [AgentAPIError("upstream failed"), NativeProtocolError("bad native event")]
)
async def test_native_exception_keeps_ownership_and_does_not_deliver(tmp_path, fault):
    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=AsyncMock(side_effect=fault),
    )
    env = SimpleNamespace(record_agent_termination=AsyncMock())
    with pytest.raises(type(fault)) as caught:
        await run_native_conversation(
            session,
            env,
            "Begin",
            logs_dir=tmp_path,
            turn_protocol=NativeFinalTextProtocol,
        )
    assert caught.value is fault
    env.record_agent_termination.assert_not_awaited()
    session.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_final_does_not_hang_on_late_unaccepted_actor_input(tmp_path):
    submitted = asyncio.Event()

    async def submit(*_):
        submitted.set()

    async def execute(_):
        session.inbox.active.set()
        await submitted.wait()
        return NativeTurnResult("session", "turn", "Complete.")

    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=execute,
        submit=submit,
        message_id=lambda value: value,
    )
    env = SimpleNamespace(
        record_agent_termination=AsyncMock(),
        pending_user_messages=AsyncMock(
            return_value=[
                {"message_id": "late", "sequence": 1, "text": "One more detail"}
            ]
        ),
        acknowledge_native_user_message=AsyncMock(),
    )
    result = await asyncio.wait_for(
        run_native_conversation(
            session,
            env,
            "Begin",
            logs_dir=tmp_path,
            turn_protocol=NativeFinalTextProtocol,
        ),
        1,
    )
    assert result.message == "Complete."
    env.acknowledge_native_user_message.assert_not_awaited()
    session.close.assert_awaited_once()


def test_native_claude_usage_sums_turns_and_uses_last_cumulative_cost():
    from harbor.agents.lifeworld.claude import LifeWorldClaude
    from harbor.models.agent.context import AgentContext

    agent = object.__new__(LifeWorldClaude)
    agent.sync_observations = lambda: None
    agent._native_session_id = "session"
    agent._native_results = [
        {
            "usage": {
                "input_tokens": 10,
                "cache_read_input_tokens": 20,
                "cache_creation_input_tokens": 30,
                "output_tokens": 4,
            },
            "total_cost_usd": 0.1,
        },
        {
            "usage": {
                "input_tokens": 5,
                "cache_read_input_tokens": 40,
                "cache_creation_input_tokens": 0,
                "output_tokens": 6,
            },
            "total_cost_usd": 0.3,
        },
    ]
    agent._native_result = agent._native_results[-1]
    context = AgentContext()
    agent.populate_context_post_run(context)
    assert context.n_input_tokens == 105
    assert context.n_cache_tokens == 90
    assert context.n_output_tokens == 10
    assert context.cost_usd == 0.3


@pytest.mark.parametrize("harness", ["claude", "codex", "opencode", "openhands-sdk"])
def test_archived_host_input_is_not_an_actor_message_even_with_same_text(
    tmp_path, harness
):
    from harbor.agents.lifeworld.codecs import NativeObservationReader
    from harbor.agents.lifeworld.events import ClaudeObservationReader

    (tmp_path / "native-host-inputs.jsonl").write_text(
        json.dumps({"native_message_id": "host-id", "source": "host_continuation"})
        + "\n"
    )

    def event(identity):
        if harness == "claude":
            return {
                "type": "user",
                "uuid": identity,
                "message": {"content": "Continue"},
            }
        if harness == "codex":
            return {
                "method": "item/completed",
                "params": {
                    "item": {
                        "type": "userMessage",
                        "clientId": identity,
                        "id": identity,
                        "content": [{"type": "text", "text": "Continue"}],
                    }
                },
            }
        if harness == "opencode":
            return {
                "method": "event",
                "params": {
                    "type": "message.part.updated",
                    "properties": {
                        "part": {
                            "type": "text",
                            "id": identity,
                            "messageID": identity,
                            "text": "Continue",
                        }
                    },
                },
            }
        return {
            "method": "event",
            "params": {
                "event": {
                    "kind": "MessageEvent",
                    "source": "user",
                    "sender": identity,
                    "llm_message": {
                        "role": "user",
                        "content": [{"type": "text", "text": "Continue"}],
                    },
                }
            },
        }

    if harness == "claude":
        (tmp_path / "claude-code.events.jsonl").write_text(
            "".join(
                json.dumps(event(identity)) + "\n"
                for identity in ["host-id", "actor-id"]
            )
        )
        (tmp_path / "claude-code.events.timing.jsonl").write_text(
            "".join(
                json.dumps(
                    {
                        "line": index,
                        "world_time": "2026-09-24T00:00:00Z",
                        "host_observed_at": "2026-09-24T00:00:00Z",
                        "source_id": str(index),
                    }
                )
                + "\n"
                for index in [1, 2]
            )
        )
        reader = ClaudeObservationReader(tmp_path)
        reader.sync(final=True)
        rows = [
            json.loads(line) for line in reader.writer.path.read_text().splitlines()
        ]
        assert len(rows) == 1 and rows[0]["kind"] == "user_message"
    else:
        if harness == "opencode":
            (tmp_path / "native-user-delivery.jsonl").write_text(
                json.dumps({"status": "submitting", "submitted_message_id": "actor-id"})
                + "\n"
            )
        reader = NativeObservationReader(tmp_path, harness)
        reader.messages = {"host-id": "user", "actor-id": "user"}
        assert reader.project(event("host-id")) == []
        expected = {"text": "Continue"}
        if harness == "codex":
            expected["origin"] = "native_session"
        assert reader.project(event("actor-id")) == [("user_message", expected)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,exception_name",
    [
        ("error_max_turns", "AgentMaxTurnsError"),
        ("error_during_execution", "AgentAPIError"),
    ],
)
async def test_claude_native_error_keeps_its_category_and_result_evidence(
    tmp_path, status, exception_name
):
    from claude_agent_sdk import ResultMessage
    from harbor_cua.claude_session import ClaudeNativeSession

    event = ResultMessage(
        subtype=status,
        duration_ms=1,
        duration_api_ms=1,
        is_error=True,
        num_turns=1,
        session_id="session",
        total_cost_usd=0,
        usage={},
        uuid="native-error",
    )

    async def receive():
        yield event

    agent = SimpleNamespace(
        _native_session_id="session",
        _native_client=SimpleNamespace(receive_messages=receive),
        _native_transport=SimpleNamespace(result_world_time_ns=lambda identity: 0),
        _confirm_native_identity=AsyncMock(),
        _native_results=[],
        logs_dir=tmp_path,
    )
    with pytest.raises(Exception) as error:
        await ClaudeNativeSession(agent, SimpleNamespace()).execute_turn(None)
    assert type(error.value).__name__ == exception_name
    assert len(agent._native_results) == 1
    assert (
        json.loads((tmp_path / "native-turn-origins.jsonl").read_text())["result_id"]
        == "native-error"
    )


@pytest.mark.asyncio
async def test_claude_child_final_and_tool_preface_do_not_finish_main_session(tmp_path):
    from claude_agent_sdk import (
        AssistantMessage,
        ResultMessage,
        TextBlock,
        ToolUseBlock,
    )
    from harbor_cua.claude_session import ClaudeNativeSession

    def final(session, identity, text):
        return ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id=session,
            uuid=identity,
            result=text,
        )

    async def receive():
        yield AssistantMessage(
            content=[
                TextBlock("I will check."),
                ToolUseBlock("tool", "Bash", {"command": "sleep 1"}),
            ],
            model="fixture",
            session_id="session",
        )
        yield AssistantMessage(
            content=[TextBlock("Child complete.")],
            model="fixture",
            parent_tool_use_id="child-tool",
            session_id="child",
        )
        yield final("child", "child-final", "Child complete.")
        yield final("session", "main-final", "Complete.")

    transport = SimpleNamespace(
        result_world_time_ns=lambda identity: 0, release_result=AsyncMock()
    )
    agent = SimpleNamespace(
        _native_session_id="session",
        _native_client=SimpleNamespace(receive_messages=receive),
        _native_transport=transport,
        _confirm_native_identity=AsyncMock(),
        _native_results=[],
        logs_dir=tmp_path,
    )
    result = await ClaudeNativeSession(agent, SimpleNamespace()).execute_turn(None)
    assert result.turn_id == "main-final" and result.message == "Complete."
    transport.release_result.assert_awaited_once_with("child-final")
    assert [
        call.args[1] for call in agent._confirm_native_identity.await_args_list
    ] == ["session"]
    assert len(agent._native_results) == 1


@pytest.mark.asyncio
async def test_claude_native_schedule_audit_preserves_create_fire_and_delete(tmp_path):
    from datetime import UTC, datetime

    from claude_agent_sdk import (
        AssistantMessage,
        ResultMessage,
        SystemMessage,
        ToolUseBlock,
        ToolResultBlock,
        UserMessage,
    )
    from harbor_cua.claude_session import ClaudeNativeSession

    messages = [
        AssistantMessage(
            content=[
                ToolUseBlock(
                    "create-tool",
                    "CronCreate",
                    {"cron": "7 18 8 10 *", "durable": True},
                )
            ],
            model="fixture",
            session_id="session",
            uuid="create-assistant",
        ),
        UserMessage(
            content=[ToolResultBlock("create-tool", "Created")],
            uuid="create-result",
            tool_use_result={
                "id": "schedule-1",
                "humanSchedule": "7 18 8 10 *",
                "recurring": False,
                "durable": True,
            },
        ),
        SystemMessage(
            subtype="init",
            data={"session_id": "session", "uuid": "scheduled-init"},
        ),
        AssistantMessage(
            content=[ToolUseBlock("delete-tool", "CronDelete", {"id": "schedule-1"})],
            model="fixture",
            session_id="session",
            uuid="delete-assistant",
        ),
        UserMessage(
            content=[ToolResultBlock("delete-tool", "Deleted")],
            uuid="delete-result",
            tool_use_result={"id": "schedule-1"},
        ),
        ResultMessage(
            subtype="success",
            duration_ms=1,
            duration_api_ms=1,
            is_error=False,
            num_turns=1,
            session_id="session",
            uuid="main-final",
            result="Complete.",
        ),
    ]

    async def receive():
        for message in messages:
            yield message

    midnight_ns = int(datetime(2026, 10, 8, tzinfo=UTC).timestamp() * 1e9)
    created_world_ns = midnight_ns + int((5 * 3600 + 55 * 60) * 1e9)
    world_times = {
        "create-assistant": 10,
        "create-result": created_world_ns,
        "scheduled-init": 19,
        "delete-assistant": 20,
        "delete-result": 21,
        "main-final": 22,
    }
    transport = SimpleNamespace(
        result_world_time_ns=lambda identity: world_times[identity],
        message_world_time_ns=lambda identity: world_times.get(identity),
        release_result=AsyncMock(),
    )
    agent = SimpleNamespace(
        _native_session_id="session",
        _native_client=SimpleNamespace(receive_messages=receive),
        _native_transport=transport,
        _confirm_native_identity=AsyncMock(),
        _native_results=[],
        logs_dir=tmp_path,
    )
    environment = SimpleNamespace(
        native_world_epoch_ns=lambda: midnight_ns,
        native_world_timezone=lambda: "Asia/Shanghai",
    )
    result = await ClaudeNativeSession(agent, environment).execute_turn(None)
    assert result.message == "Complete."
    rows = [
        json.loads(line)
        for line in (tmp_path / "native-scheduled-tasks.jsonl").read_text().splitlines()
    ]
    assert [row["state"] for row in rows] == [
        "NATIVE_SCHEDULE_TOOL_REQUEST",
        "NATIVE_SCHEDULE_CONFIRMED",
        "NATIVE_CLI_INIT",
        "NATIVE_SCHEDULE_TOOL_REQUEST",
        "NATIVE_SCHEDULE_DELETE_CONFIRMED",
        "NATIVE_RESULT_OBSERVED",
    ]
    assert rows[0]["world_time_ns"] == 10
    assert rows[1]["schedule_id"] == "schedule-1"
    assert rows[1]["next_due_world_wall_ns"] == int(
        datetime(2026, 10, 8, 10, 7, tzinfo=UTC).timestamp() * 1e9
    )
    assert rows[1]["world_wall_time_ns"] == created_world_ns
    assert rows[2]["world_time_ns"] == 19
    assert rows[2]["world_wall_time_ns"] == 19
    assert rows[4]["world_time_ns"] == 21


def test_native_schedule_cron_deadline_uses_guest_timezone():
    from datetime import UTC, datetime

    from harbor_cua.native_schedule_audit import cron_next_occurrence

    created = int(datetime(2026, 10, 8, 5, 55, tzinfo=UTC).timestamp() * 1e9)
    due = cron_next_occurrence("7 18 8 10 *", created, "Asia/Shanghai")
    assert due == int(datetime(2026, 10, 8, 10, 7, tzinfo=UTC).timestamp() * 1e9)


@pytest.mark.asyncio
async def test_codex_tool_preface_and_child_final_do_not_finish_main_thread():
    from harbor_cua.codex_server import CodexAppServerSession

    session = CodexAppServerSession(
        None, environment=None, model="fixture", provider="fixture", cwd="/tmp"
    )
    session.session_id = "main"
    session.owned_turns = {"main-turn"}

    def event(method, item=None, **params):
        return {
            "method": method,
            "params": {
                "threadId": "main",
                "turnId": "main-turn",
                **({"item": item} if item else {}),
                **params,
            },
        }

    session.rpc = SimpleNamespace(
        event=AsyncMock(
            side_effect=[
                event("item/completed", {"type": "agentMessage", "text": "Checking."}),
                event(
                    "item/started",
                    {"type": "commandExecution", "id": "cmd", "processId": "7"},
                ),
                event(
                    "item/completed",
                    {"type": "agentMessage", "text": "Child complete."},
                    threadId="child",
                ),
                event(
                    "turn/completed",
                    threadId="child",
                    turn={"id": "child-turn", "status": "completed"},
                ),
                event(
                    "item/completed",
                    {
                        "type": "agentMessage",
                        "phase": "final_answer",
                        "text": "Complete.",
                    },
                ),
                event(
                    "turn/completed", turn={"id": "main-turn", "status": "completed"}
                ),
            ]
        )
    )
    result = await session.execute_turn(None)
    assert result.message == "Complete." and result.turn_id == "main-turn"


@pytest.mark.asyncio
@pytest.mark.parametrize("finished", [True, False])
async def test_codex_reconciles_a_rejected_steer_with_native_turn_state(finished):
    from harbor_cua.codex_server import CodexAppServerSession
    from harbor_cua.native_rpc import NativeRequestRejected

    session = CodexAppServerSession(
        None, environment=None, model="fixture", provider="fixture", cwd="/tmp"
    )
    session.session_id, session.turn_id = "session", "old-turn"
    calls = []

    async def request(method, params, **kwargs):
        calls.append(method)
        if method == "turn/steer":
            raise NativeRequestRejected("native rejection")
        if method == "thread/read":
            return {
                "thread": {
                    "turns": [
                        {
                            "id": "old-turn",
                            "status": "completed" if finished else "inProgress",
                        }
                    ]
                }
            }
        assert method == "turn/start"
        return {"turn": {"id": "new-turn"}}

    session.rpc = SimpleNamespace(request=request, finish_current=AsyncMock())
    if finished:
        await session.submit("User follow-up", "native-user-id")
        assert session.turn_id == "new-turn"
        assert calls == ["turn/steer", "thread/read", "turn/start"]
    else:
        with pytest.raises(NativeRequestRejected):
            await session.submit("User follow-up", "native-user-id")
        assert calls == ["turn/steer", "thread/read"]


@pytest.mark.asyncio
async def test_opencode_main_final_is_not_replaced_by_child_or_late_actor():
    from harbor_cua.opencode import OpenCodeServerSession

    session = OpenCodeServerSession(
        None, environment=None, argv=[], cwd="/tmp", model="fixture", user="user"
    )
    session.session_id = "main"
    session.final_text_ends_episode = True
    session.latest_input = "late-actor"
    session.accepted_inputs = {"initial", "late-actor"}
    session.text = {"main-final": {"part": "Complete."}}

    def event(kind, properties):
        return {"method": "event", "params": {"type": kind, "properties": properties}}

    def message(identity, owner, finish):
        return event(
            "message.updated",
            {
                "info": {
                    "id": identity,
                    "sessionID": owner,
                    "role": "assistant",
                    "finish": finish,
                    "parentID": "initial",
                }
            },
        )

    session.rpc = SimpleNamespace(
        event=AsyncMock(
            side_effect=[
                message("tool-preface", "main", "tool-calls"),
                message("child-final", "child", "stop"),
                event(
                    "session.status", {"sessionID": "child", "status": {"type": "idle"}}
                ),
                message("main-final", "main", "stop"),
                event(
                    "session.status", {"sessionID": "main", "status": {"type": "idle"}}
                ),
            ]
        )
    )
    result = await session.execute_turn(None)
    assert result.message == "Complete." and result.turn_id == "main-final"


@pytest.mark.asyncio
async def test_openhands_child_finish_event_does_not_complete_main_conversation():
    from harbor_cua.openhands import OpenHandsConversationSession

    session = OpenHandsConversationSession(None, parameters={})
    session.rpc = SimpleNamespace(
        event=AsyncMock(
            side_effect=[
                {
                    "method": "event",
                    "params": {
                        "event": {
                            "kind": "ActionEvent",
                            "tool_name": "terminal",
                            "thought": "Checking first.",
                        }
                    },
                },
                {
                    "method": "event",
                    "params": {
                        "event": {
                            "kind": "ActionEvent",
                            "tool_name": "finish",
                            "source": "agent",
                            "action": {"message": "Child finished."},
                        }
                    },
                },
                {
                    "method": "conversation/completed",
                    "params": {
                        "input_id": "main-input",
                        "input_ids": ["main-input"],
                        "status": "finished",
                        "message": "Complete.",
                    },
                },
            ]
        )
    )
    session.accepted_inputs["main-input"] = "main-sender"
    result = await session.execute_turn(None)
    assert result.message == "Complete." and result.turn_id == "main-input"


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["codex", "opencode", "openhands"])
async def test_native_failed_boundary_keeps_api_failure(harness):
    from harbor_cua.codex_server import CodexAppServerSession
    from harbor_cua.opencode import OpenCodeServerSession
    from harbor_cua.openhands import OpenHandsConversationSession

    if harness == "codex":
        session = CodexAppServerSession(
            None, environment=None, model="fixture", provider="fixture", cwd="/tmp"
        )
        session.session_id = "main"
        session.owned_turns = {"turn"}
        message = {
            "method": "turn/completed",
            "params": {
                "threadId": "main",
                "turn": {"id": "turn", "status": "failed", "error": "upstream failed"},
            },
        }
    elif harness == "opencode":
        session = OpenCodeServerSession(
            None, environment=None, argv=[], cwd="/tmp", model="fixture", user="user"
        )
        session.session_id = "main"
        message = {
            "method": "event",
            "params": {
                "type": "session.error",
                "properties": {"sessionID": "main", "error": "upstream failed"},
            },
        }
    else:
        session = OpenHandsConversationSession(None, parameters={})
        message = {
            "method": "conversation/failed",
            "params": {
                "message": "upstream failed",
                "cause": {
                    "kind": "model_api",
                    "type": "openhands.sdk.llm.exceptions.types.LLMServiceUnavailableError",
                    "message": "upstream failed",
                },
            },
        }
    session.rpc = SimpleNamespace(event=AsyncMock(return_value=message))
    with pytest.raises(AgentAPIError, match="upstream failed"):
        await session.execute_turn(None)


@pytest.mark.asyncio
async def test_openhands_sdk_error_is_not_a_model_or_scored_agent_failure():
    from harbor.models.trial.outcome import EvaluatorFaultError, TrialStatus
    from harbor_cua.openhands import OpenHandsConversationSession

    session = OpenHandsConversationSession(None, parameters={})
    session.rpc = SimpleNamespace(
        event=AsyncMock(
            return_value={
                "method": "conversation/failed",
                "params": {
                    "message": "Conversation failed: missing cache_creation_tokens",
                    "cause": {
                        "kind": "sdk_runtime",
                        "type": "builtins.AttributeError",
                        "message": "missing cache_creation_tokens",
                    },
                },
            }
        )
    )
    with pytest.raises(EvaluatorFaultError, match="AttributeError") as raised:
        await session.execute_turn(None)
    assert raised.value.failure.status == TrialStatus.EVALUATOR_FAULTED
    assert raised.value.failure.code == "openhands_sdk_runtime_failed"
    assert raised.value.failure.phase == "agent_execution"


@pytest.mark.asyncio
async def test_openhands_failure_without_typed_cause_is_rejected():
    from harbor_cua.openhands import OpenHandsConversationSession

    session = OpenHandsConversationSession(None, parameters={})
    session.rpc = SimpleNamespace(
        event=AsyncMock(
            return_value={
                "method": "conversation/failed",
                "params": {"message": "upstream failed"},
            }
        )
    )
    with pytest.raises(NativeProtocolError, match="structured cause"):
        await session.execute_turn(None)


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["MaxIterationsReached", "OtherError"])
async def test_openhands_iteration_budget_has_agent_ownership(code):
    from harbor.models.trial.outcome import ClassifiedTrialError, TrialStatus
    from harbor_cua.openhands import OpenHandsConversationSession

    session = OpenHandsConversationSession(None, parameters={})
    session.rpc = SimpleNamespace(
        event=AsyncMock(
            side_effect=[
                {
                    "method": "event",
                    "params": {
                        "event": {
                            "kind": "ConversationErrorEvent",
                            "code": code,
                            "detail": "Agent reached maximum iterations limit (500).",
                            "classification": {"kind": "agent_action"},
                        }
                    },
                },
                {
                    "method": "conversation/completed",
                    "params": {
                        "input_id": "main",
                        "input_ids": ["main"],
                        "status": "error",
                        "message": "",
                    },
                },
            ]
        )
    )
    session.accepted_inputs["main"] = "main-sender"
    with pytest.raises(ClassifiedTrialError) as raised:
        await session.execute_turn(None)
    expected = (
        TrialStatus.AGENT_FAILED
        if code == "MaxIterationsReached"
        else TrialStatus.EVALUATOR_FAULTED
    )
    assert raised.value.failure.status == expected
    if code == "MaxIterationsReached":
        assert raised.value.failure.code == "agent_iteration_limit"
        assert raised.value.failure.owner == "agent"
        assert not raised.value.failure.retryable
