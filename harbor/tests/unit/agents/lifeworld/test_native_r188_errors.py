"""Real R188 terminal sequences, with message bodies redacted in fixtures."""

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.agents.installed.base import AgentAPIError
from harbor_cua.codex_server import CodexAppServerSession
from harbor_cua.native_user_input import NativeUserInput
from harbor_cua.persistent_session import PersistentRuntimeSession

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.mark.parametrize(
    "sample", json.loads((FIXTURES / "openclaw_overflow_r188.json").read_text())
)
async def test_real_overflow_cannot_complete_with_previous_tool_commentary(sample):
    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    session.latest_input = sample["run_id"]
    session.rpc = SimpleNamespace(
        event=AsyncMock(side_effect=[row["event"] for row in sample["events"]])
    )
    with pytest.raises(AgentAPIError, match="Context overflow"):
        await session.execute_turn(None)
    assert not session.completed_turns


async def test_later_native_recovery_supersedes_error_not_replay_invalid_flag():
    sample = json.loads((FIXTURES / "openclaw_overflow_r188.json").read_text())[0]
    session = PersistentRuntimeSession(
        None, harness="openclaw", environment=None, launch_file="/fixture"
    )
    run = sample["run_id"]
    session.latest_input = run
    failure = sample["events"][0]["event"]
    success = json.loads(json.dumps(failure))
    success["params"]["payload"]["seq"] += 100
    success["params"]["payload"]["data"] = {
        "phase": "end",
        "livenessState": "working",
        "replayInvalid": True,
    }
    tail = [row["event"] for row in sample["events"][1:]]
    tail[1]["params"]["event"]["lastAssistant"] = {
        "stopReason": "stop",
        "content": [{"type": "text", "text": "Recovered"}],
    }
    session.rpc = SimpleNamespace(
        # A late recovered broadcast of the older error cannot overwrite end.
        event=AsyncMock(side_effect=[failure, success, failure, *tail])
    )
    result = await session.execute_turn(None)
    assert result.message == "Recovered"


@pytest.mark.parametrize(
    "sample", json.loads((FIXTURES / "codex_input_races_r188.json").read_text())
)
@pytest.mark.parametrize("echo_already_observed", [False, True])
async def test_codex_old_completion_waits_for_original_new_input(
    tmp_path, sample, echo_already_observed
):
    rows = [row["event"] for row in sample["events"]]
    old, started, echo = rows
    thread = echo["params"]["threadId"]
    old_turn = old["params"]["turn"]["id"]
    new_turn = started["params"]["turn"]["id"]
    session = CodexAppServerSession(
        None,
        environment=SimpleNamespace(),
        model="fixture",
        provider="fixture",
        cwd="/tmp",
    )
    session.session_id = thread
    session.owned_threads.add(thread)
    session.owned_turns.add(old_turn)
    session.latest_submitted_turn = old_turn
    session.inbox = NativeUserInput(
        environment=SimpleNamespace(),
        session_id=thread,
        submit=session.submit,
        path=tmp_path / "inputs.jsonl",
        native_message_id_factory=lambda _: sample["client_id"],
    )
    session.inbox.active.set()
    submitted = asyncio.Event()

    async def request(method, params, **kwargs):
        assert method == "turn/start"
        assert params["clientUserMessageId"] == sample["client_id"]
        submitted.set()
        return {"turn": {"id": new_turn}}

    final = {
        "method": "item/completed",
        "params": {
            "threadId": thread,
            "turnId": new_turn,
            "item": {
                "type": "agentMessage",
                "id": "new-answer",
                "phase": "final_answer",
                "text": "Answered the new input",
            },
        },
    }
    completed = {
        "method": "turn/completed",
        "params": {"threadId": thread, "turn": {"id": new_turn, "status": "completed"}},
    }
    release = AsyncMock()
    retain = AsyncMock(return_value=release)
    # The reader has observed the older terminal; a new turn/start request is
    # now admitted while execute_turn still has that old terminal in its queue.
    await session._notification(old, retain)
    pending = [old, started, echo, final, completed]
    preobserved = {id(old)}

    async def event():
        row = pending.pop(0)
        if id(row) not in preobserved:
            await session._notification(row, retain)
        return row

    session.rpc = SimpleNamespace(
        request=AsyncMock(side_effect=request), finish_current=AsyncMock(), event=event
    )
    input_task = asyncio.create_task(
        session.inbox.submit_message(
            {"message_id": "actor-message", "sequence": 1, "text": "Follow-up input"}
        )
    )
    await submitted.wait()
    if echo_already_observed:
        for row in pending[1:]:
            await session._notification(row, retain)
            preobserved.add(id(row))
    result = await asyncio.wait_for(session.execute_turn(None), 1)
    receipt = await asyncio.wait_for(input_task, 1)
    assert result.turn_id == new_turn
    assert result.message == "Answered the new input"
    assert receipt["native_message_id"] == echo["params"]["item"]["id"]
    assert not session.inbox.pending
    session.rpc.request.assert_awaited_once()
    await session.inbox.finish_source_acceptance("actor-message")
    release.assert_awaited_once()
    assert session.latest_submitted_turn is None
    # A later native `codex queue` wake is not a host submission. The old
    # admission must not fence that independently accepted native turn.
    wake = json.loads(json.dumps(started))
    wake["params"]["turn"]["id"] = "native-scheduled-wake"
    answer = json.loads(json.dumps(final))
    answer["params"]["turnId"] = "native-scheduled-wake"
    done = json.loads(json.dumps(completed))
    done["params"]["turn"]["id"] = "native-scheduled-wake"
    pending.extend([wake, answer, done])
    result = await asyncio.wait_for(session.execute_turn(None), 1)
    assert result.turn_id == "native-scheduled-wake"
    session.rpc.request.assert_awaited_once()
