"""Closed JSON value contracts shared by author compilation and execution.

This deliberately small, dependency-free subset is descriptive data. It does
not import a package, evaluate code, or resolve remote JSON schema references.
"""

from __future__ import annotations

import json
import math
from copy import deepcopy
from typing import Any


class AuthoringError(ValueError):
    def __init__(self, code: str, path: str, message: str):
        self.code, self.path, self.message = code, path, message
        super().__init__(f"{code} at {path}: {message}")

    def as_dict(self) -> dict[str, str]:
        return {"code": self.code, "path": self.path, "message": self.message}


TYPES = frozenset({"null", "boolean", "integer", "number", "string", "object", "array"})
KEYS = frozenset(
    {
        "type",
        "properties",
        "required",
        "additionalProperties",
        "items",
        "enum",
        "minimum",
        "maximum",
        "minLength",
        "maxLength",
        "minItems",
        "maxItems",
        "description",
        "unit",
        "reference_kind",
        # Declared time meaning of a string field. "world_origin" says the
        # value is the instant the World clock's seconds count from, so the
        # Task compiler can bind and check it instead of trusting authors to
        # keep a second copy of the clock in sync.
        "clock_basis",
    }
)
CLOCK_BASES = frozenset({"world_origin"})


def types(schema: dict[str, Any]) -> set[str]:
    value = schema.get("type")
    return {value} if isinstance(value, str) else set(value or [])


def object_schema(
    properties: dict[str, Any], required=(), *, extra=False
) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": deepcopy(properties),
        "required": list(required),
        "additionalProperties": deepcopy(extra),
    }


def array_schema(items: dict[str, Any], *, maximum: int = 10000) -> dict[str, Any]:
    return {"type": "array", "items": deepcopy(items), "maxItems": maximum}


def nullable(schema: dict[str, Any]) -> dict[str, Any]:
    result = deepcopy(schema)
    result["type"] = sorted(types(schema) | {"null"})
    return result


def validate_schema(schema: Any, *, path: str = "$", depth: int = 0) -> None:
    if depth > 32 or type(schema) is not dict:
        raise AuthoringError("invalid_schema", path, "expected a bounded schema object")
    unknown = set(schema) - KEYS
    if unknown:
        raise AuthoringError("unknown_schema_field", path, str(sorted(unknown)))
    kind = schema.get("type")
    if not (
        isinstance(kind, str)
        or (type(kind) is list and kind and all(type(x) is str for x in kind))
    ):
        raise AuthoringError("invalid_schema", path, "explicit JSON type required")
    accepted = types(schema)
    if (
        not accepted
        or not accepted <= TYPES
        or (type(kind) is list and len(kind) != len(accepted))
    ):
        raise AuthoringError(
            "invalid_schema", path, "unsupported or duplicate JSON type"
        )
    for key in ("description", "unit", "reference_kind"):
        if key in schema and (type(schema[key]) is not str or not schema[key].strip()):
            raise AuthoringError(
                "invalid_schema", path + "/" + key, "expected non-empty text"
            )
    if "clock_basis" in schema and (
        schema["clock_basis"] not in CLOCK_BASES or types(schema) != {"string"}
    ):
        raise AuthoringError(
            "invalid_schema",
            path + "/clock_basis",
            "clock_basis must be world_origin on a string field",
        )
    for low, high, owner in (
        ("minimum", "maximum", {"integer", "number"}),
        ("minLength", "maxLength", {"string"}),
        ("minItems", "maxItems", {"array"}),
    ):
        for key in (low, high):
            if key not in schema:
                continue
            value = schema[key]
            valid = type(value) in (int, float) and math.isfinite(value)
            if key not in {"minimum", "maximum"}:
                valid = type(value) is int and value >= 0
            if not valid or not accepted & owner:
                raise AuthoringError(
                    "invalid_schema", path + "/" + key, "invalid bound"
                )
        if low in schema and high in schema and schema[low] > schema[high]:
            raise AuthoringError("invalid_schema", path, "minimum exceeds maximum")
    if accepted & {"object"}:
        props = schema.get("properties", {})
        required = schema.get("required", [])
        if type(props) is not dict or any(type(k) is not str or not k for k in props):
            raise AuthoringError("invalid_schema", path, "invalid properties")
        if (
            type(required) is not list
            or any(type(x) is not str for x in required)
            or len(set(required)) != len(required)
            or not set(required) <= set(props)
        ):
            raise AuthoringError("invalid_schema", path, "invalid required fields")
        for key, item in props.items():
            validate_schema(item, path=path + "/properties/" + key, depth=depth + 1)
        extra = schema.get("additionalProperties", False)
        if type(extra) is dict:
            validate_schema(extra, path=path + "/additionalProperties", depth=depth + 1)
        elif type(extra) is not bool:
            raise AuthoringError("invalid_schema", path, "invalid additionalProperties")
    elif set(schema) & {"properties", "required", "additionalProperties"}:
        raise AuthoringError("invalid_schema", path, "object keywords on a non-object")
    if "array" in accepted:
        if "items" not in schema:
            raise AuthoringError("invalid_schema", path, "array requires typed items")
        validate_schema(schema["items"], path=path + "/items", depth=depth + 1)
    elif "items" in schema:
        raise AuthoringError("invalid_schema", path, "items on a non-array")
    if "enum" in schema:
        values = schema["enum"]
        if type(values) is not list or not values:
            raise AuthoringError("invalid_schema", path, "non-empty enum required")
        copy = {k: v for k, v in schema.items() if k != "enum"}
        for index, value in enumerate(values):
            validate_value(value, copy, path=f"{path}/enum/{index}")
        if len({json.dumps(x, sort_keys=True) for x in values}) != len(values):
            raise AuthoringError("invalid_schema", path, "duplicate enum values")


