"""Load and validate versioned LifeWorld application packages.

Package manifests are engine-side deployment metadata.  Only the ``client``
projection is copied to an agent machine; runtime entrypoints, permissions,
seed data, and Actor policies remain private to the Engine Pod.
"""

from __future__ import annotations

import hashlib
import json
from math import isfinite
from copy import deepcopy
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .kernel_protocol import (
    APP_KERNEL_PROTOCOL_ID,
    AppPeerGrant,
    AppPermissionProfile,
    KernelCapabilityGrant,
)
from .product_contract import (
    AppProductContract,
    ProductContractError,
    parse_product_contract,
)


APP_PACKAGE_SCHEMA_ID = "lifeworld.app-package"
APP_REGISTRY_ROOT = Path(__file__).resolve().parents[2] / "packages" / "app"
_RUNTIME_KINDS = {"declarative", "python"}
_INTERACTION_KINDS = {"query", "command", "async_command"}
_SUCCESS_TRANSITIONS = {"stay", "detail", "confirmation", "timeline", "receipt"}
_LOADING_POLICIES = {"none", "inline", "button", "page"}
_IDEMPOTENCY_POLICIES = {"query", "request_id", "payment_request_id"}
_ERROR_PRESENTATIONS = {
    "inline",
    "banner",
    "conflict",
    "not_found",
    "login",
    "unavailable",
}
_OPERATING_MODELS = {
    "local_personal",
    "public_service",
    "provider_portal",
    "multi_provider_marketplace",
}
_UI_CONTROLS = {
    "address",
    "checkbox",
    "date",
    "datetime_parts",
    "datetime_local",
    "entity_picker",
    "file",
    "line_items",
    "number",
    "select",
    "structured_items",
    "text",
    "textarea",
    "time",
}
_RESULT_LAYOUTS = {"card", "list", "receipt", "table", "timeline"}
# The product surfaces an App can be operated through, in canonical order. This
# mirrors the World-owned interface profiles in
# ``lifeworld.task_package.runtime_capabilities``; App Packages must not invent
# a third surface, because nothing downstream would know how to expose it.
_APP_INTERFACES = ("gui", "cli")
_APP_PACKAGE_FIELDS = {
    "schema_id",
    "app_id",
    "supported_interfaces",
    "display_name",
    "version",
    "category",
    "domain",
    "operating_model",
    "app_kernel_protocol_id",
    "runtime",
    "renderer",
    "client",
    "interaction",
    "requested_permissions",
    "actions",
    "actor_policies",
    "operator_scope",
    "provider_scope",
    "product_contract",
    "data_contract",
    "data_requirements",
    "data_views",
    "ui",
    "organization_contract",
    "integration_requirements",
    "permissions_note",
    "configuration_schema",
    "service_requirements",
    "protection",
}
# Site protection tiers enforced by the platform for an App's website (v3.6
# F-1). Absent means "none": a public information site, today's behaviour.
SITE_PROTECTION_TIERS = ("none", "basic", "signed", "strict")
_OPERATION_FIELDS = {
    "name",
    "interaction_kind",
    "screen_id",
    "success_transition",
    "view_model",
    "input_adapter",
    "loading_policy",
    "idempotency_policy",
    "error_mapping",
    "input_schema",
    "ui",
    "provider_scope",
}


def site_protection_tier(value: Any, *, label: str) -> str:
    """Validate a declared website protection tier; absent means ``none``."""
    if value is None:
        return "none"
    if type(value) is not str or value not in SITE_PROTECTION_TIERS:
        raise AppPackageError(
            f"{label}.protection must be one of {list(SITE_PROTECTION_TIERS)}"
        )
    return value


def _reject_unknown(value: dict[str, Any], allowed: set[str], *, label: str) -> None:
    unknown = set(value) - allowed
    if unknown:
        raise AppPackageError(f"unknown {label} fields: {sorted(unknown)}")


def _optional_mapping(value: dict[str, Any], name: str) -> dict[str, Any]:
    item = value.get(name)
    if item is None:
        return {}
    if not isinstance(item, dict):
        raise AppPackageError(f"{name} must be an object")
    return deepcopy(item)


class AppPackageError(ValueError):
    """Raised when an App Package cannot be trusted or resolved."""


_VALUE_SCHEMA_KEYS = {
    "description",
    "additionalProperties",
    "enum",
    "items",
    "maxItems",
    "maxLength",
    "maximum",
    "minItems",
    "minLength",
    "minimum",
    "properties",
    "required",
    "type",
}
_VALUE_SCHEMA_TYPES = {"array", "boolean", "integer", "number", "object", "string"}


def _schema_value_matches_type(value: Any, schema_type: str) -> bool:
    if schema_type == "array":
        return isinstance(value, list)
    if schema_type == "boolean":
        return isinstance(value, bool)
    if schema_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if schema_type == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and isfinite(value)
        )
    if schema_type == "object":
        return isinstance(value, dict)
    return isinstance(value, str)


