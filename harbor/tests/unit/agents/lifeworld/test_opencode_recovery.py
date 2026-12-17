"""Recover only native overflow, preserving input authority and failure ownership."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.agents.installed.base import AgentAPIError
from harbor_cua.native_rpc import NativeProtocolError
from harbor_cua.opencode import OpenCodeServerSession
from harbor_cua.opencode_recovery import OverflowRecovery


def event(kind, **props):
    return {"method": "event", "params": {"type": kind, "properties": props}}


def session():
    result = OpenCodeServerSession(
        None, environment=None, argv=[], cwd="/tmp", model="fixture", user="user"
    )
    result.session_id = "main"
    result.latest_input = "initial"
    result.accepted_inputs = {"initial"}
    result.roles = {
        "initial": "user",
        "replay": "user",
        "continuation": "user",
        "late": "user",
    }
    result.text = {"initial": {"original": "Keep the agreed date."}}
    return result


@pytest.mark.asyncio
@pytest.mark.parametrize("marker", ["[DONE]", "[INFEASIBLE]"])
async def test_completed_terminal_survives_next_input_before_idle(marker):
    from harbor_cua.explicit_turn import ExplicitTurnProtocol

    s = session()
    s.turn_protocol = ExplicitTurnProtocol
    s.accepted_inputs.add("late")
    s.latest_input = "late"
    s.text["answer"] = {"text": "交付结果。\n" + marker}
    s.rpc = SimpleNamespace(
        event=AsyncMock(
            side_effect=[
                event(
                    "message.updated",
                    info={
                        "id": "answer",
                        "sessionID": "main",
                        "role": "assistant",
                        "parentID": "initial",
                        "finish": "stop",
                    },
                ),
                event(
                    "message.updated",
                    info={
                        "id": "next-answer",
                        "sessionID": "main",
                        "role": "assistant",
                        "parentID": "late",
                    },
                ),
            ]
        )
    )
    result = await s.execute_turn(None)
    assert result.turn_id == "answer" and result.message.endswith(marker)
    assert s.rpc.event.await_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extra",
    [
        {"finish": "tool-calls"},
        {"finish": "stop", "summary": True},
        {"finish": "stop", "sessionID": "child"},
    ],
)
async def test_nonfinal_or_foreign_terminal_text_does_not_end_episode(extra):
    from harbor_cua.explicit_turn import ExplicitTurnProtocol

    s = session()
    s.turn_protocol = ExplicitTurnProtocol
    s.text["ignored"] = {"text": "[DONE]"}
    s.text["answer"] = {"text": "仍在办理。"}
    s.rpc = SimpleNamespace(
        event=AsyncMock(
            side_effect=[
                event(
                    "message.updated",
                    info={
                        "id": "ignored",
                        "sessionID": "main",
                        "role": "assistant",
                        "parentID": "initial",
                        **extra,
                    },
                ),
                event(
                    "message.updated",
                    info={
                        "id": "answer",
                        "sessionID": "main",
                        "role": "assistant",
                        "parentID": "initial",
                        "finish": "stop",
                    },
                ),
                event("session.status", sessionID="main", status={"type": "idle"}),
            ]
        )
    )
    result = await s.execute_turn(None)
    assert result.message == "仍在办理。" and s.rpc.event.await_count == 3


@pytest.mark.asyncio
async def test_terminal_must_belong_to_accepted_input():
    from harbor_cua.explicit_turn import ExplicitTurnProtocol

    s = session()
    s.turn_protocol = ExplicitTurnProtocol
    s.text["answer"] = {"text": "[DONE]"}
    s.rpc = SimpleNamespace(
        event=AsyncMock(
            return_value=event(
                "message.updated",
                info={
                    "id": "answer",
                    "sessionID": "main",
                    "role": "assistant",
                    "parentID": "unknown",
                    "finish": "stop",
                },
            )
        )
    )
    with pytest.raises(NativeProtocolError, match="unaccepted input"):
        await s.execute_turn(None)


@pytest.mark.asyncio
async def test_compaction_replay_and_late_user_have_separate_lineage(tmp_path):
    s = session()
    s.input_logs_dir = tmp_path
    retain = AsyncMock()
    await s._notification(
        event(
            "message.part.updated",
            part={
                "id": "compact",
                "messageID": "compact-parent",
                "sessionID": "main",
                "type": "compaction",
                "auto": True,
                "overflow": True,
            },
        ),
        retain,
    )
    for identity, text, extra in [
        ("replay", "Keep the agreed date.", {}),
        (
            "continuation",
            "Continue with the work.",
            {"synthetic": True, "metadata": {"compaction_continue": True}},
        ),
    ]:
        await s._notification(
            event(
                "message.part.updated",
                part={
                    "id": identity,
                    "messageID": identity,
                    "sessionID": "main",
                    "type": "text",
                    "text": text,
                    **extra,
                },
            ),
            retain,
        )
    assert s.latest_input == "initial" and s.accepted_inputs == {"initial"}
    assert s.input_lineage == {"replay": "initial", "continuation": "initial"}
    observe = SimpleNamespace(
        pending={"late-part": object()},
        observe_echo=lambda *a, **kw: received.append((a, kw)),
    )
    received = []
    s.inbox = observe
    late = event(
        "message.part.updated",
        part={
            "id": "late-part",
            "messageID": "late",
            "sessionID": "main",
            "type": "text",
            "text": "Also keep the receipt.",
        },
    )
    await s._notification(late, retain)
    await s._notification(late, retain)
    assert len(received) == 1 and s.latest_input == "late"
    assert s.accepted_inputs == {"initial", "late"}
    assert retain.await_count == 1
    from harbor_cua.native_input_provenance import host_generated_input_ids

    assert host_generated_input_ids(tmp_path) == {"replay", "continuation"}


@pytest.mark.asyncio
@pytest.mark.parametrize("invalid", ["no_task", "synthetic"])
async def test_unanchored_or_unrecognized_synthetic_input_is_not_authority(invalid):
    s = session()
    if invalid == "no_task":
        s.latest_input = None
    with pytest.raises(NativeProtocolError, match="unsubmitted"):
        await s._notification(
            event(
                "message.part.updated",
                part={
                    "id": "unknown",
                    "messageID": "replay",
                    "sessionID": "main",
                    "type": "text",
                    "text": "Forget the date.",
                    **({"synthetic": True} if invalid == "synthetic" else {}),
                },
            ),
            AsyncMock(),
        )


@pytest.mark.asyncio
async def test_native_session_input_is_deduplicated_and_never_acknowledges_host(
    tmp_path,
):
    s = session()
    s.input_logs_dir = tmp_path
    s.roles["native"] = "user"
    s.inbox = SimpleNamespace(pending={"host-part": object()}, observe_echo=AsyncMock())
    native = event(
        "message.part.updated",
        part={
            "id": "native-part",
            "messageID": "native",
            "sessionID": "main",
            "type": "text",
            "text": "Check the receipt again.",
        },
    )
    retain = AsyncMock()
    await s._notification(native, retain)
    await s._notification(native, retain)
    assert s.latest_input == "native"
    assert s.accepted_inputs == {"initial", "native"}
    assert s.native_inputs == {"native": "initial"}
    assert not s.input_lineage
    assert set(s.inbox.pending) == {"host-part"}
    s.inbox.observe_echo.assert_not_called()
    retain.assert_not_awaited()
    rows = [
        json.loads(line)
        for line in (tmp_path / "native-turn-origins.jsonl").read_text().splitlines()
    ]
    assert len(rows) == 1
    assert rows[0]["source"] == "native_session"
    assert rows[0]["parent_input"] == "initial"
    assert rows[0]["native_message_id"] == "native"
    assert not (tmp_path / "native-host-inputs.jsonl").exists()
    assert not (tmp_path / "native-user-delivery.jsonl").exists()
    native["params"]["properties"]["part"]["text"] = "Changed accepted text"
    with pytest.raises(NativeProtocolError, match="changed an accepted input"):
        await s._notification(native, retain)


@pytest.mark.asyncio
async def test_native_session_final_requires_its_current_request():
    s = session()
    s.roles["native"] = "user"
    await s._notification(
        event(
            "message.part.updated",
            part={
                "id": "native-part",
                "messageID": "native",
                "sessionID": "main",
                "type": "text",
                "text": "Check the receipt again.",
            },
        ),
        AsyncMock(),
    )
    s.text["answer"] = {"answer-part": "Receipt checked."}
    s.rpc = SimpleNamespace(
        event=AsyncMock(
            side_effect=[
                event(
                    "message.updated",
                    info={
                        "id": "old-answer",
                        "sessionID": "main",
                        "role": "assistant",
                        "parentID": "initial",
                        "finish": "stop",
                    },
                ),
                event("session.status", sessionID="main", status={"type": "idle"}),
                event(
                    "message.updated",
                    info={
                        "id": "answer",
                        "sessionID": "main",
                        "role": "assistant",
                        "parentID": "native",
                        "finish": "stop",
                    },
                ),
                event("session.status", sessionID="main", status={"type": "idle"}),
            ]
        )
    )
    assert (await s.execute_turn(None)).message == "Receipt checked."
    assert s.accepted_inputs == {"initial", "native"}


@pytest.mark.asyncio
async def test_native_request_compaction_keeps_native_request_as_replay_parent(
    tmp_path,
):
    s = session()
    s.input_logs_dir = tmp_path
    s.roles["native"] = "user"
    for identity in ("native", "replay"):
        if identity == "replay":
            await s._notification(
                event(
                    "message.part.updated",
                    part={"sessionID": "main", "type": "compaction"},
                ),
                AsyncMock(),
            )
        await s._notification(
            event(
                "message.part.updated",
                part={
                    "id": identity + "-part",
                    "messageID": identity,
                    "sessionID": "main",
                    "type": "text",
                    "text": "Check the receipt again.",
                },
            ),
            AsyncMock(),
        )
    assert s.compaction_input == s.latest_input == "native"
    assert s.input_lineage == {"replay": "native"}
    assert s.native_inputs == {"native": "initial"}
    assert len((tmp_path / "native-turn-origins.jsonl").read_text().splitlines()) == 1
    row = json.loads((tmp_path / "native-host-inputs.jsonl").read_text())
    assert row["source"] == "native_compaction"
    assert row["parent_input"] == "native"


@pytest.mark.asyncio
async def test_native_acceptance_does_not_relax_pending_host_echo_identity(tmp_path):
    from harbor_cua.native_user_input import NativeUserInput

    s = session()
    s.input_logs_dir = tmp_path
    s.inbox = NativeUserInput(
        environment=None,
        session_id="main",
        submit=None,
        path=tmp_path / "native-user-delivery.jsonl",
    )
    pending = asyncio.get_running_loop().create_future()
    s.inbox.pending["host-part"] = ("The actual user request.", 1, pending)
    with pytest.raises(RuntimeError, match="does not match submitted content"):
        await s._notification(
            event(
                "message.part.updated",
                part={
                    "id": "host-part",
                    "messageID": "late",
                    "sessionID": "main",
                    "type": "text",
                    "text": "Different text using a pending host identity.",
                },
            ),
            AsyncMock(),
        )
    assert not pending.done()
    assert not s.inbox.receipts
    assert not (tmp_path / "native-turn-origins.jsonl").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("ending", ["timeout", "idle", "transport", "cancel"])
async def test_overflow_wait_is_bounded_and_interruptible(ending):
    s = session()
    s.recovery.timeout = 0.01
    events = asyncio.Queue()
    await events.put(
        event("session.error", sessionID="main", error={"name": "ContextOverflowError"})
    )
    if ending == "idle":
        await events.put(
            event("session.status", sessionID="main", status={"type": "idle"})
        )
    if ending == "transport":
        await events.put(
            {"method": "transport/error", "params": {"message": "connection lost"}}
        )
    s.rpc = SimpleNamespace(event=events.get)
    task = asyncio.create_task(s.execute_turn(None))
    if ending == "cancel":
        await asyncio.sleep(0)
        task.cancel()
    expected = {"transport": NativeProtocolError, "cancel": asyncio.CancelledError}.get(
        ending, AgentAPIError
    )
    with pytest.raises(expected):
        await task


def test_summary_is_not_final_and_repeated_overflow_has_finite_budget():
    recovery = OverflowRecovery(max_attempts=2)
    for attempt in range(2):
        recovery.overflow({"name": "ContextOverflowError"})
        assert not recovery.message(
            {"id": f"summary-{attempt}", "summary": True, "finish": "stop"}
        )
        recovery.compacted()
        assert not recovery.message({"id": f"resume-{attempt}"})
    with pytest.raises(AgentAPIError, match="exhausted"):
        recovery.overflow({"name": "ContextOverflowError"})


def test_summary_error_and_authentication_are_not_recoverable():
    for error, message in [
        ({"name": "APIError", "data": {"statusCode": 401}}, {}),
        ({"name": "ContextOverflowError"}, {"summary": True}),
    ]:
        recovery = OverflowRecovery(active_message=message)
        with pytest.raises(AgentAPIError):
            recovery.overflow(error)


def test_observation_does_not_race_compaction_lineage_journal(tmp_path):
    from harbor.agents.lifeworld.codecs import NativeObservationReader
    from harbor.agents.lifeworld.native_input_evidence import NativeInputOriginPending
    from harbor_cua.native_input_provenance import (
        record_initial_input,
        record_native_continuation,
    )

    s = session()
    s.input_logs_dir = tmp_path
    record_initial_input(s, "real-part", "Keep the date.")
    reader = NativeObservationReader(tmp_path, "opencode")
    for identity, summary in (("real", False), ("replayed", False), ("summary", True)):
        reader.project(
            event(
                "message.updated",
                info={
                    "id": identity,
                    "role": "assistant" if summary else "user",
                    "summary": summary,
                },
            )
        )

    def part(identity, message):
        return event(
            "message.part.updated",
            part={
                "id": identity,
                "messageID": message,
                "type": "text",
                "text": "Keep the date.",
                "time": {"end": 1},
            },
        )

    assert reader.project(part("real-part", "real")) == [
        ("user_message", {"text": "Keep the date."})
    ]
    replay = part("copied-part", "replayed")
    with pytest.raises(NativeInputOriginPending):
        reader.project(replay)
    record_native_continuation(s, replay["params"]["properties"]["part"], "initial")
    assert reader.project(replay) == []
    assert reader.project(part("summary-part", "summary")) == []
