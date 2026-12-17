"""Generic registration for named installed-agent tool policies.

Benchmark-specific policies belong to the benchmark's harness package. This
module retains only the small compatibility registry used by generic agents.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

__all__ = [
    "ToolPolicy",
    "register_tool_policy",
    "resolve_tool_policy",
    "tool_policy_names",
]


@dataclass(frozen=True)
class ToolPolicy:
    tools: tuple[str, ...]
    disallowed_tools: tuple[str, ...] = ()
    append_system_prompt: str | None = None
    settings: str | None = None

    def as_flag_kwargs(self) -> dict[str, Any]:
        visible = ",".join(self.tools)
        flags: dict[str, Any] = {"tools": visible, "allowed_tools": visible}
        if self.disallowed_tools:
            flags["disallowed_tools"] = ",".join(self.disallowed_tools)
        if self.append_system_prompt is not None:
            flags["append_system_prompt"] = self.append_system_prompt
        if self.settings is not None:
            flags["settings"] = self.settings
        return flags


PolicyResolver = Callable[[frozenset[str]], ToolPolicy]
_POLICIES: dict[str, PolicyResolver] = {}


def register_tool_policy(name: str, resolver: PolicyResolver) -> None:
    existing = _POLICIES.get(name)
    if existing is not None and existing is not resolver:
        raise ValueError(
            f"Tool policy is already registered with a different resolver: {name}"
        )
    _POLICIES[name] = resolver


def tool_policy_names() -> tuple[str, ...]:
    return tuple(sorted(_POLICIES))


def resolve_tool_policy(name: str, mcp_server_names: Iterable[str]) -> ToolPolicy:
    resolver = _POLICIES.get(name)
    if resolver is None:
        known = ", ".join(tool_policy_names()) or "<none>"
        raise ValueError(f"Unknown tool policy {name!r}; registered policies: {known}")
    return resolver(frozenset(mcp_server_names))