def _validate_value_schema(schema: Any, *, label: str) -> None:
    """Validate the exact closed JSON-schema subset enforced by the App boundary."""
    if not isinstance(schema, dict):
        raise AppPackageError(f"{label} schema must be an object")
    unknown = set(schema) - _VALUE_SCHEMA_KEYS
    schema_type = schema.get("type")
    if unknown or schema_type not in _VALUE_SCHEMA_TYPES:
        raise AppPackageError(f"{label} has unsupported input schema")
    if "description" in schema and not isinstance(schema["description"], str):
        raise AppPackageError(f"{label}.description must be a string")

    allowed_by_type = {
        "array": {"type", "enum", "items", "minItems", "maxItems"},
        "boolean": {"type", "enum"},
        "integer": {"type", "enum", "minimum", "maximum"},
        "number": {"type", "enum", "minimum", "maximum"},
        "object": {
            "type",
            "enum",
            "properties",
            "required",
            "additionalProperties",
        },
        "string": {"type", "enum", "minLength", "maxLength"},
    }
    if set(schema) - allowed_by_type[schema_type] - {"description"}:
        raise AppPackageError(f"{label} uses constraints for a different value type")

    if "enum" in schema:
        values = schema["enum"]
        if not isinstance(values, list) or not values:
            raise AppPackageError(f"{label}.enum must be a non-empty list")
        if not all(_schema_value_matches_type(value, schema_type) for value in values):
            raise AppPackageError(f"{label}.enum contains a value of the wrong type")
        canonical = [
            json.dumps(value, ensure_ascii=False, sort_keys=True) for value in values
        ]
        if len(canonical) != len(set(canonical)):
            raise AppPackageError(f"{label}.enum contains duplicates")

    for key in ("minLength", "maxLength", "minItems", "maxItems"):
        if key in schema and (
            not isinstance(schema[key], int)
            or isinstance(schema[key], bool)
            or schema[key] < 0
        ):
            raise AppPackageError(f"{label}.{key} must be a non-negative integer")
    for key in ("minimum", "maximum"):
        if key in schema and (
            not isinstance(schema[key], (int, float))
            or isinstance(schema[key], bool)
            or not isfinite(schema[key])
        ):
            raise AppPackageError(f"{label}.{key} must be a finite number")
    for minimum, maximum in (
        ("minLength", "maxLength"),
        ("minItems", "maxItems"),
        ("minimum", "maximum"),
    ):
        if (
            minimum in schema
            and maximum in schema
            and schema[minimum] > schema[maximum]
        ):
            raise AppPackageError(f"{label}.{minimum} exceeds {maximum}")

    if schema_type == "array":
        if "items" not in schema:
            raise AppPackageError(f"{label} array schema requires typed items")
        _validate_value_schema(schema["items"], label=f"{label}.items")
    if schema_type == "object":
        properties = schema.get("properties")
        required = schema.get("required")
        if not isinstance(properties, dict) or not isinstance(required, list):
            raise AppPackageError(
                f"{label} object schema requires properties and required"
            )
        if schema.get("additionalProperties") is not False:
            raise AppPackageError(f"{label} object schema must be closed")
        if not all(isinstance(name, str) and name for name in properties):
            raise AppPackageError(f"{label} object schema has invalid fields")
        if not all(name in properties for name in required) or len(required) != len(
            set(required)
        ):
            raise AppPackageError(f"{label}.required is invalid")
        for name, child in properties.items():
            _validate_value_schema(child, label=f"{label}.{name}")


