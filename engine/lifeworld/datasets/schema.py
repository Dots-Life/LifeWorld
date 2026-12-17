"""Closed dataset contracts; intentionally a documented JSON Schema subset.

Tables use a nonempty string primary key and top-level scalar index/FK fields.
Record schemas extend the authoring subset only with ISO date/date-time formats.
Unknown keywords are errors, never silently accepted validation promises.
"""

from __future__ import annotations

from copy import deepcopy
from datetime import date, datetime
import math
import re

from lifeworld.authoring.schema import (
    AuthoringError,
    types,
    validate_schema,
    validate_value,
)
from lifeworld.core.events import ENGINE_VERSION

REFERENCE = re.compile(
    r"^dataset://([a-z0-9][a-z0-9._-]*)@([a-zA-Z0-9][a-zA-Z0-9._-]*)$"
)
NAME = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
DIGEST = re.compile(r"^[0-9a-f]{64}$")
AUTHORITY_KINDS = frozenset(
    {
        "asset",
        "employment",
        "identity",
        "information_source",
        "institution",
        "inventory",
        "market",
        "network_layer",
        "network_node",
        "offer",
        "organization",
        "place",
        "product",
        "resource",
        "sku",
        "worker",
        "app",
        "payment_account",
        "document",
    }
)
TABLE_FIELDS = {
    "source",
    "primary_key",
    "schema",
    "partition_by",
    "indexes",
    "unique",
    "foreign_keys",
    "authority_refs",
    "constraints",
    "asset_refs",
    "description",
}
COMPARISONS = {"eq", "ne", "lt", "le", "gt", "ge"}


class DatasetError(ValueError):
    def __init__(self, code: str, path: str, message: str):
        self.code, self.path, self.message = code, path, message
        super().__init__(f"{code} at {path}: {message}")

    def as_dict(self):
        return {"code": self.code, "path": self.path, "message": self.message}


def exact(value, allowed, *, path, required=()):
    if type(value) is not dict:
        raise DatasetError("invalid_object", path, "expected an object")
    if set(value) - set(allowed):
        raise DatasetError(
            "unknown_field", path, str(sorted(set(value) - set(allowed)))
        )
    if set(required) - set(value):
        raise DatasetError(
            "missing_field", path, str(sorted(set(required) - set(value)))
        )


def parse_reference(value):
    match = REFERENCE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise DatasetError("invalid_reference", "ref", "expected dataset://id@revision")
    return match.groups()


def validate_digest(value, path):
    if not isinstance(value, str) or not DIGEST.fullmatch(value):
        raise DatasetError("invalid_digest", path, "expected a SHA-256 hex digest")


def _without_formats(schema, path):
    if type(schema) is not dict:
        raise DatasetError("invalid_schema", path, "expected an object")
    result = deepcopy(schema)
    if "format" in result:
        fmt = result.pop("format")
        if (
            type(fmt) is not str
            or fmt not in {"date", "date-time"}
            or "string" not in types(schema)
            or types(schema) - {"string", "null"}
        ):
            raise DatasetError(
                "unsupported_format", path, "date/date-time require string fields"
            )
    properties = schema.get("properties", {})
    if type(properties) is not dict:
        raise DatasetError("invalid_schema", path, "properties must be an object")
    for key, child in properties.items():
        result["properties"][key] = _without_formats(child, f"{path}/properties/{key}")
    for key in ("items", "additionalProperties"):
        if type(schema.get(key)) is dict:
            result[key] = _without_formats(schema[key], path + "/" + key)
    return result


def validate_record_schema(schema, *, path="schema"):
    try:
        validate_schema(_without_formats(schema, path), path=path)
    except AuthoringError as exc:
        raise DatasetError(exc.code, exc.path, exc.message) from exc


