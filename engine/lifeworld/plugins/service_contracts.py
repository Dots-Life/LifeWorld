"""Typed services, independently published and explicitly bound.

These contracts describe public calls, never private record schemas. The Task
compiler checks the graph without executing package code; installation checks
that the published signatures agree with the actual SDK handlers.
"""

from copy import deepcopy

from worldengine_sdk import PluginError
from lifeworld.authoring.schema import validate_schema
from lifeworld.apps.kernel_protocol import CapabilityDenied
from .schema_compatibility import require_compatible


def _name(value):
    return (
        type(value) is str
        and bool(value)
        and value == value.strip()
        and not any(mark in value for mark in "*?[]")
    )


def service_contracts(value, *, requirements=False):
    if type(value) is not dict:
        raise ValueError("service contracts must be an object")
    fields = {"kind", "input_schema", "output_schema"}
    if requirements:
        fields.add("operation")
    for name, row in value.items():
        if (
            not _name(name)
            or type(row) is not dict
            or not fields <= set(row)
            or set(row) - fields - ({"multiple", "optional_group"} if requirements else set())
        ):
            raise ValueError(f"{name}: service requires exactly {sorted(fields)}")
        if "multiple" in row and type(row["multiple"]) is not bool:
            raise ValueError(f"{name}: multiple must be a boolean")
        if "optional_group" in row and not _name(row["optional_group"]):
            raise ValueError(f"{name}: optional_group must be an exact nonempty name")
        if row["kind"] not in {"query", "command"}:
            raise ValueError(f"{name}: service kind must be query or command")
        if requirements and not _name(row["operation"]):
            raise ValueError(f"{name}: service operation must be exact")
        for field in ("input_schema", "output_schema"):
            schema = row[field]
            validate_schema(schema, path=f"services/{name}/{field}")
            if (
                schema.get("type") != "object"
                or schema.get("additionalProperties") is not False
            ):
                raise ValueError(
                    f"{name}/{field}: service schema must be a closed object"
                )
            _closed_objects(schema, f"{name}/{field}")
    return deepcopy(value)


def _closed_objects(schema, path):
    types = schema["type"] if isinstance(schema["type"], list) else [schema["type"]]
    if "object" in types:
        if schema.get("additionalProperties") is not False:
            raise ValueError(f"{path}: service compatibility requires closed objects")
        for key, child in schema.get("properties", {}).items():
            _closed_objects(child, path + "/" + key)
    if "array" in types:
        _closed_objects(schema["items"], path + "/*")


def service_bindings(value, requirements, *, label):
    required = {name for name, row in requirements.items() if "optional_group" not in row}
    groups = {}
    for name, row in requirements.items():
        if "optional_group" in row:
            groups.setdefault(row["optional_group"], set()).add(name)
    if (
        type(value) is not dict
        or not required <= set(value) <= set(requirements)
        or any(set(value) & aliases and not aliases <= set(value) for aliases in groups.values())
    ):
        raise ValueError(
            f"{label}: service_bindings must exactly bind required services and complete optional groups; "
            f"layer=Task binding; check {label}.binding.service_bindings; "
            f"required aliases={sorted(requirements)}"
        )
    for alias, targets in value.items():
        _binding_targets(requirements[alias], targets, label=f"{label}/{alias}")
    return deepcopy(value)


def _binding_targets(requirement, value, *, label):
    if requirement.get("multiple", False):
        if (
            type(value) is not list
            or not value
            or any(not _name(instance) for instance in value)
            or len(value) != len(set(value))
        ):
            raise ValueError(f"{label}: multiple service bindings require unique exact instance IDs in a nonempty list")
        return tuple(value)
    if not _name(value):
        raise ValueError(f"{label}: single service bindings require one exact instance ID")
    return (value,)


def service_edges(requirements, bindings):
    for alias, value in bindings.items():
        for target in _binding_targets(requirements[alias], value, label=alias):
            yield alias, target


def bound_service_instances(requirements, bindings, alias):
    if type(alias) is not str or alias not in requirements:
        raise PluginError("unknown_service_alias", str(alias))
    if alias not in bindings and "optional_group" in requirements[alias]:
        raise PluginError("service_unavailable", f"{alias}: this product feature is not installed")
    try:
        return _binding_targets(requirements[alias], bindings.get(alias), label=alias)
    except ValueError as exc:
        raise PluginError("invalid_service_binding", str(exc)) from exc


