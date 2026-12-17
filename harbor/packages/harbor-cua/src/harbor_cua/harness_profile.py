"""Benchmark-neutral Claude Code harness policy."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from harbor_cua.imports import import_object

SetupHook = Callable[[Any], Awaitable[None]]
McpServers = Mapping[str, Any] | Iterable[Any]
McpValidator = Callable[[McpServers], None]
RevisionFactory = Callable[[], str]
ToolPolicyFactory = Callable[[frozenset[str]], "HarnessToolPolicy"]


async def _noop_setup(environment: Any) -> None:
    return None


def _noop_validate(servers: McpServers) -> None:
    return None


@dataclass(frozen=True, slots=True)
class HarnessToolPolicy:
    """Allow-list when present, plus an unconditional deny-list."""

    allowed_tools: tuple[str, ...] | None
    disallowed_tools: tuple[str, ...] = ()
    tools: tuple[str, ...] | None = None
    append_system_prompt: str | None = None
    settings: str | None = None

    def __post_init__(self) -> None:
        allowed = set(self.allowed_tools or ())
        overlap = allowed.intersection(self.disallowed_tools)
        if overlap:
            raise ValueError(
                f"Tools cannot be both allowed and denied: {sorted(overlap)}"
            )

    def as_flag_kwargs(self) -> dict[str, Any]:
        flags: dict[str, Any] = {}
        visible_tools = self.tools if self.tools is not None else self.allowed_tools
        if visible_tools is not None:
            flags["tools"] = ",".join(visible_tools)
        if self.allowed_tools is not None:
            flags["allowed_tools"] = ",".join(self.allowed_tools)
        if self.disallowed_tools:
            flags["disallowed_tools"] = ",".join(self.disallowed_tools)
        if self.append_system_prompt is not None:
            flags["append_system_prompt"] = self.append_system_prompt
        if self.settings is not None:
            flags["settings"] = self.settings
        return flags


@dataclass(frozen=True, slots=True)
class ClaudeHarnessProfile:
    profile_id: str
    cli_version: str
    revision_factory: RevisionFactory
    tool_policy: HarnessToolPolicy
    tool_policy_factory: ToolPolicyFactory | None = None
    prompt_template_path: Path | None = None
    claude_md_path: Path | None = None
    local_skills_dir: Path | None = None
    extra_env: Mapping[str, str] = field(default_factory=dict)
    cli_flag_defaults: Mapping[str, Any] = field(default_factory=dict)
    working_directory: str | None = "/home/user"
    inherit_image_skills: bool = False
    natural_user_turns: bool = False
    natural_text_termination: bool = False
    supports_multiphase: bool = False
    multiphase_metadata_key: str = "cua_multiphase"
    multiphase_step_metadata_key: str = "cua_phase_index"
    manifest_metadata: Mapping[str, Any] = field(default_factory=dict)
    artifact_manifests: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    validate_mcp: McpValidator = _noop_validate
    setup: SetupHook = _noop_setup

    def revision(self) -> str:
        revision = self.revision_factory()
        if not revision:
            raise ValueError(
                f"Harness profile {self.profile_id!r} has an empty revision"
            )
        return revision

    def validate_mcp_servers(self, servers: McpServers) -> None:
        self.validate_mcp(servers)

    def resolve_tool_policy(self, server_names: frozenset[str]) -> HarnessToolPolicy:
        if self.tool_policy_factory is not None:
            return self.tool_policy_factory(server_names)
        return self.tool_policy

    async def setup_hook(self, environment: Any) -> None:
        await self.setup(environment)


def load_harness_profile(import_path: str) -> ClaudeHarnessProfile:
    value = import_object(import_path)
    if not isinstance(value, ClaudeHarnessProfile):
        raise TypeError(
            f"{import_path!r} resolved to {type(value).__name__}, "
            "expected ClaudeHarnessProfile"
        )
    if not value.profile_id or not value.cli_version:
        raise ValueError(f"Invalid harness profile at {import_path!r}")
    value.revision()
    return value


__all__ = [
    "ClaudeHarnessProfile",
    "HarnessToolPolicy",
    "McpServers",
    "load_harness_profile",
]
