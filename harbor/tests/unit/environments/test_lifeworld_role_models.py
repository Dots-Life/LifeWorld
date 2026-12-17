from dataclasses import dataclass
from types import SimpleNamespace

import pytest

from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment


@dataclass
class EngineConfig:
    engine_env: dict


def environment(actor="claude-opus-4-8", judge="claude-opus-4-8"):
    env = object.__new__(LifeWorldCuaEnvironment)
    env.session_id = "role-test"
    env._interface = "mixed"
    env._kwargs = {
        role + "_model_service": {
            "model": model,
            "protocol": "anthropic" if role == "actor" else "responses",
            "base_url": "https://gateway.invalid",
        }
        for role, model in [("actor", actor), ("judge", judge)]
    }
    env._actor_model_profiles = {}
    env._engine = SimpleNamespace(config=EngineConfig({"UNCHANGED": "value"}))
    return env


def test_world_roles_have_independent_models_tokens_and_named_actor_profiles(
    monkeypatch,
):
    seen = []

    def sign(service, **kwargs):
        seen.append((kwargs["role"], service["model"], service["protocol"]))
        return {**service, "api_key": "token:" + kwargs["role"]}

    monkeypatch.setattr(
        "harbor.environments.lifeworld.model_gateway.principal_service", sign
    )
    env = environment("actor-custom", "judge-custom")
    env._actor_model_profiles = {
        "budget": {
            "model": "named-custom",
            "protocol": "anthropic",
            "base_url": "https://gateway.invalid",
        }
    }
    env.bind_world_model_services()
    assert seen == [
        ("judge", "judge-custom", "responses"),
        ("actor:default", "actor-custom", "anthropic"),
        ("actor:budget", "named-custom", "anthropic"),
    ]
    assert env._judge_model_service["api_key"] == "token:judge"
    values = env._engine.config.engine_env
    assert values["LIFEWORLD_ACTOR_LLM_MODEL"] == "actor-custom"
    assert values["LIFEWORLD_ACTOR_LLM_PROTOCOL"] == "anthropic"
    assert values["LIFEWORLD_ACTOR_LLM_API_KEY"] == "token:actor:default"
    assert values["LIFEWORLD_ACTOR_LLM__BUDGET_MODEL"] == "named-custom"
    assert values["UNCHANGED"] == "value"


@pytest.mark.parametrize("role", ["actor", "judge"])
def test_missing_role_configuration_is_not_replaced_by_the_agent_model(role):
    env = environment()
    del env._kwargs[role + "_model_service"]
    with pytest.raises(ValueError, match=role):
        env.bind_world_model_services()


def test_invalid_role_protocol_is_rejected_before_gateway_request(monkeypatch):
    env = environment()
    env._kwargs["judge_model_service"]["protocol"] = "unknown"
    with pytest.raises(ValueError, match="unsupported judge"):
        env.bind_world_model_services()
