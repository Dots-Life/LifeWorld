"""Canonical schemas for offline World Data Packs and task-owned overlays.

The data plane is deliberately separate from System implementations.  Packs and
overlays describe immutable build inputs; Systems only receive the fully
resolved records before world time starts.
"""

from __future__ import annotations

import hashlib
import json
from copy import deepcopy
from dataclasses import dataclass
from typing import Any

from ..apps.package_schema import AppPackageError
from ..core.events import ENGINE_VERSION

WORLD_DATA_PACK_SCHEMA_ID = "lifeworld.world-data-pack"
WORLD_DATA_SHARD_SCHEMA_ID = "lifeworld.world-data-shard"
WORLD_DATA_PLAN_SCHEMA_ID = "lifeworld.world-data-plan"
WORLD_DATA_OVERLAY_SCHEMA_ID = "lifeworld.world-overlay"
WORLD_DATA_BUILD_MANIFEST_SCHEMA_ID = "lifeworld.world-build-manifest"

DATA_MODES = frozenset({"observed", "calibrated", "synthetic", "hybrid"})
PUBLIC_OPERATIONS = frozenset({"add", "patch", "replace", "mask"})
SERVICE_GROUPS = frozenset({"care", "repair"})


@dataclass(frozen=True)
class CollectionSchema:
    key_fields: tuple[str, ...]
    required_fields: tuple[str, ...]
    pack_allowed: bool = True
    optional_fields: tuple[str, ...] | None = None


