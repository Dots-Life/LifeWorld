"""Image-owned harness setup must never enter the carrier's root installer."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from harbor.agents.installed.codex import Codex
from harbor.agents.installed.base import BaseInstalledAgent
from harbor.agents.lifeworld.adapters import (
    LifeWorldCodex,
    LifeWorldOpenCode,
    LifeWorldOpenHands,
)
from harbor.agents.lifeworld.claude import LifeWorldClaude
from harbor.models.environment_type import EnvironmentType


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "profile", [LifeWorldCodex, LifeWorldOpenCode, LifeWorldOpenHands, LifeWorldClaude]
)
async def test_image_profiles_do_not_run_carrier_installers(tmp_path, profile):
    agent = profile(logs_dir=tmp_path, model_name="fixture")
    environment = SimpleNamespace(
        type=lambda: EnvironmentType.LIFEWORLD_LOCAL,
        exec=AsyncMock(side_effect=AssertionError("installer entered the guest")),
    )
    await agent.presetup(environment)
    await agent.postsetup(environment)
    environment.exec.assert_not_awaited()


@pytest.mark.asyncio
async def test_native_setup_does_not_open_a_guest_before_primary_session(tmp_path):
    agent = LifeWorldCodex(logs_dir=tmp_path, model_name="fixture")

    environment = SimpleNamespace(
        type=lambda: EnvironmentType.LIFEWORLD_LOCAL,
        default_user="user",
        exec=AsyncMock(side_effect=AssertionError("setup entered the guest")),
        open_native_process=AsyncMock(),
        complete_native_bootstrap=AsyncMock(),
        guest_model_base_url=lambda value: value,
    )
    await agent.presetup(environment)
    await BaseInstalledAgent.setup(agent, environment)
    environment.exec.assert_not_awaited()




@pytest.mark.parametrize(
    "profile", [LifeWorldCodex, LifeWorldOpenCode, LifeWorldOpenHands]
)
async def test_native_adapters_do_not_execute_or_upload_before_primary(
    tmp_path, profile
):
    agent = profile(
        logs_dir=tmp_path,
        model_name="fixture",
        working_directory="/home/user/Documents",
        config_directory="/home/user/.config/assistant",
        extra_env={
            "DESKTOP_MODEL_BASE_URL": "http://guest-model:19968/v1",
            "DESKTOP_MODEL_API_KEY": "fixture-only",
        },
    )
    agent._model_token_limits = {"context_window": 524288, "max_output_tokens": 131072}
    if profile is LifeWorldOpenHands:
        agent._model_capabilities = {"supports_vision": True}
    environment = SimpleNamespace(
        default_user="user",
        evaluator_runtime_user=lambda: "user",
        open_native_process=AsyncMock(),
        complete_native_bootstrap=AsyncMock(),
        guest_model_base_url=lambda v: v,
        exec=AsyncMock(side_effect=AssertionError("secondary setup process")),
        upload_file=AsyncMock(side_effect=AssertionError("secondary setup upload")),
    )
    await agent.setup(environment)
    environment.exec.assert_not_awaited()
    environment.upload_file.assert_not_awaited()
    environment.open_native_process.assert_not_awaited()
    if profile is LifeWorldOpenCode:
        assert (
            agent._native_transport.config["env"][
                "OPENCODE_EXPERIMENTAL_OUTPUT_TOKEN_MAX"
            ]
            == "131072"
        )
    assert agent._native_transport.config["argv"][:3] == [
        "/usr/bin/python3",
        "-I",
        "-c",
    ]


async def test_claude_native_setup_uses_one_primary_process(tmp_path):
    agent = LifeWorldClaude(
        logs_dir=tmp_path,
        model_name="fixture",
        working_directory="/home/user/Documents",
        config_directory="/home/user/.config/claude",
        extra_env={
            "ANTHROPIC_BASE_URL": "http://guest-model:19968",
            "ANTHROPIC_API_KEY": "fixture-only",
        },
    )
    agent._pdf_input = "native"
    env = SimpleNamespace(
        default_user="user",
        evaluator_runtime_user=lambda: "user",
        open_native_process=AsyncMock(),
        complete_native_bootstrap=AsyncMock(),
        exec=AsyncMock(side_effect=AssertionError("setup crossed primary barrier")),
        upload_file=AsyncMock(side_effect=AssertionError("setup upload")),
    )
    await agent.setup(env)
    env.exec.assert_not_awaited()
    env.upload_file.assert_not_awaited()
    env.open_native_process.assert_not_awaited()
    assert agent._native_transport.config["argv"][:3] == [
        "/usr/bin/python3",
        "-I",
        "-c",
    ]
