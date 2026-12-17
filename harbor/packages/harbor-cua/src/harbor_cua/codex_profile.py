"""Benchmark-neutral policy for a computer-use Codex harness."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from harbor_cua.imports import import_object

SetupHook = Callable[[Any], Awaitable[None]]
McpServers = Mapping[str, Any] | Iterable[Any]
McpValidator = Callable[[McpServers], None]
RevisionFactory = Callable[[], str]


async def _noop_setup(environment: Any) -> None:
    return None


def _noop_validate(servers: McpServers) -> None:
    return None


@dataclass(frozen=True, slots=True)
class CodexHarnessProfile:
    """Pinned Codex runtime policy supplied by a benchmark adapter."""

    profile_id: str
    cli_version: str
    revision_factory: RevisionFactory
    provider_name: str = "openrouter"
    provider_env_key: str = "OPENROUTER_API_KEY"
    default_base_url: str = "http://127.0.0.1:18080/v1"
    transport_python: str = "python3"
    require_preinstalled: bool = True
    cua_mcp_server_names: tuple[str, ...] = ("cua", "cua-desktop")
    provider_defaults: Mapping[str, str | int | float | bool] = field(
        default_factory=dict
    )
    feature_defaults: Mapping[str, bool] = field(default_factory=dict)
    manifest_metadata: Mapping[str, Any] = field(default_factory=dict)
    artifact_manifests: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    validate_mcp: McpValidator = _noop_validate
    setup: SetupHook = _noop_setup

    def __post_init__(self) -> None:
        if not self.profile_id or not self.cli_version:
            raise ValueError("Codex harness profile ID and CLI version are required")
        if not self.provider_name or not self.provider_env_key:
            raise ValueError(
                "Codex model provider name and environment key are required"
            )
        if not self.default_base_url.strip():
            raise ValueError("Codex default base URL cannot be empty")
        if not self.cua_mcp_server_names:
            raise ValueError("Codex harness must declare a CUA MCP server name")

    def revision(self) -> str:
        revision = self.revision_factory()
        if not revision:
            raise ValueError(
                f"Codex harness profile {self.profile_id!r} has an empty revision"
            )
        return revision

    def validate_mcp_servers(self, servers: McpServers) -> None:
        self.validate_mcp(servers)

    async def setup_hook(self, environment: Any) -> None:
        await self.setup(environment)


def load_codex_harness_profile(import_path: str) -> CodexHarnessProfile:
    value = import_object(import_path)
    if not isinstance(value, CodexHarnessProfile):
        raise TypeError(
            f"{import_path!r} resolved to {type(value).__name__}, "
            "expected CodexHarnessProfile"
        )
    value.revision()
    return value


__all__ = ["CodexHarnessProfile", "McpServers", "load_codex_harness_profile"]
