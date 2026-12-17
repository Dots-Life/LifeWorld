"""Bind package view requirements to pinned World datasets and Task changes."""

from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import os
from pathlib import Path

from lifeworld.authoring.schema import types
from lifeworld.core.events import ENGINE_VERSION
from .artifacts import canonical, dataset_bindings, publish_dataset, resolve_dataset
from .schema import (
    DatasetError,
    NAME,
    exact,
    parse_reference,
    validate_digest,
    validate_field_value,
    validate_manifest,
    validate_record,
    validate_record_schema,
)


def _digest(value):
    try:
        return hashlib.sha256(canonical(value).encode()).hexdigest()
    except (ValueError, TypeError) as exc:
        raise DatasetError("invalid_json", "data_plan", str(exc)) from exc


def normalize_views(value, *, path="data_views"):
    if type(value) is not dict:
        raise DatasetError(
            "invalid_views", path, "expected a mapping of aliases to views"
        )
    result = deepcopy(value)
    for alias, view in result.items():
        if type(alias) is not str or not alias.strip():
            raise DatasetError("invalid_view_alias", path, str(alias))
        location = path + "/" + alias
        exact(
            view,
            {
                "dataset_id",
                "table",
                "where",
                "fields",
                "writable",
                "owner_ref",
                "schema",
                "projection",
            },
            path=location,
            required={
                "dataset_id",
                "table",
                "where",
                "fields",
                "writable",
                "owner_ref",
            },
        )
        for name in ("dataset_id", "table", "owner_ref"):
            if type(view[name]) is not str or not view[name].strip():
                raise DatasetError(
                    "invalid_view", location + "/" + name, "expected nonempty text"
                )
        parse_reference("dataset://" + view["dataset_id"] + "@view")
        if not NAME.fullmatch(view["table"]):
            raise DatasetError("invalid_table_name", location, view["table"])
        if type(view["where"]) is not dict or any(
            type(k) is not str or type(v) not in {str, int, float, bool, type(None)}
            for k, v in view["where"].items()
        ):
            raise DatasetError(
                "invalid_scope", location, "where requires scalar equality filters"
            )
        _digest(view["where"])
        if view["fields"] != "*" and (
            type(view["fields"]) is not list
            or not view["fields"]
            or any(type(f) is not str or not f for f in view["fields"])
            or len(set(view["fields"])) != len(view["fields"])
        ):
            raise DatasetError(
                "invalid_projection",
                location,
                "fields requires * or distinct field names",
            )
        if type(view["writable"]) is not bool:
            raise DatasetError("invalid_view", location, "writable must be boolean")
        if "schema" in view:
            validate_record_schema(view["schema"], path=location + "/schema")
            if types(view["schema"]) != {"object"}:
                raise DatasetError(
                    "invalid_view_schema", location, "view rows are objects"
                )
        if "projection" in view:
            exact(
                view["projection"],
                {"key", "field"},
                path=location + "/projection",
                required={"key", "field"},
            )
            if any(
                type(v) is not str or not v.strip() for v in view["projection"].values()
            ):
                raise DatasetError(
                    "invalid_projection",
                    location,
                    "key and field must be nonempty strings",
                )
    return result


def _expanded_types(schema):
    result = types(schema)
    return result | {"integer"} if "number" in result else result


