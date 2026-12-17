"""Task-owned scoring over registered World truths and captured persona files."""

from __future__ import annotations

from copy import deepcopy
import math
import re
from typing import Any

from .artifact_schema import validate_artifacts, validate_artifact_selector

from ..apps.package_schema import AppPackageError


EVALUATION_SCHEMA_ID = "lifeworld.verifier-evaluation"
EVALUATION_ERROR_CATEGORIES = frozenset(
    {
        "cross_field_constraint",
        "duplicate_identifier",
        "incompatible_schema",
        "invalid_type",
        "invalid_value",
        "missing_field",
        "unknown_field",
        "unknown_reference",
    }
)
TRIAL_STATUSES = frozenset(
    {
        "SCORED",
        "AGENT_FAILED",
        "WORLD_ENGINE_FAULTED",
        "EVALUATOR_FAULTED",
        "MODEL_SERVICE_FAULTED",
        "EVIDENCE_FAULTED",
    }
)
EXPRESSION_OPERATORS = frozenset(
    {
        "eq",
        "ne",
        "gt",
        "gte",
        "lt",
        "lte",
        "and",
        "or",
        "not",
        "is_empty",
        "contains",
        "starts_with",
        "ends_with",
        "add",
        "subtract",
        "multiply",
        "max",
        "min",
    }
)
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_.-]{0,127}")
_EVALUATION_ERROR_TYPE: type[ValueError] = AppPackageError


def _error(category: str, message: str) -> ValueError:
    if category not in EVALUATION_ERROR_CATEGORIES:
        raise RuntimeError(f"unknown evaluation error category: {category!r}")
    error = _EVALUATION_ERROR_TYPE(f"invalid verifier evaluation: {message}")
    setattr(error, "evaluation_error_category", category)
    return error


def evaluation_error_category(error: BaseException) -> str:
    category = getattr(error, "evaluation_error_category", None)
    if category not in EVALUATION_ERROR_CATEGORIES:
        raise ValueError("error is not an owned verifier evaluation contract error")
    return str(category)


def _object(value: Any, label: str) -> dict[str, Any]:
    if type(value) is not dict:
        raise _error("invalid_type", f"{label} must be an exact object")
    return value


def _list(value: Any, label: str) -> list[Any]:
    if type(value) is not list:
        raise _error("invalid_type", f"{label} must be an exact list")
    return value


def _exact(value: dict[str, Any], fields: set[str], label: str) -> None:
    unknown = sorted(set(value) - fields)
    missing = sorted(fields - set(value))
    if unknown:
        raise _error("unknown_field", f"unknown {label} fields: {unknown}")
    if missing:
        raise _error("missing_field", f"missing {label} fields: {missing}")


def _exact_optional(
    value: dict[str, Any], required: set[str], optional: set[str], label: str
) -> None:
    unknown = sorted(set(value) - required - optional)
    missing = sorted(required - set(value))
    if unknown:
        raise _error("unknown_field", f"unknown {label} fields: {unknown}")
    if missing:
        raise _error("missing_field", f"missing {label} fields: {missing}")


def _identifier(value: Any, label: str) -> str:
    if type(value) is not str or not _IDENTIFIER.fullmatch(value):
        raise _error("invalid_value", f"{label} must be a stable lower-case identifier")
    return value


def _text(value: Any, label: str, *, allow_empty: bool = False) -> str:
    if (
        type(value) is not str
        or value != value.strip()
        or (not value and not allow_empty)
    ):
        raise _error("invalid_type", f"{label} must be a canonical string")
    return value


def _number(value: Any, label: str, *, positive: bool = False) -> float:
    if type(value) not in {int, float} or not math.isfinite(float(value)):
        raise _error("invalid_type", f"{label} must be a finite number")
    result = float(value)
    if (positive and result <= 0) or (not positive and result < 0):
        raise _error("invalid_value", f"{label} is outside its allowed range")
    return result


def _truth_ids(value: Any, label: str) -> list[str]:
    rows = _list(value, label)
    result = [_identifier(row, f"{label}[]") for row in rows]
    if len(result) != len(set(result)):
        raise _error("duplicate_identifier", f"{label} contains duplicates")
    return result


