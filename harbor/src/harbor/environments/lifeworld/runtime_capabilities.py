"""Controller-only LifeWorld runtime capability negotiation.

Task packages declare requirements; concrete Harbor providers declare what they
can supply.  This module is the only resolver and emits the immutable Run Plan
before any provider is started.
"""

from __future__ import annotations

import hashlib
import json
import re
import os
import uuid
import unicodedata
from dataclasses import dataclass, field as dataclass_field
from functools import lru_cache
from pathlib import Path, PurePosixPath
from typing import Any


CAPABILITY_CATALOG_SCHEMA_ID = "lifeworld.runtime-capability-catalog"
BUILD_MANIFEST_SCHEMA_ID = "lifeworld.harbor-case-build"
CONTROLLER_RUNTIME_SCHEMA_ID = "lifeworld.cua-controller-runtime"
RUN_PLAN_SCHEMA_ID = "lifeworld.run-plan"
BUILD_MANIFEST_FILENAME = "lifeworld-build.json"
CONTROLLER_RUNTIME_FILENAME = ".lifeworld-controller.json"
RUN_PLAN_FILENAME = "run-plan.json"

COMPUTER_CUA = "computer.cua"
COMPUTER_SHELL = "computer.shell"
ORDINARY_SLEEP = "time.ordinary_sleep"
SYNC_ASK_USER = "user.ask.sync"
NATIVE_USER_INPUT = "user.input.native"
TRAJECTORY_SYNC = "trajectory.sync"
SHARED_MODEL_SERVICE = "model.service.shared"
EXPLICIT_FINAL_MESSAGE = "agent.final_message.explicit"
APP_GUI = "app.gui"
APP_MCP = "app.mcp"
# Canonical product surfaces; mixed runs require both profiles.
INTERFACES = ("gui", "cli")
# Capabilities that follow from the chosen interface rather than from the Task.
# Mirrors the World-owned interface profiles; a Task never states these.
_INTERFACE_OWNED_CAPABILITIES = frozenset(
    {
        COMPUTER_CUA,
        COMPUTER_SHELL,
        ORDINARY_SLEEP,
        APP_GUI,
        APP_MCP,
        "app.client.native",
        "app.client.web_desktop",
    }
)

