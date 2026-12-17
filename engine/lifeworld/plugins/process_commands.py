"""Explicit typed package commands exported to organization processes.

Bindings authorize exact organizations and process IDs. A process is never a
resident principal and cannot acquire a resident's App identity by delegation.
"""

from copy import deepcopy

from worldengine_sdk import PluginError
from lifeworld.authoring.contracts import CapabilityContract
from lifeworld.authoring.schema import validate_schema


def process_command_contract(plugin, name, instance_id):
    spec = plugin.commands.get(name)
    if spec is None:
        raise PluginError("unknown_process_command", f"{instance_id}: {name}")
    for kind, schema in [("input", spec.input_schema), ("output", spec.output_schema)]:
        if (
            type(schema) is not dict
            or schema.get("type") != "object"
            or schema.get("additionalProperties") is not False
        ):
            raise PluginError(
                "invalid_process_command_contract",
                f"{name}: closed {kind} object schema required",
            )
        validate_schema(schema, path=f"process_commands/{name}/{kind}")
    return CapabilityContract(
        name,
        "command",
        "plugin:" + instance_id,
        "Package business command invoked by an authorized organization process.",
        deepcopy(spec.input_schema),
        deepcopy(spec.output_schema),
    )


def compile_process_grants(plugin, binding):
    rows = binding.get("process_grants", [])
    if type(rows) is not list:
        raise PluginError("invalid_process_grant", "process_grants must be a list")
    result = set()
    for row in rows:
        if type(row) is not dict or set(row) != {
            "organization_ref",
            "process_id",
            "commands",
        }:
            raise PluginError(
                "invalid_process_grant",
                "exact organization_ref, process_id and commands required",
            )
        for field in ("organization_ref", "process_id"):
            value = row[field]
            if (
                type(value) is not str
                or not value
                or value != value.strip()
                or any(c in value for c in "*?[]")
            ):
                raise PluginError(
                    "invalid_process_grant",
                    f"{field} must be an exact nonempty identity",
                )
        commands = row["commands"]
        if (
            type(commands) is not list
            or not commands
            or any(type(name) is not str for name in commands)
            or len(set(commands)) != len(commands)
        ):
            raise PluginError(
                "invalid_process_grant", "unique declared commands required"
            )
        for name in commands:
            process_command_contract(plugin, name, "declaration")
            key = (row["organization_ref"], row["process_id"], name)
            if key in result:
                raise PluginError(
                    "invalid_process_grant",
                    "duplicate organization process command grant",
                )
            result.add(key)
    return frozenset(result)
