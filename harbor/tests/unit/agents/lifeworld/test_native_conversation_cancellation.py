import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor_cua import native_conversation


@pytest.mark.asyncio
async def test_cancelled_run_does_not_ask_fenced_harness_to_ack_shutdown(
    tmp_path, monkeypatch
):
    entered, release = asyncio.Event(), asyncio.Event()
    closed = []

    async def conversation(*args, **kwargs):
        entered.set()
        await asyncio.Event().wait()

    async def close(*, force=False):
        closed.append(force)
        if not force:
            # At a world DDL the evaluated user group is already stopped.
            # Its application-level RPC cannot produce a shutdown response.
            await release.wait()

    monkeypatch.setattr(
        native_conversation, "_run_connected_conversation", conversation
    )
    session = SimpleNamespace(start=AsyncMock(), close=close)
    task = asyncio.create_task(
        native_conversation.run_native_conversation(
            session,
            SimpleNamespace(),
            "original instruction",
            logs_dir=tmp_path,
        )
    )
    await entered.wait()
    task.cancel()
    try:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(asyncio.shield(task), 0.2)
        assert closed == [True]
    finally:
        release.set()
        if not task.done():
            task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


@pytest.mark.asyncio
async def test_successful_conversation_keeps_its_normal_close_contract(
    tmp_path, monkeypatch
):
    expected = object()
    monkeypatch.setattr(
        native_conversation,
        "_run_connected_conversation",
        AsyncMock(return_value=expected),
    )
    close = AsyncMock()
    session = SimpleNamespace(start=AsyncMock(), close=close)
    result = await native_conversation.run_native_conversation(
        session,
        SimpleNamespace(),
        "original instruction",
        logs_dir=tmp_path,
    )
    assert result is expected
    close.assert_awaited_once_with(force=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("resumed", [False, True])
async def test_first_message_ends_with_the_users_completion_request(
    tmp_path, monkeypatch, resumed
):
    """v3.6 F-9: [DONE] is the user's request at the end of the first message."""
    from harbor_cua.explicit_turn import COMPLETION_REQUEST
    from harbor.agents.lifeworld.turn_protocol import PROTOCOL

    connected = AsyncMock(return_value=object())
    monkeypatch.setattr(native_conversation, "_run_connected_conversation", connected)
    session = SimpleNamespace(
        start=AsyncMock(), close=AsyncMock(),
        resume_session_id="previous" if resumed else None,
    )
    request = "帮我把复诊改到周三。\n\n我需要在 2026年11月6日 17:00 前办好。"
    await native_conversation.run_native_conversation(
        session, SimpleNamespace(), request, logs_dir=tmp_path, turn_protocol=PROTOCOL
    )
    sent = connected.await_args.args[2]
    if resumed:
        assert sent == request  # a resumed conversation already has it
    else:
        assert sent.startswith(request) and sent.endswith(COMPLETION_REQUEST)
    assert "[DONE]" not in session.system_instructions
    assert "platform" not in session.system_instructions.lower()


@pytest.mark.asyncio
async def test_without_a_marker_protocol_the_first_message_is_unchanged(
    tmp_path, monkeypatch
):
    connected = AsyncMock(return_value=object())
    monkeypatch.setattr(native_conversation, "_run_connected_conversation", connected)
    session = SimpleNamespace(start=AsyncMock(), close=AsyncMock())
    await native_conversation.run_native_conversation(
        session, SimpleNamespace(), "original instruction", logs_dir=tmp_path
    )
    assert connected.await_args.args[2] == "original instruction"
