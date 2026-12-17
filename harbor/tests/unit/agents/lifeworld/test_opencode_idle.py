"""Native message bookkeeping after idle must not cancel World fast-forward."""

import asyncio
from contextlib import suppress
from types import SimpleNamespace

import pytest

from harbor_cua.native_conversation import _wait_for_native_event
from harbor_cua.opencode import OpenCodeServerSession


def event(kind, **properties):
    return {"method": "event", "params": {"type": kind, "properties": properties}}


@pytest.mark.asyncio
@pytest.mark.parametrize("wake", ["busy", "user", "part", "delta", "question"])
async def test_post_idle_message_updates_do_not_wake_or_repeat_a_turn(
    wake, monkeypatch
):
    session = OpenCodeServerSession(
        None, environment=None, argv=[], cwd="/tmp", model="fixture", user="user"
    )
    session.session_id = "ses_main"
    session.latest_input = "user-1"
    session.text["answer-1"] = {"text-1": "I will check later."}
    events = asyncio.Queue()
    drained = asyncio.Event()

    async def read_event():
        value = await events.get()
        if events.empty():
            drained.set()
        return value

    session.rpc = SimpleNamespace(event=read_event)
    old_user = {"id": "user-1", "role": "user", "sessionID": "ses_main"}
    old_answer = {
        "id": "answer-1",
        "role": "assistant",
        "sessionID": "ses_main",
        "parentID": "user-1",
        "finish": "stop",
    }
    idle = event("session.status", sessionID="ses_main", status={"type": "idle"})
    for value in [
        event("message.updated", sessionID="ses_main", info=old_user),
        event("message.updated", sessionID="ses_main", info=old_answer),
        idle,
    ]:
        events.put_nowait(value)
    assert (await session.execute_turn(None)).turn_id == "answer-1"

    started, cancelled = asyncio.Event(), asyncio.Event()

    async def fast_forward():
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    waiting = asyncio.create_task(
        _wait_for_native_event(
            session, SimpleNamespace(fast_forward_idle_world=fast_forward)
        )
    )
    try:
        await started.wait()
        drained.clear()
        # r78 publishes session.idle then an old user message.updated. Include
        # old final/part frames and duplicate idle to prevent a false result too.
        for value in [
            event("session.idle", sessionID="ses_main"),
            event("message.updated", sessionID="ses_main", info=old_user),
            event("message.updated", sessionID="ses_main", info=old_answer),
            event(
                "message.part.updated",
                part={
                    "id": "text-1",
                    "messageID": "answer-1",
                    "sessionID": "ses_main",
                },
            ),
            event(
                "message.part.delta",
                sessionID="ses_main",
                messageID="answer-1",
                delta="old text",
            ),
            idle,
            event("session.status", sessionID="ses_other", status={"type": "busy"}),
            event("server.heartbeat"),
        ]:
            events.put_nowait(value)
        await drained.wait()
        await asyncio.sleep(0)
        assert not cancelled.is_set()
        assert not waiting.done()

        session.latest_input = "user-2"
        session.text["answer-2"] = {"text-2": "Follow-up completed."}
        wake_event = {
            "busy": event(
                "session.status", sessionID="ses_main", status={"type": "busy"}
            ),
            "user": event(
                "message.updated",
                info={"id": "user-2", "role": "user", "sessionID": "ses_main"},
            ),
            "part": event(
                "message.part.updated",
                part={"id": "text-2", "messageID": "answer-2", "sessionID": "ses_main"},
            ),
            "delta": event(
                "message.part.delta",
                sessionID="ses_main",
                messageID="answer-2",
                delta="Follow-up",
            ),
            "question": event("question.asked", sessionID="ses_main", id="question-2"),
        }[wake]

        async def answer_question(_):
            pass

        monkeypatch.setattr(session, "answer_question", answer_question)
        events.put_nowait(wake_event)
        await asyncio.wait_for(cancelled.wait(), 1)
        assert not waiting.done()
        events.put_nowait(
            event(
                "message.updated",
                info={**old_answer, "id": "answer-2", "parentID": "user-2"},
            )
        )
        events.put_nowait(idle)
        result = await asyncio.wait_for(waiting, 1)
        assert result.turn_id == "answer-2"
        assert result.message == "Follow-up completed."
    finally:
        waiting.cancel()
        with suppress(asyncio.CancelledError):
            await waiting
