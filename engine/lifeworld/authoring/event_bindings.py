"""Typed views of published event fields for organization process bindings."""

from __future__ import annotations

from copy import deepcopy
from .schema import AuthoringError, object_schema, validate_value, schema_at
from .contracts import capability
from .expressions import check_binding


def event_schema(contract):
    fields = {}
    schema = contract.payload_schema
    for name, accepted in schema.properties.items():
        kinds = set(accepted)
        if name in schema.value_schemas:
            fields[name] = deepcopy(schema.value_schemas[name])
            continue
        if "array" in kinds:
            # The primitive event catalog does not describe element
            # types. Do not pretend that array leaves are binding-ready.
            continue
        field = {"type": sorted(kinds) if len(kinds) > 1 else next(iter(kinds))}
        if "object" in kinds:
            field.update(properties={}, required=[], additionalProperties=True)
        if name in schema.enums:
            field["enum"] = list(schema.enums[name])
        if name in schema.minimums:
            field["minimum"] = schema.minimums[name]
        if name in schema.maximums:
            field["maximum"] = schema.maximums[name]
        fields[name] = field
    payload = object_schema(fields, [key for key in schema.required if key in fields])
    return object_schema(
        {
            "payload": payload,
            "type": {"type": "string"},
            "event_id": {"type": "string"},
            "at_sec": {"type": "integer"},
        },
        ["payload", "type", "event_id", "at_sec"],
    )


def validate_process_bindings(definition, events, *, resolve_contract=None):
    sources = [
        event_schema(events.require(row["trigger"]["event_type"]))
        for row in definition["rules"]
        if row["trigger"]["kind"] == "event"
    ]
    if not sources:
        raise AuthoringError(
            "unreachable_process",
            definition["process_id"],
            "a process requires an event trigger to create its instances",
        )
    common = deepcopy(sources[0]["properties"]["payload"]["properties"])
    for source in sources[1:]:
        props = source["properties"]["payload"]["properties"]
        common = {
            key: value
            for key, value in common.items()
            if key in props and value == props[key]
        }
    origin = object_schema(
        {
            "payload": object_schema(common),
            "type": {"type": "string"},
            "event_id": {"type": "string"},
            "at_sec": {"type": "integer"},
        }
    )
    for rule in definition["rules"]:
        trigger = rule["trigger"]
        event = event_schema(
            events.require(
                trigger["event_type"]
                if trigger["kind"] == "event"
                else "OrganizationProcessTimerFired"
            )
        )
        if trigger["kind"] == "event":
            for field, expected in trigger.get("payload_equals", {}).items():
                spec = schema_at(
                    event["properties"]["payload"],
                    field.split("."),
                    path=rule["rule_id"] + "/payload_equals",
                )
                validate_value(
                    expected, spec, path=f"{rule['rule_id']}/payload_equals/{field}"
                )
            for field, expected in definition["event_scope"].items():
                validate_value(
                    expected,
                    event["properties"]["payload"]["properties"][field],
                    path=f"{rule['rule_id']}/event_scope/{field}",
                )
        context = {
            "event": event,
            "origin": origin,
            "instance_id": {"type": "string"},
            "organization_ref": {"type": "string"},
            "process_id": {"type": "string"},
            "now_sec": {"type": "integer"},
        }
        for effect in rule.get("effects", []):
            contract = (
                resolve_contract(effect)
                if resolve_contract is not None
                else capability(effect["capability"], kind="command")
            )
            check_binding(
                effect["payload"],
                contract.input_schema,
                context,
                path=f"{rule['rule_id']}/payload",
            )
            check_binding(
                effect["resource_ref"],
                {"type": "string", "minLength": 1},
                context,
                path=f"{rule['rule_id']}/resource_ref",
            )
