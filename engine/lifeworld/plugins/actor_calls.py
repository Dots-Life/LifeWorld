"""Publishers explicitly grant named Actor policies typed commands and views."""

from copy import deepcopy
from worldengine_sdk import PluginError

from ..authoring.contracts import CapabilityContract
from .process_commands import process_command_contract
from .event_routing import exact


def actor_contract(plugin, name, instance_id, kind):
    if kind == "command":
        return process_command_contract(plugin, name, instance_id)
    if name not in plugin.views:
        raise PluginError("actor_view_not_exported", name)
    spec = plugin.queries[name]
    return CapabilityContract(
        name,
        "query",
        "plugin:" + instance_id,
        plugin.views[name]["source_name"],
        deepcopy(spec.input_schema),
        deepcopy(spec.output_schema),
    )


def compile_actor_grants(plugin, binding, instance_id):
    rows = binding.get("actor_grants", [])
    if type(rows) is not list:
        raise PluginError("invalid_actor_grant", "actor_grants must be an array")
    result = set()
    for row in rows:
        if (
            type(row) is not dict
            or set(row) != {"actor_id", "policy_id", "commands", "views"}
            or not exact(row["actor_id"])
            or not exact(row["policy_id"])
        ):
            raise PluginError(
                "invalid_actor_grant",
                "exact actor_id, policy_id, commands and views required",
            )
        for field, kind in (("commands", "command"), ("views", "query")):
            names = row[field]
            if (
                type(names) is not list
                or any(not exact(name) for name in names)
                or len(set(names)) != len(names)
            ):
                raise PluginError(
                    "invalid_actor_grant", "unique exact exported operations required"
                )
            for name in names:
                actor_contract(plugin, name, instance_id, kind)
                key = row["actor_id"], row["policy_id"], kind, name
                if key in result:
                    raise PluginError("invalid_actor_grant", "duplicate Actor grant")
                result.add(key)
        if not row["commands"] and not row["views"]:
            raise PluginError("invalid_actor_grant", "grant must export an operation")
    return frozenset(result)