def _load_mapping(path: Path) -> dict[str, Any]:
    if path.name != "app.json":
        raise AppPackageError(f"App Package manifest must be named app.json: {path}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AppPackageError(f"cannot read package manifest: {path}") from exc
    try:
        value = json.loads(text)
    except json.JSONDecodeError as exc:
        raise AppPackageError(f"invalid JSON package manifest: {path}") from exc
    if not isinstance(value, dict):
        raise AppPackageError(f"package manifest must be an object: {path}")
    return value


def _resolve_owned(root: Path, relative: str, *, kind: str, directory: bool) -> Path:
    if not relative or Path(relative).is_absolute():
        raise AppPackageError(f"{kind} must be a non-empty package-relative path")
    root = root.resolve()
    target = (root / relative).resolve()
    if target != root and root not in target.parents:
        raise AppPackageError(f"{kind} escapes the App Package: {relative}")
    exists = target.is_dir() if directory else target.is_file()
    if not exists:
        raise AppPackageError(f"{kind} does not exist: {relative}")
    return target


def _resolve_client_root(package_root: Path, relative: str) -> Path:
    return _resolve_owned(
        package_root.resolve(), relative, kind="client root", directory=True
    )


@dataclass(frozen=True)
class AppRuntimeSpec:
    kind: str
    entrypoint: str = ""

    def __post_init__(self) -> None:
        if self.kind not in _RUNTIME_KINDS:
            raise AppPackageError(f"unsupported App runtime: {self.kind!r}")
        if self.kind in {"python"} and not self.entrypoint:
            raise AppPackageError(f"{self.kind} runtime requires an entrypoint")


@dataclass(frozen=True)
class AppClientSpec:
    root: str
    entrypoint: str = "index.html"
    receipt: str = ""
    icon: str = "icon.svg"
    assets: tuple[str, ...] = ()
    mode: str = "renderer"
    delivery_variants: tuple[dict, ...] = ()
    website_enabled: bool = True

    def __post_init__(self):
        if type(self.website_enabled) is not bool:
            raise AppPackageError("client.website_enabled must be boolean")
        if self.mode not in {"renderer", "static"}:
            raise AppPackageError("client.mode must be renderer or static")


def _validate_operation_product_contract(operation: Any) -> None:
    schema = operation.input_schema
    if not isinstance(schema, dict):
        raise AppPackageError(f"{operation.name}.input_schema must be an object")
    unknown = set(schema) - {"type", "properties", "required", "additionalProperties"}
    if unknown or schema.get("type") != "object":
        raise AppPackageError(
            f"{operation.name}.input_schema must be a closed object schema"
        )
    if schema.get("additionalProperties") is not False:
        raise AppPackageError(
            f"{operation.name}.input_schema must reject additional properties"
        )
    properties = schema.get("properties")
    required = schema.get("required")
    if not isinstance(properties, dict) or not isinstance(required, list):
        raise AppPackageError(
            f"{operation.name}.input_schema requires properties and required"
        )
    if not all(isinstance(name, str) and name for name in properties):
        raise AppPackageError(f"{operation.name}.input_schema has invalid fields")
    for field_name, field_schema in properties.items():
        _validate_value_schema(field_schema, label=f"{operation.name}.{field_name}")
    if not all(
        isinstance(name, str) and name in properties for name in required
    ) or len(required) != len(set(required)):
        raise AppPackageError(f"{operation.name}.required is invalid")
    payload_fields = {payload for _product, payload in operation.input_adapter}
    if payload_fields != set(properties):
        raise AppPackageError(
            f"{operation.name}.input_schema must exactly cover input_adapter payloads"
        )

    ui = operation.ui
    if not isinstance(ui, dict) or set(ui) != {"fields", "result", "refresh"}:
        raise AppPackageError(
            f"{operation.name}.ui requires fields, result, and refresh"
        )
    fields = ui.get("fields")
    product_fields = {product for product, _payload in operation.input_adapter}
    if not isinstance(fields, dict) or set(fields) != product_fields:
        raise AppPackageError(
            f"{operation.name}.ui.fields must exactly cover product inputs"
        )
    allowed_field_keys = {
        "control",
        "help",
        "label",
        "multiple",
        "options",
        "placeholder",
        "source",
    }
    for field_name, field_ui in fields.items():
        if not isinstance(field_ui, dict) or set(field_ui) - allowed_field_keys:
            raise AppPackageError(f"{operation.name}.{field_name} UI is invalid")
        if field_ui.get("control") not in _UI_CONTROLS:
            raise AppPackageError(
                f"{operation.name}.{field_name} has unsupported UI control"
            )
        if not str(field_ui.get("label", "")).strip():
            raise AppPackageError(f"{operation.name}.{field_name} requires a UI label")
    result = ui.get("result")
    if (
        not isinstance(result, dict)
        or set(result) - {"empty_text", "layout", "title"}
        or result.get("layout") not in _RESULT_LAYOUTS
    ):
        raise AppPackageError(f"{operation.name}.ui.result is invalid")
    refresh = ui.get("refresh")
    if not isinstance(refresh, dict) or set(refresh) - {
        "interval_sec",
        "mode",
        "while_statuses",
    }:
        raise AppPackageError(f"{operation.name}.ui.refresh is invalid")
    if refresh.get("mode") not in {"manual", "poll"}:
        raise AppPackageError(f"{operation.name}.ui.refresh mode is invalid")
    if refresh.get("mode") == "poll" and (
        not isinstance(refresh.get("interval_sec"), int) or refresh["interval_sec"] < 1
    ):
        raise AppPackageError(
            f"{operation.name}.ui.refresh polling requires interval_sec"
        )
    object.__setattr__(operation, "input_schema", deepcopy(schema))
    object.__setattr__(operation, "ui", deepcopy(ui))


@dataclass(frozen=True)
class AppOperationSpec:
    name: str
    interaction_kind: str
    screen_id: str
    success_transition: str
    view_model: tuple[str, ...] = ()
    input_adapter: tuple[tuple[str, str], ...] = ()
    loading_policy: str = "inline"
    idempotency_policy: str = "request_id"
    error_mapping: tuple[tuple[str, str], ...] = ()
    input_schema: dict[str, Any] = field(default_factory=dict)
    ui: dict[str, Any] = field(default_factory=dict)
    provider_scope: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.name or self.name.startswith("_") or "." in self.name:
            raise AppPackageError(f"invalid product operation: {self.name!r}")
        if self.interaction_kind not in _INTERACTION_KINDS:
            raise AppPackageError(
                f"invalid interaction kind for {self.name}: {self.interaction_kind!r}"
            )
        if self.success_transition not in _SUCCESS_TRANSITIONS:
            raise AppPackageError(
                f"invalid success transition for {self.name}: {self.success_transition!r}"
            )
        if self.interaction_kind == "query" and self.success_transition == "receipt":
            raise AppPackageError(
                f"query operation cannot produce a receipt: {self.name}"
            )
        if self.loading_policy not in _LOADING_POLICIES:
            raise AppPackageError(
                f"invalid loading policy for {self.name}: {self.loading_policy!r}"
            )
        if self.idempotency_policy not in _IDEMPOTENCY_POLICIES:
            raise AppPackageError(
                f"invalid idempotency policy for {self.name}: "
                f"{self.idempotency_policy!r}"
            )
        if self.interaction_kind == "query" and self.idempotency_policy != "query":
            raise AppPackageError(
                f"query operation requires query idempotency: {self.name}"
            )
        if not self.view_model:
            raise AppPackageError(
                f"operation requires an explicit public view model: {self.name}"
            )
        if len(self.view_model) != len(set(self.view_model)):
            raise AppPackageError(f"duplicate public view field: {self.name}")
        if "error" not in self.view_model:
            raise AppPackageError(
                f"operation.view_model must explicitly declare error: {self.name}"
            )
        if any(
            not field_name
            or field_name.startswith("_")
            or field_name == "document_handle"
            for field_name in self.view_model
        ):
            raise AppPackageError(f"invalid public view field: {self.name}")
        product_fields = [row[0] for row in self.input_adapter]
        payload_fields = [row[1] for row in self.input_adapter]
        if len(product_fields) != len(set(product_fields)):
            raise AppPackageError(f"duplicate product input field: {self.name}")
        if len(payload_fields) != len(set(payload_fields)):
            raise AppPackageError(f"duplicate command payload field: {self.name}")
        for code, presentation in self.error_mapping:
            if not code or presentation not in _ERROR_PRESENTATIONS:
                raise AppPackageError(
                    f"invalid error mapping for {self.name}: {code!r} -> "
                    f"{presentation!r}"
                )
        if not isinstance(self.provider_scope, dict):
            raise AppPackageError(f"{self.name}.provider_scope must be an object")
        object.__setattr__(self, "provider_scope", deepcopy(self.provider_scope))
        _validate_operation_product_contract(self)

    def payload_field(self, product_field: str) -> str:
        for product_name, payload_name in self.input_adapter:
            if product_name == product_field:
                return payload_name
        raise AppPackageError(
            f"input field is absent from Product Contract: {self.name}.{product_field}"
        )


@dataclass(frozen=True)
class ProductInteractionSpec:
    screens: tuple[str, ...]
    operations: tuple[AppOperationSpec, ...]
    public_collections: tuple[str, ...] = ()

    def operation(self, name: str) -> AppOperationSpec:
        for operation in self.operations:
            if operation.name == name:
                return operation
        raise AppPackageError(f"operation is absent from Product Contract: {name}")

    def public_dict(self) -> dict[str, Any]:
        return {
            "screens": list(self.screens),
            "operations": [
                {
                    "name": row.name,
                    "interaction_kind": row.interaction_kind,
                    "screen_id": row.screen_id,
                    "success_transition": row.success_transition,
                    "view_model": list(row.view_model),
                    "input_adapter": dict(row.input_adapter),
                    "loading_policy": row.loading_policy,
                    "idempotency_policy": row.idempotency_policy,
                    "error_mapping": dict(row.error_mapping),
                    "input_schema": deepcopy(row.input_schema),
                    "ui": deepcopy(row.ui),
                    "provider_scope": deepcopy(row.provider_scope),
                }
                for row in self.operations
            ],
            "public_collections": list(self.public_collections),
        }


@dataclass(frozen=True)
class DeclarativeActionSpec:
    name: str
    description: str
    kind: str
    input_schema: dict[str, Any] = field(default_factory=dict)
    collection: str = ""
    id_field: str = "id"
    status_field: str = "status"
    status_value: str = ""
    program: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not self.name or self.name.startswith("_") or "." in self.name:
            raise AppPackageError(f"invalid declarative action name: {self.name!r}")
        if self.kind not in {"list", "get", "set_status", "kernel"}:
            raise AppPackageError(f"unsupported declarative action kind: {self.kind!r}")
        if self.kind in {"list", "get", "set_status"} and not self.collection:
            raise AppPackageError(f"action {self.name!r} requires a collection")
        if self.kind == "set_status" and not self.status_value:
            raise AppPackageError(f"action {self.name!r} requires status_value")


@dataclass(frozen=True)
class AppPackageManifest:
    schema_id: str
    app_id: str
    display_name: str
    version: str
    category: str
    domain: str
    operating_model: str
    app_kernel_protocol_id: str
    runtime: AppRuntimeSpec
    client: AppClientSpec
    supported_interfaces: tuple[str, ...]
    interaction: ProductInteractionSpec
    requested_permissions: AppPermissionProfile
    actions: tuple[DeclarativeActionSpec, ...]
    actor_policies: tuple[dict[str, Any], ...]
    operator_scope: dict[str, Any]
    provider_scope: dict[str, Any]
    product_contract: AppProductContract
    data_contract: dict[str, Any]
    data_requirements: dict[str, Any]
    ui: dict[str, Any]
    organization_contract: dict[str, Any]
    integration_requirements: tuple[str, ...]
    permissions_note: str
    package_root: Path
    content_digest: str
    renderer: str = ""
    source_app_id: str = ""
    service_requirements: dict[str, Any] = field(default_factory=dict)
    data_views: dict[str, Any] = field(default_factory=dict)
    protection: str = "none"
    configuration_schema: dict[str, Any] = field(
        default_factory=lambda: {
            "type": "object",
            "properties": {},
            "required": [],
            "additionalProperties": False,
        }
    )

    def client_root(self) -> Path:
        return _resolve_client_root(self.package_root, self.client.root)

    def client_file(self, name: str) -> Path:
        client_root = self.client_root()
        return _resolve_owned(client_root, name, kind="client asset", directory=False)

    def load_runtime_class(self) -> type:
        if self.runtime.kind != "python":
            raise AppPackageError("this package has no Python runtime")
        from ..package_runtime.app import runtime_class

        return runtime_class(self)

    def load_renderer_class(self):
        if not self.client.website_enabled:
            return None
        if self.client.mode == "static":
            from functools import partial
            from ..gui.static_client import StaticClientRenderer

            return partial(StaticClientRenderer, package=self)
        if not self.renderer:
            if self.ui.get("pages"):
                from functools import partial
                from ..gui.declarative_renderer import DeclarativePackageRenderer

                return partial(DeclarativePackageRenderer, package=self)
            return None
        from ..package_runtime.renderer import renderer_class

        return renderer_class(self)

    def private_dict(self) -> dict[str, Any]:
        return {
            "schema_id": self.schema_id,
            "app_id": self.app_id,
            "source_app_id": self.source_app_id or self.app_id,
            "display_name": self.display_name,
            "version": self.version,
            "category": self.category,
            "domain": self.domain,
            "operating_model": self.operating_model,
            "app_kernel_protocol_id": self.app_kernel_protocol_id,
            "renderer": self.renderer,
            "runtime": {
                "kind": self.runtime.kind,
                "entrypoint": self.runtime.entrypoint,
            },
            "interaction": self.interaction.public_dict(),
            "operator_scope": deepcopy(self.operator_scope),
            "provider_scope": deepcopy(self.provider_scope),
            "product_contract": self.product_contract.public_dict(),
            "data_contract": deepcopy(self.data_contract),
            "data_requirements": deepcopy(self.data_requirements),
            "data_views": deepcopy(self.data_views),
            "ui": deepcopy(self.ui),
            "organization_contract": deepcopy(self.organization_contract),
            "service_requirements": deepcopy(self.service_requirements),
            "integration_requirements": list(self.integration_requirements),
            "permissions_note": self.permissions_note,
            "content_digest": self.content_digest,
            "configuration_schema": deepcopy(self.configuration_schema),
        }

    def public_dict(self) -> dict[str, Any]:
        return {
            "app_id": self.app_id,
            "display_name": self.display_name,
            "version": self.version,
            "category": self.category,
            "domain": self.domain,
            "operating_model": self.operating_model,
            "client": {
                "entrypoint": self.client.entrypoint,
                "receipt": self.client.receipt,
                "icon": self.client.icon,
                "assets": list(self.client.assets),
                "mode": self.client.mode,
            },
            "interaction": self.interaction.public_dict(),
            "operator_scope": deepcopy(self.operator_scope),
            "provider_scope": deepcopy(self.provider_scope),
            "product_contract": self.product_contract.public_dict(),
            "data_contract": deepcopy(self.data_contract),
            "ui": deepcopy(self.ui),
        }


ACTOR_POLICY_DECLARATION_PROTOCOL = "lifeworld.actor-policy"


def _actor_policy_rows(value: Any) -> tuple[dict[str, Any], ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise AppPackageError("actor_policies must be a list")
    result = []
    seen: set[str] = set()
    for row in value:
        if not isinstance(row, dict):
            raise AppPackageError("actor policy declaration must be an object")
        _reject_unknown(
            row,
            {"policy_id", "protocol", "actor_selector", "triggers", "entrypoint"},
            label="actor policy",
        )
        policy_id = str(row.get("policy_id", "")).strip()
        if not policy_id or policy_id in seen:
            raise AppPackageError(
                "actor policy_id must be non-empty and unique within its App"
            )
        seen.add(policy_id)
        if row.get("protocol") != ACTOR_POLICY_DECLARATION_PROTOCOL:
            raise AppPackageError(f"unsupported Actor policy protocol: {policy_id}")
        selector = row.get("actor_selector")
        if not isinstance(selector, dict) or not selector:
            raise AppPackageError(f"{policy_id}: actor_selector must be an object")
        triggers = row.get("triggers")
        if (
            not isinstance(triggers, list)
            or not triggers
            or not all(isinstance(item, str) and item for item in triggers)
        ):
            raise AppPackageError(f"{policy_id}: triggers must contain strings")
        if not str(row.get("entrypoint", "")).strip():
            raise AppPackageError(f"{policy_id}: entrypoint is required")
        result.append(dict(row))
    return tuple(result)


def _kernel_grants(rows: Any) -> tuple[KernelCapabilityGrant, ...]:
    if rows is None:
        return ()
    if not isinstance(rows, list):
        raise AppPackageError("kernel permissions must be a list")
    grants = []
    for row in rows:
        if not isinstance(row, dict):
            raise AppPackageError("kernel permission must be an object")
        _reject_unknown(
            row,
            {"capability", "resources", "constraints"},
            label="kernel permission",
        )
        resources = row.get("resources", ["*"])
        if not isinstance(resources, list) or not all(
            isinstance(value, str) and value for value in resources
        ):
            raise AppPackageError("kernel permission resources must be strings")
        grants.append(
            KernelCapabilityGrant(
                capability=str(row.get("capability", "")),
                resources=tuple(resources),
                constraints=dict(row.get("constraints") or {}),
            )
        )
    return tuple(grants)


def _peer_grants(rows: Any) -> tuple[AppPeerGrant, ...]:
    if rows is None:
        return ()
    if not isinstance(rows, list):
        raise AppPackageError("peer permissions must be a list")
    grants = []
    for row in rows:
        if not isinstance(row, dict):
            raise AppPackageError("peer permission must be an object")
        _reject_unknown(row, {"target_app_id", "operations"}, label="peer permission")
        operations = row.get("operations", [])
        if not isinstance(operations, list) or not all(
            isinstance(value, str) and value for value in operations
        ):
            raise AppPackageError("peer permission operations must be strings")
        grants.append(
            AppPeerGrant(
                target_app_id=str(row.get("target_app_id", "")),
                operations=tuple(operations),
            )
        )
    return tuple(grants)


def _permission_profile(
    app_id: str, value: Any, *, allowed_fields: set[str], label: str
) -> AppPermissionProfile:
    if value is None:
        value = {}
    if not isinstance(value, dict):
        raise AppPackageError(f"{label} must be an object")
    _reject_unknown(value, allowed_fields, label=label)
    declared_app_id = value.get("app_id")
    if "app_id" in allowed_fields and declared_app_id != app_id:
        raise AppPackageError(
            f"{label}.app_id must match the containing App: {app_id!r}"
        )
    return AppPermissionProfile(
        app_id=app_id,
        kernel=_kernel_grants(value.get("kernel")),
        peers=_peer_grants(value.get("peers")),
    )


def permission_profile_from_dict(app_id: str, value: Any) -> AppPermissionProfile:
    """Parse an App manifest or Task installation permission declaration."""
    return _permission_profile(
        app_id,
        value,
        allowed_fields={"kernel", "peers"},
        label="permission declaration",
    )


def permission_profile_from_engine_bundle(
    app_id: str, value: Any
) -> AppPermissionProfile:
    """Parse the closed permission projection embedded in an Engine Bundle."""
    return _permission_profile(
        app_id,
        value,
        allowed_fields={"app_id", "kernel", "peers"},
        label="Engine Bundle permission projection",
    )


def _digest_package(root: Path, client_root: Path) -> str:
    digest = hashlib.sha256()
    sources = [("package", root)]
    if client_root != root and root not in client_root.parents:
        sources.append(("client", client_root))
    for namespace, source_root in sources:
        for path in sorted(
            item
            for item in source_root.rglob("*")
            if item.is_file()
            and "__pycache__" not in item.parts
            and item.suffix != ".pyc"
        ):
            relative = path.relative_to(source_root).as_posix()
            digest.update(f"{namespace}/{relative}".encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
    return f"sha256:{digest.hexdigest()}"


def _interaction_spec(
    value: Any,
    *,
    actions: tuple[DeclarativeActionSpec, ...],
    runtime_kind: str,
) -> ProductInteractionSpec:
    if value is None:
        raise AppPackageError("App Packages require an explicit interaction contract")
    if not isinstance(value, dict):
        raise AppPackageError("interaction must be an object")
    unknown = set(value) - {"screens", "operations", "public_collections"}
    if unknown:
        raise AppPackageError(f"unknown interaction fields: {sorted(unknown)}")
    screens_value = value.get("screens") or ["index"]
    operation_rows = value.get("operations") or []
    collections_value = value.get("public_collections") or []
    if (
        not isinstance(screens_value, list)
        or not screens_value
        or not all(isinstance(item, str) and item for item in screens_value)
    ):
        raise AppPackageError("interaction.screens must contain screen ids")
    if not isinstance(collections_value, list) or not all(
        isinstance(item, str) and item for item in collections_value
    ):
        raise AppPackageError("interaction.public_collections must contain names")
    if not isinstance(operation_rows, list) or not operation_rows:
        raise AppPackageError("interaction.operations must be a non-empty list")
    operations = []
    for row in operation_rows:
        if not isinstance(row, dict):
            raise AppPackageError("interaction operation must be an object")
        _reject_unknown(row, _OPERATION_FIELDS, label="interaction operation")
        view_model = row.get("view_model") or []
        if not isinstance(view_model, list) or not all(
            isinstance(item, str) and item for item in view_model
        ):
            raise AppPackageError("operation.view_model must contain field names")
        input_adapter = row.get("input_adapter")
        error_mapping = row.get("error_mapping")
        if not isinstance(input_adapter, dict) or not all(
            isinstance(key, str) and key and isinstance(mapped, str) and mapped
            for key, mapped in input_adapter.items()
        ):
            raise AppPackageError("operation.input_adapter must be a field mapping")
        if not isinstance(error_mapping, dict) or not all(
            isinstance(code, str)
            and code
            and isinstance(presentation, str)
            and presentation
            for code, presentation in error_mapping.items()
        ):
            raise AppPackageError("operation.error_mapping must be an object")
        operation = AppOperationSpec(
            name=str(row.get("name", "")),
            interaction_kind=str(row.get("interaction_kind", "")),
            screen_id=str(row.get("screen_id", "")),
            success_transition=str(row.get("success_transition", "")),
            view_model=tuple(view_model),
            input_adapter=tuple(input_adapter.items()),
            loading_policy=str(row.get("loading_policy", "")),
            idempotency_policy=str(row.get("idempotency_policy", "")),
            error_mapping=tuple(error_mapping.items()),
            input_schema=deepcopy(row.get("input_schema")),
            ui=deepcopy(row.get("ui")),
            provider_scope=deepcopy(row.get("provider_scope") or {}),
        )
        if operation.screen_id not in screens_value:
            raise AppPackageError(
                f"operation {operation.name} references unknown screen {operation.screen_id}"
            )
        operations.append(operation)
    names = [operation.name for operation in operations]
    if len(names) != len(set(names)):
        raise AppPackageError("interaction operation names must be unique")
    if runtime_kind == "declarative" and set(names) != {
        action.name for action in actions
    }:
        raise AppPackageError(
            "declarative interaction operations must exactly cover actions"
        )
    if runtime_kind == "declarative":
        action_collections = {action.collection for action in actions}
        unowned = set(collections_value) - action_collections
        if unowned:
            raise AppPackageError(
                "declarative public collections have no declared owner: "
                f"{sorted(unowned)}"
            )
    return ProductInteractionSpec(
        tuple(screens_value), tuple(operations), tuple(collections_value)
    )


def _supported_interfaces(value: dict[str, Any], *, app_id: str) -> tuple[str, ...]:
    """Validate the closed set of product surfaces one App declares."""

    raw = value.get("supported_interfaces")
    if raw is None:
        raise AppPackageError(
            f"{app_id}: App Package must declare supported_interfaces"
        )
    if type(raw) is not list or not raw:
        raise AppPackageError(
            f"{app_id}: supported_interfaces must be a non-empty list"
        )
    if any(type(item) is not str or not item or item != item.strip() for item in raw):
        raise AppPackageError(
            f"{app_id}: supported_interfaces must contain canonical strings"
        )
    rows = list(raw)
    if len(rows) != len(set(rows)):
        raise AppPackageError(
            f"{app_id}: supported_interfaces cannot contain duplicates"
        )
    unknown = sorted(set(rows) - set(_APP_INTERFACES))
    if unknown:
        raise AppPackageError(
            f"{app_id}: supported_interfaces contains unknown interfaces: {unknown}"
        )
    canonical = [row for row in _APP_INTERFACES if row in set(rows)]
    if rows != canonical:
        raise AppPackageError(
            f"{app_id}: supported_interfaces must use canonical interface order"
        )
    return tuple(canonical)


def load_app_package(package_root: str | Path) -> AppPackageManifest:
    root = Path(package_root).resolve()
    if not root.is_dir():
        raise AppPackageError(f"App Package directory does not exist: {root}")
    manifest_path = root / "app.json"
    if not manifest_path.is_file():
        raise AppPackageError(f"App Package has no app.json: {root}")
    value = _load_mapping(manifest_path)
    _reject_unknown(value, _APP_PACKAGE_FIELDS, label="App Package")
    if value.get("schema_id") != APP_PACKAGE_SCHEMA_ID:
        raise AppPackageError("unsupported App Package schema")
    app_id = str(value.get("app_id", "")).strip()
    if not app_id or any(
        char not in "abcdefghijklmnopqrstuvwxyz0123456789-_" for char in app_id
    ):
        raise AppPackageError(f"invalid app_id: {app_id!r}")
    protocol = str(value.get("app_kernel_protocol_id", ""))
    if protocol != APP_KERNEL_PROTOCOL_ID:
        raise AppPackageError(f"unsupported App-Kernel protocol: {protocol!r}")
    operating_model = str(value.get("operating_model", "")).strip()
    if operating_model not in _OPERATING_MODELS:
        raise AppPackageError(f"unsupported App operating model: {operating_model!r}")

    supported_interfaces = _supported_interfaces(value, app_id=app_id)

    from ..plugins.service_contracts import service_contracts

    try:
        required_services = service_contracts(
            value.get("service_requirements", {}), requirements=True
        )
    except ValueError as exc:
        raise AppPackageError(f"{app_id}.service_requirements: {exc}") from exc
    runtime_value = value.get("runtime") or {}
    client_value = value.get("client") or {}
    if not isinstance(runtime_value, dict) or not isinstance(client_value, dict):
        raise AppPackageError("runtime and client must be objects")
    _reject_unknown(runtime_value, {"kind", "entrypoint"}, label="runtime")
    _reject_unknown(
        client_value,
        {
            "root",
            "entrypoint",
            "receipt",
            "icon",
            "assets",
            "mode",
            "delivery_variants",
            "website_enabled",
        },
        label="client",
    )
    runtime = AppRuntimeSpec(
        kind=str(runtime_value.get("kind", "")),
        entrypoint=str(runtime_value.get("entrypoint", "")),
    )
    declared_assets = client_value.get("assets", [])
    if (
        type(declared_assets) is not list
        or not all(type(item) is str for item in declared_assets)
        or len(declared_assets) != len(set(declared_assets))
    ):
        raise AppPackageError("client.assets must be a unique list of paths")
    from .client_delivery import validate_variants

    variants = validate_variants(client_value.get("delivery_variants", []), root)
    if variants and "gui" not in supported_interfaces:
        raise AppPackageError("CLI-only packages cannot declare GUI delivery variants")
    client = AppClientSpec(
        root=str(client_value.get("root", "client")),
        entrypoint=str(client_value.get("entrypoint", "index.html")),
        receipt=str(client_value.get("receipt", "")),
        icon=str(client_value.get("icon", "icon.svg")),
        assets=tuple(client_value.get("assets", [])),
        mode=client_value.get("mode", "renderer"),
        delivery_variants=variants,
        website_enabled=client_value.get("website_enabled", True),
    )
    if not client.website_enabled and (
        client.assets
        or client.receipt
        or value.get("renderer")
        or value.get("ui", {}).get("pages")
    ):
        raise AppPackageError(
            "disabled website cannot declare web assets, receipt or renderer"
        )
    if "gui" in supported_interfaces and not client.website_enabled and not variants:
        raise AppPackageError("GUI App requires a website or a delivery variant")
    client_root = (
        _resolve_client_root(root, client.root)
        if ("gui" in supported_interfaces and client.website_enabled)
        or (root / client.root).is_dir()
        else root
    )
    if type(client_value.get("assets", [])) is not list or len(client.assets) != len(
        set(client.assets)
    ):
        raise AppPackageError("client.assets must be a unique list")
    for asset in client.assets:
        if type(asset) is not str or Path(asset).suffix.lower() not in {
            ".css",
            ".js",
            ".svg",
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
            ".gif",
            ".woff2",
            ".woff",
            ".mjs",
            ".bcmap",
            ".pfb",
            ".json",
            ".wasm",
            ".ico",
            ".html",
            ".htm",
            ".txt",
            ".pdf",
            ".ttf",
            ".otf",
            ".avif",
            ".mp3",
            ".mp4",
            ".webm",
            ".ogg",
            ".wav",
            ".webmanifest",
        }:
            if not Path(asset).name.startswith("LICENSE"):
                raise AppPackageError("unsupported public client asset")
        _resolve_owned(client_root, asset, kind="public client asset", directory=False)
    for label, relative in (
        (
            ("client entrypoint", client.entrypoint),
            ("client icon", client.icon),
        )
        if "gui" in supported_interfaces and client.website_enabled
        else ()
    ):
        _resolve_owned(client_root, relative, kind=label, directory=False)
    if client.receipt:
        _resolve_owned(
            client_root, client.receipt, kind="client receipt", directory=False
        )

    requested = permission_profile_from_dict(app_id, value.get("requested_permissions"))
    action_rows = value.get("actions", [])
    if not isinstance(action_rows, list):
        raise AppPackageError("actions must be a list")
    for row in action_rows:
        if isinstance(row, dict):
            _reject_unknown(
                row,
                {
                    "name",
                    "description",
                    "kind",
                    "input_schema",
                    "collection",
                    "id_field",
                    "status_field",
                    "status_value",
                    "program",
                },
                label="declarative action",
            )
    actions = tuple(
        DeclarativeActionSpec(
            name=str(row.get("name", "")),
            description=str(row.get("description", "")),
            kind=str(row.get("kind", "")),
            input_schema=dict(row.get("input_schema") or {}),
            collection=str(row.get("collection", "")),
            id_field=str(row.get("id_field", "id")),
            status_field=str(row.get("status_field", "status")),
            status_value=str(row.get("status_value", "")),
            program=deepcopy(row.get("program", {})),
        )
        for row in action_rows
        if isinstance(row, dict)
    )
    if len(actions) != len(action_rows):
        raise AppPackageError("each declarative action must be an object")
    if runtime.kind == "declarative" and not actions:
        raise AppPackageError("declarative App Package must define actions")
    actor_policies = _actor_policy_rows(value.get("actor_policies"))
    integration_value = value.get("integration_requirements") or []
    if not isinstance(integration_value, list) or not all(
        isinstance(item, str) and item.strip() for item in integration_value
    ):
        raise AppPackageError("integration_requirements must contain strings")
    permissions_note = value.get("permissions_note", "")
    if not isinstance(permissions_note, str):
        raise AppPackageError("permissions_note must be a string")
    protection = site_protection_tier(value.get("protection"), label=app_id)
    interaction = _interaction_spec(
        value.get("interaction"), actions=actions, runtime_kind=runtime.kind
    )
    from ..authoring.program import validate_program
    from ..authoring.schema import object_schema, validate_schema

    configuration_schema = deepcopy(
        value.get("configuration_schema", object_schema({}))
    )
    validate_schema(configuration_schema, path=f"{app_id}/configuration_schema")
    if configuration_schema.get("type") != "object":
        raise AppPackageError("configuration_schema must describe an object")
    for action in actions:
        operation = interaction.operation(action.name)
        if action.input_schema != operation.input_schema:
            raise AppPackageError(
                f"{action.name}: action and product input schemas must agree"
            )
        if action.kind == "kernel":
            validate_program(
                action.program,
                input_schema=action.input_schema,
                configuration_schema=configuration_schema,
                permissions=requested,
                interaction_kind=operation.interaction_kind,
                view_model=operation.view_model,
            )
        elif action.program:
            raise AppPackageError(
                f"{action.name}: collection actions cannot declare a kernel program"
            )
    try:
        product_contract = parse_product_contract(
            value.get("product_contract"), interaction, app_id=app_id
        )
    except ProductContractError as exc:
        raise AppPackageError(str(exc)) from exc
    requires_receipt = any(
        operation.success_transition == "receipt"
        for operation in interaction.operations
    )
    if client.mode == "static" and (
        value.get("renderer") or client.receipt or value.get("ui", {}).get("pages")
    ):
        raise AppPackageError(
            "static clients own their routes and UI; renderer, receipt and template pages must be absent"
        )
    if (
        "gui" in supported_interfaces
        and client.website_enabled
        and client.mode == "renderer"
        and requires_receipt != bool(client.receipt)
    ):
        raise AppPackageError(
            "client.receipt must be declared exactly when a Product operation "
            "uses the receipt transition"
        )
    # Which product surfaces this App is willing to be operated through. Both
    # are built from the same operations -- the GUI renders them and the MCP
    # tools call them -- so an App normally supports both. Narrowing to "gui"
    # is a claim that the operations genuinely cannot be driven without sight.
    supported_interfaces = _supported_interfaces(value, app_id=app_id)

    manifest = AppPackageManifest(
        schema_id=APP_PACKAGE_SCHEMA_ID,
        app_id=app_id,
        display_name=str(value.get("display_name", app_id)).strip() or app_id,
        version=str(value.get("version", "")).strip(),
        category=str(value.get("category", "应用")).strip() or "应用",
        domain=str(value.get("domain", "")).strip(),
        operating_model=operating_model,
        app_kernel_protocol_id=protocol,
        runtime=runtime,
        client=client,
        supported_interfaces=supported_interfaces,
        interaction=interaction,
        requested_permissions=requested,
        actions=actions,
        actor_policies=actor_policies,
        operator_scope=_optional_mapping(value, "operator_scope"),
        provider_scope=_optional_mapping(value, "provider_scope"),
        product_contract=product_contract,
        data_contract=_optional_mapping(value, "data_contract"),
        data_requirements=_optional_mapping(value, "data_requirements"),
        ui=_optional_mapping(value, "ui"),
        organization_contract=_optional_mapping(value, "organization_contract"),
        integration_requirements=tuple(integration_value),
        service_requirements=required_services,
        permissions_note=permissions_note,
        data_views=_optional_mapping(value, "data_views"),
        package_root=root,
        renderer=str(value.get("renderer", "")),
        content_digest=_digest_package(root, client_root),
        configuration_schema=configuration_schema,
        protection=protection,
    )

    if "gui" in supported_interfaces and client.website_enabled:
        try:
            renderer = manifest.load_renderer_class()
        except Exception as exc:
            raise AppPackageError(
                f"{app_id}: GUI renderer cannot be loaded: {exc}"
            ) from exc
        from functools import partial

        renderer_type = renderer.func if isinstance(renderer, partial) else renderer
        if (
            not callable(renderer)
            or not callable(getattr(renderer_type, "render", None))
            or not callable(getattr(renderer_type, "action", None))
        ):
            raise AppPackageError(
                f"{app_id}: GUI is declared but no renderer implementation exists"
            )
    if runtime.kind == "python":
        from ..core.base_app import BaseApp

        try:
            runtime_class = manifest.load_runtime_class()
        except Exception as exc:
            raise AppPackageError(
                f"{app_id}: product runtime cannot be loaded: {exc}"
            ) from exc
        if not isinstance(runtime_class, type) or not issubclass(
            runtime_class, BaseApp
        ):
            raise AppPackageError(f"{app_id}: product runtime must implement BaseApp")
        for operation in manifest.interaction.operations:
            method = getattr(runtime_class, operation.name, None)
            if not callable(method) or not getattr(method, "_is_tool", False):
                raise AppPackageError(
                    f"{app_id}: product operation {operation.name!r} has no callable handler"
                )
    if "cli" in supported_interfaces and not manifest.interaction.operations:
        raise AppPackageError(
            f"{app_id}: CLI is declared but no product operations exist"
        )
    if "gui" in supported_interfaces and manifest.ui.get("pages"):
        from ..authoring.frontend import validate_pages

        validate_pages(manifest)
    return manifest


def app_registry_root() -> Path:
    from ..task_package.content_packages import content_package_root

    return content_package_root() / "app"


def load_installed_package(app_id: str, version: str = "") -> AppPackageManifest:
    from ..plugins.source_registry import registered_versions, resolve_component

    if not version:
        versions = registered_versions("app", app_id)
        if len(versions) != 1:
            raise AppPackageError(
                f"App {app_id!r} requires an explicit installed version; available={versions}"
            )
        version = versions[0]
    package = load_app_package(resolve_component("app", app_id, version))
    if package.app_id != app_id or package.version != version:
        raise AppPackageError(
            f"App Package identity does not match app://{app_id}@{version}"
        )
    return package


def list_installed_package_versions() -> dict[str, AppPackageManifest]:
    """Enumerate every registered revision without selecting an implicit latest App."""
    from ..plugins.source_registry import registered_versions

    root = app_registry_root()
    registrations = root.parent / ".sources" / "app"
    registered_sources = set()
    names = set()
    if registrations.is_dir():
        for descriptor in registrations.glob("*/*.json"):
            registration = json.loads(descriptor.read_text())
            registered_sources.add((root.parent / registration["source"]).resolve())
            names.add(descriptor.parent.name)
    if root.is_dir():
        for identity in root.iterdir():
            if not identity.is_dir() or identity.name.startswith("."):
                continue
            if any(
                version.is_dir()
                and version.resolve() not in registered_sources
                and (
                    (version / "app.json").is_file()
                    or (version / "worldengine.json").is_file()
                )
                for version in identity.iterdir()
            ):
                names.add(identity.name)
    return {
        f"{name}@{version}": load_installed_package(name, version)
        for name in sorted(names)
        for version in registered_versions("app", name)
    }


def list_installed_packages() -> dict[str, AppPackageManifest]:
    """List a sealed single-version registry; ambiguous author registries fail closed."""
    result = {}
    for package in list_installed_package_versions().values():
        if package.app_id in result:
            raise AppPackageError(
                f"App {package.app_id!r} requires an explicit installed version"
            )
        result[package.app_id] = package
    return result


def _constraints_preserve_package_limits(
    granted: dict[str, Any], requested: dict[str, Any]
) -> bool:
    """Return whether a Task grant preserves every package-side restriction."""

    for key, requested_value in requested.items():
        if key not in granted:
            return False
        granted_value = granted[key]
        if (
            key.startswith("max_")
            and isinstance(requested_value, (int, float))
            and isinstance(granted_value, (int, float))
        ):
            if float(granted_value) > float(requested_value):
                return False
        elif granted_value != requested_value:
            return False
    return True


def validate_permission_subset(
    granted: AppPermissionProfile, requested: AppPermissionProfile
) -> None:
    if granted.app_id != requested.app_id:
        raise AppPackageError("permission profile app_id mismatch")
    for grant in granted.kernel:
        if not all(
            any(
                candidate.allows(grant.capability, resource)
                and _constraints_preserve_package_limits(
                    grant.constraints, candidate.constraints
                )
                for candidate in requested.kernel
            )
            for resource in grant.resources
        ):
            raise AppPackageError(
                f"{granted.app_id} was granted unrequested capability "
                f"{grant.capability} on {grant.resources}; layer=package permission ceiling; "
                f"check task.json apps[{granted.app_id}].grants.kernel against "
                "app.json requested_permissions (or app_contract.json generated permissions). "
                "Organization services use explicit plugin:<instance> scopes and service_requirements; "
                "do not invent a public system capability or widen resources to *."
            )
    for grant in granted.peers:
        for operation in grant.operations:
            if not any(
                candidate.allows(grant.target_app_id, operation)
                for candidate in requested.peers
            ):
                raise AppPackageError(
                    f"{granted.app_id} was granted unrequested peer operation "
                    f"{grant.target_app_id}.{operation}"
                )


class AppRuntimeContext:
    """Public runtime services injected into every installed Python App.

    Authoritative reads, mutations, and App delegation are available only via
    the capability-scoped ``KernelPort``. Clock, RNG and the generic async
    queue support product-owned client workflows; no World/System handle is
    exposed.
    """

    def __init__(
        self,
        world_context: Any,
        permissions: AppPermissionProfile,
        binding: dict[str, Any] | None = None,
        *,
        service_requirements: dict[str, Any] | None = None,
    ):
        self._world_context = world_context
        self._permissions = permissions
        self._binding = deepcopy(binding or {})
        from lifeworld.plugins.service_contracts import service_contracts

        self._service_requirements = service_contracts(
            service_requirements if service_requirements is not None else {},
            requirements=True,
        )

    @property
    def app_id(self):
        return self._permissions.app_id

    @property
    def binding(self):
        return deepcopy(self._binding)

    @property
    def configuration(self):
        return deepcopy(self._binding.get("configuration", {}))

    def service_instances(self, alias):
        """Return only the explicitly selected providers of this service."""
        from lifeworld.plugins.service_contracts import bound_service_instances

        return bound_service_instances(
            self._service_requirements, self._binding.get("service_bindings", {}), alias
        )

    def service_instance(self, alias, *, instance_id=None):
        """Resolve a declared service alias selected by this App installation."""
        from lifeworld.plugins.service_contracts import select_service_instance

        return select_service_instance(
            self._service_requirements,
            self._binding.get("service_bindings", {}),
            alias,
            instance_id=instance_id,
        )

    @property
    def backend_instance(self):
        from worldengine_sdk import PluginError

        if not self._world_context.has_system("plugins"):
            raise PluginError(
                "backend_unavailable", "this App has no installed backend"
            )
        instances = [
            runtime.instance_id
            for runtime in self._world_context.get_system("plugins").instances.values()
            if runtime.operation_permissions is not None
            and runtime.operation_permissions.app_id == self._permissions.app_id
        ]
        if len(instances) != 1:
            raise PluginError(
                "backend_selection_required",
                "this App must select an explicit backend instance",
            )
        return instances[0]

    @property
    def clock(self):
        from .runtime_services import AppClock

        return AppClock(self._world_context.clock)

    @property
    def rng(self):
        from .runtime_services import AppRandom

        return AppRandom(self._world_context.rng, self._permissions.app_id)

    @property
    def async_queue(self):
        from .async_port import AppAsyncPort

        return AppAsyncPort(
            self._world_context.async_queue,
            self._permissions,
            lambda: self.current_user,
        )

    @property
    def current_user(self) -> str:
        return self._world_context.current_user

    @property
    def current_user_name(self) -> str:
        return self._world_context.current_user_name

    @property
    def plugins(self):
        from ..plugins.port import PluginPort

        return PluginPort(self._world_context, self._permissions.app_id)

    @property
    def scheduling(self):
        from .scheduling import AppSchedulingPort

        return AppSchedulingPort(self)

    @property
    def datasets(self):
        from worldengine_sdk.datasets import Datasets

        return Datasets(
            self._world_context, owner_key="app:" + self._permissions.app_id
        )

    @property
    def kernel_port(self):
        from .kernel_protocol import KernelPort

        return KernelPort(
            self._world_context.kernel,
            self._permissions,
            self._world_context.current_user,
            binding=self._binding,
        )
