from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from harbor_cua.claude_code import CuaClaudeCode
from harbor_cua.harness_profile import ClaudeHarnessProfile, HarnessToolPolicy
from harbor_cua.runtime_profile import (
    CuaRuntimeProfile,
    RuntimeService,
    load_runtime_profile,
)


class _Runtime(CuaRuntimeProfile):
    profile_id = "test-runtime"

    def revision(self) -> str:
        return "revision"

    def validate_task(self, task):
        return None

    def services(self):
        return (RuntimeService("control", 5000),)

    async def wait_ready(self, environment, timeout_sec):
        return None

    async def provision_agent_runtime(self, environment):
        return None

    async def probe_agent_runtime(self, environment):
        return None


RUNTIME = _Runtime()


def test_runtime_profile_loader_accepts_only_typed_profiles() -> None:
    loaded = load_runtime_profile(f"{__name__}:RUNTIME")
    assert loaded is RUNTIME
    assert loaded.services() == (RuntimeService("control", 5000),)
    assert loaded.default_client_password({}) == "password"


def test_deny_only_harness_policy_is_a_first_class_contract() -> None:
    profile = ClaudeHarnessProfile(
        profile_id="deny-only",
        cli_version="1.2.3",
        revision_factory=lambda: "abc",
        tool_policy=HarnessToolPolicy(None, ("WebFetch",)),
    )
    assert profile.tool_policy.allowed_tools is None
    assert profile.tool_policy.disallowed_tools == ("WebFetch",)


OVERRIDABLE_DENY_PROFILE = ClaudeHarnessProfile(
    profile_id="overridable-deny",
    cli_version="1.2.3",
    revision_factory=lambda: "abc",
    tool_policy=HarnessToolPolicy(None, ("WebFetch",)),
)


@pytest.mark.parametrize(
    ("override", "extra", "expected"),
    [
        (None, (), ("WebFetch",)),
        (("Bash",), (), ("Bash",)),
        ((), ("Read",), ("Read",)),
    ],
)
def test_yaml_can_override_profile_disallowed_tools(
    tmp_path: Path,
    override: tuple[str, ...] | None,
    extra: tuple[str, ...],
    expected: tuple[str, ...],
) -> None:
    agent = CuaClaudeCode(
        logs_dir=tmp_path,
        model_name="test-model",
        harness_profile_import_path=f"{__name__}:OVERRIDABLE_DENY_PROFILE",
        disallowed_tools_override=override,
        extra_disallowed_tools=extra,
    )

    policy = agent._effective_tool_policy()

    assert policy.disallowed_tools == expected


@pytest.mark.parametrize("revision", ["legacy", "unlisted-worker-revision"])
def test_harness_rejects_changed_profile_source_revision(
    tmp_path: Path, revision: str
) -> None:
    with pytest.raises(ValueError, match="harness_profile_revision"):
        CuaClaudeCode(
            logs_dir=tmp_path,
            model_name="test-model",
            harness_profile_import_path=f"{__name__}:OVERRIDABLE_DENY_PROFILE",
            harness_profile_revision=revision,
        )


class _Files:
    def __init__(self) -> None:
        self.writes: list[tuple[str, bytes, int]] = []

    async def write_file(self, path: str, data: bytes, *, mode: int) -> None:
        self.writes.append((path, data, mode))