def value_type(value: Any) -> str:
    return {
        type(None): "null",
        bool: "boolean",
        int: "integer",
        float: "number",
        str: "string",
        list: "array",
        dict: "object",
    }.get(type(value), "invalid")


def validate_value(
    value: Any, schema: dict[str, Any], *, path: str = "$", depth: int = 0
) -> None:
    if depth > 64:
        raise AuthoringError("value_too_deep", path, "JSON nesting exceeds 64")
    kind = value_type(value)
    accepted = types(schema)
    if kind not in accepted and not (kind == "integer" and "number" in accepted):
        raise AuthoringError(
            "type_mismatch", path, f"expected {sorted(accepted)}, got {kind}"
        )
    if kind in {"integer", "number"}:
        if not math.isfinite(value):
            raise AuthoringError("invalid_number", path, "finite number required")
        if "minimum" in schema and value < schema["minimum"]:
            raise AuthoringError(
                "out_of_range", path, f"minimum is {schema['minimum']}"
            )
        if "maximum" in schema and value > schema["maximum"]:
            raise AuthoringError(
                "out_of_range", path, f"maximum is {schema['maximum']}"
            )
    if "enum" in schema and not any(
        type(value) is type(x) and value == x for x in schema["enum"]
    ):
        raise AuthoringError("invalid_enum", path, f"expected one of {schema['enum']}")
    if kind in {"string", "array"}:
        low, high = (
            ("minLength", "maxLength") if kind == "string" else ("minItems", "maxItems")
        )
        if len(value) < schema.get(low, 0) or len(value) > schema.get(high, 1000000):
            raise AuthoringError(
                "invalid_length", path, "value outside declared length bounds"
            )
    if kind == "array":
        for index, item in enumerate(value):
            validate_value(
                item, schema["items"], path=f"{path}/{index}", depth=depth + 1
            )
    if kind == "object":
        if any(type(key) is not str for key in value):
            raise AuthoringError("invalid_object", path, "JSON keys must be strings")
        props = schema.get("properties", {})
        missing = set(schema.get("required", [])) - set(value)
        if missing:
            raise AuthoringError("missing_fields", path, str(sorted(missing)))
        extra = schema.get("additionalProperties", False)
        unknown = set(value) - set(props)
        if unknown and extra is False:
            raise AuthoringError("unknown_fields", path, str(sorted(unknown)))
        for key, item in value.items():
            item_schema = props.get(key, extra)
            if type(item_schema) is dict:
                validate_value(item, item_schema, path=f"{path}/{key}", depth=depth + 1)
            elif item_schema is True:
                # Open JSON metadata is data, never an executable binding source.
                try:
                    json.dumps(item, allow_nan=False)
                except (TypeError, ValueError, RecursionError) as exc:
                    raise AuthoringError(
                        "invalid_json", f"{path}/{key}", str(exc)
                    ) from exc


def schema_at(schema: dict[str, Any], parts: list[str], *, path: str) -> dict[str, Any]:
    current = schema
    for part in parts:
        if "object" in types(current):
            candidate = current.get("properties", {}).get(part)
            if candidate is None:
                candidate = current.get("additionalProperties")
            if type(candidate) is not dict:
                raise AuthoringError(
                    "unknown_reference_path", path, f"field {part!r} is not declared"
                )
            current = candidate
        elif "array" in types(current) and part.isdigit():
            current = current["items"]
        else:
            raise AuthoringError(
                "unknown_reference_path", path, f"cannot select {part!r}"
            )
    return deepcopy(current)


def compatible(source: dict[str, Any], target: dict[str, Any]) -> bool:
    source_types, target_types = types(source), types(target)
    if "number" in target_types:
        target_types.add("integer")
    if not source_types <= target_types:
        return False
    if "enum" in target and (
        "enum" not in source or any(x not in target["enum"] for x in source["enum"])
    ):
        return False
    if "object" in source_types:
        sprops, tprops = source.get("properties", {}), target.get("properties", {})
        if not set(target.get("required", [])) <= set(source.get("required", [])):
            return False
        if target.get("additionalProperties", False) is False and not set(
            sprops
        ) <= set(tprops):
            return False
        if any(not compatible(sprops[k], tprops[k]) for k in set(sprops) & set(tprops)):
            return False
    if "array" in source_types and not compatible(source["items"], target["items"]):
        return False
    return True
