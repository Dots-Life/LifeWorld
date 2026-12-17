"""Explicit SDK operation scopes and host-supplied App authority ceilings."""

from copy import deepcopy
from dataclasses import asdict
import math
import json

from worldengine_sdk import PluginError
from ..apps.kernel_protocol import (
    AppPermissionProfile,
    KernelCapabilityGrant,
    KernelPort,
)


def validate_operation_binding(binding):
    _validate_interfaces(binding.get("app_interfaces", {}), "app_interface")
    _validate_interfaces(binding.get("service_interfaces", {}), "service_interface")
    _validate_grants(binding)


def _validate_interfaces(interfaces, label):
    if type(interfaces) is not dict:
        raise PluginError(
            "invalid_" + label,
            label + "s must map exact caller identities to operations",
        )
    for app, kinds in interfaces.items():
        if (
            not isinstance(app, str)
            or not app
            or app != app.strip()
            or any(mark in app for mark in "*?[")
        ):
            raise PluginError(
                "invalid_" + label, "exact caller identities are required"
            )
        if type(kinds) is not dict or set(kinds) - {"query", "command"}:
            raise PluginError(
                "invalid_" + label, "interfaces require query or command lists"
            )
        for names in kinds.values():
            if (
                type(names) is not list
                or not names
                or any(
                    type(name) is not str
                    or not name
                    or any(mark in name for mark in "*?[")
                    for name in names
                )
                or len(names) != len(set(names))
            ):
                raise PluginError(
                    "invalid_" + label,
                    "exact, unique operation names are required",
                )


def _validate_grants(binding):
    resources = binding.get("resources", {})
    if type(resources) is not dict:
        raise PluginError(
            "invalid_operation_grant",
            "resources must map operations to explicit scopes",
        )
    for name, values in resources.items():
        if (
            type(name) is not str
            or not name.strip()
            or name != name.strip()
            or any(mark in name for mark in "*?[")
            or type(values) is not list
            or not values
            or any(
                type(value) is not str or not value.strip() or value != value.strip()
                for value in values
            )
        ):
            raise PluginError(
                "invalid_operation_grant",
                "exact operations and nonempty resource scopes required",
            )
    for key in ("query_constraints", "command_constraints"):
        rows = binding.get(key, {})
        if (
            type(rows) is not dict
            or set(rows) - set(resources)
            or any(type(value) is not dict for value in rows.values())
        ):
            raise PluginError(
                "invalid_operation_grant", key + " must name granted operations"
            )
    if type(binding.get("constraints", {})) is not dict:
        raise PluginError("invalid_operation_grant", "constraints must be an object")
    merge_limits(binding.get("constraints", {}))
    for kind in ("query", "command"):
        for name in resources:
            bound_grant(binding, name, kind)


def merge_limits(*values):
    """Intersect numeric maxima; incompatible opaque restrictions fail closed."""
    result = {}
    for value in values:
        for key, item in value.items():
            if key.startswith("max_"):
                if (
                    type(item) not in (int, float)
                    or not math.isfinite(item)
                    or item < 0
                ):
                    raise PluginError("invalid_operation_limit", key)
                result[key] = min(result.get(key, item), item)
            elif key not in result or result[key] == item:
                result[key] = deepcopy(item)
            else:
                raise PluginError("incompatible_operation_limits", key)
    return result


def bound_grant(binding, name, kind):
    if name not in binding.get("resources", {}):
        raise PluginError(
            "operation_not_granted",
            name + ": declare this operation in binding.resources",
        )
    return KernelCapabilityGrant(
        name,
        tuple(binding["resources"][name]),
        merge_limits(
            binding.get("constraints", {}),
            binding.get(kind + "_constraints", {}).get(name, {}),
        ),
    )


def enforce_resources(grant, name, refs, *, resolve=None):
    from ..authoring.access import allows_resources

    if not allows_resources(grant, name, refs or [""], resolve=resolve):
        raise PluginError(
            "resource_binding_mismatch",
            name + ": resource is outside the package or App grant",
        )


def authority_record(permissions, binding):
    return (
        None
        if permissions is None
        else dict(
            permissions=json.loads(json.dumps(asdict(permissions))),
            binding=deepcopy(binding),
        )
    )


def operation_constraints(context, name, kind, payload, resource_ref):
    from ..authoring.access import operation_resource_refs, allows_resources

    binding = context.binding
    try:
        refs = operation_resource_refs(name, payload, resource_ref)
    except ValueError as exc:
        raise PluginError("resource_binding_mismatch", str(exc)) from exc
    grant = bound_grant(binding, name, kind)
    resolver = context.runtime.world.kernel.resource_aliases
    enforce_resources(grant, name, refs, resolve=resolver)
    port = KernelPort(
        context.runtime.world.kernel,
        AppPermissionProfile(context.app_id, (grant,)),
        context.actor_id or "plugin:" + context.instance_id,
        binding=binding,
    )
    result = port._effective_grant(grant).constraints
    for permissions, scope in context._operation_ceilings:
        # Every concrete reference must fit one effective grant, not separate
        # grants with incompatible limits for different input fields.
        candidates = [
            row
            for row in permissions.kernel
            if allows_resources(row, name, refs or [""], resolve=resolver)
        ]
        if not candidates:
            raise PluginError(
                "app_operation_not_granted",
                name + ": outside the installed App authority",
            )
        ceiling = KernelPort(
            context.runtime.world.kernel, permissions, context.actor_id, binding=scope
        )._effective_grant(candidates[0])
        # Tenant scope comes only from the actual installation; package values
        # cannot replace it. Ordinary restrictions still intersect.
        privileges = {
            "act_for_holder",
            "read_other_holders",
            "issue",
            "register",
            "manage_policy",
            "read_queue",
        }
        shared = {
            key: result.get(key) is True and ceiling.constraints.get(key) is True
            for key in privileges
            if key in result or key in ceiling.constraints
        }
        ordinary = {
            key: value
            for key, value in result.items()
            if not key.startswith(("_tenant_", "_actor_")) and key not in privileges
        }
        upper = {
            key: value
            for key, value in ceiling.constraints.items()
            if key not in privileges
        }
        result = {**merge_limits(ordinary, upper), **shared}

    return result
