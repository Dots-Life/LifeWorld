"""Explain and narrow Task grants from declared App bindings without inventing scope."""

from .access import reference_expressions
from .expressions import resolve
from .schema import AuthoringError
from ..apps.package_schema import (
    permission_profile_from_dict,
    validate_permission_subset,
)


def runtime_dependent(value):
    if type(value) is dict:
        if "$literal" in value:
            return False
        if "$ref" in value:
            return value["$ref"].split(".")[0] not in {
                "configuration",
                "binding",
                "actor",
            }
        return any(runtime_dependent(item) for item in value.values())
    return type(value) is list and any(runtime_dependent(item) for item in value)


def resource_pattern(expression, context):
    try:
        if runtime_dependent(expression):
            raise AuthoringError(
                "dynamic_scope", "resource_ref", "runtime input remains variable"
            )
        value = resolve(expression, context)
        return (
            (value, "resolved")
            if type(value) is str and value
            else (None, "unspecified routing scope")
        )
    except AuthoringError:
        # A published prefix can describe a dynamic entity, but no prefix may be
        # inferred from its natural-language label or an unknown input field.
        if type(expression) is dict and set(expression) == {"$concat"}:
            prefix = ""
            for part in expression["$concat"]:
                if runtime_dependent(part):
                    break
                try:
                    value = resolve(part, context)
                except AuthoringError:
                    break
                if type(value) is not str:
                    break
                prefix += value
            if prefix and ":" in prefix:
                return prefix + "*", "dynamic resource; domain ownership still checked"
        return None, "resource depends on an unresolved argument or query result"


def plan_grants(package, binding, principal_id):
    context = {
        "configuration": binding.get("configuration", {}),
        "binding": binding,
        "actor": {"id": principal_id},
    }
    groups, unresolved, explanations = {}, [], []
    for action in package.actions:
        if action.kind != "kernel":
            continue
        for row in action.program["reads"] + action.program["writes"]:
            name = row["capability"]
            expressions = [row["resource_ref"]]
            expressions.extend(reference_expressions(name, row["payload"]))
            for expression in expressions:
                resource, reason = resource_pattern(expression, context)
                explanation = {
                    "action": action.name,
                    "capability": name,
                    "expression": expression,
                    "resource": resource,
                    "reason": reason,
                }
                explanations.append(explanation)
                if resource is None:
                    unresolved.append(explanation)
                else:
                    groups.setdefault(name, set()).add(resource)
    grants = {
        "kernel": [
            {"capability": name, "resources": sorted(resources)}
            for name, resources in sorted(groups.items())
        ],
        "peers": [],
    }
    # Retain declared constraint ceilings. The plan must never drop max_amount
    # or a domain-specific condition while narrowing its resource list.
    for row in grants["kernel"]:
        candidates = [
            g
            for g in package.requested_permissions.kernel
            if g.capability == row["capability"]
        ]
        if len(candidates) != 1:
            raise AuthoringError(
                "ambiguous_grant",
                row["capability"],
                "one explicit requested capability grant required",
            )
        row["constraints"] = dict(candidates[0].constraints)
    validate_permission_subset(
        permission_profile_from_dict(package.app_id, grants),
        package.requested_permissions,
    )
    return {
        "app_id": package.app_id,
        "ready": not unresolved,
        "grants": grants,
        "unresolved": unresolved,
        "derivation": explanations,
        "note": "Unresolved scopes require an explicit author choice. This tool never adds an unrestricted wildcard grant.",
    }
