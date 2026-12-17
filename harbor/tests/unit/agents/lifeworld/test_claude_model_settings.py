"""Both Claude surfaces use the same declared model, without sharing authority."""

import json

from claude_agent_sdk import ClaudeAgentOptions
import pytest

from harbor.agents.lifeworld.claude import LifeWorldClaude
from harbor_cua.claude_model import ClaudeModelSettings
from harbor_cua.engine_participant import EngineParticipant
from lifeworld.model_service.configuration import native_model_settings


def model(thinking=None, *, output=131072):
    return {
        "model_info": {
            "max_input_tokens": 1048576,
            "max_output_tokens": output,
            "harness_capabilities": {"supports_vision": True},
        },
        "litellm_params": {"extra_body": {"thinking": thinking}},
    }


@pytest.mark.parametrize("thinking", [None, {"type": "disabled"}])
def test_actor_and_main_use_the_same_model_but_distinct_tools(
    tmp_path, monkeypatch, thinking
):
    resolved = native_model_settings(model(thinking))
    main = LifeWorldClaude.__new__(LifeWorldClaude)
    main._extra_env = {}
    main.bind_model_service(
        {
            "protocol": "anthropic",
            "pdf_input": "local",
            "api_key": "main-scoped",
            "base_url": "http://fixture.invalid",
            "native_model_settings": json.dumps(resolved),
        }
    )
    executable = tmp_path / "claude"
    executable.touch()
    monkeypatch.setattr(
        "harbor_cua.engine_participant._cli_version", lambda _: "fixture"
    )
    actor = EngineParticipant(
        session_id="fixture-session",
        root=tmp_path / "actor",
        system="My own role",
        definitions=[],
        model="fixture",
        base_url="http://fixture.invalid",
        token="actor-scoped",
        execute=None,
        cli_path=executable,
        model_settings=resolved,
    )
    native_main = main._native_model_settings.apply(
        ClaudeAgentOptions(
            tools=["Bash"],
            env={"CLAUDE_CODE_MAX_OUTPUT_TOKENS": "2048"},
            effort="high",
        )
    )
    keys = actor.model_settings.environment()
    assert {k: native_main.env[k] for k in keys} == {
        k: actor.options.env[k] for k in keys
    }
    assert native_main.env["CLAUDE_CODE_MAX_OUTPUT_TOKENS"] == "32000"
    assert int(native_main.env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"]) + 32000 < 1048576
    assert native_main.thinking == actor.options.thinking == thinking
    assert native_main.tools == ["Bash"] and actor.options.tools == []
    assert actor.options.setting_sources == [] and actor.options.strict_mcp_config
    assert actor.options.env["ANTHROPIC_AUTH_TOKEN"] == "actor-scoped"
    assert native_main.effort == (None if thinking else "high")


def test_explicit_thinking_budget_retains_room_for_answer_and_model_cap():
    resolved = native_model_settings(model({"type": "enabled", "budget_tokens": 64000}))
    assert resolved["max_output_tokens"] == 68096
    ClaudeModelSettings.parse(resolved)
    with pytest.raises(ValueError, match="no room"):
        native_model_settings(
            model({"type": "enabled", "budget_tokens": 8192}, output=8192)
        )
    assert native_model_settings(model(output=4096))["max_output_tokens"] == 4096


@pytest.mark.parametrize(
    "change",
    [
        {"max_output_tokens": 0},
        {"supports_vision": "true"},
        {"thinking": {"type": "disabled", "unexpected": True}},
        {"thinking": {"type": "enabled", "budget_tokens": 40000}},
    ],
)
def test_invalid_native_model_contract_is_rejected(change):
    resolved = {**native_model_settings(model()), **change}
    with pytest.raises(ValueError):
        ClaudeModelSettings.parse(resolved)


@pytest.mark.parametrize("extra", [None, False, []])
def test_invalid_provider_body_is_not_silently_treated_as_defaults(extra):
    declared = model()
    declared["litellm_params"]["extra_body"] = extra
    with pytest.raises(ValueError, match="extra_body"):
        native_model_settings(declared)