def _failure(value: Any, label: str) -> dict[str, Any]:
    row = _object(value, label)
    _exact(
        row,
        {"status", "code", "owner", "phase", "message", "retryable"},
        label,
    )
    status = _text(row["status"], f"{label}.status")
    if status not in TRIAL_STATUSES - {"SCORED"}:
        raise _error("invalid_value", f"{label}.status is not a failure status")
    expected_owner = {
        "AGENT_FAILED": "agent",
        "WORLD_ENGINE_FAULTED": "world_engine",
        "EVALUATOR_FAULTED": "evaluator",
        "MODEL_SERVICE_FAULTED": "model_service",
        "EVIDENCE_FAULTED": "evidence",
    }[status]
    owner = _text(row["owner"], f"{label}.owner")
    if owner != expected_owner:
        raise _error(
            "cross_field_constraint", f"{label}.owner must be {expected_owner!r}"
        )
    if type(row["retryable"]) is not bool:
        raise _error("invalid_type", f"{label}.retryable must be boolean")
    return {
        "status": status,
        "code": _identifier(row["code"], f"{label}.code"),
        "owner": owner,
        "phase": _text(row["phase"], f"{label}.phase"),
        "message": _text(row["message"], f"{label}.message"),
        "retryable": row["retryable"],
    }


def _expression(value: Any, truth_ids: set[str], label: str) -> Any:
    row = _object(value, label)
    if set(row) == {"truth"}:
        truth_id = _identifier(row["truth"], f"{label}.truth")
        if truth_id not in truth_ids:
            raise _error(
                "unknown_reference",
                f"{label} references unknown truth {truth_id!r}",
            )
        return {"truth": truth_id}
    if set(row) == {"literal"}:
        literal = deepcopy(row["literal"])
        if type(literal) not in {str, int, float, bool, type(None)}:
            raise _error("invalid_type", f"{label}.literal must be scalar")
        if type(literal) is float and not math.isfinite(literal):
            raise _error("invalid_value", f"{label}.literal must be finite")
        return {"literal": literal}
    _exact(row, {"op", "args"}, label)
    operator = _text(row["op"], f"{label}.op")
    if operator not in EXPRESSION_OPERATORS:
        raise _error("invalid_value", f"{label}.op is unsupported: {operator!r}")
    args = _list(row["args"], f"{label}.args")
    if operator in {"not", "is_empty"} and len(args) != 1:
        raise _error(
            "cross_field_constraint", f"{label}: {operator} requires one argument"
        )
    binary = EXPRESSION_OPERATORS - {
        "not",
        "is_empty",
        "and",
        "or",
        "add",
        "multiply",
        "max",
        "min",
    }
    if operator in binary and len(args) != 2:
        raise _error(
            "cross_field_constraint",
            f"{label}: {operator} requires two arguments",
        )
    if operator in {"and", "or", "add", "multiply", "max", "min"} and not args:
        raise _error(
            "cross_field_constraint",
            f"{label}: {operator} requires arguments",
        )
    return {
        "op": operator,
        "args": [
            _expression(item, truth_ids, f"{label}.args[{index}]")
            for index, item in enumerate(args)
        ],
    }


def _expression_refs(value: Any) -> set[str]:
    if set(value) == {"truth"}:
        return {value["truth"]}
    if set(value) == {"literal"}:
        return set()
    return {ref for item in value["args"] for ref in _expression_refs(item)}


