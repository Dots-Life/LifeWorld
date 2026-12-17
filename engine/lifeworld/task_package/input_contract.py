"""Portable authoring checks shared by assembly and the public SDK."""

from __future__ import annotations
from pathlib import PurePosixPath
from typing import Any
from ..apps.package_schema import AppPackageError
from .runtime_capabilities import (
    RuntimeCapabilityContractError,
    validate_required_runtime_capabilities,
    INTERFACE_OWNED_CAPABILITIES,
)

DEFAULT_AGENT_TIMEOUT_SEC = 5 * 60 * 60


_MONTHS = (
    "January", "February", "March", "April", "May", "June",
    "July", "August", "September", "October", "November", "December",
)


def deadline_sentence(
    runtime: dict[str, Any], timezone_name: str, *, locale: str = ""
) -> str | None:
    """The user's own words for the enforced world deadline (v3.6 F-9).

    Authors only fill ``agent_runtime.world_deadline_at``; the request ends
    with one natural sentence in the persona's local time and the desktop's
    language, e.g. ``我需要在 2026年11月6日 17:00 前办好。`` or
    ``I need this done by 17:00 on November 6, 2026.`` -- no platform jargon.
    """
    from ..core.clock import parse_world_datetime, resolve_timezone

    deadline = runtime["world_deadline_at"]
    if deadline is None:
        return None
    local = parse_world_datetime(deadline).astimezone(resolve_timezone(timezone_name))
    if locale.lower().startswith("en"):
        month = _MONTHS[local.month - 1]
        return f"I need this done by {local:%H:%M} on {month} {local.day}, {local.year}."
    return f"我需要在 {local.year}年{local.month}月{local.day}日 {local:%H:%M} 前办好。"


def delivery_instruction(
    instruction: str, runtime: dict[str, Any], timezone_name: str, *, locale: str = ""
) -> str:
    """Append the user's deadline sentence to the end of the request."""
    sentence = deadline_sentence(runtime, timezone_name, locale=locale)
    if sentence is None:
        return instruction
    return instruction + "\n\n" + sentence


def validate_initial_fact_selection(value):
    if type(value) is not list:
        raise AppPackageError("initial_facts must be a list")
    seen = set()
    for row in value:
        if type(row) is not dict or set(row) != {"source", "fact", "provider"}:
            raise AppPackageError(
                "Initial fact selection requires source, fact and provider"
            )
        source = row["source"]
        if (
            type(source) is not dict
            or set(source) != {"kind", "ref"}
            or source["kind"] not in {"person", "organization"}
        ):
            raise AppPackageError(
                "Initial fact source requires an exact person or organization"
            )
        if any(
            type(item) is not str or not item.strip()
            for item in [source["ref"], row["fact"], row["provider"]]
        ):
            raise AppPackageError(
                "Initial fact selection requires exact nonempty identities"
            )
        key = (source["kind"], source["ref"], row["fact"])
        if key in seen:
            raise AppPackageError(
                "One source fact cannot initialize multiple providers"
            )
        seen.add(key)
    return value


def validate_product_binding(app_id, mode, binding):
    """Checks that need only the public App manifest and installation binding."""
    if not isinstance(binding, dict):
        raise AppPackageError(f"{app_id}.binding must be an object")
    operator_ref = binding.get("operator_ref")
    institutions = binding.get("institution_refs")
    scope = binding.get("provider_scope") or {}
    if not isinstance(scope, dict):
        raise AppPackageError(f"{app_id}.binding.provider_scope must be an object")
    if mode == "local_personal" and (
        operator_ref or institutions or any(scope.values())
    ):
        raise AppPackageError(
            f"{app_id} local_personal App cannot declare a tenant binding"
        )
    if mode == "provider_portal" and not operator_ref:
        raise AppPackageError(f"{app_id} provider_portal requires binding.operator_ref")
    if mode == "provider_portal" and any(scope.values()):
        raise AppPackageError(
            f"{app_id} provider_portal cannot aggregate provider_scope"
        )


