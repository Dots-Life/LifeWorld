import asyncio
from uuid import uuid4

import pytest
from fastapi import HTTPException

from lifeworld.model_service.participants import ParticipantSessions, authenticate
from lifeworld.model_service.dump import register_identity


@pytest.fixture(autouse=True)
def model_settings(monkeypatch):
    # Session/transaction tests inject the resolved native model contract.
    monkeypatch.setattr(
        ParticipantSessions,
        "model_settings",
        lambda self, identity: {
            "context_window": 200000,
            "max_output_tokens": 8192,
            "supports_vision": False,
            "thinking": None,
        },
    )


class Harness:
    created = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.created.append(self)
        self.turns = []
        self.closed = False

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        self.closed = True

    async def turn(self, turn_id, text, *, record):
        self.turns.append(turn_id)
        result = await self.kwargs["execute"](turn_id, "native-call", "accept", {})
        return {
            "text": str(result),
            "session_id": self.kwargs["session_id"],
            "turn_id": turn_id,
        }


def request(actor="receptionist"):
    return {
        "actor_id": actor,
        "timeout_sec": 3600,
        "turn_id": str(uuid4()),
        "system": "My role policy",
        "input": "Handle this request",
        "tools": [
            {
                "name": "accept",
                "description": "Accept my booking",
                "input_schema": {"type": "object"},
            }
        ],
    }