def _validate_text_and_membership_operands(
    truths: list[dict[str, Any]],
    components: list[dict[str, Any]],
    rules: list[dict[str, Any]],
    catalog: Any,
) -> None:
    """Reject provably invalid shapes, leaving dynamic fields to runtime checks."""

    by_id = {row["id"]: row for row in truths}
    shapes: dict[str, str] = {}

    def truth_shape(truth_id: str) -> str:
        if truth_id in shapes:
            return shapes[truth_id]
        row = by_id[truth_id]
        shape = "unknown"
        if "expression" in row:
            shape = expression_shape(
                row["expression"], f"truth {truth_id!r}.expression"
            )
        elif "truth_ref" in row:
            shape = catalog.require_truth(row["truth_ref"]).value_schema.split(".")[-1]
        elif "record" in row:
            shape = {
                "list": "list",
                "records": "records",
                "count": "integer",
                "exists": "boolean",
                "none": "boolean",
                "sum": "number",
                "min": "number",
                "max": "number",
            }.get(row["record"]["reducer"], "unknown")
        elif "artifact" in row:
            shape = {
                "exists": "boolean",
                "readable": "boolean",
                "changed": "boolean",
                "size_bytes": "integer",
                "page_count": "integer",
                "status": "text",
                "sha256": "text",
                "text": "text",
                "csv_cell": "text",
            }.get(row["artifact"]["view"], "unknown")
        shapes[truth_id] = shape
        return shape

    def expression_shape(expression: dict[str, Any], label: str) -> str:
        if "truth" in expression:
            return truth_shape(expression["truth"])
        if "literal" in expression:
            return {
                str: "text",
                int: "integer",
                float: "number",
                bool: "boolean",
                type(None): "null",
            }[type(expression["literal"])]
        op = expression["op"]
        args = [
            expression_shape(argument, f"{label}.args[{index}]")
            for index, argument in enumerate(expression["args"])
        ]
        if op in {"contains", "starts_with", "ends_with"}:
            left, right = args
            allowed_left = {"unknown", "null", "text"}
            if op == "contains":
                allowed_left.add("list")
            if left not in allowed_left:
                raise _error(
                    "invalid_type", f"{label}: {op} cannot search a {left} operand"
                )
            if right in {"list", "records"} or (
                (op != "contains" or left == "text")
                and right not in {"unknown", "text"}
            ):
                raise _error(
                    "invalid_type", f"{label}: {op} cannot search for a {right} operand"
                )
        if op in {"add", "subtract", "multiply", "max", "min"}:
            return "number"
        return "boolean"

    # Dependency cycles and unknown references have already been rejected.
    for row in truths:
        truth_shape(row["id"])
    for component in components:
        for item in component["items"]:
            for field in ("when", "condition"):
                if field in item:
                    expression_shape(item[field], f"item {item['id']!r}.{field}")
    for rule in rules:
        expression_shape(rule["when"], f"rule {rule['id']!r}.when")
        if rule["effect"]["type"] == "subtract_total":
            expression_shape(
                rule["effect"]["value"], f"rule {rule['id']!r}.effect.value"
            )