def _validate_agent_runtime(value: Any) -> dict[str, Any]:
    """Validate the controller-only formal agent runtime contract."""

    if type(value) is not dict:
        raise AppPackageError("agent_runtime must be an object")
    allowed = {
        "working_directory",
        "allow_internet",
        "required_capabilities",
        "timeout_sec",
        "world_deadline_at",
        "completion",
    }
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise AppPackageError(f"unknown agent_runtime fields: {unknown}")
    required = {
        "working_directory",
        "allow_internet",
        "required_capabilities",
    }
    missing = sorted(required - set(value))
    if missing:
        raise AppPackageError(f"missing agent_runtime fields: {missing}")

    timeout_sec = value.get("timeout_sec", DEFAULT_AGENT_TIMEOUT_SEC)
    if type(timeout_sec) is not int or timeout_sec <= 0:
        raise AppPackageError("agent_runtime.timeout_sec must be a positive integer")
    from lifeworld.time_runtime.deadline import deadline_ns

    world_deadline_at = value.get("world_deadline_at")
    try:
        deadline_ns(world_deadline_at)
    except ValueError as exc:
        raise AppPackageError(str(exc)) from exc

    raw = value["working_directory"]
    if type(raw) is not str:
        raise AppPackageError("agent_runtime.working_directory must be a string")
    path = PurePosixPath(raw)
    if (
        not raw
        or raw != raw.strip()
        or path.is_absolute()
        or path == PurePosixPath(".")
        or any(
            part in {"", ".", "..", "~"} or part.startswith(".") for part in path.parts
        )
        or any(ord(char) < 32 for char in raw)
    ):
        raise AppPackageError(
            "agent_runtime.working_directory must be a visible path relative "
            "to the persona user home"
        )
    allow_internet = value["allow_internet"]
    if type(allow_internet) is not bool:
        raise AppPackageError("agent_runtime.allow_internet must be a boolean")
    try:
        required_capabilities = validate_required_runtime_capabilities(
            value["required_capabilities"]
        )
    except RuntimeCapabilityContractError as exc:
        raise AppPackageError(str(exc)) from exc
    # Product-surface requirements are derived from App installations.
    restated = sorted(set(required_capabilities) & INTERFACE_OWNED_CAPABILITIES)
    if restated:
        raise AppPackageError(
            "agent_runtime.required_capabilities must not restate "
            f"interface-owned capabilities: {restated}; they are supplied by "
            "the selected interface profile"
        )
    # I-17: how a Trial ends. Absent means the historical [DONE] marker
    # contract; omitted from compiled artifacts so old builds are unchanged.
    completion = value.get("completion")
    if completion is not None and completion not in {"marker", "quiescence"}:
        raise AppPackageError(
            "agent_runtime.completion must be 'marker' or 'quiescence'"
        )
    if completion == "quiescence" and world_deadline_at is None:
        raise AppPackageError(
            "agent_runtime.completion 'quiescence' requires world_deadline_at"
        )
    return {
        **({"completion": completion} if completion is not None else {}),
        "timeout_sec": timeout_sec,
        "world_deadline_at": world_deadline_at,
        "working_directory": path.as_posix(),
        "allow_internet": allow_internet,
        "required_capabilities": required_capabilities,
    }


def _exact_fields(value: dict[str, Any], allowed: set[str], *, label: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise AppPackageError(f"unknown {label} fields: {unknown}")


def _required_fields(value: dict[str, Any], required: set[str], *, label: str) -> None:
    missing = sorted(required - set(value))
    if missing:
        raise AppPackageError(f"missing {label} fields: {missing}")


def _strict_string(value: Any, *, label: str) -> str:
    if not isinstance(value, str):
        raise AppPackageError(f"{label} must be a string")
    if value != value.strip():
        raise AppPackageError(f"{label} must not contain surrounding whitespace")
    if not value:
        raise AppPackageError(f"{label} cannot be empty")
    return value


def _task_metadata_projection(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        raise AppPackageError("Task metadata must be an object")
    fields = {"difficulty", "purpose", "world_data_purpose"}
    _exact_fields(value, fields, label="Task metadata")
    _required_fields(value, {"difficulty"}, label="Task metadata")
    return {
        field_name: _strict_string(value[field_name], label=f"metadata.{field_name}")
        for field_name in ("difficulty", "purpose", "world_data_purpose")
        if field_name in value
    }
