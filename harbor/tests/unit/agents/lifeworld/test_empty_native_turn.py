"""Silent native results wait for real input without invoking the user model."""

import asyncio
import json
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.agents.installed.base import AgentAPIError
from harbor.models.trial.outcome import EvidenceFaultError
from harbor.trial.pause_clock import DisabledPauseClock
from harbor.trial.trial import (
    AgentTimeoutError,
    WorldDeadlineError,
    _wait_for_agent_execution,
)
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


PROTOCOLS = [ExplicitTurnProtocol, NativeFinalTextProtocol]


@pytest.mark.parametrize(
    "marker, action", [("[DONE]", "DONE"), ("[INFEASIBLE]", "FAIL")]
)
async def test_explicit_terminal_is_not_deferred_by_pending_inputs(
    tmp_path, marker, action
):

    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        has_pending_native_inputs=True,
        execute_turn=AsyncMock(
            return_value=NativeTurnResult("session", "final", marker)
        ),
    )
    env = SimpleNamespace(
        record_agent_termination=AsyncMock(),
        user_simulator_enabled=lambda: True,
        resolve_user_turn=AsyncMock(),
    )
    result = await run_native_conversation(
        session,
        env,
        "Begin",
        logs_dir=tmp_path,
        turn_protocol=ExplicitTurnProtocol,
    )
    assert result.message == marker
    session.execute_turn.assert_awaited_once()
    env.record_agent_termination.assert_awaited_once_with(action)
    env.resolve_user_turn.assert_not_awaited()


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("message", [None, "", " \n "])
async def test_empty_turn_stays_idle_until_cancellation(tmp_path, protocol, message):
    waiting, sleep_stopped = asyncio.Event(), asyncio.Event()

    async def execute(text, *, on_activity=None):
        if text is not None and text.startswith("Begin"):
            return NativeTurnResult("session", "empty", message)
        assert text is None
        waiting.set()
        await asyncio.Event().wait()

    async def fast_forward():
        try:
            await asyncio.Event().wait()
        finally:
            sleep_stopped.set()

    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=AsyncMock(side_effect=execute),
    )
    env = SimpleNamespace(
        record_agent_termination=AsyncMock(),
        user_simulator_enabled=lambda: True,
        # A simulator that chooses not to reply.
        resolve_user_turn=AsyncMock(return_value=None),
        fast_forward_idle_world=fast_forward,
    )
    running = asyncio.create_task(
        run_native_conversation(
            session,
            env,
            "Begin",
            logs_dir=tmp_path,
            turn_protocol=protocol,
        )
    )
    await asyncio.wait_for(waiting.wait(), 1)
    await asyncio.sleep(0.02)
    assert not running.done()
    session.close.assert_not_awaited()
    env.record_agent_termination.assert_not_awaited()
    env.resolve_user_turn.assert_not_awaited()
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    assert sleep_stopped.is_set()
    assert [call.args for call in session.execute_turn.await_args_list] == [
        (delivered(protocol),),
        (None,),
    ]
    rows = [
        json.loads(line)
        for line in (tmp_path / "native-empty-turns.jsonl").read_text().splitlines()
    ]
    assert [(row["turn_id"], row["state"]) for row in rows] == [
        ("empty", "WAITING_NATIVE_INPUT")
    ]
    assert not (tmp_path / "empty-turn-recovery.jsonl").exists()
    assert not (tmp_path / "partial-completion.json").exists()
    session.close.assert_awaited_once()


@pytest.mark.parametrize("text", ["\u200b", "<!-- silence -->", "\ufeff \n<!-- x -->"])
@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_invisible_turn_preserves_raw_text_and_waits_without_user_delivery(
    tmp_path, text, protocol
):
    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=AsyncMock(
            side_effect=[
                NativeTurnResult("session", "silent", text),
                NativeTurnResult("session", "done", "All finished.\n[DONE]"),
            ]
        ),
    )

    async def wait():
        await asyncio.Event().wait()

    env = SimpleNamespace(
        record_agent_termination=AsyncMock(),
        user_simulator_enabled=lambda: True,
        resolve_user_turn=AsyncMock(side_effect=AssertionError("unexpected user turn")),
        fast_forward_idle_world=wait,
    )
    result = await run_native_conversation(
        session, env, "Start", logs_dir=tmp_path, turn_protocol=protocol
    )
    assert result.turn_id == "done"
    env.resolve_user_turn.assert_not_awaited()
    assert session.execute_turn.await_args_list[-1].args == (None,)
    assert (
        json.loads((tmp_path / "native-empty-turns.jsonl").read_text())["message"]
        == text
    )