def _require_schema(available, requested, path):
    """Conservatively prove every produced value meets the consumer contract."""
    for annotation in ("unit", "reference_kind"):
        if (
            annotation in requested
            and available.get(annotation) != requested[annotation]
        ):
            raise DatasetError(
                "schema_mismatch", path, annotation + " is not guaranteed"
            )
    if "enum" in available:
        for value in available["enum"]:
            try:
                validate_field_value(value, requested, path=path)
            except DatasetError as exc:
                raise DatasetError(
                    "schema_mismatch",
                    path,
                    "dataset enum violates the requested contract",
                ) from exc
        return
    if not _expanded_types(available) <= _expanded_types(requested):
        raise DatasetError(
            "schema_mismatch",
            path,
            "dataset permits types outside the requested contract",
        )
    if "enum" in requested:
        actual = types(available)
        if not actual <= {"boolean", "null"}:
            raise DatasetError(
                "schema_mismatch", path, "dataset does not constrain the requested enum"
            )
        finite = ([False, True] if "boolean" in actual else []) + (
            [None] if "null" in actual else []
        )
        for item in finite:
            if not any(
                type(item) is type(value) and item == value
                for value in requested["enum"]
            ):
                raise DatasetError(
                    "schema_mismatch", path, "dataset enum is wider than requested"
                )
    for key in ("format", "unit", "reference_kind"):
        if key in requested and available.get(key) != requested[key]:
            raise DatasetError("schema_mismatch", path, key + " is not guaranteed")
    for low, high, kinds in (
        ("minimum", "maximum", {"integer", "number"}),
        ("minLength", "maxLength", {"string"}),
        ("minItems", "maxItems", {"array"}),
    ):
        if not types(available) & kinds:
            continue
        default_low = float("-inf") if low == "minimum" else 0
        default_high = float("inf") if high == "maximum" else 1000000
        if low in requested and available.get(low, default_low) < requested[low]:
            raise DatasetError("schema_mismatch", path, low + " is not guaranteed")
        if high in requested and available.get(high, default_high) > requested[high]:
            raise DatasetError("schema_mismatch", path, high + " is not guaranteed")
    if "object" in types(available):
        produced = available.get("properties", {})
        consumed = requested.get("properties", {})
        if not set(requested.get("required", [])) <= set(available.get("required", [])):
            raise DatasetError(
                "schema_mismatch", path, "requested required fields are not guaranteed"
            )
        allowed_extra = requested.get("additionalProperties", False)
        actual_extra = available.get("additionalProperties", False)
        for name, schema in produced.items():
            accepted = consumed.get(name, allowed_extra)
            if accepted is False:
                raise DatasetError(
                    "schema_mismatch",
                    path + "/" + name,
                    "consumer forbids a field the dataset may return",
                )
            if isinstance(accepted, dict):
                _require_schema(schema, accepted, path + "/" + name)
        for name, schema in consumed.items():
            if name not in produced and actual_extra is not False:
                if actual_extra is True:
                    raise DatasetError(
                        "schema_mismatch",
                        path + "/" + name,
                        "open data does not guarantee the requested field type",
                    )
                _require_schema(actual_extra, schema, path + "/" + name)
        if actual_extra is not False:
            if allowed_extra is False or (
                actual_extra is True and allowed_extra is not True
            ):
                raise DatasetError(
                    "schema_mismatch",
                    path,
                    "additionalProperties is wider than requested",
                )
            if isinstance(actual_extra, dict) and isinstance(allowed_extra, dict):
                _require_schema(
                    actual_extra, allowed_extra, path + "/additionalProperties"
                )
    if "array" in types(available):
        _require_schema(available["items"], requested["items"], path + "/items")


