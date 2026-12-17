"""Compile two-sided package event routes before any handler can run."""

from copy import deepcopy
from dataclasses import dataclass
import math

from worldengine_sdk import PluginError
from lifeworld.authoring.schema import validate_value
from lifeworld.kernel.projection_safety import (
    projection_path_is_engine_internal,
    strip_engine_internal_projection,
)


DELIVERY_FIELDS = frozenset(
    {
        "type",
        "payload",
        "event_id",
        "at_sec",
        "commit_seq",
        "correlation_id",
        "causation_id",
        "source",
        "producer_instance_id",
    }
)


def exact(value):
    return (
        type(value) is str
        and bool(value)
        and value == value.strip()
        and not any(c in value for c in "*?[]")
    )


def reject(message):
    raise PluginError("invalid_event_subscription", message)


@dataclass(frozen=True)
class EventRoute:
    instance_id: str
    event_type: str
    fields: tuple[str, ...]
    scope: str
    field: str
    target: str
    where: dict
    payload_schema: dict | None = None

    def project(self, event):
        if self.scope == "package":
            if (
                event.source != "system:plugins"
                or event.aggregate_ref != "plugin:" + self.target
            ):
                return None
        elif self.field and event.payload.get(self.field) != self.target:
            return None
        if any(
            event.payload.get(field) not in values
            for field, values in self.where.items()
        ):
            return None
        payload = strip_engine_internal_projection(
            {
                field: event.payload[field]
                for field in self.fields
                if field in event.payload
            }
        )
        if self.payload_schema is not None:
            validate_value(
                payload, self.payload_schema, path="event_delivery/" + self.event_type
            )
        return dict(
            type=event.type,
            payload=payload,
            event_id=event.event_id,
            at_sec=event.at_sec,
            commit_seq=event.commit_seq,
            correlation_id=event.correlation_id,
            causation_id=event.causation_id,
            source=event.source,
            producer_instance_id=self.target if self.scope == "package" else "",
        )

    def describe(self):
        return dict(
            instance_id=self.instance_id,
            event_type=self.event_type,
            scope=self.scope,
            field=self.field,
            target=self.target,
            fields=list(self.fields),
            where=deepcopy(self.where),
            payload_schema=deepcopy(self.payload_schema),
        )


def canonical_event_scope(contract, scope, binding, *, label):
    """One owner export and actual principal rule for every content host."""
    delivery = contract.package_delivery if contract else None
    if delivery is None:
        reject(f"{label}: owner has not exported this signal to packages")
    field = target = ""
    if scope == "public":
        if not delivery.public:
            reject(f"{label}: signal is not public")
    elif scope in {"organization", "app", "subject"}:
        field = getattr(delivery, scope + "_field")
        target = binding.get(
            {"organization": "operator_ref", "app": "app_id", "subject": "actor_id"}[
                scope
            ]
        )
        if not field or not exact(target):
            reject(
                f"{label}: scope requires an owner export and an exact bound principal"
            )
    else:
        reject(f"{label}: unknown event scope")
    return field, target, delivery.fields