@pytest.mark.parametrize("protocol", PROTOCOLS)
@pytest.mark.parametrize("count", [1, 4])
async def test_multiple_real_empty_turns_do_not_inject_or_exhaust_retries(
    tmp_path, protocol, count
):
    final = "[DONE]" if protocol is ExplicitTurnProtocol else "Complete."
    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=AsyncMock(
            side_effect=[
                *(
                    NativeTurnResult("session", f"empty-{index}", "")
                    for index in range(count)
                ),
                NativeTurnResult("session", "final", final),
            ]
        ),
    )

    async def fast_forward():
        await asyncio.Event().wait()

    env = SimpleNamespace(
        record_agent_termination=AsyncMock(),
        user_simulator_enabled=lambda: True,
        resolve_user_turn=AsyncMock(return_value=None),
        fast_forward_idle_world=fast_forward,
    )
    result = await run_native_conversation(
        session, env, "Begin", logs_dir=tmp_path, turn_protocol=protocol
    )
    assert result.message == final
    assert [call.args for call in session.execute_turn.await_args_list] == [
        (delivered(protocol),)
    ] + [(None,)] * count
    env.record_agent_termination.assert_awaited_once_with("DONE")
    env.resolve_user_turn.assert_not_awaited()
    assert (
        len((tmp_path / "native-empty-turns.jsonl").read_text().splitlines()) == count
    )


@pytest.mark.parametrize("protocol", PROTOCOLS)
async def test_real_user_delivery_after_empty_turn_keeps_original_inbox(
    tmp_path, protocol
):
    ready, user_arrived, acknowledged = (asyncio.Event() for _ in range(3))
    inputs = asyncio.Queue()
    final = "[DONE]" if protocol is ExplicitTurnProtocol else "Complete."

    async def source(after):
        await user_arrived.wait()
        if after:
            await asyncio.Event().wait()
        return [
            {
                "message_id": "actor-message-0",
                "sequence": 1,
                "text": "The signed document is ready.",
            }
        ]

    async def submit(text, identity):
        await inputs.put((text, identity))

    async def accept(identity, receipt):
        assert identity == "actor-message-0"
        assert receipt["session_id"] == "session"
        acknowledged.set()
        return True

    async def execute(text, *, on_activity=None):
        session.inbox.active.set()
        if text is not None and text.startswith("Begin"):
            assert await session.inbox.finish_turn(has_final_text=False)
            return NativeTurnResult("session", "empty", "")
        assert text is None
        ready.set()
        content, identity = await inputs.get()
        assert content == "The signed document is ready."
        on_activity()
        session.inbox.observe_echo(identity, content)
        await acknowledged.wait()
        assert await session.inbox.finish_turn(has_final_text=True)
        return NativeTurnResult("session", "final", final)

    async def fast_forward():
        await asyncio.Event().wait()

    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        message_id=lambda identity: identity,
        submit=AsyncMock(side_effect=submit),
        execute_turn=AsyncMock(side_effect=execute),
    )
    env = SimpleNamespace(
        pending_user_messages=source,
        acknowledge_native_user_message=accept,
        record_agent_termination=AsyncMock(),
        user_simulator_enabled=lambda: True,
        resolve_user_turn=AsyncMock(return_value=None),
        fast_forward_idle_world=fast_forward,
    )
    running = asyncio.create_task(
        run_native_conversation(
            session, env, "Begin", logs_dir=tmp_path, turn_protocol=protocol
        )
    )
    await asyncio.wait_for(ready.wait(), 1)
    inbox = session.inbox
    assert not inbox.closed and not running.done()
    user_arrived.set()
    assert (await asyncio.wait_for(running, 2)).message == final
    assert inbox.cursor == 1
    assert inbox.receipts["actor-message-0"]["receipt"]["status"] == "native_accepted"
    session.submit.assert_awaited_once_with(
        "The signed document is ready.", "actor-message-0"
    )
    assert [call.args for call in session.execute_turn.await_args_list] == [
        (delivered(protocol),),
        (None,),
    ]
    env.resolve_user_turn.assert_not_awaited()