def validate_bound_view(view, artifact, *, path):
    if view["table"] not in artifact.tables:
        raise DatasetError("table_unavailable", path, view["table"])
    table = artifact.tables[view["table"]]
    properties = table["schema"].get("properties", {})
    indexed = {table["primary_key"], *table.get("partition_by", [])}
    for group in table.get("indexes", []) + table.get("unique", []):
        indexed.update(group)
    for reference in table.get("foreign_keys", []):
        indexed.update(reference["fields"])
    for name, value in view["where"].items():
        if name not in properties or not NAME.fullmatch(name):
            raise DatasetError("unknown_filter", path, name)
        field_types = types(properties[name]) - {"null"}
        if len(field_types) != 1 or not field_types <= {
            "string",
            "integer",
            "number",
            "boolean",
        }:
            raise DatasetError(
                "invalid_filter_type", path, name + " requires one scalar type"
            )
        validate_field_value(value, properties[name], path=path + "/where/" + name)
        if name not in indexed:
            raise DatasetError(
                "dataset_filter_not_indexed", path, name + " requires a declared index"
            )
    if not set(table.get("partition_by", [])) <= set(view["where"]):
        raise DatasetError(
            "unbound_partition", path, "view must bind every declared partition field"
        )
    for reference in table.get("authority_refs", []):
        if (
            reference["target_kind"] == "organization"
            and reference["cardinality"] == "one"
        ):
            field = reference["path"].removeprefix("/")
            if (
                field in table.get("partition_by", [])
                and view["where"][field] != view["owner_ref"]
            ):
                raise DatasetError(
                    "view_owner_scope_mismatch", path, field + " differs from owner_ref"
                )
    fields = set(properties) if view["fields"] == "*" else set(view["fields"])
    if not fields <= set(properties):
        raise DatasetError(
            "unknown_projection_field", path, str(sorted(fields - set(properties)))
        )
    if "schema" in view:
        if not set(view["schema"].get("properties", {})) <= fields:
            raise DatasetError(
                "schema_mismatch", path, "requested fields are hidden by the view"
            )
        produced = deepcopy(table["schema"])
        if view["fields"] != "*":
            produced["properties"] = {
                name: item
                for name, item in produced.get("properties", {}).items()
                if name in fields
            }
            produced["required"] = [
                name for name in produced.get("required", []) if name in fields
            ]
            produced["additionalProperties"] = False
            # Projection changes enum objects; comparing the unprojected values
            # would incorrectly reject a valid restricted consumer schema.
            if "enum" in produced:
                produced["enum"] = [
                    {key: value for key, value in item.items() if key in fields}
                    for item in produced["enum"]
                ]
        _require_schema(produced, view["schema"], path)
    if "projection" in view and view["projection"]["field"] not in fields:
        raise DatasetError(
            "unknown_projection_field", path, view["projection"]["field"]
        )


def _normalize_owners(views):
    if type(views) is not dict:
        raise DatasetError("invalid_views", "views", "expected owner to view mapping")
    normalized = {}
    for owner, owner_views in views.items():
        if (
            type(owner) is not str
            or ":" not in owner
            or owner.split(":", 1)[0] not in {"organization", "app", "package"}
            or not owner.split(":", 1)[1].strip()
        ):
            raise DatasetError("invalid_data_owner", "views", str(owner))
        normalized[owner] = normalize_views(owner_views, path="views/" + owner)
        for alias, view in normalized[owner].items():
            if owner.startswith("organization:") and view[
                "owner_ref"
            ] != owner.removeprefix("organization:"):
                raise DatasetError(
                    "view_owner_mismatch", owner + "/" + alias, view["owner_ref"]
                )
    return normalized


def load_task_overlay(root, relative, persona_id):
    if relative is None:
        return []
    if type(relative) is not str or not relative or Path(relative).is_absolute():
        raise DatasetError(
            "invalid_overlay_path", "data_overlay", "expected a Task-local JSON path"
        )
    target = (Path(root) / relative).resolve()
    if not target.is_relative_to(Path(root).resolve()) or not target.is_file():
        raise DatasetError("invalid_overlay_path", "data_overlay", relative)
    from lifeworld.task_package.compiler import _replace_persona_token

    try:
        value = _replace_persona_token(json.loads(target.read_text()), persona_id)
    except (ValueError, OSError) as exc:
        raise DatasetError("invalid_overlay", relative, str(exc)) from exc
    exact(
        value,
        {"schema_id", "engine_version", "operations"},
        path="data_overlay",
        required={"schema_id", "engine_version", "operations"},
    )
    if (
        value["schema_id"] != "lifeworld.task-data-overlay"
        or value["engine_version"] != ENGINE_VERSION
    ):
        raise DatasetError(
            "incompatible_overlay", relative, "expected the current Task data overlay"
        )
    return normalize_overlay_operations(value["operations"])