def compile_event_routes(instances, contracts, declarations):
    """No subscriptions, records, or event contracts are mutated by preflight."""
    grants = {}
    for source, runtime in instances.items():
        rows = runtime.binding.get("event_grants", [])
        if type(rows) is not list:
            reject(f"{source}: event_grants must be an array")
        for row in rows:
            if type(row) is not dict or set(row) != {
                "event_type",
                "subscriber_instance_id",
                "fields",
            }:
                reject(
                    f"{source}: event grant requires event_type, subscriber_instance_id and fields"
                )
            event, target, fields = (
                row["event_type"],
                row["subscriber_instance_id"],
                row["fields"],
            )
            if (
                not exact(event)
                or event not in runtime.event_schemas
                or not exact(target)
                or target not in instances
            ):
                reject(
                    f"{source}: event grant must name an owned event and installed subscriber"
                )
            if (
                type(fields) is not list
                or not fields
                or any(
                    not exact(field)
                    or field not in runtime.event_schemas[event]["properties"]
                    or projection_path_is_engine_internal(field)
                    or field == "metadata"
                    for field in fields
                )
                or len(set(fields)) != len(fields)
            ):
                reject(
                    f"{source}: event grant fields must be unique declared business fields"
                )
            key = source, event, target
            if key in grants:
                reject(f"{source}: duplicate event grant")
            grants[key] = tuple(fields)
    routes = {}
    used_grants = set()
    for instance, runtime in instances.items():
        subscriptions = runtime.binding.get("event_subscriptions", {})
        if type(subscriptions) is not dict or set(subscriptions) != set(
            runtime.plugin.events
        ):
            reject(
                f"{instance}: event_subscriptions must exactly bind all declared event handlers"
            )
        for event, rule in subscriptions.items():
            if type(rule) is not dict or set(rule) - {
                "scope",
                "source_instance_id",
                "where",
                "payload_schema",
            }:
                reject(f"{instance}/{event}: unknown subscription field")
            scope = rule.get("scope")
            if type(scope) is not str:
                reject(f"{instance}/{event}: event scope must be a string")
            field = target = ""
            if scope == "package":
                target = rule.get("source_instance_id")
                if (
                    not exact(target)
                    or target not in instances
                    or event not in instances[target].event_schemas
                ):
                    reject(
                        f"{instance}/{event}: source instance must own the declared event"
                    )
                if (
                    event not in declarations
                    or declarations[event][0] != instances[target].package_id
                ):
                    reject(
                        f"{instance}/{event}: event publisher does not match its registered owner"
                    )
                if target == instance:
                    fields = tuple(instances[target].event_schemas[event]["properties"])
                else:
                    key = target, event, instance
                    if key not in grants:
                        reject(
                            f"{instance}/{event}: publisher has not granted this subscriber"
                        )
                    fields = grants[key]
                    used_grants.add(key)
            else:
                if "source_instance_id" in rule:
                    reject(
                        f"{instance}/{event}: canonical signals cannot name a package source"
                    )
                contract = contracts.get(event)
                field, target, fields = canonical_event_scope(
                    contract, scope, runtime.binding, label=f"{instance}/{event}"
                )
            accepted_schema = rule.get("payload_schema")
            if accepted_schema is not None:
                from lifeworld.authoring.schema import validate_schema
                from .schema_compatibility import require_compatible

                if scope != "package":
                    reject(
                        f"{instance}/{event}: payload_schema requires an explicit package publisher"
                    )
                try:
                    validate_schema(
                        accepted_schema, path=f"{instance}/{event}/payload_schema"
                    )
                    emitted = instances[target].event_schemas[event]
                    provided = {
                        "type": "object",
                        "properties": {
                            key: emitted["properties"][key] for key in fields
                        },
                        "required": [
                            key for key in emitted.get("required", []) if key in fields
                        ],
                        "additionalProperties": False,
                    }
                    require_compatible(provided, accepted_schema)
                except ValueError as exc:
                    reject(
                        f"{target} -> {instance}/{event}: incompatible subscriber contract: {exc}"
                    )
            where = rule.get("where", {})
            if type(where) is not dict or set(where) - set(fields):
                reject(f"{instance}/{event}: filters must name delivered fields")
            for name, values in where.items():
                if (
                    type(values) is not list
                    or not 1 <= len(values) <= 256
                    or any(
                        type(value) not in (str, int, float, bool)
                        or (type(value) is float and not math.isfinite(value))
                        for value in values
                    )
                ):
                    reject(
                        f"{instance}/{event}: filter values must be a bounded array of exact scalar values"
                    )
                value_schema = (
                    instances[target].event_schemas[event]["properties"][name]
                    if scope == "package"
                    else {"type": list(contract.payload_schema.properties[name])}
                )
                try:
                    for value in values:
                        validate_value(
                            value,
                            value_schema,
                            path=f"event_subscriptions/{event}/where/{name}",
                        )
                except ValueError as exc:
                    reject(str(exc))
            routes.setdefault(event, []).append(
                EventRoute(
                    instance,
                    event,
                    tuple(fields),
                    scope,
                    field,
                    target,
                    deepcopy(where),
                    deepcopy(accepted_schema),
                )
            )
    if set(grants) - used_grants:
        reject(
            "every publisher event grant must match an explicit subscription from that instance"
        )
    return routes