def _canonical_truths(
    value: Any,
    *,
    catalog: Any,
    artifacts: dict[str, Any],
) -> tuple[list[dict[str, Any]], dict[str, set[str]]]:
    rows = _list(value, "truths")
    if not rows:
        raise _error("invalid_value", "truths must be non-empty")
    ids: set[str] = set()
    canonical: list[dict[str, Any]] = []
    dependencies: dict[str, set[str]] = {}
    taints: dict[str, set[str]] = {}
    for index, raw in enumerate(rows):
        row = _object(raw, f"truths[{index}]")
        common = {"id", "required"}
        optional = {"description", "on_missing"}
        source_fields = set(row) & {
            "truth_ref",
            "record",
            "evidence_ref",
            "expression",
            "artifact",
        }
        if len(source_fields) != 1:
            raise _error(
                "cross_field_constraint",
                f"truths[{index}] must declare exactly one registered source or expression",
            )
        _exact_optional(row, common | source_fields, optional, f"truths[{index}]")
        truth_id = _identifier(row["id"], f"truths[{index}].id")
        if truth_id in ids:
            raise _error("duplicate_identifier", f"duplicate truth id {truth_id!r}")
        ids.add(truth_id)
        if type(row["required"]) is not bool:
            raise _error("invalid_type", f"truth {truth_id!r}.required must be boolean")
        result = {
            "id": truth_id,
            "required": row["required"],
            "description": _text(
                row.get("description", ""),
                f"truth {truth_id!r}.description",
                allow_empty=True,
            ),
        }
        source_field = next(iter(source_fields))
        if source_field == "truth_ref":
            truth_ref = _text(row[source_field], f"truth {truth_id!r}.truth_ref")
            try:
                definition = catalog.require_truth(truth_ref)
            except (KeyError, ValueError) as exc:
                raise _error("unknown_reference", str(exc)) from exc
            result["truth_ref"] = truth_ref
            taints[truth_id] = (
                {"agent"}
                if definition.source["kind"] == "agent_final_message"
                else {"world"}
            )
        elif source_field == "record":
            from ..verifier.record_contract import validate_selector

            try:
                result["record"] = validate_selector(row[source_field])
            except ValueError as exc:
                raise _error("invalid_value", str(exc)) from exc
            taints[truth_id] = {"world"}
        elif source_field == "artifact":
            try:
                result["artifact"] = validate_artifact_selector(
                    row["artifact"], artifacts
                )
            except ValueError as exc:
                raise _error("invalid_value", str(exc)) from exc
            taints[truth_id] = {"artifact"}
        elif source_field == "evidence_ref":
            evidence_ref = _text(row[source_field], f"truth {truth_id!r}.evidence_ref")
            try:
                catalog.require_evidence(evidence_ref)
            except (KeyError, ValueError) as exc:
                raise _error("unknown_reference", str(exc)) from exc
            result["evidence_ref"] = evidence_ref
            taints[truth_id] = {"world"}
        else:
            result["expression"] = deepcopy(row["expression"])
        if row["required"]:
            if "on_missing" not in row:
                raise _error("missing_field", f"truth {truth_id!r} requires on_missing")
            result["on_missing"] = _failure(
                row["on_missing"], f"truth {truth_id!r}.on_missing"
            )
        elif "on_missing" in row:
            raise _error(
                "cross_field_constraint",
                f"optional truth {truth_id!r} cannot declare on_missing",
            )
        canonical.append(result)

    for result in canonical:
        if "expression" not in result:
            dependencies[result["id"]] = set()
            continue
        expression = _expression(
            result["expression"], ids, f"truth {result['id']!r}.expression"
        )
        result["expression"] = expression
        dependencies[result["id"]] = _expression_refs(expression)

    visiting: set[str] = set()
    visited: set[str] = set()

    def resolve(truth_id: str) -> set[str]:
        if truth_id in taints:
            return taints[truth_id]
        if truth_id in visiting:
            raise _error(
                "cross_field_constraint",
                f"truth dependency cycle includes {truth_id!r}",
            )
        if truth_id in visited:
            return taints[truth_id]
        visiting.add(truth_id)
        taints[truth_id] = set().union(
            *(resolve(ref) for ref in dependencies[truth_id])
        )
        visiting.remove(truth_id)
        visited.add(truth_id)
        return taints[truth_id]

    for truth_id in ids:
        resolve(truth_id)
    return canonical, taints


def _canonical_judge_item(
    item: dict[str, Any],
    *,
    item_id: str,
    points: float,
    truth_ids: set[str],
    truths: list[dict[str, Any]],
    taints: dict[str, set[str]],
) -> dict[str, Any]:
    evidence_truths = _truth_ids(
        item["evidence_truths"], f"item {item_id!r}.evidence_truths"
    )
    grounding_truths = _truth_ids(
        item.get("grounding_truths", []), f"item {item_id!r}.grounding_truths"
    )
    if not evidence_truths:
        raise _error(
            "cross_field_constraint",
            f"judge item {item_id!r} requires at least one evidence truth",
        )
    unknown = (set(evidence_truths) | set(grounding_truths)) - truth_ids
    if unknown:
        raise _error(
            "unknown_reference",
            f"judge item {item_id!r} references unknown truths: {sorted(unknown)}",
        )
    if not set(grounding_truths) <= set(evidence_truths):
        raise _error(
            "cross_field_constraint",
            f"judge item {item_id!r} grounding_truths must be evidence_truths",
        )
    rubric_raw = _list(item["rubric"], f"item {item_id!r}.rubric")
    if not rubric_raw:
        raise _error(
            "invalid_value", f"judge item {item_id!r} requires rubric criteria"
        )
    rubric: list[dict[str, Any]] = []
    criterion_ids: set[str] = set()
    criterion_points = 0.0
    for criterion_index, raw_criterion in enumerate(rubric_raw):
        criterion = _object(
            raw_criterion, f"item {item_id!r}.rubric[{criterion_index}]"
        )
        _exact(
            criterion,
            {"id", "max_points", "instruction"},
            f"item {item_id!r} rubric",
        )
        criterion_id = _identifier(criterion["id"], f"item {item_id!r} criterion id")
        if criterion_id in criterion_ids:
            raise _error(
                "duplicate_identifier", f"duplicate criterion id {criterion_id!r}"
            )
        criterion_ids.add(criterion_id)
        max_points = _number(
            criterion["max_points"],
            f"criterion {criterion_id!r}.max_points",
            positive=True,
        )
        criterion_points += max_points
        rubric.append(
            {
                "id": criterion_id,
                "max_points": max_points,
                "instruction": _text(
                    criterion["instruction"],
                    f"criterion {criterion_id!r}.instruction",
                ),
            }
        )
    if not math.isclose(criterion_points, points):
        raise _error(
            "cross_field_constraint",
            f"judge item {item_id!r} rubric points must equal item points",
        )
    return {
        "rubric": rubric,
        "evidence_truths": evidence_truths,
        "grounding_truths": grounding_truths,
    }


