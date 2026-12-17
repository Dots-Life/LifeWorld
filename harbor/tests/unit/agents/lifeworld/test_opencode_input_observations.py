"""Input origin classification may lag the mirror without losing source order."""

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.agents.lifeworld.codecs import NativeObservationReader
from harbor.agents.lifeworld.trajectory import write_trajectory
from harbor.models.trial.outcome import EvidenceFaultError
from harbor_cua.native_input_provenance import (
    record_initial_input,
    record_native_continuation,
)
from harbor_cua.opencode import OpenCodeServerSession

AT = "2026-10-19T09:20:00.123456789+08:00"
HOST = "2026-10-23T10:00:00+08:00"


def event(kind, **properties):
    return {"method": "event", "params": {"type": kind, "properties": properties}}


def part(identity="queued", *, session="main", text="Check the receipt.", **extra):
    return {
        "id": identity + "-part",
        "messageID": identity,
        "sessionID": session,
        "type": "text",
        "text": text,
        **extra,
    }


def native_session(root):
    session = OpenCodeServerSession(
        None, environment=None, argv=[], cwd="/tmp", model="fixture", user="user"
    )
    session.session_id = "main"
    session.latest_input = "initial"
    session.accepted_inputs = {"initial"}
    session.roles = {"initial": "user", "queued": "user"}
    session.input_logs_dir = root
    session.inbox = SimpleNamespace(pending={}, observe_echo=AsyncMock())
    record_initial_input(session, "initial-part", "Initial task")
    return session


def append(root, name, rows):
    with (root / name).open("a") as stream:
        for row in rows:
            stream.write(json.dumps(row) + "\n")


def mirror(root, rows):
    append(root, "native-events.jsonl", rows)
    append(
        root,
        "native-events.timing.jsonl",
        [
            {
                "line": i,
                "world_time": AT,
                "host_observed_at": HOST,
                "source_id": f"source-{i}",
            }
            for i in range(1, len(rows) + 1)
        ],
    )


def input_rows(value):
    return [
        event("message.updated", info={"id": value["messageID"], "role": "user"}),
        event("message.part.updated", part=value),
    ]


@pytest.mark.asyncio
async def test_mirror_before_acceptance_returns_without_retaining_output_and_resumes_once(
    tmp_path,
):
    session = native_session(tmp_path)
    value = part()
    rows = input_rows(value)
    rows += [
        event("message.updated", info={"id": "reply", "role": "assistant"}),
        event(
            "message.part.updated",
            part={**part("reply", text="Checking now."), "time": {"end": 1}},
        ),
        event("message.part.updated", part=value),
    ]
    mirror(tmp_path, rows)
    reader = NativeObservationReader(tmp_path, "opencode")
    # This is the production observer's independent thread call. It must return
    # while classification is absent so the native consumer can finish handoff.
    await asyncio.wait_for(asyncio.to_thread(reader.sync), timeout=1)
    pending_offset = reader.offset
    assert reader.line == 1
    assert reader.times[2]["source_id"] == "source-2"
    assert not reader.writer.path.exists()
    await asyncio.wait_for(asyncio.to_thread(reader.sync), timeout=1)
    assert reader.offset == pending_offset
    retain = AsyncMock()
    await session._notification(rows[1], retain)
    retain.assert_not_awaited()
    session.inbox.observe_echo.assert_not_called()
    reader.sync(final=True)
    observations = [
        json.loads(line) for line in reader.writer.path.read_text().splitlines()
    ]
    assert [row["kind"] for row in observations] == [
        "user_message",
        "assistant_message",
    ]
    assert observations[0]["data"] == {
        "text": value["text"],
        "origin": "native_session",
    }
    assert observations[0]["observed_at"] == AT
    assert observations[0]["external_event_id"] == "opencode:source-2:2:0"
    assert reader.offset == (tmp_path / "native-events.jsonl").stat().st_size
    reader.sync(final=True)
    assert len(reader.writer.path.read_text().splitlines()) == 2
    write_trajectory(tmp_path, harness="opencode", version="fixture", model="fixture")
    step = json.loads((tmp_path / "trajectory.json").read_text())["steps"][0]
    assert step["extra"]["message_origin"] == "native_session"
    assert step["extra"]["native_source_id"] == "source-2"
    assert step["timestamp"] == AT
    assert not (tmp_path / "native-user-delivery.jsonl").exists()


