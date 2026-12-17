"""Typed, non-executable value bindings for Apps and organization processes."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from .schema import (
    AuthoringError,
    array_schema,
    compatible,
    object_schema,
    schema_at,
    types,
    validate_value,
    value_type,
)

OPERATORS = frozenset({"$ref", "$literal", "$concat", "$coalesce", "$map"})


def _operator(value: dict, path: str) -> str | None:
    operators = set(value) & OPERATORS
    if any(type(key) is not str for key in value):
        raise AuthoringError("invalid_object", path, "JSON keys must be strings")
    unknown = {key for key in value if key.startswith("$")} - OPERATORS
    if unknown or (operators and (len(value) != 1 or len(operators) != 1)):
        raise AuthoringError(
            "invalid_expression", path, "one supported operator per expression required"
        )
    return next(iter(operators)) if operators else None


def literal_schema(value: Any) -> dict:
    kind = value_type(value)
    if kind == "object":
        return object_schema(
            {k: literal_schema(v) for k, v in value.items()}, value.keys()
        )
    if kind == "array":
        if not value:
            return array_schema({"type": "null"}, maximum=0)
        item_schemas = [literal_schema(v) for v in value]
        if all(x == item_schemas[0] for x in item_schemas):
            item = item_schemas[0]
        else:
            item = {"type": sorted({value_type(v) for v in value})}
            if "array" in types(item):
                raise AuthoringError(
                    "heterogeneous_array", "$", "declare homogeneous array bindings"
                )
        return array_schema(item)
    if kind == "invalid":
        raise AuthoringError("invalid_literal", "$", "expected JSON value")
    return {"type": kind, "enum": [value]}


def infer(value: Any, context: dict, *, path: str = "$", depth: int = 0) -> dict:
    if depth > 32:
        raise AuthoringError(
            "expression_too_deep", path, "maximum expression depth is 32"
        )
    if type(value) is dict:
        op = _operator(value, path)
        if op == "$literal":
            return literal_schema(value[op])
        if op == "$ref":
            reference = value[op]
            if (
                type(reference) is not str
                or not reference
                or any(not p for p in reference.split("."))
            ):
                raise AuthoringError(
                    "invalid_reference", path, "expected a dotted value reference"
                )
            return schema_at(object_schema(context), reference.split("."), path=path)
        if op == "$map":
            row = value[op]
            if type(row) is not dict or set(row) != {"items", "as", "value"}:
                raise AuthoringError(
                    "invalid_map", path, "map requires items, as and value"
                )
            alias = row["as"]
            if type(alias) is not str or not alias.isidentifier() or alias in context:
                raise AuthoringError(
                    "invalid_map", path, "map alias must be a fresh identifier"
                )
            source = infer(row["items"], context, path=path, depth=depth + 1)
            if types(source) != {"array"}:
                raise AuthoringError(
                    "invalid_map", path, "map requires a non-null array"
                )
            item = infer(
                row["value"],
                {**context, alias: source["items"]},
                path=path,
                depth=depth + 1,
            )
            return array_schema(item, maximum=source.get("maxItems", 10000))
        if op in {"$concat", "$coalesce"}:
            rows = value[op]
            if type(rows) is not list or not 1 <= len(rows) <= 32:
                raise AuthoringError(
                    "invalid_expression", path, "expected 1..32 operands"
                )
            schemas = [
                infer(row, context, path=f"{path}/{op}/{i}", depth=depth + 1)
                for i, row in enumerate(rows)
            ]
            if op == "$concat":
                if any(types(row) != {"string"} for row in schemas):
                    raise AuthoringError(
                        "type_mismatch", path, "concat requires strings"
                    )
                return {"type": "string"}
            kinds = set().union(*(types(row) - {"null"} for row in schemas))
            if "null" in types(schemas[-1]):
                kinds.add("null")
            first = next(
                (row for row in schemas if types(row) - {"null"}), {"type": "null"}
            )
            result = {
                k: deepcopy(v) for k, v in first.items() if k not in {"enum", "type"}
            }
            result["type"] = sorted(kinds) or ["null"]
            return result
        return object_schema(
            {
                k: infer(v, context, path=f"{path}/{k}", depth=depth + 1)
                for k, v in value.items()
            },
            value.keys(),
        )
    if type(value) is list:
        if not value:
            return array_schema({"type": "null"}, maximum=0)
        rows = [
            infer(v, context, path=f"{path}/{i}", depth=depth + 1)
            for i, v in enumerate(value)
        ]
        item = deepcopy(rows[0])
        item.pop("enum", None)
        if any(not compatible(row, item) for row in rows):
            raise AuthoringError(
                "heterogeneous_array",
                path,
                "array binding elements must have compatible types",
            )
        return array_schema(item)
    return literal_schema(value)


def check_binding(value: Any, target: dict, context: dict, *, path: str) -> None:
    if type(value) is dict:
        op = _operator(value, path)
        if op == "$literal":
            validate_value(value[op], target, path=path)
            return
        if op == "$coalesce":
            infer(value, context, path=path)
            # Every reachable non-null branch must satisfy the target.
            for branch in value[op]:
                source = infer(branch, context, path=path)
                remaining = types(source) - {"null"}
                if remaining:
                    source["type"] = sorted(remaining)
                    if "enum" in source:
                        source["enum"] = [x for x in source["enum"] if x is not None]
                    if not compatible(source, target):
                        raise AuthoringError(
                            "binding_type_mismatch",
                            path,
                            "coalesce branch is incompatible",
                        )
            if "null" in types(
                infer(value[op][-1], context, path=path)
            ) and "null" not in types(target):
                raise AuthoringError(
                    "binding_type_mismatch",
                    path,
                    "nullable coalesce requires a non-null default",
                )
            return
    if not _contains_expression(value):
        validate_value(value, target, path=path)
        return
    if (
        type(value) is dict
        and _operator(value, path) is None
        and "object" in types(target)
    ):
        props = target.get("properties", {})
        missing = set(target.get("required", [])) - set(value)
        if missing:
            raise AuthoringError("missing_fields", path, str(sorted(missing)))
        for key, item in value.items():
            field = props.get(key, target.get("additionalProperties", False))
            if field is False:
                raise AuthoringError(
                    "unknown_fields", path + "/" + key, "field is not declared"
                )
            if type(field) is dict:
                check_binding(item, field, context, path=path + "/" + key)
            else:
                infer(item, context, path=path + "/" + key)
        return
    if type(value) is list and "array" in types(target):
        if (
            not target.get("minItems", 0)
            <= len(value)
            <= target.get("maxItems", 1000000)
        ):
            raise AuthoringError(
                "invalid_length", path, "array outside declared bounds"
            )
        for index, item in enumerate(value):
            check_binding(item, target["items"], context, path=f"{path}/{index}")
        return
    inferred = infer(value, context, path=path)
    if not compatible(inferred, target):
        raise AuthoringError(
            "binding_type_mismatch",
            path,
            f"source {sorted(types(inferred))} does not satisfy {target}",
        )


def _contains_expression(value: Any) -> bool:
    if type(value) is dict:
        return any(type(k) is str and k.startswith("$") for k in value) or any(
            _contains_expression(v) for v in value.values()
        )
    return type(value) is list and any(_contains_expression(v) for v in value)


def resolve(value: Any, context: dict, *, path: str = "$", depth: int = 0) -> Any:
    if depth > 32:
        raise AuthoringError(
            "expression_too_deep", path, "maximum expression depth is 32"
        )
    if type(value) is dict:
        op = _operator(value, path)
        if op == "$literal":
            return deepcopy(value[op])
        if op == "$ref":
            current = context
            for part in value[op].split("."):
                if type(current) is dict and part in current:
                    current = current[part]
                elif (
                    type(current) is list
                    and part.isdigit()
                    and int(part) < len(current)
                ):
                    current = current[int(part)]
                else:
                    raise AuthoringError("binding_value_unavailable", path, value[op])
            return deepcopy(current)
        if op == "$map":
            spec = value[op]
            rows = resolve(spec["items"], context, path=path, depth=depth + 1)
            if type(rows) is not list or len(rows) > 10000:
                raise AuthoringError(
                    "invalid_map",
                    path,
                    "map requires an array of at most 10000 elements",
                )
            return [
                resolve(
                    spec["value"],
                    {**context, spec["as"]: row},
                    path=path,
                    depth=depth + 1,
                )
                for row in rows
            ]
        if op == "$concat":
            operands = [
                resolve(v, context, path=path, depth=depth + 1) for v in value[op]
            ]
            if any(type(v) is not str for v in operands):
                raise AuthoringError("type_mismatch", path, "concat requires strings")
            return "".join(operands)
        if op == "$coalesce":
            for row in value[op]:
                try:
                    result = resolve(row, context, path=path, depth=depth + 1)
                except AuthoringError as exc:
                    if exc.code != "binding_value_unavailable":
                        raise
                    continue
                if result is not None:
                    return result
            return None
        return {
            k: resolve(v, context, path=f"{path}/{k}", depth=depth + 1)
            for k, v in value.items()
        }
    if type(value) is list:
        return [
            resolve(v, context, path=f"{path}/{i}", depth=depth + 1)
            for i, v in enumerate(value)
        ]
    return deepcopy(value)