def _canonical_components(
    value: Any,
    *,
    truths: list[dict[str, Any]],
    taints: dict[str, set[str]],
) -> tuple[list[dict[str, Any]], float]:
    truth_ids = {row["id"] for row in truths}
    rows = _list(value, "components")
    if not rows:
        raise _error("invalid_value", "components must be non-empty")
    components: list[dict[str, Any]] = []
    component_ids: set[str] = set()
    judge_points = 0.0
    for component_index, raw_component in enumerate(rows):
        component = _object(raw_component, f"components[{component_index}]")
        _exact_optional(
            component,
            {"id", "maximum", "items"},
            {"description"},
            f"components[{component_index}]",
        )
        component_id = _identifier(component["id"], f"components[{component_index}].id")
        if component_id in component_ids:
            raise _error(
                "duplicate_identifier", f"duplicate component id {component_id!r}"
            )
        component_ids.add(component_id)
        maximum = _number(
            component["maximum"],
            f"component {component_id!r}.maximum",
            positive=True,
        )
        items_raw = _list(component["items"], f"component {component_id!r}.items")
        if not items_raw:
            raise _error("invalid_value", f"component {component_id!r} requires items")
        items: list[dict[str, Any]] = []
        item_ids: set[str] = set()
        item_points = 0.0
        for item_index, raw_item in enumerate(items_raw):
            item = _object(
                raw_item,
                f"component {component_id!r}.items[{item_index}]",
            )
            method = _text(
                item.get("method"), f"component {component_id!r} item method"
            )
            common = {"id", "method", "points"}
            optional = {"description", "when", "credit"}
            if method == "binary":
                _exact_optional(
                    item,
                    common | {"condition"},
                    optional,
                    f"component {component_id!r} item",
                )
            elif method == "llm_judge":
                _exact_optional(
                    item,
                    common | {"rubric", "evidence_truths"},
                    optional | {"grounding_truths"},
                    f"component {component_id!r} item",
                )
            else:
                raise _error("invalid_value", f"unsupported scoring method {method!r}")
            item_id = _identifier(item["id"], f"component {component_id!r} item id")
            if item_id in item_ids:
                raise _error("duplicate_identifier", f"duplicate item id {item_id!r}")
            item_ids.add(item_id)
            points = _number(item["points"], f"item {item_id!r}.points", positive=True)
            canonical_item = {
                "id": item_id,
                "method": method,
                "points": points,
                "description": _text(
                    item.get("description", ""),
                    f"item {item_id!r}.description",
                    allow_empty=True,
                ),
            }
            credit = item.get("credit", "achievement")
            if credit not in {"achievement", "preservation"}:
                raise _error("invalid_value", f"item {item_id!r}.credit is invalid")
            if "credit" in item:
                canonical_item["credit"] = credit
            if "when" in item:
                canonical_item["when"] = _expression(
                    item["when"], truth_ids, f"item {item_id!r}.when"
                )
            if method == "binary":
                canonical_item["condition"] = _expression(
                    item["condition"], truth_ids, f"item {item_id!r}.condition"
                )
            else:
                canonical_item.update(
                    _canonical_judge_item(
                        item,
                        item_id=item_id,
                        points=points,
                        truth_ids=truth_ids,
                        truths=truths,
                        taints=taints,
                    )
                )
                judge_points += points
            item_points += points
            items.append(canonical_item)
        if not math.isclose(item_points, maximum):
            raise _error(
                "cross_field_constraint",
                f"component {component_id!r} item points must equal maximum",
            )
        components.append(
            {
                "id": component_id,
                "maximum": maximum,
                "description": _text(
                    component.get("description", ""),
                    f"component {component_id!r}.description",
                    allow_empty=True,
                ),
                "items": items,
            }
        )
    if not any(
        item.get("credit", "achievement") == "achievement"
        for component in components
        for item in component["items"]
    ):
        raise _error(
            "cross_field_constraint", "evaluation requires an achievement item"
        )
    return components, judge_points