COLLECTION_SCHEMAS: dict[str, CollectionSchema] = {
    "business_calendars": CollectionSchema(
        ("calendar_id",),
        (
            "calendar_id",
            "name",
            "timezone",
            "working_weekdays",
            "exceptions",
            "valid_from",
            "valid_until",
        ),
        optional_fields=(),
    ),
    "environment_conditions": CollectionSchema(
        ("area_id",),
        ("area_id", "weather", "source", "confidence"),
        optional_fields=("temperature_c", "aqi", "pm25", "season", "public"),
    ),
    "places": CollectionSchema(
        ("place_id",),
        ("place_id", "name"),
        optional_fields=("city", "kind", "latitude", "longitude", "attributes"),
    ),
    "roads": CollectionSchema(
        ("origin", "destination"), ("origin", "destination", "distance_km")
    ),
    "organizations": CollectionSchema(
        ("organization_id",),
        ("organization_id", "name", "kind"),
        optional_fields=(
            "place_id",
            "opening_hours",
            "attributes",
            "parent_ref",
            "operator_ref",
            "brand_ref",
            "capacity_bindings",
        ),
    ),
    "storefronts": CollectionSchema(
        ("storefront_id",),
        (
            "storefront_id",
            "organization_ref",
            "app_id",
            "channel",
            "name",
            "place_ref",
            "offer_refs",
            "service_resource_refs",
            "contact_role_ids",
        ),
        optional_fields=(),
    ),
    "supply_links": CollectionSchema(
        ("link_id",),
        (
            "link_id",
            "organization_ref",
            "sku_ref",
            "inventory_ref",
            "facility_ref",
            "relationship",
        ),
        optional_fields=(),
    ),
    "capacities": CollectionSchema(
        ("resource_id",), ("resource_id", "owner_ref", "kind", "capacity")
    ),
    "inventory": CollectionSchema(
        ("item_id",),
        ("item_id", "total"),
        optional_fields=(
            "item_type",
            "area",
            "category",
            "available",
            "low_stock_threshold",
            "public_listing",
            "sku_ref",
            "facility_ref",
            "unit",
            "attributes",
        ),
    ),
    "couriers": CollectionSchema(("courier_id",), ("courier_id", "name", "place_id")),
    "locations": CollectionSchema(("entity_ref",), ("entity_ref", "place_id")),
    "identities": CollectionSchema(("subject_id",), ("subject_id", "name")),
    "credentials": CollectionSchema(
        ("credential_id",), ("credential_id", "subject_id", "kind")
    ),
    "authority_grants": CollectionSchema(
        ("grant_id",), ("grant_id", "principal_ref", "delegate_ref", "permission")
    ),
    "relationships": CollectionSchema(
        ("relationship_id",), ("relationship_id", "subject_ref", "related_ref", "kind")
    ),
    "network_layers": CollectionSchema(("layer_id",), ("layer_id", "kind")),
    "network_nodes": CollectionSchema(("node_id",), ("node_id",)),
    "network_edges": CollectionSchema(
        ("edge_id",), ("edge_id", "layer_id", "origin_ref", "destination_ref")
    ),
    "resources": CollectionSchema(
        ("resource_id",), ("resource_id", "owner_ref", "kind")
    ),
    "resource_accounts": CollectionSchema(
        ("resource_id", "holder_ref"), ("resource_id", "holder_ref")
    ),
    "institutions": CollectionSchema(
        ("institution_id",), ("institution_id", "name", "kind")
    ),
    "commitments": CollectionSchema(
        ("commitment_id",), ("commitment_id", "title", "participants"), False
    ),
    "information_sources": CollectionSchema(("source_id",), ("source_id", "name")),
    "observations": CollectionSchema(
        ("observation_id",), ("observation_id", "source_ref", "topic")
    ),
    "policies": CollectionSchema(("policy_id",), ("policy_id", "name", "kind")),
    "workers": CollectionSchema(
        ("worker_id",),
        ("worker_id", "name", "organization_ref"),
        optional_fields=(
            "skills",
            "place_id",
            "shift_start_hour",
            "shift_end_hour",
            "occupation",
            "credentials",
            "service_areas",
            "employment_ref",
            "hourly_rate",
            "currency",
            "attributes",
            "active",
        ),
    ),
    "employment": CollectionSchema(
        ("employment_id",),
        ("employment_id", "worker_ref", "organization_ref", "role", "status"),
        optional_fields=(
            "place_id",
            "start_date",
            "end_date",
            "employment_type",
            "attributes",
        ),
    ),
    "assets": CollectionSchema(
        ("asset_id",), ("asset_id", "owner_ref", "kind", "name")
    ),
    "products": CollectionSchema(
        ("product_id",),
        ("product_id", "name", "category"),
        optional_fields=("brand", "attributes"),
    ),
    "skus": CollectionSchema(
        ("sku_id",), ("sku_id", "product_ref"), optional_fields=("name", "attributes")
    ),
    "catalog_offers": CollectionSchema(
        ("offer_id",),
        ("offer_id", "provider_ref", "name", "category"),
        optional_fields=(
            "price",
            "currency",
            "area",
            "valid_from",
            "valid_until",
            "attributes",
            "product_ref",
            "sku_ref",
            "channel",
            "available",
        ),
    ),
    "reviews": CollectionSchema(
        ("review_id",), ("review_id", "entity_ref", "author_ref", "rating", "content")
    ),
    "markets": CollectionSchema(
        ("area", "category"),
        ("area", "category", "base_price"),
        optional_fields=(
            "supply",
            "demand",
            "elasticity",
            "inventory_shortage_supply_multiplier",
        ),
    ),
    "supply_work_orders": CollectionSchema(
        ("work_order_id",), ("work_order_id", "owner_ref"), False
    ),
    "messages": CollectionSchema(
        ("message_id",), ("message_id", "sender_ref", "recipient_ref"), False
    ),
    "operating_signal_bindings": CollectionSchema(
        ("binding_id",), ("binding_id", "consumer"), False
    ),
}


