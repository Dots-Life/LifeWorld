"""Original media crosses both RPC boundaries once, within finite limits."""

import socket
import threading
import time

import pytest
import uvicorn
from fastapi import FastAPI, HTTPException
from starlette.requests import Request

from lifeworld.actors.model import ActorModelError, RuntimeActorModelClient
from lifeworld.actors.rpc_limits import MAX_PARTICIPANT_RPC_BYTES
from lifeworld.model_service import participant_proxy, participants
from lifeworld.model_service.dump import register_identity
from lifeworld.model_service.participant_transport import read_rpc_body
from tests.test_participant_sessions import Harness, request


@pytest.mark.asyncio
async def test_chunked_oversize_is_rejected_before_reading_remainder():
    reads = []

    async def receive():
        reads.append(1)
        return {
            "type": "http.request",
            "body": b"x" * (MAX_PARTICIPANT_RPC_BYTES // 2 + 1),
            "more_body": True,
        }

    with pytest.raises(HTTPException) as error:
        await read_rpc_body(Request({"type": "http"}, receive))
    assert error.value.status_code == 413
    assert len(reads) == 2


def test_engine_rejects_above_budget_before_sending_or_business_execution(monkeypatch):
    monkeypatch.setattr(
        "urllib.request.urlopen", lambda *a, **kw: pytest.fail("must reject locally")
    )
    client = RuntimeActorModelClient(
        protocol="anthropic",
        base_url="http://unused",
        model="fixture",
        api_key="fixture",
    )
    with pytest.raises(ActorModelError) as error:
        client._rpc("POST", "/turns", {"input": "x" * MAX_PARTICIPANT_RPC_BYTES}, None)
    assert error.value.code == "actor_harness_input_too_large"
    with pytest.raises(ValueError, match="8 MiB"):
        RuntimeActorModelClient(
            protocol="anthropic",
            base_url="http://unused",
            model="fixture",
            api_key="fixture",
            max_request_bytes=MAX_PARTICIPANT_RPC_BYTES + 1,
        )


def test_original_large_input_and_result_roundtrip_through_proxy_once(
    tmp_path, monkeypatch
):
    from lifeworld.model_service.participant_server import app

    large = "x" * 2_720_048
    observed, executed = [], []

    class LargeHarness(Harness):
        async def turn(self, turn_id, text, *, record):
            observed.append(text)
            result = await self.kwargs["execute"](turn_id, "one", "accept", {})
            assert result == {"original": large}
            return {"text": "verified"}

    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(tmp_path))
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    monkeypatch.setattr(
        participants.ParticipantSessions, "model_settings", lambda *a: {}
    )
    service = participants.ParticipantSessions(
        tmp_path / "participants", factory=LargeHarness
    )
    monkeypatch.setattr(participants, "_sessions", service)
    token = register_identity(
        tmp_path, trial="large", principal="actor:default", model="fixture"
    )
    uds = str(tmp_path / "participant.sock")
    monkeypatch.setenv("LIFEWORLD_PARTICIPANT_SOCKET", uds)
    participant = uvicorn.Server(uvicorn.Config(app, uds=uds, log_level="error"))
    gateway_app = FastAPI()
    gateway_app.include_router(participant_proxy.router)
    gateway_socket = socket.socket()
    gateway_socket.bind(("127.0.0.1", 0))
    gateway = uvicorn.Server(uvicorn.Config(gateway_app, log_level="error"))
    threads = [
        threading.Thread(target=participant.run, daemon=True),
        threading.Thread(
            target=lambda: gateway.run(sockets=[gateway_socket]), daemon=True
        ),
    ]
    for thread in threads:
        thread.start()
    try:
        deadline = time.monotonic() + 10
        while (
            not (participant.started and gateway.started)
            and time.monotonic() < deadline
        ):
            time.sleep(0.01)
        assert participant.started and gateway.started
        client = RuntimeActorModelClient(
            protocol="anthropic",
            base_url=f"http://127.0.0.1:{gateway_socket.getsockname()[1]}",
            model="fixture",
            api_key=token,
        )
        body = {**request(), "input": large}
        body.pop("timeout_sec")

        def execute(call):
            executed.append(call["call_id"])
            return {"original": large}

        assert client.run_turn(body, execute)["text"] == "verified"
        assert client.run_turn(body, execute)["text"] == "verified"
        assert observed == [large]
        assert len(executed) == 1
    finally:
        gateway.should_exit = participant.should_exit = True
        for thread in threads:
            thread.join(15)
            assert not thread.is_alive()
        gateway_socket.close()
