"""v3.6 F-3: native clients see the upstream model and a neutral provider.

The platform alias (e.g. ``sft_teacher_final``) is an experiment name. The
gateway maps the visible upstream name back to the trial's bound alias, so
only client-visible configuration changes; evidence keeps ``model_name``.
"""

import json

import pytest

from harbor.agents.lifeworld.adapters import LifeWorldCodex, LifeWorldOpenCode
from harbor.agents.lifeworld.claude import LifeWorldClaude
from harbor.agents.lifeworld.configuration import PROTOCOLS
from harbor.agents.lifeworld.extended_configuration import runtime_configuration
from harbor_cua.model_budget import PROVIDER_ID

ALIAS = "sft_teacher_final"
VISIBLE = "example-model"
LIMITS = {"context_window": 524288, "max_output_tokens": 131072}


def service(protocol="anthropic", **extra):
    return {
        "protocol": protocol,
        "base_url": "http://model.test/v1",
        "model": ALIAS,
        "visible_model": VISIBLE,
        "api_key": "fixture-only",
        "model_token_limits": json.dumps(LIMITS),
        "model_capabilities": json.dumps({"supports_vision": True}),
        **extra,
    }


def test_provider_id_is_neutral():
    assert PROVIDER_ID not in {"gateway", "lifeworld"}
    assert "gateway" not in PROVIDER_ID.lower()


def test_opencode_config_names_the_upstream_model_not_the_alias(tmp_path):
    agent = LifeWorldOpenCode(logs_dir=tmp_path, model_name=ALIAS)
    agent.bind_model_service(service())
    config = agent._native_config()
    text = json.dumps(config)
    assert ALIAS not in text
    assert config["model"] == f"{PROVIDER_ID}/{VISIBLE}"
    assert "gateway" not in config["provider"]
    assert config["provider"][PROVIDER_ID]["models"][VISIBLE]
    # Evidence and accounting keep the platform alias.
    assert agent.model_name == ALIAS


@pytest.mark.parametrize("harness", ["openclaw", "dsh"])
def test_extended_runtime_config_carries_no_alias(harness):
    config = runtime_configuration(
        harness,
        model=VISIBLE,
        base_url="http://model.test/v1",
        cwd="/home/user/Documents",
        directory="/home/user/.config/assistant",
        servers=[],
        vision=True,
        gateway_token="t",
        system_instructions="",
        context_window=524288,
        max_tokens=32768,
    )
    text = json.dumps(config)
    assert ALIAS not in text
    if harness == "openclaw":
        assert config["models"]["providers"][PROVIDER_ID]["models"][0]["id"] == VISIBLE
        assert config["agents"]["defaults"]["model"]["primary"] == f"{PROVIDER_ID}/{VISIBLE}"
    else:
        model = next(row for row in config if row["id"] == "model")
        assert list(model["config"]["providers"]) == [PROVIDER_ID]


def test_codex_profile_provider_is_neutral(tmp_path):
    agent = LifeWorldCodex(logs_dir=tmp_path, model_name=ALIAS)
    agent.bind_model_service(service(protocol=PROTOCOLS["codex"]))
    assert agent.harness_profile.provider_name == PROVIDER_ID
    assert agent._client_model() == VISIBLE


def test_claude_env_names_the_upstream_model(tmp_path):
    agent = LifeWorldClaude(logs_dir=tmp_path, model_name=ALIAS)
    agent.bind_model_service(service(pdf_input="local"))
    env = agent._native_environment()
    for key in (
        "ANTHROPIC_MODEL",
        "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "CLAUDE_CODE_SUBAGENT_MODEL",
    ):
        if key in env:
            assert env[key] == VISIBLE, key
    assert ALIAS not in json.dumps(env)


def test_without_a_gateway_binding_clients_fall_back_to_model_name(tmp_path):
    agent = LifeWorldOpenCode(logs_dir=tmp_path, model_name=ALIAS)
    assert agent._client_model() == ALIAS
