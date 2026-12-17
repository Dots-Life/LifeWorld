"""A Trial owns Actor lifetime; progress and committed tools remain intact."""

import asyncio
import json
import time
from uuid import uuid4

import pytest

from lifeworld.actors.model import ActorModelError, DEFAULT_ACTOR_MODEL_TIMEOUT_SEC
from lifeworld.model_service.participant_budget import (
    budget_path,
    publish_budget,
    read_budget,
)
from lifeworld.model_service.participants import ParticipantSessions


IDENTITY = {"trial": "budgeted", "principal": "actor:default", "model": "fixture"}


@pytest.mark.parametrize("timeout", [-1, 0, True, float("inf"), float("nan")])
def test_invalid_budget_cannot_disable_timeout(tmp_path, timeout):
    with pytest.raises(ValueError, match="execution budget"):
        publish_budget(
            tmp_path, IDENTITY["trial"], phase="agent_execution", timeout_sec=timeout
        )


def test_budget_uses_controller_utc_and_existing_phase_limit(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "lifeworld.model_service.participant_budget.time.time", lambda: 2000.0
    )
    publish_budget(tmp_path, IDENTITY["trial"], phase="before_agent", timeout_sec=3600)
    assert read_budget(tmp_path, IDENTITY["trial"])["deadline_at"] == 5600.0
    publish_budget(
        tmp_path, IDENTITY["trial"], phase="agent_execution", timeout_sec=7200
    )
    assert read_budget(tmp_path, IDENTITY["trial"])["deadline_at"] == 9200.0
    assert DEFAULT_ACTOR_MODEL_TIMEOUT_SEC == 4800


@pytest.mark.asyncio
async def test_task_deadline_retires_actor_without_model_fault_or_new_tools(
    tmp_path, monkeypatch
):
    from tests.test_participant_sessions import Harness, request

    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    monkeypatch.setattr(ParticipantSessions, "model_settings", lambda *a: {})
    service = ParticipantSessions(tmp_path / "participants", factory=Harness)
    publish_budget(
        tmp_path, IDENTITY["trial"], phase="agent_execution", timeout_sec=100
    )
    body = request()
    try:
        await service.begin(IDENTITY, "secret", body)
        state = await service.poll(IDENTITY, body["turn_id"])
        first = state["calls"][0]
        receipt = {"ok": True, "receipt": "committed-once"}
        service.result(IDENTITY, body["turn_id"], first["call_id"], receipt)
        assert (await service.poll(IDENTITY, body["turn_id"]))["status"] == "completed"
        path = budget_path(tmp_path, IDENTITY["trial"])
        budget = json.loads(path.read_text())
        budget["deadline_at"] = time.time() - 1
        path.write_text(json.dumps(budget))
        next_turn = {**request(), "turn_id": str(uuid4())}
        await service.begin(IDENTITY, "secret", next_turn)
        state = await service.poll(IDENTITY, next_turn["turn_id"])
        assert state["status"] == "cancelled"
        assert state["calls"] == []
        error = ActorModelError(state["error"]["message"], code=state["error"]["code"])
        assert error.failure()["owner"] == "controller"
        assert error.failure()["status"] == "CANCELLED"
        assert (
            service.owned_turn(IDENTITY, body["turn_id"])["calls"][first["call_id"]][
                "result"
            ]
            == receipt
        )
    finally:
        await service.close(IDENTITY)
    closed = json.loads(
        next((tmp_path / "participants").glob("*/closed.json")).read_text()
    )
    assert closed["source"] == "trial_controller"
    assert closed["closed_at"] >= closed["cancellation_requested_at"]