@pytest.mark.parametrize("limit", ["world", "wall", "execution"])
async def test_empty_wait_uses_existing_controller_limit_and_cleanup(tmp_path, limit):
    ready, sleep_stopped = asyncio.Event(), asyncio.Event()

    async def execute(text, *, on_activity=None):
        if text is not None and text.startswith("Begin"):
            return NativeTurnResult("session", "empty", "")
        assert text is None
        ready.set()
        await asyncio.Event().wait()

    async def fast_forward():
        try:
            await asyncio.Event().wait()
        finally:
            sleep_stopped.set()

    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=AsyncMock(side_effect=execute),
    )
    env = SimpleNamespace(
        record_agent_termination=AsyncMock(), fast_forward_idle_world=fast_forward
    )
    running = asyncio.create_task(
        run_native_conversation(
            session,
            env,
            "Begin",
            logs_dir=tmp_path,
            turn_protocol=NativeFinalTextProtocol,
        )
    )
    await asyncio.wait_for(ready.wait(), 1)
    receipt = {"reason": "world_deadline", "world_time_ns": 123, "relative_ns": 23}
    options = (
        {"termination_probe": AsyncMock(return_value=receipt)}
        if limit == "world"
        else {"wall_timeout_sec": 0.02}
        if limit == "wall"
        else {}
    )
    expected = WorldDeadlineError if limit == "world" else AgentTimeoutError
    with pytest.raises(expected) as caught:
        await _wait_for_agent_execution(
            running,
            0.02 if limit == "execution" else 10,
            DisabledPauseClock(),
            logging.getLogger(__name__),
            **options,
        )
    if limit == "world":
        assert caught.value.receipt == receipt
    assert running.cancelled() and sleep_stopped.is_set()
    env.record_agent_termination.assert_not_awaited()
    session.close.assert_awaited_once()
    assert not (tmp_path / "partial-completion.json").exists()


@pytest.mark.parametrize(
    "fault",
    [AgentAPIError("upstream failed"), NativeProtocolError("invalid native input")],
)
async def test_native_fault_after_empty_wait_preserves_ownership(tmp_path, fault):
    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=AsyncMock(
            side_effect=[NativeTurnResult("session", "empty", ""), fault]
        ),
    )

    async def fast_forward():
        await asyncio.Event().wait()

    env = SimpleNamespace(
        record_agent_termination=AsyncMock(), fast_forward_idle_world=fast_forward
    )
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


@pytest.mark.parametrize("message", [12, {}, []])
async def test_malformed_result_is_a_protocol_error_not_an_empty_wait(
    tmp_path, message
):
    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=AsyncMock(
            return_value=NativeTurnResult("session", "bad", message)
        ),
    )
    env = SimpleNamespace(record_agent_termination=AsyncMock())
    with pytest.raises(NativeProtocolError, match="invalid final message"):
        await run_native_conversation(
            session,
            env,
            "Begin",
            logs_dir=tmp_path,
            turn_protocol=NativeFinalTextProtocol,
        )
    assert not (tmp_path / "native-empty-turns.jsonl").exists()
    env.record_agent_termination.assert_not_awaited()


async def test_empty_turn_evidence_failure_is_owned_by_the_controller(
    tmp_path, monkeypatch
):
    from pathlib import Path

    original = Path.open

    def open_file(path, *args, **kwargs):
        if path.name == "native-empty-turns.jsonl":
            raise PermissionError("explicit evidence fixture")
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", open_file)
    session = SimpleNamespace(
        session_id="session",
        start=AsyncMock(),
        close=AsyncMock(),
        execute_turn=AsyncMock(return_value=NativeTurnResult("session", "empty", "")),
    )
    env = SimpleNamespace(record_agent_termination=AsyncMock())
    with pytest.raises(EvidenceFaultError, match="could not be persisted"):
        await run_native_conversation(
            session,
            env,
            "Begin",
            logs_dir=tmp_path,
            turn_protocol=NativeFinalTextProtocol,
        )
    session.execute_turn.assert_awaited_once_with("Begin")
    env.record_agent_termination.assert_not_awaited()