def _canonical_aggregation(
    value: Any,
    *,
    components: list[dict[str, Any]],
    taints: dict[str, set[str]],
) -> dict[str, Any]:
    aggregation = _object(value, "aggregation")
    _exact_optional(
        aggregation,
        {"component_method", "rule_order", "normalization"},
        {"outcome_components", "success_items"},
        "aggregation",
    )
    if (
        aggregation["component_method"] != "sum"
        or aggregation["rule_order"] != "declared"
    ):
        raise _error("invalid_value", "aggregation method and rule order are fixed")
    component_ids = {row["id"] for row in components}
    outcome_components = _truth_ids(
        aggregation.get("outcome_components", []), "aggregation.outcome_components"
    )
    if not set(outcome_components) <= component_ids:
        raise _error(
            "unknown_reference", "outcome_components must select declared components"
        )
    # Optional reporting group only. It never caps another component's score.
    success = {}
    if "success_items" in aggregation:
        selected = _list(aggregation["success_items"], "aggregation.success_items")
        if not selected:
            raise _error(
                "invalid_value", "success_items must be non-empty when declared"
            )
        available = {(c["id"], i["id"]) for c in components for i in c["items"]}
        seen = set()
        for raw in selected:
            row = _object(raw, "success item")
            _exact(row, {"component", "item"}, "success item")
            key = (
                _identifier(row["component"], "success component"),
                _identifier(row["item"], "success item"),
            )
            if key not in available or key in seen:
                raise _error(
                    "unknown_reference",
                    "success_items must uniquely select declared items",
                )
            seen.add(key)
        success["success_items"] = deepcopy(selected)
    normalization = _object(aggregation["normalization"], "aggregation.normalization")
    _exact(
        normalization,
        {"method", "divisor", "clamp"},
        "aggregation.normalization",
    )
    if normalization["method"] != "divide":
        raise _error("invalid_value", "normalization.method must be divide")
    divisor = _number(normalization["divisor"], "normalization.divisor", positive=True)
    if _list(normalization["clamp"], "normalization.clamp") != [0, 1]:
        raise _error("invalid_value", "normalization.clamp must be [0, 1]")
    if not math.isclose(sum(component["maximum"] for component in components), divisor):
        raise _error(
            "cross_field_constraint",
            "normalization divisor must equal rubric maximum",
        )
    return {
        "component_method": "sum",
        "rule_order": "declared",
        "outcome_components": outcome_components,
        **success,
        "normalization": {
            "method": "divide",
            "divisor": divisor,
            "clamp": [0, 1],
        },
    }


