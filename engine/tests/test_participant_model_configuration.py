"""Actor settings are resolved from the same registered catalog as Main."""

from copy import deepcopy

import pytest
from fastapi import HTTPException

from lifeworld.model_service.configuration import model_digest
from lifeworld.model_service.dump import write_json
from lifeworld.model_service.participants import ParticipantSessions
from tests.test_participant_sessions import Harness, request


@pytest.fixture
def configured(tmp_path, monkeypatch):
    monkeypatch.setenv("LIFEWORLD_MODEL_BASE_URL", "http://fixture.invalid")
    model = {
        "model_name": "fixture",
        "model_info": {
            "max_input_tokens": 1048576,
            "max_output_tokens": 131072,
            "harness_capabilities": {"supports_vision": True},
        },
        "litellm_params": {"extra_body": {"thinking": {"type": "disabled"}}},
    }

    def save(value):
        write_json(tmp_path / "models.json", [value])
        write_json(
            tmp_path / "availability.json",
            {"fixture": {"digest": model_digest(value), "protocols": ["anthropic"]}},
        )

    save(model)
    return tmp_path, model, save


@pytest.mark.asyncio
async def test_model_policy_is_bound_to_session_and_receipts_survive_config_change(
    configured,
):
    root, model, save = configured
    service = ParticipantSessions(root / "participants", factory=Harness)
    owner = {"trial": "one", "principal": "actor:default", "model": "fixture"}
    body = request()
    Harness.created = []
    try:
        await service.begin(owner, "actor-token", body)
        state = await service.poll(owner, body["turn_id"])
        result = {"ok": True, "receipt": "committed-once"}
        service.result(owner, body["turn_id"], state["calls"][0]["call_id"], result)
        completed = await service.poll(owner, body["turn_id"])
        assert completed["status"] == "completed"
        settings = Harness.created[0].kwargs["model_settings"]
        assert settings == {
            "context_window": 1048576,
            "max_output_tokens": 32000,
            "supports_vision": True,
            "thinking": {"type": "disabled"},
        }
        changed = deepcopy(model)
        changed["model_info"]["max_output_tokens"] = 8192
        save(changed)
        assert await service.begin(owner, "actor-token", body) == completed
        with pytest.raises(HTTPException, match="cannot change"):
            await service.begin(owner, "actor-token", request())
        assert len(Harness.created) == 1
    finally:
        await service.close()


def test_stale_or_missing_model_declaration_fails_before_native_launch(configured):
    root, model, save = configured
    service = ParticipantSessions(root / "participants", factory=Harness)
    owner = {"trial": "one", "principal": "actor:default", "model": "fixture"}
    write_json(
        root / "availability.json",
        {"fixture": {"digest": "stale", "protocols": ["anthropic"]}},
    )
    with pytest.raises(ValueError, match="preflight"):
        service.model_settings(owner)
    del model["model_info"]["harness_capabilities"]
    save(model)
    with pytest.raises(ValueError, match="declared"):
        service.model_settings(owner)