def normalize_overlay_operations(operations):
    if type(operations) is not list:
        raise DatasetError("invalid_overlay", "operations", "expected a list")
    result = deepcopy(operations)
    for i, row in enumerate(result):
        path = "data_overlay/operations/" + str(i)
        exact(
            row,
            {"dataset_id", "table", "key", "operation", "data", "expected_revision"},
            path=path,
            required={"dataset_id", "table", "key", "operation"},
        )
        for name in ("dataset_id", "table", "key"):
            if type(row[name]) is not str or not row[name].strip():
                raise DatasetError(
                    "invalid_overlay", path, name + " requires nonempty text"
                )
        if type(row["operation"]) is not str or row["operation"] not in {
            "insert",
            "update",
            "delete",
        }:
            raise DatasetError("invalid_overlay_operation", path, str(row["operation"]))
        if row["operation"] == "delete":
            if "data" in row:
                raise DatasetError(
                    "invalid_overlay", path, "delete must not include data"
                )
        elif type(row.get("data")) is not dict:
            raise DatasetError("invalid_overlay", path, "insert/update requires data")
        if "expected_revision" in row and (
            type(row["expected_revision"]) is not int or row["expected_revision"] < 0
        ):
            raise DatasetError(
                "invalid_revision",
                path,
                "expected_revision must be a nonnegative integer",
            )
        _digest(row)
    return result


def _validate_bound_plan(artifacts, views, overlay):
    for artifact in artifacts.values():
        for dependency in artifact.manifest["dependencies"]:
            dataset_id, _ = parse_reference(dependency["ref"])
            other = artifacts.get(dataset_id)
            if (
                other is None
                or other.ref != dependency["ref"]
                or other.artifact_digest != dependency["artifact_digest"]
            ):
                raise DatasetError(
                    "dataset_dependency_mismatch", artifact.ref, dependency["ref"]
                )
    normalized = _normalize_owners(views)
    for owner, own in normalized.items():
        for alias, view in own.items():
            if view["dataset_id"] not in artifacts:
                raise DatasetError(
                    "dataset_unavailable", owner + "/" + alias, view["dataset_id"]
                )
            validate_bound_view(
                view, artifacts[view["dataset_id"]], path=owner + "/" + alias
            )
    operations = normalize_overlay_operations(overlay)
    for index, row in enumerate(operations):
        location = f"data_overlay/operations/{index}"
        if (
            row["dataset_id"] not in artifacts
            or row["table"] not in artifacts[row["dataset_id"]].tables
        ):
            raise DatasetError(
                "overlay_target_unavailable", location, "dataset/table is not selected"
            )
        table = artifacts[row["dataset_id"]].tables[row["table"]]
        if row["operation"] == "insert":
            validate_record(row["data"], table, path=location)
        elif row["operation"] == "update":
            patch_schema = {**table["schema"], "required": []}
            validate_field_value(row["data"], patch_schema, path=location)
        if (
            row["operation"] != "delete"
            and table["primary_key"] in row["data"]
            and row["data"][table["primary_key"]] != row["key"]
        ):
            raise DatasetError(
                "overlay_key_mismatch",
                location,
                "record primary key differs from operation key",
            )
    return normalized, operations


