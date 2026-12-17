"""World-owned formal runtime capability catalog and Task requirements."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

RUNTIME_CAPABILITY_CATALOG_SCHEMA_ID = "lifeworld.runtime-capability-catalog"
RUNTIME_CAPABILITY_CATALOG_PATH = (
    Path(__file__).resolve().parents[2]
    / "contracts"
    / "lifeworld"
    / "runtime-capabilities"
    / "corpus.json"
)
RUNTIME_PROVIDER_ROLES = ("agent", "controller", "environment")
_CAPABILITY_ID = re.compile(r"^[a-z][a-z0-9]*(?:[._][a-z][a-z0-9]*)+$")


class RuntimeCapabilityContractError(ValueError):
    """The World-owned runtime capability contract is malformed or violated."""


@dataclass(frozen=True)
class RuntimeCapability:
    """One implementation-neutral capability and its required provider roles."""

    capability_id: str
    required_provider_roles: tuple[str, ...]
    description: str


@dataclass(frozen=True)
class RuntimeCapabilityCatalog:
    """The canonical formal-runtime capability contract."""

    schema_id: str
    provider_roles: tuple[str, ...]
    capabilities: tuple[RuntimeCapability, ...]

    @property
    def capability_ids(self) -> tuple[str, ...]:
        return tuple(item.capability_id for item in self.capabilities)


def _strict_string(value: Any, *, label: str) -> str:
    if type(value) is not str or not value or value != value.strip():
        raise RuntimeCapabilityContractError(
            f"{label} must be a non-empty canonical string"
        )
    return value


def _strict_object_pairs(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise RuntimeCapabilityContractError(
                f"runtime capability catalog contains duplicate field {key!r}"
            )
        value[key] = item
    return value


def load_runtime_capability_catalog(
    path: str | Path = RUNTIME_CAPABILITY_CATALOG_PATH,
) -> RuntimeCapabilityCatalog:
    """Load and fully validate the World-owned capability catalog."""

    source = Path(path)
    if source.is_symlink() or not source.is_file():
        raise RuntimeCapabilityContractError(
            f"runtime capability catalog must be a real file: {source}"
        )
    try:
        value = json.loads(
            source.read_text(encoding="utf-8"),
            object_pairs_hook=_strict_object_pairs,
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RuntimeCapabilityContractError(
            f"runtime capability catalog is not valid UTF-8 JSON: {source}"
        ) from exc
    if type(value) is not dict or set(value) != {
        "schema_id",
        "provider_roles",
        "capabilities",
    }:
        raise RuntimeCapabilityContractError(
            "runtime capability catalog must contain exactly schema_id, "
            "provider_roles, and capabilities"
        )
    if (
        type(value["schema_id"]) is not str
        or value["schema_id"] != RUNTIME_CAPABILITY_CATALOG_SCHEMA_ID
    ):
        raise RuntimeCapabilityContractError(
            "unsupported runtime capability catalog schema identity: "
            f"{value['schema_id']!r}"
        )
    roles = value["provider_roles"]
    if (
        type(roles) is not list
        or any(type(role) is not str for role in roles)
        or roles != list(RUNTIME_PROVIDER_ROLES)
    ):
        raise RuntimeCapabilityContractError(
            "runtime capability catalog provider_roles must equal the canonical "
            f"order {list(RUNTIME_PROVIDER_ROLES)!r}"
        )
    rows = value["capabilities"]
    if type(rows) is not list or not rows:
        raise RuntimeCapabilityContractError(
            "runtime capability catalog capabilities must be a non-empty list"
        )

    capabilities: list[RuntimeCapability] = []
    seen: set[str] = set()
    for index, row in enumerate(rows):
        label = f"runtime capability catalog capabilities[{index}]"
        if type(row) is not dict or set(row) != {
            "id",
            "required_provider_roles",
            "description",
        }:
            raise RuntimeCapabilityContractError(
                f"{label} must contain exactly id, required_provider_roles, "
                "and description"
            )
        capability_id = _strict_string(row["id"], label=f"{label}.id")
        if _CAPABILITY_ID.fullmatch(capability_id) is None:
            raise RuntimeCapabilityContractError(
                f"{label}.id is not a canonical capability ID"
            )
        if capability_id in seen:
            raise RuntimeCapabilityContractError(
                f"runtime capability catalog contains duplicate ID {capability_id!r}"
            )
        seen.add(capability_id)
        required_roles = row["required_provider_roles"]
        if type(required_roles) is not list or not required_roles:
            raise RuntimeCapabilityContractError(
                f"{label}.required_provider_roles must be a non-empty list"
            )
        if any(type(role) is not str for role in required_roles):
            raise RuntimeCapabilityContractError(
                f"{label}.required_provider_roles must contain strings"
            )
        if len(required_roles) != len(set(required_roles)):
            raise RuntimeCapabilityContractError(
                f"{label}.required_provider_roles cannot contain duplicates"
            )
        canonical_roles = [
            role for role in RUNTIME_PROVIDER_ROLES if role in required_roles
        ]
        if required_roles != canonical_roles:
            raise RuntimeCapabilityContractError(
                f"{label}.required_provider_roles must use known roles in canonical order"
            )
        description = _strict_string(row["description"], label=f"{label}.description")
        capabilities.append(
            RuntimeCapability(
                capability_id=capability_id,
                required_provider_roles=tuple(required_roles),
                description=description,
            )
        )
    return RuntimeCapabilityCatalog(
        schema_id=RUNTIME_CAPABILITY_CATALOG_SCHEMA_ID,
        provider_roles=RUNTIME_PROVIDER_ROLES,
        capabilities=tuple(capabilities),
    )


def validate_required_runtime_capabilities(value: Any) -> list[str]:
    """Validate one explicit known, unique, catalog-ordered capability subset."""

    if type(value) is not list:
        raise RuntimeCapabilityContractError(
            "agent_runtime.required_capabilities must be a list"
        )
    if not value:
        raise RuntimeCapabilityContractError(
            "agent_runtime.required_capabilities cannot be empty"
        )
    rows = [
        _strict_string(
            item,
            label=f"agent_runtime.required_capabilities[{index}]",
        )
        for index, item in enumerate(value)
    ]
    if len(rows) != len(set(rows)):
        raise RuntimeCapabilityContractError(
            "agent_runtime.required_capabilities cannot contain duplicates"
        )
    catalog_ids = load_runtime_capability_catalog().capability_ids
    unknown = sorted(set(rows) - set(catalog_ids))
    if unknown:
        raise RuntimeCapabilityContractError(
            "agent_runtime.required_capabilities contains unknown capabilities: "
            f"{unknown}"
        )
    canonical_subset = [
        capability_id for capability_id in catalog_ids if capability_id in rows
    ]
    if rows != canonical_subset:
        raise RuntimeCapabilityContractError(
            "agent_runtime.required_capabilities must use canonical catalog order"
        )
    return rows


# Interface profiles compose from the union of explicit Task App selections.
INTERFACE_PROFILES: dict[str, tuple[str, ...]] = {
    "gui": ("computer.cua", "computer.shell", "time.ordinary_sleep", "app.gui"),
    "cli": ("computer.shell", "time.ordinary_sleep", "app.mcp"),
}
# Capabilities a Task must not restate: they follow from the interface, and a
# Task that names them can only ever agree redundantly or disagree wrongly.
INTERFACE_OWNED_CAPABILITIES: frozenset[str] = frozenset(
    capability
    for capabilities in [
        *INTERFACE_PROFILES.values(),
        ("app.client.web_desktop", "app.client.native"),
    ]
    for capability in capabilities
)


def interface_profile(interface: str) -> tuple[str, ...]:
    """Return the capabilities the named interface requires, in catalog order."""

    try:
        capabilities = INTERFACE_PROFILES[interface]
    except KeyError as error:
        raise RuntimeCapabilityContractError(
            f"unknown interaction interface: {interface!r}; "
            f"expected one of {sorted(INTERFACE_PROFILES)}"
        ) from error
    catalog_ids = load_runtime_capability_catalog().capability_ids
    unknown = sorted(set(capabilities) - set(catalog_ids))
    if unknown:
        raise RuntimeCapabilityContractError(
            f"interface profile {interface!r} names unknown capabilities: {unknown}"
        )
    return tuple(row for row in catalog_ids if row in set(capabilities))


def validate_app_interfaces(
    value: Any, *, label: str = "apps[].interfaces"
) -> list[str]:
    """Validate a Task installation's explicit, ordered product surfaces."""
    if type(value) is not list or not value:
        raise RuntimeCapabilityContractError(f"{label} must be a non-empty list")
    if any(type(row) is not str for row in value) or len(set(value)) != len(value):
        raise RuntimeCapabilityContractError(
            f"{label} must contain unique interface strings"
        )
    if value != [row for row in INTERFACE_PROFILES if row in value]:
        raise RuntimeCapabilityContractError(
            f"{label} must be a canonical subset of ['gui', 'cli']"
        )
    return list(value)


def compose_runtime_capabilities(
    *,
    required_capabilities: list[str],
    interfaces: list[str] | tuple[str, ...],
    gui_clients: tuple[dict, ...] = (),
) -> list[str]:
    """Combine a Task's intrinsic requirements with its interface's own.

    This is the only place the two are joined, so a trial's capability set is
    always exactly ``task intrinsic ∪ selected interface`` -- never a hand-written
    union that has drifted from one or the other.
    """

    combined = set(required_capabilities)
    combined.update(
        "app.client." + row["kind"]
        for row in gui_clients
        if row.get("kind") in {"native", "web_desktop"}
    )
    for interface in interfaces:
        combined.update(interface_profile(interface))
    catalog_ids = load_runtime_capability_catalog().capability_ids
    return [row for row in catalog_ids if row in combined]