_CATALOG_PATH = Path(__file__).with_name("runtime-capabilities.json")
_BUILD_FIELDS = frozenset(
    {
        "schema_id",
        "task_id",
        "release_id",
        "version",
        "compiler",
        "world",
        "app_interfaces",
        "interfaces",
        "required_runtime_capabilities",
        "source_digest",
        "composition_digest",
        "bundle_digest",
        "composition_lock",
    }
)
_CONTROLLER_FIELDS = frozenset(
    {
        "schema_id",
        "agent_runtime",
        "app_interfaces",
        "guest_runtime",
        "agent_filesystem",
    }
)
# Organization bindings may embed media (e.g. album photos) twice in task.json.
_MAX_CONTRACT_BYTES = 64 * 1024 * 1024
_CAPABILITY_ID_RE = re.compile(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+")
_GUEST_USER_RE = re.compile(r"[a-z_][a-z0-9_-]{0,31}")


class RuntimeCapabilityError(ValueError):
    """An owned, fail-closed runtime contract or negotiation error."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.owner = "controller"
        self.phase = "runtime_capability_negotiation"


@dataclass(frozen=True)
class CapabilityCatalog:
    schema_id: str
    provider_roles: tuple[str, ...]
    capabilities: tuple[str, ...]
    required_roles: dict[str, tuple[str, ...]]


@dataclass(frozen=True)
class TaskRuntimeContract:
    task_id: str
    release_id: str
    version: str
    build_digest: str
    composition_digest: str
    interface: str
    interfaces: tuple[str, ...]
    app_interfaces: dict[str, tuple[str, ...]]
    required_capabilities: tuple[str, ...]
    agent_runtime: dict[str, Any]
    guest_runtime: dict[str, str]
    gui_clients: dict[str, dict] = dataclass_field(default_factory=dict)
    native_software: tuple[dict, ...] = ()

    def __post_init__(self) -> None:
        if (
            type(self.task_id) is not str
            or not self.task_id
            or self.task_id.strip() != self.task_id
        ):
            raise RuntimeCapabilityError(
                "runtime_contract_invalid", "runtime task_id is invalid"
            )
        for field, value in (
            ("build_digest", self.build_digest),
            ("composition_digest", self.composition_digest),
        ):
            if (
                type(value) is not str
                or len(value) != 71
                or not value.startswith("sha256:")
                or any(character not in "0123456789abcdef" for character in value[7:])
            ):
                raise RuntimeCapabilityError(
                    "runtime_contract_invalid", f"runtime {field} is invalid"
                )
        if type(self.app_interfaces) is not dict:
            raise _fail_contract("runtime app_interfaces must be an object")
        from .native_software import validate_requirements

        try:
            validate_requirements(list(self.native_software))
        except (TypeError, ValueError) as exc:
            raise _fail_contract(str(exc)) from exc
        validated = _app_interfaces(
            {key: list(value) for key, value in self.app_interfaces.items()}
        )
        interfaces = tuple(
            row
            for row in INTERFACES
            if any(row in selected for selected in validated.values())
            or (row == "cli" and bool(self.native_software))
        )
        if self.interfaces != interfaces or self.interface != (
            interfaces[0] if len(interfaces) == 1 else "mixed"
        ):
            raise _fail_contract(
                "runtime interface summary diverges from app_interfaces"
            )
        if (
            type(self.required_capabilities) is not tuple
            or not self.required_capabilities
        ):
            raise _fail_contract("runtime required capabilities are malformed")
        if type(self.agent_runtime) is not dict or set(self.agent_runtime) - {
            "timeout_sec",
            "world_deadline_at",
            "completion",
        } != {
            "working_directory",
            "allow_internet",
            "required_capabilities",
        }:
            raise _fail_contract("runtime agent_runtime is malformed")
        if (
            type(self.agent_runtime["working_directory"]) is not str
            or type(self.agent_runtime["allow_internet"]) is not bool
            or type(self.agent_runtime["required_capabilities"]) is not list
        ):
            raise _fail_contract("runtime agent_runtime values are malformed")
        _validate_task_timeout(self.agent_runtime)
        expected = set(
            self.agent_runtime["required_capabilities"]
        ) | _interface_capabilities(interfaces)
        expected.update(
            "app.client." + row["kind"]
            for row in self.gui_clients.values()
            if row.get("kind") in {"native", "web_desktop"}
        )
        if set(self.required_capabilities) != expected:
            raise _fail_contract("runtime capabilities diverge from app_interfaces")
        if set(self.guest_runtime) != {
            "user",
            "home_directory",
            "working_directory",
        } or any(type(value) is not str for value in self.guest_runtime.values()):
            raise RuntimeCapabilityError(
                "runtime_contract_invalid", "runtime guest_runtime is malformed"
            )
        expected_working_directory = resolve_guest_working_directory(
            self.agent_runtime["working_directory"],
            self.guest_runtime["user"],
        )
        if (
            self.guest_runtime["home_directory"]
            != f"/home/{self.guest_runtime['user']}"
            or self.guest_runtime["working_directory"] != expected_working_directory
        ):
            raise RuntimeCapabilityError(
                "runtime_contract_invalid", "runtime guest_runtime projection diverges"
            )


@dataclass(frozen=True)
class RuntimeCapabilityProvider:
    role: str
    implementation: str
    capabilities: frozenset[str]

    def __post_init__(self) -> None:
        if (
            type(self.role) is not str
            or not self.role
            or self.role.strip() != self.role
        ):
            raise RuntimeCapabilityError(
                "runtime_contract_invalid", "runtime provider role is invalid"
            )
        if (
            type(self.implementation) is not str
            or not self.implementation
            or self.implementation.strip() != self.implementation
            or type(self.capabilities) is not frozenset
            or any(
                type(item) is not str
                or item.strip() != item
                or _CAPABILITY_ID_RE.fullmatch(item) is None
                for item in self.capabilities
            )
        ):
            raise RuntimeCapabilityError(
                "runtime_contract_invalid", f"runtime provider {self.role} is malformed"
            )


@dataclass(frozen=True)
class ResolvedRunPlan:
    app_interfaces: dict[str, tuple[str, ...]]
    interfaces: tuple[str, ...]
    interface: str
    task_id: str
    build_digest: str
    composition_digest: str
    required_capabilities: tuple[str, ...]
    providers: tuple[RuntimeCapabilityProvider, ...]
    bindings: tuple[tuple[str, tuple[str, ...]], ...]

    def __post_init__(self) -> None:
        if (
            type(self.task_id) is not str
            or not self.task_id
            or self.task_id.strip() != self.task_id
            or type(self.build_digest) is not str
            or type(self.composition_digest) is not str
            or type(self.required_capabilities) is not tuple
            or not self.required_capabilities
            or any(type(item) is not str for item in self.required_capabilities)
            or type(self.providers) is not tuple
            or type(self.bindings) is not tuple
            or any(
                type(provider) is not RuntimeCapabilityProvider
                for provider in self.providers
            )
        ):
            raise RuntimeCapabilityError(
                "runtime_contract_invalid", "resolved runtime plan is malformed"
            )
        for binding in self.bindings:
            if (
                type(binding) is not tuple
                or len(binding) != 2
                or type(binding[0]) is not str
                or type(binding[1]) is not tuple
                or any(type(role) is not str for role in binding[1])
            ):
                raise RuntimeCapabilityError(
                    "runtime_contract_invalid", "runtime binding is malformed"
                )

        if tuple(binding[0] for binding in self.bindings) != self.required_capabilities:
            raise RuntimeCapabilityError(
                "runtime_contract_invalid",
                "runtime bindings do not match required capabilities",
            )

    def capabilities_for(self, role: str) -> frozenset[str]:
        return frozenset(
            capability for capability, roles in self.bindings if role in roles
        )

    def is_bound(self, capability: str) -> bool:
        return any(bound == capability for bound, _roles in self.bindings)

    def as_dict(self, catalog: CapabilityCatalog) -> dict[str, Any]:
        order = {
            capability: index for index, capability in enumerate(catalog.capabilities)
        }
        return {
            "schema_id": RUN_PLAN_SCHEMA_ID,
            "task": {
                "task_id": self.task_id,
                "build_digest": self.build_digest,
                "composition_digest": self.composition_digest,
                "required_capabilities": list(self.required_capabilities),
                "app_interfaces": {
                    key: list(value) for key, value in self.app_interfaces.items()
                },
                "interfaces": list(self.interfaces),
                "interface": self.interface,
            },
            "interaction": {"mode": "agent"},
            "providers": [
                {
                    "role": provider.role,
                    "implementation": provider.implementation,
                    "capabilities": sorted(
                        provider.capabilities,
                        key=order.__getitem__,
                    ),
                }
                for provider in self.providers
            ],
            "bindings": [
                {"capability": capability, "providers": list(roles)}
                for capability, roles in self.bindings
            ],
        }


def _fail_contract(message: str) -> RuntimeCapabilityError:
    return RuntimeCapabilityError("runtime_contract_invalid", message)


def _strict_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    value: dict[str, Any] = {}
    for key, item in pairs:
        if key in value:
            raise _fail_contract(f"runtime contract contains duplicate field {key!r}")
        value[key] = item
    return value


def _load_json_object(path: Path) -> dict[str, Any]:
    if not path.is_file() or path.is_symlink():
        raise _fail_contract(
            f"required runtime contract is missing or unsafe: {path.name}"
        )
    try:
        size = path.stat().st_size
        if size <= 0 or size > _MAX_CONTRACT_BYTES:
            raise _fail_contract(f"runtime contract has invalid size: {path.name}")
        value = json.loads(
            path.read_text(encoding="utf-8"), object_pairs_hook=_strict_object
        )
    except RuntimeCapabilityError:
        raise
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as error:
        raise _fail_contract(
            f"runtime contract is not strict JSON: {path.name}"
        ) from error
    if type(value) is not dict:
        raise _fail_contract(f"runtime contract must be an object: {path.name}")
    return value


@lru_cache(maxsize=1)
def load_capability_catalog() -> CapabilityCatalog:
    value = _load_json_object(_CATALOG_PATH)
    if set(value) != {"schema_id", "provider_roles", "capabilities"}:
        raise _fail_contract("capability catalog has invalid root fields")
    if value.get("schema_id") != CAPABILITY_CATALOG_SCHEMA_ID:
        raise _fail_contract("capability catalog has invalid schema_id")
    raw_roles = value.get("provider_roles")
    raw_capabilities = value.get("capabilities")
    if (
        type(raw_roles) is not list
        or not raw_roles
        or any(
            type(role) is not str or not role or role.strip() != role
            for role in raw_roles
        )
        or len(set(raw_roles)) != len(raw_roles)
    ):
        raise _fail_contract("capability catalog provider_roles are invalid")
    roles = tuple(raw_roles)
    if roles != ("agent", "controller", "environment"):
        raise _fail_contract("capability catalog provider_roles are not canonical")
    if type(raw_capabilities) is not list or not raw_capabilities:
        raise _fail_contract("capability catalog capabilities are invalid")
    capability_ids: list[str] = []
    required_roles: dict[str, tuple[str, ...]] = {}
    for item in raw_capabilities:
        if type(item) is not dict or set(item) != {
            "id",
            "required_provider_roles",
            "description",
        }:
            raise _fail_contract("capability catalog entry has invalid fields")
        capability = item.get("id")
        description = item.get("description")
        item_roles = item.get("required_provider_roles")
        if (
            type(capability) is not str
            or _CAPABILITY_ID_RE.fullmatch(capability) is None
            or capability.strip() != capability
        ):
            raise _fail_contract("capability catalog entry has invalid id")
        if capability in required_roles:
            raise _fail_contract(f"duplicate capability catalog id: {capability}")
        if (
            type(description) is not str
            or not description
            or description.strip() != description
        ):
            raise _fail_contract(f"capability {capability} has no description")
        if type(item_roles) is not list or not item_roles:
            raise _fail_contract(f"capability {capability} has invalid provider roles")
        if any(type(role) is not str or role.strip() != role for role in item_roles):
            raise _fail_contract(f"capability {capability} provider roles are invalid")
        canonical_roles = tuple(role for role in roles if role in item_roles)
        if list(canonical_roles) != item_roles or len(set(item_roles)) != len(
            item_roles
        ):
            raise _fail_contract(
                f"capability {capability} provider roles are not canonical"
            )
        capability_ids.append(capability)
        required_roles[capability] = canonical_roles
    return CapabilityCatalog(
        schema_id=CAPABILITY_CATALOG_SCHEMA_ID,
        provider_roles=roles,
        capabilities=tuple(capability_ids),
        required_roles=required_roles,
    )


def _json_digest(value: Any) -> str:
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(payload).hexdigest()


def _case_inventory(root: Path) -> dict[str, dict[str, Any]]:
    from worldengine_sdk.file_inventory import file_inventory

    try:
        return file_inventory(root, exclude=(BUILD_MANIFEST_FILENAME,))
    except ValueError as error:
        raise _fail_contract(str(error)) from error


def _digest(value: Any, field: str) -> str:
    if (
        type(value) is not str
        or not value.startswith("sha256:")
        or len(value) != 71
        or any(character not in "0123456789abcdef" for character in value[7:])
    ):
        raise _fail_contract(f"{field} is not a canonical sha256 digest")
    return value


def _visible_relative_path(value: Any, *, label: str) -> PurePosixPath:
    if type(value) is not str or not value or value.strip() != value:
        raise _fail_contract(f"{label} must be a canonical relative path")
    path = PurePosixPath(value)
    if (
        path.is_absolute()
        or path == PurePosixPath(".")
        or any(
            part in {"", ".", "..", "~"} or part.startswith(".") for part in path.parts
        )
        or any(ord(character) < 32 for character in value)
    ):
        raise _fail_contract(f"{label} must be a canonical relative path")
    return path


def resolve_guest_working_directory(relative: Any, guest_user: Any) -> str:
    """Bind one authored home-relative directory to an explicit guest identity."""

    if (
        type(guest_user) is not str
        or _GUEST_USER_RE.fullmatch(guest_user) is None
        or guest_user.strip() != guest_user
    ):
        raise _fail_contract("LifeWorld runtime guest user is invalid")
    path = _visible_relative_path(relative, label="agent working_directory")
    return (PurePosixPath("/home") / guest_user / path).as_posix()


def _validate_agent_filesystem_manifest(value: Any) -> None:
    if type(value) is not dict or set(value) != {
        "schema_id",
        "base_pack",
        "entries",
    }:
        raise _fail_contract("LifeWorld controller agent_filesystem has invalid fields")
    if value.get("schema_id") != "lifeworld.agent-filesystem":
        raise _fail_contract(
            "LifeWorld controller agent_filesystem has invalid schema_id"
        )
    base_pack = value.get("base_pack")
    if type(base_pack) is not str or not base_pack or base_pack.strip() != base_pack:
        raise _fail_contract(
            "LifeWorld controller agent_filesystem base_pack is invalid"
        )
    entries = value.get("entries")
    if type(entries) is not list:
        raise _fail_contract(
            "LifeWorld controller agent_filesystem entries are invalid"
        )
    for entry in entries:
        if type(entry) is not dict:
            raise _fail_contract("LifeWorld agent_filesystem entry must be an object")
        op = entry.get("op")
        expected_fields = (
            {"op", "target", "origin"}
            if op == "remove"
            else {
                "op",
                "target",
                "origin",
                "source",
                "mode",
                "mtime",
                "digest",
                "size",
                "mime",
            }
        )
        if type(op) is not str or op not in {"add", "replace", "remove"}:
            raise _fail_contract("LifeWorld agent_filesystem operation is invalid")
        if set(entry) != expected_fields:
            raise _fail_contract("LifeWorld agent_filesystem entry has invalid fields")
        origin = entry.get("origin")
        if type(origin) is not str or origin not in {"base", "persona", "task"}:
            raise _fail_contract("LifeWorld agent_filesystem origin is invalid")
        target = entry.get("target")
        if type(target) is not dict or set(target) != {"root", "path"}:
            raise _fail_contract("LifeWorld agent_filesystem target is invalid")
        root = target.get("root")
        if type(root) is not str or root not in {
            "home",
            "desktop",
            "documents",
            "downloads",
            "pictures",
            "removable_media",
            "browser",
        }:
            raise _fail_contract("LifeWorld agent_filesystem target root is invalid")
        _visible_relative_path(target.get("path"), label="agent_filesystem target")
        if root == "browser" and target["path"] not in {"History", "Bookmarks"}:
            raise _fail_contract("browser overlay permits only History and Bookmarks")
        if op == "remove":
            continue
        _visible_relative_path(entry.get("source"), label="agent_filesystem source")
        _digest(entry.get("digest"), "agent_filesystem digest")
        if (
            type(entry.get("mode")) is not int
            or not 0 <= entry["mode"] <= 0o777
            or type(entry.get("mtime")) is not int
            or entry["mtime"] < 0
            or type(entry.get("size")) is not int
            or entry["size"] < 0
        ):
            raise _fail_contract("LifeWorld agent_filesystem metadata is invalid")
        mime = entry.get("mime")
        if type(mime) is not str or not mime or mime.strip() != mime:
            raise _fail_contract("LifeWorld agent_filesystem mime is invalid")


def _interfaces(value: Any) -> tuple[str, ...]:
    if type(value) is not list or not value:
        raise _fail_contract("interfaces must be a non-empty array")
    if any(type(item) is not str for item in value) or len(set(value)) != len(value):
        raise _fail_contract("interfaces must contain unique strings")
    unknown = sorted(set(value) - set(INTERFACES))
    if unknown:
        raise _fail_contract(f"unknown supported interfaces: {unknown}")
    canonical = tuple(item for item in INTERFACES if item in value)
    if tuple(value) != canonical:
        raise _fail_contract("interfaces are not in canonical order")
    return canonical


def _capability_list(
    value: Any, catalog: CapabilityCatalog, *, label: str
) -> tuple[str, ...]:
    if type(value) is not list or not value:
        raise _fail_contract(f"{label} must be a non-empty array")
    if any(type(item) is not str for item in value) or len(set(value)) != len(value):
        raise _fail_contract(f"{label} must contain unique strings")
    unknown = sorted(set(value) - set(catalog.capabilities))
    if unknown:
        raise _fail_contract(f"unknown required runtime capabilities: {unknown}")
    canonical = tuple(item for item in catalog.capabilities if item in value)
    if tuple(value) != canonical:
        raise _fail_contract(f"{label} are not in canonical order")
    return canonical


def _app_interfaces(value: Any) -> dict[str, tuple[str, ...]]:
    if type(value) is not dict:
        raise _fail_contract("app_interfaces must be an object")
    if any(
        type(key) is not str or not re.fullmatch(r"[a-z0-9_-]+", key) for key in value
    ):
        raise _fail_contract("app_interfaces contains an invalid app ID")
    return {key: _interfaces(row) for key, row in value.items()}


def _interface_capabilities(interfaces: tuple[str, ...]) -> set[str]:
    result = {COMPUTER_SHELL, ORDINARY_SLEEP}
    if "gui" in interfaces:
        result.update({COMPUTER_CUA, APP_GUI})
    if "cli" in interfaces:
        result.add(APP_MCP)
    return result


def _validate_task_timeout(agent_runtime: dict[str, Any]) -> None:
    from datetime import datetime
    import re

    deadline = agent_runtime.get("world_deadline_at")
    if deadline is not None:
        try:
            if type(deadline) is not str or not re.fullmatch(
                r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:Z|[+-]\d{2}:\d{2})", deadline
            ):
                raise ValueError("absolute timezone-aware timestamp required")
            datetime.fromisoformat(deadline)
        except ValueError as error:
            raise _fail_contract("invalid LifeWorld world_deadline_at") from error
    # I-17: optional completion contract; absent means the [DONE] marker.
    if agent_runtime.get("completion", "marker") not in {"marker", "quiescence"}:
        raise _fail_contract("LifeWorld agent_runtime.completion is invalid")
    # Optional authoring budget; execution remains owned by task.toml / Trial.
    if "timeout_sec" in agent_runtime:
        value = agent_runtime["timeout_sec"]
        if type(value) is not int or value <= 0:
            raise _fail_contract(
                "LifeWorld agent_runtime.timeout_sec must be a positive integer"
            )


def load_task_runtime_contract(
    task_root: Path,
    *,
    task_name: str,
    catalog: CapabilityCatalog,
    verifier_enabled: bool = True,
) -> TaskRuntimeContract:
    """Load and cryptographically bind one current LifeWorld Harbor case."""

    root = task_root.resolve()
    manifest = _load_json_object(root / BUILD_MANIFEST_FILENAME)
    controller = _load_json_object(root / CONTROLLER_RUNTIME_FILENAME)
    if set(manifest) != _BUILD_FIELDS:
        raise _fail_contract(
            f"LifeWorld build manifest has invalid fields: missing={sorted(_BUILD_FIELDS - set(manifest))}, unexpected={sorted(set(manifest) - _BUILD_FIELDS)}"
        )
    if set(controller) - {"native_software"} != _CONTROLLER_FIELDS:
        raise _fail_contract("LifeWorld controller runtime has invalid fields")
    if manifest.get("schema_id") != BUILD_MANIFEST_SCHEMA_ID:
        raise _fail_contract("LifeWorld build manifest has invalid schema_id")
    if controller.get("schema_id") != CONTROLLER_RUNTIME_SCHEMA_ID:
        raise _fail_contract("LifeWorld controller runtime has invalid schema_id")

    task_id = manifest.get("task_id")
    if (
        type(task_id) is not str
        or not 1 <= len(task_id) <= 128
        or task_id != unicodedata.normalize("NFC", task_id)
        or not task_id[0].isalnum()
        or ".." in task_id
        or any(not (c.isalnum() or c in "-_.") for c in task_id)
    ):
        raise _fail_contract("LifeWorld build manifest has invalid task_id")
    release_id, version = manifest.get("release_id"), manifest.get("version")
    if (
        type(release_id) is not str
        or ".." in release_id
        or re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}", release_id) is None
    ):
        raise _fail_contract("LifeWorld build manifest has invalid release_id")
    if (
        type(version) is not str
        or re.fullmatch(r"[0-9]+(?:\.[0-9]+)*(?:[-+][a-zA-Z0-9.-]+)?", version) is None
    ):
        raise _fail_contract("LifeWorld build manifest has invalid version")
    if task_name != f"lifeworld/{release_id}":
        raise _fail_contract("LifeWorld task identity does not match build manifest")
    compiler = manifest.get("compiler")
    if (
        type(compiler) is not dict
        or set(compiler) != {"id", "engine_version"}
        or compiler.get("id") != "lifeworld.task-package.compiler"
        or type(compiler.get("engine_version")) is not str
        or not compiler["engine_version"]
    ):
        raise _fail_contract("LifeWorld build manifest compiler identity is invalid")
    world = manifest.get("world")
    if type(world) is not dict or set(world) != {"seed", "epoch"}:
        raise _fail_contract("LifeWorld build manifest world identity is invalid")
    if (
        type(world.get("seed")) is not int
        or type(world.get("epoch")) is not str
        or not world["epoch"]
    ):
        raise _fail_contract("LifeWorld build manifest world values are invalid")

    app_interfaces = _app_interfaces(manifest.get("app_interfaces"))
    from .native_software import validate_requirements

    try:
        native_software = validate_requirements(controller.get("native_software", []))
    except ValueError as exc:
        raise _fail_contract(str(exc)) from exc
    interfaces = tuple(
        row
        for row in INTERFACES
        if any(row in values for values in app_interfaces.values())
        or (row == "cli" and bool(native_software))
    )
    if not interfaces:
        raise _fail_contract("Task requires an App interface or native CLI software")
    if manifest.get("interfaces") != list(interfaces):
        raise _fail_contract("build interfaces diverge from app_interfaces")
    interface = interfaces[0] if len(interfaces) == 1 else "mixed"
    required = _capability_list(
        manifest.get("required_runtime_capabilities"),
        catalog,
        label="required_runtime_capabilities",
    )
    composition_lock = manifest.get("composition_lock")
    if type(composition_lock) is not dict:
        raise _fail_contract("LifeWorld composition_lock must be an object")
    if any(
        composition_lock.get(key) != manifest[key]
        for key in ("task_id", "release_id", "version")
    ):
        raise _fail_contract("LifeWorld task identity is not bound to composition_lock")
    composition_digest = _digest(
        manifest.get("composition_digest"), "composition_digest"
    )
    if composition_digest != _json_digest(composition_lock):
        raise _fail_contract(
            "LifeWorld composition_digest does not match composition_lock"
        )
    _digest(manifest.get("source_digest"), "source_digest")
    bundle_digest = _digest(manifest.get("bundle_digest"), "bundle_digest")
    if bundle_digest != _json_digest(_case_inventory(root)):
        raise _fail_contract("LifeWorld bundle_digest does not match task contents")

    agent_runtime = composition_lock.get("agent_runtime")
    if type(agent_runtime) is not dict or set(agent_runtime) - {
        "timeout_sec",
        "world_deadline_at",
        "completion",
    } != {
        "working_directory",
        "allow_internet",
        "required_capabilities",
    }:
        raise _fail_contract("LifeWorld composition_lock agent_runtime is invalid")
    _validate_task_timeout(agent_runtime)
    working_directory = agent_runtime.get("working_directory")
    if (
        type(working_directory) is not str
        or working_directory.strip() != working_directory
    ):
        raise _fail_contract("LifeWorld agent working_directory is invalid")
    working_path = PurePosixPath(working_directory)
    if (
        not working_directory
        or working_path.is_absolute()
        or working_path == PurePosixPath(".")
        or any(
            part in {"", ".", "..", "~"} or part.startswith(".")
            for part in working_path.parts
        )
        or any(ord(character) < 32 for character in working_directory)
    ):
        raise _fail_contract("LifeWorld agent working_directory is invalid")
    if type(agent_runtime.get("allow_internet")) is not bool:
        raise _fail_contract("LifeWorld agent allow_internet is invalid")
    # The lock records the Task's intrinsic requirements; `required` is those
    # plus whatever the selected interface adds. Checking containment rather than
    # equality is the point: the extra entries must be exactly the interface's,
    # so a build manifest cannot smuggle in a capability the Task never asked for.
    intrinsic = agent_runtime.get("required_capabilities")
    if type(intrinsic) is not list or not set(intrinsic).issubset(set(required)):
        raise _fail_contract("LifeWorld agent_runtime capability requirements diverge")
    interface_supplied = set(required) - set(intrinsic)
    if not interface_supplied <= _INTERFACE_OWNED_CAPABILITIES:
        raise _fail_contract(
            "LifeWorld build manifest adds capabilities no interface supplies: "
            f"{sorted(interface_supplied - _INTERFACE_OWNED_CAPABILITIES)}"
        )

    # The verifier is part of the digest-bound bundle. Its model demand must
    # be declared before a world starts, even when no actor/dialog requires one.
    verifier_path = root / "verifier" / "task.json"
    if verifier_enabled and verifier_path.is_file():
        verifier = _load_json_object(verifier_path)
        evaluation_wrapper = verifier.get("evaluation")
        if (
            verifier.get("schema_id") != "lifeworld.task-package"
            or verifier.get("projection") != "verifier"
            or not isinstance(evaluation_wrapper, dict)
            or (
                evaluation_wrapper != {"mode": "none"}
                and not isinstance(evaluation_wrapper.get("evaluation"), dict)
            )
        ):
            raise _fail_contract("LifeWorld verifier model requirements cannot be read")
        components = (
            []
            if evaluation_wrapper == {"mode": "none"}
            else evaluation_wrapper["evaluation"].get("components")
        )
        if not isinstance(components, list):
            raise _fail_contract("LifeWorld verifier components must be a list")
        needs_judge = any(
            isinstance(component, dict)
            and isinstance(component.get("items"), list)
            and any(
                isinstance(item, dict) and item.get("method") == "llm_judge"
                for item in component["items"]
            )
            for component in components
        )
        if needs_judge and SHARED_MODEL_SERVICE not in intrinsic:
            raise _fail_contract(
                "verifier uses llm_judge but agent_runtime.required_capabilities "
                "does not declare model.service.shared; update the Task and rebuild"
            )

    controller_runtime = controller.get("agent_runtime")
    expected_controller_runtime = {
        "working_directory": working_directory,
        "allow_internet": agent_runtime["allow_internet"],
        "world_deadline_at": agent_runtime.get("world_deadline_at"),
        **(
            {"completion": agent_runtime["completion"]}
            if "completion" in agent_runtime
            else {}
        ),
    }
    if (
        type(controller_runtime) is not dict
        or controller_runtime != expected_controller_runtime
    ):
        raise _fail_contract(
            "LifeWorld controller agent_runtime is not bound to composition_lock"
        )
    guest_runtime = controller.get("guest_runtime")
    if type(guest_runtime) is not dict or set(guest_runtime) != {
        "user",
        "home_directory",
        "working_directory",
    }:
        raise _fail_contract("LifeWorld controller guest_runtime has invalid fields")
    guest_user = guest_runtime.get("user")
    expected_guest_working_directory = resolve_guest_working_directory(
        working_directory,
        guest_user,
    )
    if (
        type(guest_runtime.get("home_directory")) is not str
        or guest_runtime["home_directory"] != f"/home/{guest_user}"
        or type(guest_runtime.get("working_directory")) is not str
        or guest_runtime["working_directory"] != expected_guest_working_directory
    ):
        raise _fail_contract(
            "LifeWorld controller guest_runtime is not bound to agent_runtime"
        )

    _validate_agent_filesystem_manifest(controller.get("agent_filesystem"))
    if native_software != composition_lock.get("native_software", []):
        raise _fail_contract("native software is not bound to composition_lock")

    wire_interfaces = {key: list(value) for key, value in app_interfaces.items()}
    if (
        composition_lock.get("app_interfaces") != wire_interfaces
        or controller.get("app_interfaces") != wire_interfaces
    ):
        raise _fail_contract("app_interfaces are not bound to composition_lock")
    lock_apps = composition_lock.get("apps")
    if (
        type(lock_apps) is not list
        or len(lock_apps) != len(wire_interfaces)
        or {
            row.get("app_id"): row.get("interfaces")
            for row in lock_apps
            if type(row) is dict
        }
        != wire_interfaces
    ):
        raise _fail_contract("composition_lock apps diverge from app_interfaces")
    engine_task = _load_json_object(
        root / "environment" / "lifeworld-engine" / "task.json"
    )
    if any(
        engine_task.get(key) != manifest[key]
        for key in ("task_id", "release_id", "version")
    ):
        raise _fail_contract(
            "Engine Bundle task identity diverges from composition_lock"
        )
    if engine_task.get("app_interfaces") != wire_interfaces:
        raise _fail_contract(
            "Engine Bundle app_interfaces diverge from composition_lock"
        )
    from .client_delivery import validate_selection

    gui_clients = {}
    engine_clients = {
        row["app_id"]: row.get("gui_client", {}) for row in engine_task.get("apps", [])
    }
    for row in lock_apps:
        app_id = row["app_id"]
        selected = validate_selection(row.get("gui_client", {}))
        if selected != engine_clients.get(app_id):
            raise _fail_contract("GUI client selection diverges from Engine Bundle")
        if selected and "gui" not in app_interfaces[app_id]:
            raise _fail_contract("CLI-only App selected a GUI client")
        gui_clients[app_id] = selected
        if selected.get("artifact_digest"):
            artifact = (
                root
                / "environment/lifeworld-engine/client-artifacts"
                / app_id
                / "client.zip"
            )
            if (
                artifact.is_symlink()
                or not artifact.is_file()
                or "sha256:" + hashlib.sha256(artifact.read_bytes()).hexdigest()
                != selected["artifact_digest"]
            ):
                raise _fail_contract("Client artifact does not match sealed digest")
    # Bind actual launcher inputs to the sealed composition; no compiler report
    # can replace a variant, domain or artifact through environment kwargs.
    import tomllib

    task_config = tomllib.loads((root / "task.toml").read_text())
    desktop_value = (
        task_config.get("environment", {}).get("env", {}).get("LIFEWORLD_DESKTOP_APPS")
    )
    if any(
        row.get("kind") in {"native", "web_desktop"} for row in gui_clients.values()
    ):
        if type(desktop_value) is not str:
            raise _fail_contract("Desktop artifact requires launcher declarations")
        desktop = json.loads(desktop_value)
        if {row["id"]: row.get("gui_client", {}) for row in desktop} != gui_clients:
            raise _fail_contract("Desktop launchers diverge from sealed GUI clients")
    return TaskRuntimeContract(
        gui_clients=gui_clients,
        native_software=tuple(native_software),
        task_id=task_id,
        release_id=release_id,
        version=version,
        build_digest=bundle_digest,
        composition_digest=composition_digest,
        interface=interface,
        interfaces=interfaces,
        app_interfaces=app_interfaces,
        required_capabilities=required,
        agent_runtime=dict(agent_runtime),
        guest_runtime=dict(guest_runtime),
    )


def resolve_capability_bindings(requirements, providers, catalog):
    """Shared provider negotiation for evaluated Tasks and personal computers."""
    if not set(requirements).issubset(catalog.capabilities):
        raise _fail_contract("runtime requirements include unknown capabilities")
    by_role: dict[str, RuntimeCapabilityProvider] = {}
    known = set(catalog.capabilities)
    for provider in providers:
        if provider.role not in catalog.provider_roles or provider.role in by_role:
            raise _fail_contract(
                f"invalid or duplicate runtime provider role: {provider.role}"
            )
        if not provider.implementation.strip():
            raise _fail_contract(
                f"runtime provider {provider.role} has no implementation"
            )
        unknown = sorted(provider.capabilities - known)
        if unknown:
            raise _fail_contract(
                f"runtime provider {provider.role} declares unknown capabilities: {unknown}"
            )
        by_role[provider.role] = provider
    if tuple(by_role) != catalog.provider_roles:
        raise _fail_contract(
            "runtime providers are missing or not in canonical role order"
        )

    bindings: list[tuple[str, tuple[str, ...]]] = []
    for capability in requirements:
        roles = catalog.required_roles[capability]
        missing = [
            role for role in roles if capability not in by_role[role].capabilities
        ]
        if missing:
            raise RuntimeCapabilityError(
                "runtime_capability_unsatisfied",
                f"runtime capability {capability!r} is missing providers: {missing}",
            )
        bindings.append((capability, roles))
    return tuple(bindings)


def resolve_run_plan(
    contract: TaskRuntimeContract,
    providers: tuple[RuntimeCapabilityProvider, ...],
    catalog: CapabilityCatalog,
    *,
    controller_requirements: frozenset[str],
) -> ResolvedRunPlan:
    if (
        type(contract) is not TaskRuntimeContract
        or type(providers) is not tuple
        or type(catalog) is not CapabilityCatalog
        or any(
            type(provider) is not RuntimeCapabilityProvider for provider in providers
        )
    ):
        raise _fail_contract("runtime negotiation inputs are malformed")
    canonical_requirements = tuple(
        capability
        for capability in catalog.capabilities
        if capability in contract.required_capabilities
    )
    if type(
        controller_requirements
    ) is not frozenset or not controller_requirements.issubset(catalog.capabilities):
        raise _fail_contract("controller requirements are unknown or malformed")
    if contract.required_capabilities != canonical_requirements:
        raise _fail_contract("runtime requirements are unknown or non-canonical")

    requirements = tuple(
        capability
        for capability in catalog.capabilities
        if capability in contract.required_capabilities
        or capability in controller_requirements
    )
    bindings = resolve_capability_bindings(requirements, providers, catalog)
    return ResolvedRunPlan(
        app_interfaces=dict(contract.app_interfaces),
        interfaces=contract.interfaces,
        interface=contract.interface,
        task_id=contract.task_id,
        build_digest=contract.build_digest,
        composition_digest=contract.composition_digest,
        required_capabilities=requirements,
        providers=providers,
        bindings=tuple(bindings),
    )


def write_run_plan(
    path: Path,
    plan: ResolvedRunPlan,
    catalog: CapabilityCatalog,
    *,
    model_gateway: dict[str, Any] | None = None,
) -> None:
    """Atomically persist the controller-only Run Plan."""

    if type(plan) is not ResolvedRunPlan or type(catalog) is not CapabilityCatalog:
        raise _fail_contract("Run Plan publication inputs are malformed")

    path.parent.mkdir(parents=True, exist_ok=True)
    document = plan.as_dict(catalog)
    if model_gateway is not None:
        document["model_gateway"] = model_gateway
    payload = json.dumps(document, ensure_ascii=False, indent=2, sort_keys=False) + "\n"
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        try:
            descriptor = os.open(
                path,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                0o600,
            )
        except FileExistsError as error:
            # Capacity waits recreate the Trial object in the same immutable
            # trial directory. Republishing identical capability bindings is
            # idempotent; a different plan still violates immutability.
            try:
                existing = path.read_text(encoding="utf-8")
            except (OSError, UnicodeError):
                raise _fail_contract("existing Run Plan cannot be verified") from error
            if existing == payload:
                return
            raise _fail_contract("Run Plan already exists and is immutable") from error
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
        except BaseException:
            path.unlink(missing_ok=True)
            raise
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)