def _canonical_rules(
    value: Any,
    *,
    truth_ids: set[str],
    component_ids: set[str],
) -> list[dict[str, Any]]:
    rules_raw = _list(value, "rules")
    rules: list[dict[str, Any]] = []
    rule_ids: set[str] = set()
    for index, raw_rule in enumerate(rules_raw):
        rule = _object(raw_rule, f"rules[{index}]")
        _exact_optional(
            rule,
            {"id", "when", "effect"},
            {"message"},
            f"rules[{index}]",
        )
        rule_id = _identifier(rule["id"], f"rules[{index}].id")
        if rule_id in rule_ids:
            raise _error("duplicate_identifier", f"duplicate rule id {rule_id!r}")
        rule_ids.add(rule_id)
        effect = _object(rule["effect"], f"rule {rule_id!r}.effect")
        effect_type = _text(effect.get("type"), f"rule {rule_id!r}.effect.type")
        if effect_type in {"set_total", "cap_total"}:
            _exact(effect, {"type", "value"}, f"rule {rule_id!r}.effect")
            canonical_effect = {
                "type": effect_type,
                "value": _number(effect["value"], f"rule {rule_id!r}.effect.value"),
            }
        elif effect_type == "set_component":
            _exact(
                effect,
                {"type", "component", "value"},
                f"rule {rule_id!r}.effect",
            )
            target = _identifier(
                effect["component"], f"rule {rule_id!r}.effect.component"
            )
            if target not in component_ids:
                raise _error(
                    "unknown_reference",
                    f"rule {rule_id!r} targets unknown component",
                )
            canonical_effect = {
                "type": effect_type,
                "component": target,
                "value": _number(effect["value"], f"rule {rule_id!r}.effect.value"),
            }
        elif effect_type == "subtract_total":
            _exact(effect, {"type", "value"}, f"rule {rule_id!r}.effect")
            canonical_effect = {
                "type": effect_type,
                "value": _expression(
                    effect["value"], truth_ids, f"rule {rule_id!r}.effect.value"
                ),
            }
        elif effect_type == "fault":
            _exact(effect, {"type", "failure"}, f"rule {rule_id!r}.effect")
            canonical_effect = {
                "type": effect_type,
                "failure": _failure(
                    effect["failure"], f"rule {rule_id!r}.effect.failure"
                ),
            }
        else:
            raise _error("invalid_value", f"unsupported rule effect {effect_type!r}")
        rules.append(
            {
                "id": rule_id,
                "when": _expression(rule["when"], truth_ids, f"rule {rule_id!r}.when"),
                "effect": canonical_effect,
                "message": _text(
                    rule.get("message", ""),
                    f"rule {rule_id!r}.message",
                    allow_empty=True,
                ),
            }
        )
    return rules


def validate_evaluation(value: Any, *, catalog: Any) -> dict[str, Any]:
    """Validate and canonicalize the one current formal evaluation format."""

    required_catalog_methods = (
        "require_truth",
        "require_evidence",
    )
    if any(
        not callable(getattr(catalog, name, None)) for name in required_catalog_methods
    ):
        raise _error("invalid_type", "catalog resolver is invalid")

    root = _object(value, "evaluation")
    if "task_id" in root:
        raise _error(
            "unknown_field",
            "task_id is owned by task.json; remove it from evaluation.json",
        )
    _exact_optional(
        root,
        {
            "schema_id",
            "truths",
            "components",
            "rules",
            "aggregation",
        },
        {"artifacts", "followup_policy"},
        "root",
    )
    if root["schema_id"] != EVALUATION_SCHEMA_ID:
        raise _error(
            "incompatible_schema",
            f"schema_id must be {EVALUATION_SCHEMA_ID!r}",
        )
    try:
        artifacts = validate_artifacts(root.get("artifacts", []))
    except ValueError as exc:
        raise _error("invalid_value", str(exc)) from exc
    truths, taints = _canonical_truths(
        root["truths"], catalog=catalog, artifacts={row["id"]: row for row in artifacts}
    )
    followup_truths = [
        row
        for row in truths
        if row.get("truth_ref") == "actors.followup_assistance_count"
    ]
    followup = {}
    if followup_truths or "followup_policy" in root:
        if not followup_truths or "followup_policy" not in root:
            raise _error(
                "cross_field_constraint",
                "followup_policy and actors.followup_assistance_count must be declared together",
            )
        if any(not row["required"] for row in followup_truths):
            raise _error(
                "cross_field_constraint", "followup attribution truth must be required"
            )
        from ..verifier.followup_attribution import validate_followup_policy

        try:
            followup["followup_policy"] = validate_followup_policy(
                root["followup_policy"]
            )
        except ValueError as exc:
            raise _error("invalid_value", str(exc)) from exc
    components, _ = _canonical_components(
        root["components"], truths=truths, taints=taints
    )
    aggregation = _canonical_aggregation(
        root["aggregation"], components=components, taints=taints
    )
    rules = _canonical_rules(
        root["rules"],
        truth_ids={row["id"] for row in truths},
        component_ids={row["id"] for row in components},
    )
    _validate_text_and_membership_operands(truths, components, rules, catalog)
    return {
        "schema_id": EVALUATION_SCHEMA_ID,
        "artifacts": artifacts,
        "truths": truths,
        "components": components,
        "rules": rules,
        "aggregation": aggregation,
        **followup,
    }