@pytest.mark.asyncio
async def test_turn_delivery_is_idempotent_and_sessions_are_isolated(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    Harness.created = []
    service = ParticipantSessions(tmp_path, factory=Harness)
    owner = {"trial": "one", "principal": "actor:default", "model": "fixture"}
    other = {**owner, "trial": "two"}
    first = request()
    try:
        assert await service.begin(owner, "secret", first) == await service.begin(
            owner, "secret", first
        )
        with pytest.raises(HTTPException, match="different input"):
            await service.begin(owner, "secret", {**first, "input": "changed request"})
        with pytest.raises(HTTPException, match="active turn"):
            await service.begin(owner, "secret", request())
        with pytest.raises(HTTPException):
            await service.poll(other, first["turn_id"])
        state = await service.poll(owner, first["turn_id"])
        assert len(state["calls"]) == 1
        call = state["calls"][0]
        result = {"ok": True, "receipt": "committed-once"}
        assert service.result(owner, first["turn_id"], call["call_id"], result)[
            "accepted"
        ]
        assert service.result(owner, first["turn_id"], call["call_id"], result)[
            "accepted"
        ]
        with pytest.raises(HTTPException, match="differs"):
            service.result(owner, first["turn_id"], call["call_id"], {"ok": False})
        state = await service.poll(owner, first["turn_id"])
        assert state["status"] == "completed"
        second = request()
        await service.begin(owner, "secret", second)
        parallel = request("kitchen")
        await service.begin(owner, "secret", parallel)
        another_trial = request()
        await service.begin(other, "other-secret", another_trial)
        await asyncio.sleep(0)
        assert len(Harness.created) == 3
        assert len(Harness.created[0].turns) == 2
        assert len({h.kwargs["session_id"] for h in Harness.created}) == 3
    finally:
        await service.close()
    assert all(h.closed for h in Harness.created)
    assert service.owned_turn(owner, second["turn_id"])["status"] == "cancelled"


@pytest.mark.asyncio
async def test_gateway_restart_cannot_reexecute_an_uncertain_turn(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    identity = {"trial": "one", "principal": "actor:default", "model": "fixture"}
    service = ParticipantSessions(tmp_path, factory=Harness)
    body = request()
    await service.begin(identity, "secret", body)
    restarted = ParticipantSessions(tmp_path, factory=Harness)
    try:
        with pytest.raises(HTTPException, match="uncertain turn"):
            await restarted.begin(identity, "secret", body)
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_agent_and_judge_credentials_cannot_control_actor_sessions(
    tmp_path, monkeypatch
):
    from types import SimpleNamespace

    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(tmp_path))
    for role in ("agent", "judge"):
        token = register_identity(
            tmp_path, trial="trial", principal=role, model="fixture"
        )
        with pytest.raises(HTTPException) as error:
            await authenticate(
                SimpleNamespace(headers={"authorization": "Bearer " + token})
            )
        assert error.value.status_code == 403


@pytest.mark.asyncio
async def test_turn_deadline_retires_committed_turn_without_replacement(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    identity = {"trial": "timeout", "principal": "actor:default", "model": "fixture"}
    waiting = asyncio.Event()

    class SlowHarness(Harness):
        async def turn(self, turn_id, text, *, record):
            await super().turn(turn_id, text, record=record)
            waiting.set()
            await asyncio.Event().wait()

    service = ParticipantSessions(tmp_path, factory=SlowHarness)
    body = {**request(), "timeout_sec": 1}
    try:
        await service.begin(identity, "secret", body)
        state = await service.poll(identity, body["turn_id"])
        call_id = state["calls"][0]["call_id"]
        receipt = {"ok": True, "receipt": "already-committed"}
        service.result(identity, body["turn_id"], call_id, receipt)
        await waiting.wait()
        state = await service.poll(identity, body["turn_id"])
        assert state["status"] == "failed"
        assert state["error"]["code"] == "actor_harness_timeout"
        assert await service.begin(identity, "secret", body) == state
        assert service.result(identity, body["turn_id"], call_id, receipt)["accepted"]
        with pytest.raises(HTTPException, match="active turn"):
            await service.begin(identity, "secret", request())
        assert service.cancel(identity, body["turn_id"]) == state
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_cancellation_is_immediate_scoped_and_does_not_erase_completion(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    identity = {"trial": "cancel", "principal": "actor:default", "model": "fixture"}
    service = ParticipantSessions(tmp_path, factory=Harness)
    body = request()
    try:
        await service.begin(identity, "secret", body)
        state = await service.poll(identity, body["turn_id"])
        with pytest.raises(HTTPException):
            service.cancel({**identity, "trial": "other"}, body["turn_id"])
        service.result(
            identity, body["turn_id"], state["calls"][0]["call_id"], {"ok": True}
        )
        state = await service.poll(identity, body["turn_id"])
        assert state["status"] == "completed"
        assert service.cancel(identity, body["turn_id"]) == state
        next_turn = request()
        await service.begin(identity, "secret", next_turn)
        cancelled = service.cancel(identity, next_turn["turn_id"])
        assert cancelled["status"] == "cancelled"
        assert await service.poll(identity, next_turn["turn_id"]) == cancelled
    finally:
        await service.close()


@pytest.mark.asyncio
async def test_cleanup_closes_an_unused_scope_across_restart(tmp_path, monkeypatch):
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    identity = {"trial": "closed", "principal": "actor:default", "model": "fixture"}
    service = ParticipantSessions(tmp_path, factory=Harness)
    await service.close(identity)
    await service.close(identity)
    restarted = ParticipantSessions(tmp_path, factory=Harness)
    for current in (service, restarted):
        with pytest.raises(HTTPException) as raised:
            await current.begin(identity, "secret", request())
        assert raised.value.status_code == 409
        assert raised.value.detail["error"]["message"] == "participant owner has been closed"
    other = {**identity, "trial": "live"}
    try:
        state = await restarted.begin(other, "secret", request())
        assert state["status"] == "running"
    finally:
        await restarted.close()


def test_expiry_during_tool_commit_preserves_timeout_across_actual_rpc(
    tmp_path, monkeypatch
):
    import socket
    import threading
    import time

    import uvicorn

    from lifeworld.actors.model import ActorModelError, RuntimeActorModelClient
    from lifeworld.model_service import participants
    from lifeworld.model_service.participant_server import app

    class BatchHarness(Harness):
        async def turn(self, turn_id, text, *, record):
            async with asyncio.TaskGroup() as pending:
                for native_id in ("first", "second"):
                    pending.create_task(
                        self.kwargs["execute"](turn_id, native_id, "accept", {})
                    )

    Harness.created = []
    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(tmp_path))
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    service = ParticipantSessions(tmp_path / "participants", factory=BatchHarness)
    monkeypatch.setattr(participants, "_sessions", service)
    identity = {"trial": "late-tool", "principal": "actor:default", "model": "fixture"}
    token = register_identity(tmp_path, **identity)
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="on"))
    thread = threading.Thread(target=lambda: server.run(sockets=[sock]), daemon=True)
    thread.start()
    executions = []
    body = request()
    body.pop("timeout_sec")

    def commit(call):
        # An admitted World transaction finishes atomically even when its
        # participant expires. No remaining queued operation may start.
        executions.append(call["native_id"])
        time.sleep(1.25)
        return {"ok": True, "receipt": "committed-once"}

    try:
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.01)
        assert server.started
        client = RuntimeActorModelClient(
            protocol="anthropic",
            base_url=f"http://127.0.0.1:{sock.getsockname()[1]}",
            model="fixture",
            api_key=token,
            timeout_sec=1,
        )
        for _ in range(2):
            with pytest.raises(ActorModelError) as raised:
                client.run_turn(body, commit)
            assert raised.value.code == "actor_harness_timeout"
            assert raised.value.failure()["owner"] == "model_service"
        assert executions == ["first"]
        assert len(Harness.created) == 1
        # The RPC owner is the Trial scope bound to this provisioning's credential.
        import hashlib

        identity = {**identity, "binding": hashlib.sha256(token.encode()).hexdigest()}
        state = service.owned_turn(identity, body["turn_id"])
        assert state["error"]["code"] == "actor_harness_timeout"
        assert len(state["calls"]) == 2
        calls = list(state["calls"].values())
        assert calls[0]["result"] == {"ok": True, "receipt": "committed-once"}
        assert calls[0]["committed_after_close"] is True
        assert calls[1]["result"] is None
        # A lost acknowledgement cannot admit the queued second operation.
        with pytest.raises(HTTPException) as late:
            service.result(
                identity,
                body["turn_id"],
                calls[0]["request"]["call_id"],
                calls[0]["result"],
            )
        assert late.value.detail["error"]["code"] == "actor_harness_timeout"
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        sock.close()
    assert not thread.is_alive()
    assert Harness.created[0].closed