def test_delayed_compaction_classification_skips_replayed_input(tmp_path):
    session = native_session(tmp_path)
    value = part("replay", text="Initial task")
    mirror(tmp_path, input_rows(value))
    reader = NativeObservationReader(tmp_path, "opencode")
    reader.sync()
    assert reader.line == 1
    record_native_continuation(session, value, "initial")
    reader.sync(final=True)
    assert reader.line == 2
    assert not reader.writer.path.exists()


def test_actor_submission_keeps_existing_origin_and_never_creates_an_ack(tmp_path):
    native_session(tmp_path)
    value = part("actor", text="Please keep the date.")
    append(
        tmp_path,
        "native-user-delivery.jsonl",
        [{"status": "submitting", "submitted_message_id": value["id"]}],
    )
    before = (tmp_path / "native-user-delivery.jsonl").read_bytes()
    mirror(tmp_path, input_rows(value))
    reader = NativeObservationReader(tmp_path, "opencode")
    reader.sync(final=True)
    row = json.loads(reader.writer.path.read_text())
    assert row["data"] == {"text": value["text"]}
    assert (tmp_path / "native-user-delivery.jsonl").read_bytes() == before


def test_final_unclassified_input_fails_with_owned_evidence_error(tmp_path):
    native_session(tmp_path)
    mirror(tmp_path, input_rows(part()))
    reader = NativeObservationReader(tmp_path, "opencode")
    with pytest.raises(EvidenceFaultError, match="without classification evidence"):
        reader.sync(final=True)
    assert reader.line == 1
    assert not reader.writer.path.exists()


@pytest.mark.parametrize(
    "mutation",
    [{"session_id": "other"}, {"native_message_id": "other"}, {"text": "Changed"}],
)
def test_conflicting_acceptance_receipt_is_not_silently_used(tmp_path, mutation):
    native_session(tmp_path)
    value = part()
    append(
        tmp_path,
        "native-turn-origins.jsonl",
        [
            {
                "source": "native_session",
                "native_part_id": value["id"],
                "native_message_id": value["messageID"],
                "session_id": "main",
                "text": value["text"],
                **mutation,
            }
        ],
    )
    mirror(tmp_path, input_rows(value))
    with pytest.raises(EvidenceFaultError, match="conflicts"):
        NativeObservationReader(tmp_path, "opencode").sync()


@pytest.mark.parametrize("value", [part(session="child"), part(synthetic=True)])
def test_internal_child_or_synthetic_input_does_not_wait_for_main_acceptance(
    tmp_path, value
):
    native_session(tmp_path)
    mirror(tmp_path, input_rows(value))
    reader = NativeObservationReader(tmp_path, "opencode")
    reader.sync(final=True)
    assert reader.line == 2
    assert not reader.writer.path.exists()


@pytest.mark.asyncio
async def test_partial_acceptance_receipt_is_pending_until_its_newline(tmp_path):
    session = native_session(tmp_path)
    value = part()
    mirror(tmp_path, input_rows(value))
    await session._notification(event("message.part.updated", part=value), AsyncMock())
    path = tmp_path / "native-turn-origins.jsonl"
    complete = path.read_bytes()
    path.write_bytes(complete[:-1])
    reader = NativeObservationReader(tmp_path, "opencode")
    reader.sync()
    assert reader.line == 1
    path.write_bytes(complete)
    reader.sync(final=True)
    assert (
        json.loads(reader.writer.path.read_text())["data"]["origin"] == "native_session"
    )