def resolve_data_plan(declarations, views, overlay, *, source_root):
    if type(declarations) is not list:
        raise DatasetError(
            "invalid_datasets", "world.datasets", "expected pinned dataset references"
        )
    selected = {}
    for declaration in declarations:
        exact(declaration, {"ref"}, path="world.datasets", required={"ref"})
        dataset_id, _revision = parse_reference(declaration["ref"])
        if dataset_id in selected:
            raise DatasetError(
                "duplicate_dataset",
                dataset_id,
                "World must select one revision per dataset",
            )
        selected[dataset_id] = declaration["ref"]
    configured = os.environ.get("LIFEWORLD_DATASET_SOURCE_ROOT")
    data_root = (
        Path(configured).resolve()
        if configured
        else Path(source_root).resolve() / "dataset" / "source"
    )
    artifacts, visiting = {}, set()
    bindings = dataset_bindings()

    def resolve(ref):
        dataset_id, revision = parse_reference(ref)
        if selected.get(dataset_id) != ref:
            raise DatasetError(
                "dataset_dependency_mismatch",
                ref,
                "dependency is not selected by this World",
            )
        if dataset_id in artifacts:
            return artifacts[dataset_id]
        if ref in visiting:
            raise DatasetError(
                "dataset_dependency_cycle",
                ref,
                "dataset release dependencies must be acyclic",
            )
        visiting.add(ref)
        source = data_root / dataset_id / revision
        if ref not in bindings and source.is_dir():
            try:
                manifest = validate_manifest(
                    json.loads((source / "dataset.json").read_text())
                )
            except (ValueError, OSError) as exc:
                if isinstance(exc, DatasetError):
                    raise
                raise DatasetError(
                    "invalid_dataset_source", str(source), str(exc)
                ) from exc
            if (manifest["dataset_id"], manifest["revision"]) != (dataset_id, revision):
                raise DatasetError("dataset_identity_mismatch", str(source), ref)
            dependency_artifacts = {}
            for dependency in manifest.get("dependencies", []):
                resolved = resolve(dependency["ref"])
                if resolved.artifact_digest != dependency["artifact_digest"]:
                    raise DatasetError(
                        "dataset_dependency_mismatch", ref, dependency["ref"]
                    )
                dependency_artifacts[dependency["ref"]] = resolved
            # Publication verifies source_digest even when it reuses an existing
            # release; editing a pinned source never silently keeps stale data.
            artifact = publish_dataset(
                source, dependency_artifacts=dependency_artifacts
            )
        else:
            artifact = resolve_dataset(ref)
            for dependency in artifact.manifest["dependencies"]:
                resolve(dependency["ref"])
        if artifact.ref != ref:
            raise DatasetError("dataset_identity_mismatch", str(source), ref)
        visiting.remove(ref)
        artifacts[dataset_id] = artifact
        return artifact

    for ref in selected.values():
        resolve(ref)
    normalized, operations = _validate_bound_plan(artifacts, views, overlay)
    plan = {
        "schema_id": "lifeworld.data-plan",
        "engine_version": ENGINE_VERSION,
        "datasets": [artifact.lock() for _, artifact in sorted(artifacts.items())],
        "views": normalized,
        "overlay": operations,
    }
    plan["content_digest"] = _digest(plan)
    return plan


def validate_data_plan(value):
    exact(
        value,
        {
            "schema_id",
            "engine_version",
            "datasets",
            "views",
            "overlay",
            "content_digest",
        },
        path="data_plan",
        required={
            "schema_id",
            "engine_version",
            "datasets",
            "views",
            "overlay",
            "content_digest",
        },
    )
    if (
        value["schema_id"] != "lifeworld.data-plan"
        or value["engine_version"] != ENGINE_VERSION
    ):
        raise DatasetError(
            "incompatible_data_plan", "data_plan", "expected current data plan"
        )
    validate_digest(value["content_digest"], "data_plan/content_digest")
    if (
        _digest({key: item for key, item in value.items() if key != "content_digest"})
        != value["content_digest"]
    ):
        raise DatasetError(
            "data_plan_digest_mismatch", "data_plan", "plan differs from its lock"
        )
    if type(value["datasets"]) is not list:
        raise DatasetError("invalid_data_plan", "data_plan", "datasets must be a list")
    artifacts = {}
    for lock in value["datasets"]:
        exact(
            lock,
            {"ref", "source_digest", "artifact_digest"},
            path="data_plan/datasets",
            required={"ref", "source_digest", "artifact_digest"},
        )
        validate_digest(lock["source_digest"], "data_plan/source_digest")
        artifact = resolve_dataset(lock["ref"], expected_digest=lock["artifact_digest"])
        if artifact.lock() != lock or artifact.dataset_id in artifacts:
            raise DatasetError(
                "dataset_lock_mismatch",
                lock["ref"],
                "dataset selection is not canonical",
            )
        artifacts[artifact.dataset_id] = artifact
    _validate_bound_plan(artifacts, value["views"], value["overlay"])
    return deepcopy(value)