def _formats(value, schema, path):
    if value is None:
        return
    fmt = schema.get("format")
    if fmt:
        try:
            if fmt == "date":
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
                    raise ValueError("expected YYYY-MM-DD")
                date.fromisoformat(value)
            else:
                if not re.fullmatch(
                    r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})",
                    value,
                ):
                    raise ValueError("expected a timestamp with timezone")
                datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, TypeError) as exc:
            raise DatasetError(
                "invalid_format", path, f"invalid {fmt}: {value!r}"
            ) from exc
    if isinstance(value, dict):
        for key, item in value.items():
            child = schema.get("properties", {}).get(
                key, schema.get("additionalProperties")
            )
            if isinstance(child, dict):
                _formats(item, child, path + "/" + key)
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _formats(item, schema["items"], f"{path}/{index}")


def pointer(value, path, *, label="record"):
    current = value
    for part in path[1:].split("/"):
        part = part.replace("~1", "/").replace("~0", "~")
        try:
            if isinstance(current, list):
                current = current[int(part)]
            else:
                current = current[part]
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise DatasetError("missing_reference_field", label, path) from exc
    return current


def _pointer_schema(schema, pointer_path, path):
    if (
        not isinstance(pointer_path, str)
        or not pointer_path.startswith("/")
        or pointer_path == "/"
    ):
        raise DatasetError("invalid_pointer", path, "expected a non-root JSON Pointer")
    current = schema
    for part in pointer_path[1:].split("/"):
        if re.search(r"~(?![01])", part):
            raise DatasetError("invalid_pointer", path, pointer_path)
        part = part.replace("~1", "/").replace("~0", "~")
        if "object" in types(current) and part in current.get("properties", {}):
            current = current["properties"][part]
        elif "array" in types(current) and part.isdigit():
            current = current["items"]
        else:
            raise DatasetError("undeclared_reference_field", path, pointer_path)
    return current


def _fields(value, schema, path, *, nonempty=True):
    if (
        type(value) is not list
        or (nonempty and not value)
        or any(type(f) is not str for f in value)
        or len(value) != len(set(value))
    ):
        raise DatasetError("invalid_fields", path, "expected distinct field names")
    for field in value:
        if not NAME.fullmatch(field):
            raise DatasetError("invalid_index_field", path, field)
        if field not in schema.get("properties", {}):
            raise DatasetError("undeclared_field", path, field)
        if not types(schema["properties"][field]) <= {
            "string",
            "integer",
            "number",
            "boolean",
            "null",
        }:
            raise DatasetError("non_scalar_field", path, field)
        if len(types(schema["properties"][field]) - {"null"}) != 1:
            raise DatasetError(
                "ambiguous_index_type",
                path,
                field + " requires one non-null scalar type",
            )
    return value


