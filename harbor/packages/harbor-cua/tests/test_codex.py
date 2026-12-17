from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock

import harbor_cua.codex as codex_module
import pytest
from harbor_cua.codex import CuaCodex
from harbor_cua.codex_profile import CodexHarnessProfile

from harbor.environments.base import BaseEnvironment
from harbor.models.task.config import MCPServerConfig


def _profile(**overrides: Any) -> CodexHarnessProfile:
    values: dict[str, Any] = {
        "profile_id": "test-cua-codex",
        "cli_version": "0.0.0-cua",
        "revision_factory": lambda: "profile-revision",
        "provider_name": "openrouter",
        "provider_env_key": "OPENROUTER_API_KEY",
        "default_base_url": "http://127.0.0.1:18080/v1",
        "require_preinstalled": True,
        "manifest_metadata": {"benchmark": "test"},
    }
    values.update(overrides)
    return CodexHarnessProfile(**values)


def _agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    profile: CodexHarnessProfile | None = None,
    **kwargs: Any,
) -> CuaCodex:
    selected = profile or _profile()
    monkeypatch.setattr(
        codex_module,
        "load_codex_harness_profile",
        lambda _path: selected,
    )
    return CuaCodex(
        logs_dir=tmp_path,
        harness_profile_import_path="tests:CODEX_PROFILE",
        **kwargs,
    )


def _cua_server() -> MCPServerConfig:
    return MCPServerConfig(
        name="cua",
        transport="stdio",
        command="node",
        args=["/home/user/cua_mcp_server/src/index.js"],
    )


def test_profile_pins_revision_and_cli_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = _agent(tmp_path, monkeypatch)

    assert agent.version() == "0.0.0-cua"
    assert agent._harness_profile_revision == "profile-revision"

    with pytest.raises(ValueError, match="harness_profile_revision"):
        _agent(tmp_path, monkeypatch, harness_profile_revision="different-revision")
    agent._write_harness_manifest()
    manifest = json.loads((tmp_path / "harness.json").read_text())
    assert manifest["profile_revision"] == "profile-revision"
    assert manifest["requested_profile_revision"] is None
    with pytest.raises(ValueError, match="version is fixed"):
        _agent(tmp_path, monkeypatch, version="0.114.0")


@pytest.mark.asyncio
async def test_install_requires_matching_preinstalled_fork(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = _agent(tmp_path, monkeypatch)
    matching = SimpleNamespace(
        exec=AsyncMock(
            return_value=SimpleNamespace(
                return_code=0,
                stdout="codex-cli 0.0.0-cua\n",
            )
        )
    )

    await agent.install(cast(BaseEnvironment, matching))
    assert matching.exec.await_args.kwargs["suppress_stdout"] is False

    stale = SimpleNamespace(
        exec=AsyncMock(
            return_value=SimpleNamespace(
                return_code=0,
                stdout="codex-cli 0.114.0\n",
            )
        )
    )
    with pytest.raises(RuntimeError, match="required fork"):
        await agent.install(cast(BaseEnvironment, stale))


def test_config_uses_responses_provider_and_cua_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = _agent(
        tmp_path,
        monkeypatch,
        model_name="openai/gpt-5.6-sol",
        base_url="https://gateway.example/v1/",
        mcp_servers=[_cua_server()],
        provider_overrides={"stream_idle_timeout_ms": 3_600_000},
        web_search="disabled",
        feature_overrides={"multi_agent_v2": True},
    )

    config = agent._build_config_toml("http://localhost:5000")

    assert config.index('model_provider = "openrouter"') < config.index("[")
    assert config.index('web_search = "disabled"') < config.index("[")
    assert 'base_url = "https://gateway.example/v1"' in config
    assert 'env_key = "OPENROUTER_API_KEY"' in config
    assert "[mcp_servers.cua]" in config
    assert 'command = "node"' in config
    assert 'args = ["/home/user/cua_mcp_server/src/index.js"]' in config
    assert 'env = { CUA_SERVER_URL = "http://localhost:5000" }' in config
    assert "stream_idle_timeout_ms = 3600000" in config
    assert "multi_agent_v2 = true" in config


def test_rejects_invalid_web_search_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with pytest.raises(ValueError, match="web_search"):
        _agent(
            tmp_path,
            monkeypatch,
            web_search=cast(Any, "unsupported"),
        )


def test_exec_keeps_full_model_slug_and_uses_unlinked_stdin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = _agent(
        tmp_path,
        monkeypatch,
        model_name="openai/gpt-5.6-sol",
    )

    command = agent._build_exec_command("/logs/agent/.harbor-prompt")

    assert "--model openai/gpt-5.6-sol" in command
    assert "exec 3< /logs/agent/.harbor-prompt" in command
    assert "rm -f /logs/agent/.harbor-prompt" in command
    assert "<&3 3<&-" in command
    assert "model_reasoning_effort=high" in command


def test_harness_manifest_records_profile_and_effective_provider(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    agent = _agent(
        tmp_path,
        monkeypatch,
        mcp_servers=[_cua_server()],
        provider_overrides={"request_max_retries": 4},
    )

    agent._write_harness_manifest()

    payload = json.loads((tmp_path / "harness.json").read_text(encoding="utf-8"))
    assert payload["benchmark"] == "test"
    assert payload["profile_id"] == "test-cua-codex"
    assert payload["profile_revision"] == "profile-revision"
    assert payload["codex_cli_version"] == "0.0.0-cua"
    assert payload["provider_overrides"] == {"request_max_retries": 4}
    assert payload["web_search"] is None
