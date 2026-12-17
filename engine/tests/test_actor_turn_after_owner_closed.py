"""v3.6 I-13: an Actor turn that reaches a retired participant owner.

When the agent ends, the Trial controller closes its participant services
(dots-harbor ``LifeWorldEnvironment.after_agent_execution``). An Actor turn the
Engine dispatches afterwards (e.g. a reply to the agent's last message) used to
fail with ``participant RPC HTTP 409: participant owner has been closed`` and
was settled as an Actor *model* failure, failing the whole Trial. It is a
controller retirement and must settle as ``actor_trial_cancelled``.
"""

import json
import urllib.error
from io import BytesIO
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from lifeworld.actors.model import ActorModelError, RuntimeActorModelClient
from lifeworld.model_service.participants import ParticipantSessions
from tests.test_participant_sessions import Harness, request


def _client():
    return RuntimeActorModelClient(
        protocol="anthropic", base_url="https://model.invalid", model="test", api_key="fixture"
    )


def _reject_with(monkeypatch, detail):
    monkeypatch.setattr("lifeworld.actors.model.time.sleep", lambda _: None)
    body = json.dumps({"detail": detail}).encode()
    monkeypatch.setattr(
        "lifeworld.actors.model.urllib.request.urlopen",
        Mock(side_effect=urllib.error.HTTPError("https://model.invalid", 409, "x", {}, BytesIO(body))),
    )


@pytest.mark.asyncio
async def test_retired_owner_rejects_new_turn_as_controller_cancellation(tmp_path, monkeypatch):
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    identity = {"trial": "ended", "principal": "actor:lin", "model": "fixture"}
    service = ParticipantSessions(tmp_path, factory=Harness)
    await service.close(identity)
    with pytest.raises(HTTPException) as raised:
        await service.begin(identity, "secret", request())
    assert raised.value.status_code == 409
    assert raised.value.detail == {
        "code": "participant_turn_closed",
        "status": "cancelled",
        "error": {"code": "actor_trial_cancelled", "message": "participant owner has been closed"},
    }


@pytest.mark.parametrize(
    "detail",
    [
        # Current participant service: structured terminal rejection.
        {"code": "participant_turn_closed", "status": "cancelled",
         "error": {"code": "actor_trial_cancelled", "message": "participant owner has been closed"}},
        # Older service still running: bare string detail.
        "participant owner has been closed",
    ],
)
def test_turn_after_owner_closed_settles_as_controller_retirement(monkeypatch, detail):
    _reject_with(monkeypatch, detail)
    with pytest.raises(ActorModelError) as raised:
        _client().run_turn({"turn_id": "test"}, None)
    failure = raised.value.failure()
    assert failure["code"] == "actor_trial_cancelled"
    assert failure["owner"] == "controller" and failure["status"] == "CANCELLED"


def test_other_409_rejections_remain_model_service_faults(monkeypatch):
    _reject_with(monkeypatch, "participant turn identity conflicts")
    with pytest.raises(ActorModelError) as raised:
        _client().run_turn({"turn_id": "test"}, None)
    failure = raised.value.failure()
    assert failure["code"] == "actor_harness_http_error"
    assert failure["owner"] == "model_service"


async def _bound(token):
    from types import SimpleNamespace

    from lifeworld.model_service.participants import authenticate

    identity, _ = await authenticate(
        SimpleNamespace(headers={"authorization": "Bearer " + token})
    )
    return identity


@pytest.mark.asyncio
async def test_reprovisioned_trial_gets_a_fresh_owner_after_capacity_wait(
    tmp_path, monkeypatch
):
    """A Nex capacity failure re-queues the same preview id (= Trial name).

    The failed provisioning's teardown closes its participants. The next
    provisioning registers fresh credentials for the same Trial name; its Actor
    turns must be accepted, while late turns of the retired provisioning and
    turns after the new provisioning genuinely ends stay cancelled (I-13).
    """
    from lifeworld.model_service.dump import register_identity
    from lifeworld.model_service.participants import (
        digest,
        export_participant_evidence,
    )

    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(tmp_path))
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    scope = {
        "trial": "preview-capacity",
        "principal": "actor:default",
        "model": "fixture",
    }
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
    service = ParticipantSessions(tmp_path / "participants", factory=Harness)

    # Provisioning 1 binds credentials, then fails on capacity and tears down.
    failed = await _bound(register_identity(tmp_path, **scope))
    await service.close(failed)

    # Same preview id re-provisioned after the capacity wait.
    second_token = register_identity(tmp_path, **scope)
    second = await _bound(second_token)
    assert digest(second) != digest(failed)
    first = request()
    try:
        accepted = await service.begin(second, second_token, first)
        assert accepted["status"] == "running"
        call = (await service.poll(second, first["turn_id"]))["calls"][0]
        service.result(second, first["turn_id"], call["call_id"], {"ok": True})
        assert (await service.poll(second, first["turn_id"]))["status"] == "completed"

        # A late turn that still carries the retired provisioning's credential.
        with pytest.raises(HTTPException) as late:
            await service.begin(failed, "retired", request())
        assert late.value.detail["error"]["code"] == "actor_trial_cancelled"
    finally:
        # The re-provisioned Trial genuinely ends.
        await service.close(second)
    with pytest.raises(HTTPException) as after_end:
        await service.begin(second, second_token, request())
    assert after_end.value.status_code == 409
    assert after_end.value.detail["error"]["code"] == "actor_trial_cancelled"

    # Persisted scopes stay Trial-keyed: evidence and termination receipts for
    # both provisionings export under the same Trial without the binding.
    output = tmp_path / "export"
    export_participant_evidence(tmp_path, scope["trial"], output)
    exported = sorted(output.glob("*/scope.json"))
    assert len(exported) == 2
    assert all(json.loads(path.read_text()) == scope for path in exported)
    for path in output.glob("*/closed.json"):
        assert json.loads(path.read_text())["source"] == "trial_controller"


@pytest.mark.asyncio
async def test_same_binding_stays_closed_across_service_restart(tmp_path, monkeypatch):
    from lifeworld.model_service.dump import register_identity

    monkeypatch.setenv("LIFEWORLD_MODEL_GATEWAY_STATE", str(tmp_path))
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    token = register_identity(
        tmp_path, trial="ended", principal="actor:default", model="fixture"
    )
    await ParticipantSessions(tmp_path / "participants", factory=Harness).close(
        await _bound(token)
    )
    restarted = ParticipantSessions(tmp_path / "participants", factory=Harness)
    with pytest.raises(HTTPException) as raised:
        await restarted.begin(await _bound(token), token, request())
    assert raised.value.detail["error"]["code"] == "actor_trial_cancelled"