def validate_table(table, *, path="table", source=True):
    required = {"primary_key", "schema"} | ({"source"} if source else set())
    allowed = (
        TABLE_FIELDS
        if source
        else TABLE_FIELDS | {"sqlite_table", "key_column", "data_column", "row_count"}
    )
    exact(table, allowed, path=path, required=required)
    schema = table["schema"]
    validate_record_schema(schema, path=path + "/schema")
    if types(schema) != {"object"}:
        raise DatasetError("invalid_table_schema", path, "table rows must be objects")
    key = table["primary_key"]
    _fields([key], schema, path + "/primary_key")
    if key not in schema.get("required", ()) or types(schema["properties"][key]) != {
        "string"
    }:
        raise DatasetError(
            "invalid_primary_key", path, "primary key must be a required string"
        )
    _fields(
        table.get("partition_by", []), schema, path + "/partition_by", nonempty=False
    )
    for kind in ("indexes", "unique"):
        entries = table.get(kind, [])
        if type(entries) is not list:
            raise DatasetError("invalid_indexes", path + "/" + kind, "expected a list")
        for index, fields in enumerate(entries):
            _fields(fields, schema, f"{path}/{kind}/{index}")
    for kind in ("authority_refs", "asset_refs"):
        entries = table.get(kind, [])
        if type(entries) is not list:
            raise DatasetError(
                "invalid_references", path + "/" + kind, "expected a list"
            )
        for index, reference in enumerate(entries):
            location = f"{path}/{kind}/{index}"
            allowed = {"path", "cardinality"} | (
                {"target_kind"} if kind == "authority_refs" else set()
            )
            exact(reference, allowed, path=location, required=allowed)
            field_schema = _pointer_schema(schema, reference["path"], location)
            if reference["cardinality"] == "many":
                if "array" not in types(field_schema) or types(field_schema) - {
                    "array",
                    "null",
                }:
                    raise DatasetError(
                        "invalid_reference_schema", location, "many requires array"
                    )
                field_schema = field_schema["items"]
            elif reference["cardinality"] != "one":
                raise DatasetError(
                    "invalid_cardinality", location, "expected one or many"
                )
            if "string" not in types(field_schema) or types(field_schema) - {
                "string",
                "null",
            }:
                raise DatasetError(
                    "invalid_reference_schema",
                    location,
                    "reference values must be strings or null",
                )
            if kind == "authority_refs" and (
                type(reference["target_kind"]) is not str
                or reference["target_kind"] not in AUTHORITY_KINDS
            ):
                raise DatasetError(
                    "unknown_authority", location, str(reference["target_kind"])
                )
    foreign_keys = table.get("foreign_keys", [])
    if type(foreign_keys) is not list:
        raise DatasetError("invalid_foreign_keys", path, "expected a list")
    for index, fk in enumerate(foreign_keys):
        location = f"{path}/foreign_keys/{index}"
        exact(
            fk,
            {"fields", "table", "target_fields", "dataset_ref"},
            path=location,
            required={"fields", "table", "target_fields"},
        )
        _fields(fk["fields"], schema, location)
        if not isinstance(fk["table"], str) or not NAME.fullmatch(fk["table"]):
            raise DatasetError("invalid_table", location, str(fk["table"]))
        targets = fk["target_fields"]
        if (
            type(targets) is not list
            or any(type(x) is not str for x in targets)
            or len(targets) != len(fk["fields"])
        ):
            raise DatasetError(
                "invalid_foreign_key", location, "source/target field counts must match"
            )
        if "dataset_ref" in fk:
            parse_reference(fk["dataset_ref"])
    constraints = table.get("constraints", [])
    if type(constraints) is not list:
        raise DatasetError("invalid_constraints", path, "expected a list")
    for index, check in enumerate(constraints):
        location = f"{path}/constraints/{index}"
        exact(
            check,
            {"left", "op", "right_field", "right_value"},
            path=location,
            required={"left", "op"},
        )
        _fields([check["left"]], schema, location)
        if (
            type(check["op"]) is not str
            or check["op"] not in COMPARISONS
            or ("right_field" in check) == ("right_value" in check)
        ):
            raise DatasetError(
                "invalid_constraint",
                location,
                "one comparison and one right operand required",
            )
        if "right_field" in check:
            _fields([check["right_field"]], schema, location)
        elif type(check["right_value"]) not in {str, int, float, bool, type(None)} or (
            type(check["right_value"]) is float
            and not math.isfinite(check["right_value"])
        ):
            raise DatasetError(
                "invalid_constraint",
                location,
                "right_value must be a finite JSON scalar",
            )


def validate_field_value(value, schema, *, path="value"):
    """Validate a declared value, including the dataset date/time extensions."""
    try:
        validate_value(value, _without_formats(schema, path), path=path)
    except AuthoringError as exc:
        raise DatasetError(exc.code, exc.path, exc.message) from exc
    _formats(value, schema, path)