def canonical_json(value: Any) -> str:
    try:
        return json.dumps(
            value,
            ensure_ascii=False,
            allow_nan=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    except (TypeError, ValueError) as exc:
        raise AppPackageError("world data must be JSON-serializable") from exc


def content_digest(value: Any) -> str:
    return hashlib.sha256(canonical_json(value).encode("utf-8")).hexdigest()


def record_key(collection: str, data: dict[str, Any]) -> str:
    schema = COLLECTION_SCHEMAS.get(collection)
    if schema is None:
        raise AppPackageError(f"unknown world data collection: {collection}")
    values = []
    for field in schema.key_fields:
        value = str(data.get(field, "")).strip()
        if not value:
            raise AppPackageError(
                f"world data {collection} record requires key field {field}"
            )
        values.append(value)
    if collection == "roads":
        values = sorted(values)
    return "|".join(values)


def _validate_fields(collection: str, data: dict[str, Any]) -> None:
    schema = COLLECTION_SCHEMAS[collection]
    if schema.optional_fields is not None:
        allowed = set(schema.required_fields) | set(schema.optional_fields)
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise AppPackageError(f"unknown world data {collection} fields: {unknown}")
    if "opening_hours" in data:
        _validate_opening_hours(
            data["opening_hours"], label=f"{collection}.opening_hours"
        )
    _validate_service_contract_fields(collection, data)


def _validate_opening_hours(value: Any, *, label: str) -> None:
    from ..core.business_time import validate_opening_hours

    try:
        validate_opening_hours(value)
    except (ValueError, TypeError) as exc:
        raise AppPackageError(f"{label}: {exc}") from exc


def _validate_service_refs(value: Any, *, label: str) -> None:
    if type(value) is not list or not value:
        raise AppPackageError(f"{label} must be a non-empty list")
    refs = []
    for item in value:
        if type(item) is not str or not item.strip() or item != item.strip():
            raise AppPackageError(f"{label} entries must be canonical strings")
        refs.append(item)
    if refs != sorted(set(refs)):
        raise AppPackageError(f"{label} must be unique and canonically ordered")


def _validate_service_contract_fields(collection: str, data: dict[str, Any]) -> None:
    attributes = data.get("attributes")
    if attributes is None:
        return
    if type(attributes) is not dict:
        raise AppPackageError(f"world data {collection}.attributes must be an object")
    if collection == "organizations" and "commerce_policy" in attributes:
        from ..products.commerce import validate_policy

        try:
            validate_policy(data["attributes"]["commerce_policy"], partial=True)
        except (ValueError, TypeError) as exc:
            raise AppPackageError(
                f"invalid organization commerce_policy: {exc}"
            ) from exc
    if collection == "organizations" and "service_catalog" in attributes:
        catalog = attributes["service_catalog"]
        if type(catalog) is not dict or not catalog:
            raise AppPackageError(
                "organization attributes.service_catalog must be a non-empty object"
            )
        for service_ref, service in catalog.items():
            label = f"organization service_catalog[{service_ref!r}]"
            if (
                type(service_ref) is not str
                or not service_ref.strip()
                or service_ref != service_ref.strip()
            ):
                raise AppPackageError(
                    "organization service_catalog keys must be canonical strings"
                )
            if type(service) is not dict:
                raise AppPackageError(f"{label} must be an object")
            allowed = {
                "capability_ref",
                "capacity",
                "display_name",
                "group",
                "opening_hours",
                "pricing",
            }
            unknown_service_fields = sorted(set(service) - allowed)
            if unknown_service_fields:
                raise AppPackageError(
                    f"{label} has unknown fields: {unknown_service_fields}"
                )
            missing = sorted(
                {"capacity", "display_name", "group", "opening_hours", "pricing"}
                - set(service)
            )
            if missing:
                raise AppPackageError(f"{label} is missing fields: {missing}")
            from ..products.home_services import validate_service_terms

            try:
                validate_service_terms(service["pricing"])
            except ValueError as exc:
                raise AppPackageError(f"{label}.pricing: {exc}") from exc
            if (
                type(service["display_name"]) is not str
                or not service["display_name"].strip()
            ):
                raise AppPackageError(
                    f"{label}.display_name must be a non-empty string"
                )
            if service["group"] not in SERVICE_GROUPS:
                raise AppPackageError(
                    f"{label}.group must be one of {sorted(SERVICE_GROUPS)}"
                )
            capacity = service["capacity"]
            if type(capacity) is not int or capacity <= 0:
                raise AppPackageError(f"{label}.capacity must be a positive integer")
            _validate_opening_hours(
                service["opening_hours"], label=f"{label}.opening_hours"
            )
            capability_ref = service.get("capability_ref")
            if capability_ref is not None and (
                type(capability_ref) is not str
                or not capability_ref.startswith("capability:")
                or capability_ref == "capability:"
                or capability_ref != capability_ref.strip()
            ):
                raise AppPackageError(
                    f"{label}.capability_ref must use the capability namespace"
                )
    if collection == "workers" and "service_refs" in attributes:
        _validate_service_refs(
            attributes["service_refs"],
            label="world data workers.attributes.service_refs",
        )


def _validate_required(collection: str, data: dict[str, Any]) -> None:
    if (
        collection == "organizations"
        and "parent_ref" in data
        and type(data["parent_ref"]) is not str
    ):
        raise ValueError(
            "organizations.parent_ref must be an organization identifier string"
        )
    if collection in {"storefronts", "supply_links"}:
        from ..authoring.schema import validate_value
        from ..domain.organization_channels import STOREFRONT_SCHEMA, SUPPLY_LINK_SCHEMA

        validate_value(
            data,
            STOREFRONT_SCHEMA if collection == "storefronts" else SUPPLY_LINK_SCHEMA,
            path=collection,
        )
    schema = COLLECTION_SCHEMAS[collection]
    missing = [
        field
        for field in schema.required_fields
        if field not in data
        or data[field] is None
        or (isinstance(data[field], str) and not data[field].strip())
    ]
    if missing:
        raise AppPackageError(
            f"world data {collection} record is missing: {', '.join(missing)}"
        )

    if (
        collection == "inventory"
        and "public_listing" in data
        and type(data["public_listing"]) is not bool
    ):
        raise AppPackageError("public_listing must be boolean")
    if collection == "inventory" and "low_stock_threshold" in data:
        threshold = data["low_stock_threshold"]
        if type(threshold) is not int or not 0 <= threshold <= data["total"]:
            raise AppPackageError(
                "low_stock_threshold must be an integer within [0, total]"
            )

    if collection == "markets" and "inventory_shortage_supply_multiplier" in data:
        from math import isfinite

        value = data["inventory_shortage_supply_multiplier"]
        if type(value) not in (int, float) or not isfinite(value) or not 0 < value <= 1:
            raise AppPackageError(
                "inventory_shortage_supply_multiplier must be in (0, 1]"
            )

    if collection == "business_calendars":
        from ..core.business_time import BusinessCalendar

        try:
            BusinessCalendar.from_mapping(data)
        except (ValueError, TypeError) as exc:
            raise AppPackageError(f"invalid business calendar: {exc}") from exc


def normalize_provenance(
    value: dict[str, Any] | None,
    *,
    defaults: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if value is not None and not isinstance(value, dict):
        raise AppPackageError("world data provenance must be an object")
    result = {**deepcopy(defaults or {}), **deepcopy(value or {})}
    allowed = {
        "source_id",
        "source_uri",
        "data_mode",
        "observed_at",
        "confidence",
        "license_id",
        "method",
        "notes",
    }
    unknown = sorted(set(result) - allowed)
    if unknown:
        raise AppPackageError(f"unknown provenance fields: {unknown}")
    source_id = str(result.get("source_id", "")).strip()
    data_mode = str(result.get("data_mode", "")).strip()
    if not source_id or data_mode not in DATA_MODES:
        raise AppPackageError(
            "provenance requires source_id and data_mode="
            "observed|calibrated|synthetic|hybrid"
        )
    if (
        data_mode in {"observed", "hybrid"}
        and not str(result.get("observed_at", "")).strip()
    ):
        raise AppPackageError(
            f"{data_mode} provenance requires an observed_at timestamp"
        )
    confidence = float(result.get("confidence", 1.0))
    if not 0.0 <= confidence <= 1.0:
        raise AppPackageError("provenance.confidence must be between zero and one")
    result["source_id"] = source_id
    result["data_mode"] = data_mode
    result["confidence"] = confidence
    return result


def normalize_operation(
    value: dict[str, Any],
    *,
    default_provenance: dict[str, Any] | None = None,
    pack: bool = False,
) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise AppPackageError("world overlay operations must be objects")
    allowed_fields = {
        "operation",
        "collection",
        "data",
        "provenance",
        "expected_digest",
    }
    unknown = sorted(set(value) - allowed_fields)
    if unknown:
        raise AppPackageError(f"unknown world overlay operation fields: {unknown}")
    operation = str(value.get("operation", "")).strip()
    permitted = PUBLIC_OPERATIONS
    if operation not in permitted:
        raise AppPackageError(
            "world overlay operation must be add, patch, replace, or mask"
        )
    collection = str(value.get("collection", "")).strip()
    schema = COLLECTION_SCHEMAS.get(collection)
    if schema is None:
        raise AppPackageError(f"unknown world data collection: {collection}")
    if pack and not schema.pack_allowed:
        raise AppPackageError(
            f"World Data Packs cannot contain runtime scenario collection {collection}"
        )
    data = value.get("data")
    if not isinstance(data, dict):
        raise AppPackageError("world overlay operation data must be an object")
    data = deepcopy(data)
    _validate_fields(collection, data)
    record_key(collection, data)
    if operation in {"add", "replace"}:
        _validate_required(collection, data)
    expected_digest = str(value.get("expected_digest", "")).strip()
    if operation in {"patch", "replace", "mask"} and not expected_digest:
        raise AppPackageError(
            f"{operation} operation on {collection} requires expected_digest"
        )
    return {
        "operation": operation,
        "collection": collection,
        "data": data,
        "provenance": normalize_provenance(
            value.get("provenance"), defaults=default_provenance
        ),
        "expected_digest": expected_digest,
    }


def normalize_overlay(
    value: dict[str, Any] | None,
    *,
    expected_scope: str,
) -> dict[str, Any]:
    if expected_scope not in {"organization", "persona", "task"}:
        raise AppPackageError(f"unknown world overlay scope: {expected_scope!r}")
    value = deepcopy(value or {})
    if not value:
        result = {
            "engine_version": ENGINE_VERSION,
            "schema_id": WORLD_DATA_OVERLAY_SCHEMA_ID,
            "overlay_id": f"{expected_scope}:empty",
            "scope": expected_scope,
            "default_provenance": {
                "source_id": f"{expected_scope}:empty",
                "data_mode": "synthetic",
                "confidence": 1.0,
                "method": "empty-overlay",
            },
            "operations": [],
        }
        if expected_scope == "task":
            result["scenario_premise"] = None
        else:
            result["dynamics"] = {}
        return result
    if not isinstance(value, dict):
        raise AppPackageError("world data overlay must be an object")
    allowed = {
        "engine_version",
        "schema_id",
        "overlay_id",
        "scope",
        "default_provenance",
        "operations",
    }
    allowed.add("scenario_premise" if expected_scope == "task" else "dynamics")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise AppPackageError(f"unknown world overlay fields: {unknown}")
    if value.get("engine_version") != ENGINE_VERSION:
        raise AppPackageError(f"world overlay engine_version must be {ENGINE_VERSION}")
    if value.get("schema_id") != WORLD_DATA_OVERLAY_SCHEMA_ID:
        raise AppPackageError(
            f"world overlay schema_id must be {WORLD_DATA_OVERLAY_SCHEMA_ID}"
        )
    overlay_id = str(value.get("overlay_id", "")).strip()
    scope = str(value.get("scope", "")).strip()
    if not overlay_id or scope != expected_scope:
        raise AppPackageError(
            f"world overlay requires overlay_id and scope={expected_scope!r}"
        )
    defaults = normalize_provenance(value.get("default_provenance"))
    rows = value.get("operations") or []
    if not isinstance(rows, list):
        raise AppPackageError("world overlay operations must be a list")
    if expected_scope == "task" and rows:
        raise AppPackageError(
            "Task overlay operations must be empty; scenario_premise is the "
            "only Task-owned world input"
        )
    result = {
        "engine_version": ENGINE_VERSION,
        "schema_id": WORLD_DATA_OVERLAY_SCHEMA_ID,
        "overlay_id": overlay_id,
        "scope": scope,
        "default_provenance": defaults,
        "operations": [
            normalize_operation(
                row,
                default_provenance=defaults,
            )
            for row in rows
        ],
    }
    if expected_scope == "task":
        premise = value.get("scenario_premise")
        if premise is None:
            result["scenario_premise"] = None
        else:
            from ..simulation.scenario_premise import (
                ScenarioPremise,
                ScenarioPremiseError,
            )

            try:
                result["scenario_premise"] = ScenarioPremise.from_mapping(
                    premise
                ).as_dict()
            except ScenarioPremiseError as exc:
                raise AppPackageError(f"invalid Task scenario_premise: {exc}") from exc
    else:
        dynamics = value.get("dynamics") or {}
        if not isinstance(dynamics, dict):
            raise AppPackageError("world overlay dynamics must be an object")
        result["dynamics"] = deepcopy(dynamics)
    return result