def select_service_instance(requirements, bindings, alias, *, instance_id=None):
    targets = bound_service_instances(requirements, bindings, alias)
    choices = ", ".join(targets)
    if instance_id is None:
        if len(targets) != 1:
            raise PluginError("service_instance_required", f"{alias}: select an exact service option; available choices: {choices}")
        return targets[0]
    if type(instance_id) is not str or instance_id not in targets:
        raise PluginError("service_not_bound", f"{alias}: unavailable service option {instance_id}; available choices: {choices}")
    return instance_id


def initialization_dependencies(value, requirements, *, label):
    """Only explicitly declared startup edges constrain initialization order."""
    if (
        type(value) is not list
        or any(type(alias) is not str for alias in value)
        or len(value) != len(set(value))
        or set(value) - set(requirements)
    ):
        raise ValueError(f"{label}: initialize_after must list unique service aliases")
    return tuple(value)


def _match_contract(required, provided, label):
    if provided is None or provided["kind"] != required["kind"]:
        raise ValueError(
            f"{label}: missing public {required['kind']} service {required['operation']}"
        )
    require_compatible(
        required["input_schema"], provided["input_schema"], label + "/input"
    )
    require_compatible(
        provided["output_schema"], required["output_schema"], label + "/output"
    )


def validate_component_graph(descriptors):
    """Validate both ends of every service edge before any initializer executes.

    Runtime collaboration may be cyclic. The explicit initialization subgraph
    must be acyclic. Returned identities use a stable topological order.
    """
    from .operation_authority import (
        bound_grant,
        enforce_resources,
        validate_operation_binding,
    )

    instances = {}
    resource_owners = {}
    for row in descriptors:
        identity = row["instance_id"]
        if not _name(identity) or identity in instances:
            raise ValueError(f"duplicate or invalid service instance: {identity}")
        service_contracts(row.get("service_exports", {}))
        claims = (row.get("binding") or {}).get("managed_resources", [])
        if (
            type(claims) is not list
            or any(not _name(ref) for ref in claims)
            or len(claims) != len(set(claims))
        ):
            raise ValueError(
                f"{identity}: managed_resources must list unique exact resource references"
            )
        for ref in claims:
            if ref in resource_owners:
                raise ValueError(
                    f"{ref}: conflicting resource authorities {resource_owners[ref]} and {identity}"
                )
            resource_owners[ref] = identity
        instances[identity] = row
    edges = {}
    for identity, row in instances.items():
        binding = row.get("binding") or {}
        try:
            validate_operation_binding(binding)
        except PluginError as exc:
            raise ValueError(f"{identity}: {exc}") from exc
        service_contracts(row.get("service_exports", {}))
        requirements = service_contracts(
            row.get("service_requirements", {}), requirements=True
        )
        bindings = service_bindings(
            binding.get("service_bindings", {}), requirements, label=identity
        )
        startup = initialization_dependencies(
            row.get("initialize_after", []), requirements, label=identity
        )
        edges[identity] = {target for alias, target in service_edges(requirements, bindings) if alias in startup}
        for alias, target in service_edges(requirements, bindings):
            label = f"{identity}/{alias} -> {target}"
            provider = instances.get(target)
            if provider is None:
                raise ValueError(f"{label}: missing service instance")
            if identity == target:
                raise ValueError(
                    f"{label}: a service dependency must name another instance"
                )
            required = requirements[alias]
            operation, kind = required["operation"], required["kind"]
            _match_contract(
                required, provider.get("service_exports", {}).get(operation), label
            )
            interfaces = (provider.get("binding") or {}).get("service_interfaces", {})
            if operation not in interfaces.get(identity, {}).get(kind, []):
                raise ValueError(
                    f"{label}: provider has not authorized this service operation {operation}"
                )
            try:
                enforce_resources(
                    bound_grant(binding, operation, kind),
                    operation,
                    ["plugin:" + target],
                )
            except PluginError as exc:
                raise ValueError(
                    f"{label}: caller has no service grant: {exc}"
                ) from exc
    order = []
    remaining = {key: set(value) for key, value in edges.items()}
    while remaining:
        ready = sorted(
            key for key, dependencies in remaining.items() if not dependencies
        )
        if not ready:
            raise ValueError(
                f"cyclic service initialization dependencies: {sorted(remaining)}"
            )
        order.extend(ready)
        for key in ready:
            del remaining[key]
        for dependencies in remaining.values():
            dependencies.difference_update(ready)
    return tuple(order)


def validate_service_implementation(plugin, exports):
    try:
        contracts = service_contracts(exports)
        for operation, contract in contracts.items():
            specs = plugin.queries if contract["kind"] == "query" else plugin.commands
            spec = specs.get(operation)
            if spec is None:
                raise ValueError(f"{operation}: service operation is not public")
            if (
                spec.input_schema != contract["input_schema"]
                or spec.output_schema != contract["output_schema"]
            ):
                raise ValueError(
                    f"{operation}: published service schemas disagree with SDK handler"
                )
    except ValueError as exc:
        raise PluginError("invalid_service_contract", str(exc)) from exc