@pytest.mark.asyncio
async def test_default_budget_allows_progress_beyond_the_old_180_second_cut(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace
    from tests.test_participant_sessions import Harness, request
    from lifeworld.model_service import participants

    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    monkeypatch.setattr(ParticipantSessions, "model_settings", lambda *a: {})
    elapsed = 0.0
    crossed_old_limit, continue_clock = asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()

    async def tick(seconds):
        nonlocal elapsed
        elapsed += seconds
        if elapsed >= 200:
            crossed_old_limit.set()
            await continue_clock.wait()
        await asyncio.sleep(0)

    # Drive the *actual expiry coroutine* through 200 seconds without sleeping
    # in the test. The old 180s policy retires the turn before this checkpoint.
    monkeypatch.setattr(
        participants,
        "asyncio",
        SimpleNamespace(
            **{
                name: getattr(asyncio, name)
                for name in dir(asyncio)
                if not name.startswith("_")
            },
        ),
    )
    participants.asyncio.get_running_loop = lambda: SimpleNamespace(
        time=lambda: elapsed,
        create_future=loop.create_future,
    )
    participants.asyncio.sleep = tick
    service = ParticipantSessions(tmp_path / "participants", factory=Harness)
    body = {**request(), "timeout_sec": DEFAULT_ACTOR_MODEL_TIMEOUT_SEC}
    try:
        await service.begin(IDENTITY, "secret", body)
        await asyncio.wait_for(crossed_old_limit.wait(), 1)
        state = await service.poll(IDENTITY, body["turn_id"])
        assert elapsed == 200
        assert state["status"] == "running"
        service.result(
            IDENTITY, body["turn_id"], state["calls"][0]["call_id"], {"ok": True}
        )
        state = await service.poll(IDENTITY, body["turn_id"])
        assert state["status"] == "completed"
    finally:
        continue_clock.set()
        await service.close()


@pytest.mark.asyncio
async def test_cancellation_join_has_independent_bound_and_no_false_closed_receipt(
    tmp_path, monkeypatch
):
    from tests.test_participant_sessions import Harness, request
    from lifeworld.model_service import participants
    from fastapi import HTTPException
    from types import SimpleNamespace

    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    monkeypatch.setattr(ParticipantSessions, "model_settings", lambda *a: {})
    service = ParticipantSessions(tmp_path / "participants", factory=Harness)
    body = request()
    await service.begin(IDENTITY, "secret", body)
    await service.poll(IDENTITY, body["turn_id"])
    original = participants.asyncio

    async def expired_join(tasks, *, timeout):
        assert timeout == 30
        return set(), set(tasks)

    monkeypatch.setattr(
        participants,
        "asyncio",
        SimpleNamespace(
            **{
                name: getattr(asyncio, name)
                for name in dir(asyncio)
                if not name.startswith("_")
            },
        ),
    )
    participants.asyncio.wait = expired_join
    with pytest.raises(HTTPException, match="did not join"):
        await service.close(IDENTITY)
    assert not list((tmp_path / "participants").glob("*/closed.json"))
    monkeypatch.setattr(participants, "asyncio", original)
    await service.close(IDENTITY)
    assert len(list((tmp_path / "participants").glob("*/closed.json"))) == 1


@pytest.mark.asyncio
async def test_late_receipt_checks_deadline_before_expiry_task_runs(
    tmp_path, monkeypatch
):
    from fastapi import HTTPException
    from tests.test_participant_sessions import Harness, request

    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    monkeypatch.setattr(ParticipantSessions, "model_settings", lambda *a: {})
    service = ParticipantSessions(tmp_path / "participants", factory=Harness)
    publish_budget(
        tmp_path, IDENTITY["trial"], phase="agent_execution", timeout_sec=100
    )
    body = request()
    try:
        await service.begin(IDENTITY, "secret", body)
        state = await service.poll(IDENTITY, body["turn_id"])
        call_id = state["calls"][0]["call_id"]
        path = budget_path(tmp_path, IDENTITY["trial"])
        budget = json.loads(path.read_text())
        budget["deadline_at"] = time.time() - 1
        path.write_text(json.dumps(budget))
        # No await: the expiry coroutine cannot observe the updated deadline.
        receipt = {"ok": True, "receipt": "committed-once"}
        with pytest.raises(HTTPException) as error:
            service.result(IDENTITY, body["turn_id"], call_id, receipt)
        assert error.value.detail["error"]["code"] == "actor_trial_cancelled"
        call = service.owned_turn(IDENTITY, body["turn_id"])["calls"][call_id]
        assert call["result"] == receipt
        assert call["committed_after_close"] is True
        assert not call["future"].done()
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_final_native_result_checks_deadline_before_completion(
    tmp_path, monkeypatch
):
    from tests.test_participant_sessions import Harness, request

    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    monkeypatch.setattr(ParticipantSessions, "model_settings", lambda *a: {})
    publish_budget(
        tmp_path, IDENTITY["trial"], phase="agent_execution", timeout_sec=100
    )

    class BoundaryHarness(Harness):
        async def turn(self, turn_id, text, *, record):
            path = budget_path(tmp_path, IDENTITY["trial"])
            budget = json.loads(path.read_text())
            budget["deadline_at"] = time.time() - 1
            path.write_text(json.dumps(budget))
            # Return without yielding to the expiry task.
            return {"text": "late result"}

    service = ParticipantSessions(tmp_path / "participants", factory=BoundaryHarness)
    body = request()
    try:
        await service.begin(IDENTITY, "secret", body)
        state = await service.poll(IDENTITY, body["turn_id"])
        assert state["status"] == "cancelled"
        assert state["result"] is None
        assert state["error"]["code"] == "actor_trial_cancelled"
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_service_shutdown_does_not_claim_trial_controller_cancellation(
    tmp_path, monkeypatch
):
    from tests.test_participant_sessions import Harness, request

    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    monkeypatch.setattr(ParticipantSessions, "model_settings", lambda *a: {})
    service = ParticipantSessions(tmp_path / "participants", factory=Harness)
    body = request()
    await service.begin(IDENTITY, "secret", body)
    await service.poll(IDENTITY, body["turn_id"])
    await service.close()
    turn = service.owned_turn(IDENTITY, body["turn_id"])
    assert turn["error"]["code"] == "actor_harness_cancelled"
    closed = json.loads(
        next((tmp_path / "participants").glob("*/closed.json")).read_text()
    )
    assert closed["source"] == "participant_service_shutdown"