def validate_record(row, table, *, path="record"):
    validate_field_value(row, table["schema"], path=path)
    if not row[table["primary_key"]].strip():
        raise DatasetError("invalid_primary_key", path, "primary key cannot be empty")
    for check in table.get("constraints", []):
        left = row.get(check["left"])
        right = (
            row.get(check["right_field"])
            if "right_field" in check
            else check["right_value"]
        )
        # As with SQL CHECK, optional/null operands do not create a value.
        if left is None or right is None:
            continue
        left_schema = table["schema"]["properties"][check["left"]]
        right_schema = table["schema"]["properties"].get(
            check.get("right_field"), left_schema
        )
        left = _comparison_value(left, left_schema, path)
        right = _comparison_value(right, right_schema, path)
        try:
            valid = {
                "eq": lambda: left == right,
                "ne": lambda: left != right,
                "lt": lambda: left < right,
                "le": lambda: left <= right,
                "gt": lambda: left > right,
                "ge": lambda: left >= right,
            }[check["op"]]()
        except TypeError as exc:
            raise DatasetError("constraint_type_mismatch", path, str(check)) from exc
        if not valid:
            raise DatasetError("business_constraint", path, str(check))
    for kind in ("authority_refs", "asset_refs"):
        for reference in table.get(kind, []):
            value = pointer(row, reference["path"], label=path)
            values = [value] if reference["cardinality"] == "one" else (value or [])
            values = [item for item in values if item is not None]
            if any(not item.strip() for item in values) or len(values) != len(
                set(values)
            ):
                raise DatasetError(
                    "invalid_reference",
                    path + reference["path"],
                    "references must be nonempty and distinct",
                )


def validate_manifest(value):
    exact(
        value,
        {
            "schema_id",
            "engine_version",
            "dataset_id",
            "revision",
            "description",
            "tables",
            "assets",
            "dependencies",
        },
        path="dataset",
        required={"schema_id", "engine_version", "dataset_id", "revision", "tables"},
    )
    if (
        value["schema_id"] != "lifeworld.dataset"
        or value["engine_version"] != ENGINE_VERSION
    ):
        raise DatasetError(
            "incompatible_dataset",
            "dataset",
            f"requires lifeworld.dataset and {ENGINE_VERSION}",
        )
    if type(value["dataset_id"]) is not str or type(value["revision"]) is not str:
        raise DatasetError(
            "invalid_identity", "dataset", "dataset_id and revision must be strings"
        )
    parse_reference(f"dataset://{value['dataset_id']}@{value['revision']}")
    if type(value["tables"]) is not dict or not value["tables"]:
        raise DatasetError(
            "invalid_tables", "tables", "expected nonempty table mapping"
        )
    for name, table in value["tables"].items():
        if not isinstance(name, str) or not NAME.fullmatch(name):
            raise DatasetError("invalid_table_name", "tables", str(name))
        validate_table(table, path="tables/" + name)
    assets = value.get("assets", {})
    if type(assets) is not dict:
        raise DatasetError("invalid_assets", "assets", "expected an asset mapping")
    for name, asset in assets.items():
        if not isinstance(name, str) or not name.strip():
            raise DatasetError("invalid_asset_id", "assets", str(name))
        exact(
            asset,
            {"path", "sha256", "media_type"},
            path="assets/" + name,
            required={"path", "sha256", "media_type"},
        )
        validate_digest(asset["sha256"], "assets/" + name)
        if type(asset["media_type"]) is not str or not asset["media_type"].strip():
            raise DatasetError(
                "invalid_media_type", "assets/" + name, "media_type is required"
            )
    dependencies = value.get("dependencies", [])
    if type(dependencies) is not list:
        raise DatasetError("invalid_dependencies", "dependencies", "expected a list")
    seen = set()
    for dep in dependencies:
        exact(
            dep,
            {"ref", "artifact_digest"},
            path="dependencies",
            required={"ref", "artifact_digest"},
        )
        parse_reference(dep["ref"])
        validate_digest(dep["artifact_digest"], "dependencies")
        if dep["ref"] in seen:
            raise DatasetError("duplicate_dependency", "dependencies", dep["ref"])
        seen.add(dep["ref"])
    return deepcopy(value)


def sqlite_expression(field, data_column="data"):
    """Identical expression text for published indexes and runtime queries."""
    if (
        not isinstance(field, str)
        or not NAME.fullmatch(field)
        or not NAME.fullmatch(data_column)
    ):
        raise DatasetError("invalid_sql_field", "field", str(field))
    return f"json_extract({data_column}, '$.{field}')"


def _comparison_value(value, schema, path):
    if schema.get("format"):
        _formats(value, schema, path)
        if schema["format"] == "date-time":
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        return date.fromisoformat(value)
    return value