def validate_service_graph(installations, descriptors, *, actor_id):
    """Both parties grant a selected, owned instance and agree on each payload."""
    order = validate_component_graph(descriptors)
    instances = {row["instance_id"]: row for row in descriptors}
    for installation in installations:
        app = installation.package
        requirements = service_contracts(app.service_requirements, requirements=True)
        bindings = service_bindings(
            installation.binding.get("service_bindings", {}),
            requirements,
            label=app.app_id,
        )
        for alias, target in service_edges(requirements, bindings):
            label = f"{app.app_id}/{alias} -> {target}"
            task_path = f"task.json apps[{app.app_id}]"
            provider_path = (
                f"service instance {target} (worldengine.json/templates.json)"
            )
            provider = instances.get(target)
            if provider is None:
                raise ValueError(
                    f"{label}: missing service instance; layer=Task installation; edit task.json organizations and {task_path}.binding.service_bindings"
                )
            if target not in installation.binding.get("instance_refs", []):
                raise ValueError(
                    f"{label}: service instance is outside instance_refs; layer=Task scope; edit {task_path}.binding.instance_refs"
                )
            owner = provider["binding"].get("operator_ref")
            private_app = provider.get("owner_app_id") == app.app_id
            component_owner = provider.get("component_owner")
            personal = False
            if component_owner is not None:
                from lifeworld.composition.components import validate_owner

                component_owner = validate_owner(component_owner)
                owner_field = {
                    "app": "app_id",
                    "person": "actor_id",
                    "organization": "operator_ref",
                }[component_owner["kind"]]
                if provider["binding"].get(owner_field) != component_owner["ref"]:
                    raise ValueError(
                        f"{label}: component binding disagrees with its actual owner; layer=component ownership; check {provider_path}"
                    )
                if component_owner["kind"] == "person":
                    if component_owner["ref"] != actor_id:
                        raise ValueError(
                            f"{label}: personal service belongs to another person; layer=Task ownership; select a component owned by the authenticated App user"
                        )
                    personal = True
                if component_owner["kind"] == "app" and (
                    component_owner["ref"] != app.app_id or not private_app
                ):
                    raise ValueError(
                        f"{label}: private component belongs to another App; layer=component ownership; check {provider_path}"
                    )
            if not (private_app or personal) and (
                not owner or owner not in provider["scope_owners"]
            ):
                raise ValueError(
                    f"{label}: service requires its actual organization owner; layer=organization ownership; check {provider_path} binding.operator_ref and declared organization records"
                )
            app_owners = set(
                installation.binding.get("provider_scope", {}).get(
                    "organization_refs", []
                )
            )
            app_owners.add(installation.binding.get("operator_ref", ""))
            if not (private_app or personal) and owner not in app_owners:
                raise ValueError(
                    f"{label}: service owner is outside the App organization scope; layer=Task ownership; edit {task_path}.binding.operator_ref/provider_scope.organization_refs"
                )
            required = requirements[alias]
            operation = required["operation"]
            provided = provider.get("service_exports", {}).get(operation)
            if provided is None or provided["kind"] != required["kind"]:
                raise ValueError(
                    f"{label}: missing public {required['kind']} service {operation}; layer=organization export; check {provider_path} service_exports and actual SDK handler"
                )
            if operation not in provider["binding"].get("app_interfaces", {}).get(
                app.app_id, {}
            ).get(required["kind"], []):
                raise ValueError(
                    f"{label}: organization has not authorized this App operation {operation}; layer=organization authorization; edit {provider_path} binding.app_interfaces[{app.app_id}].{required['kind']}"
                )
            try:
                installation.permissions.kernel_grant_for(operation, "plugin:" + target)
            except CapabilityDenied as exc:
                raise ValueError(
                    f"{label}: App has no grant for {operation}; layer=Task grants; edit {task_path}.grants.kernel for capability={operation}, resource=plugin:{target}; also check the App requested_permissions ceiling"
                ) from exc
            # Caller-produced input must fit the provider, and provider-produced
            # output must fit this particular caller's declared adapter.
            require_compatible(
                required["input_schema"],
                provided["input_schema"],
                label
                + "/input (App service_requirements.input_schema -> organization service_exports.input_schema)",
            )
            require_compatible(
                provided["output_schema"],
                required["output_schema"],
                label
                + "/output (organization service_exports.output_schema -> App service_requirements.output_schema)",
            )
    return order
