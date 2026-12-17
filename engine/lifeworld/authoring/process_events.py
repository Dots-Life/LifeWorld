"""Organization process event admission shares canonical package owner exports."""

from types import SimpleNamespace

from worldengine_sdk import PluginError
from ..apps.package_schema import AppPackageError
from .schema import validate_value
from ..plugins.event_routing import EventRoute, canonical_event_scope, exact
from ..kernel.projection_safety import projection_path_is_engine_internal


def compile_process_routes(definitions, contracts, instances):
    grants, used, routes, filtered = {}, set(), {}, {}
    try:
        for source, runtime in instances.items():
            rows = runtime.binding.get("process_event_grants", [])
            if type(rows) is not list:
                raise ValueError("process_event_grants must be an array")
            for row in rows:
                if type(row) is not dict or set(row) != {
                    "event_type",
                    "organization_ref",
                    "process_id",
                    "fields",
                }:
                    raise ValueError(
                        "process event grant requires event_type, organization_ref, process_id and fields"
                    )
                if any(
                    not exact(row[key])
                    for key in ("event_type", "organization_ref", "process_id")
                ):
                    raise ValueError("process event grant identities must be exact")
                key = row["organization_ref"] + "|" + row["process_id"]
                if (
                    key not in definitions
                    or row["event_type"] not in runtime.event_schemas
                ):
                    raise ValueError(
                        "process event grant requires an installed process and owned event"
                    )
                fields = row["fields"]
                if (
                    type(fields) is not list
                    or not fields
                    or len(set(fields)) != len(fields)
                    or any(
                        not exact(field)
                        or field
                        not in runtime.event_schemas[row["event_type"]]["properties"]
                        or field == "metadata"
                        or projection_path_is_engine_internal(field)
                        for field in fields
                    )
                ):
                    raise ValueError(
                        "process event grant fields must be declared business fields"
                    )
                grant_key = source, row["event_type"], key
                if grant_key in grants:
                    raise ValueError("duplicate process event grant")
                grants[grant_key] = tuple(fields)
        for key, definition in definitions.items():
            subscriptions = definition["event_subscriptions"]
            event_types = {
                row["trigger"]["event_type"]
                for row in definition["rules"]
                if row["trigger"]["kind"] == "event"
            }
            if type(subscriptions) is not dict or set(subscriptions) != event_types:
                raise ValueError(
                    f"{key}: event_subscriptions must exactly bind process event triggers"
                )
            for event, rule in subscriptions.items():
                if (
                    type(rule) is not dict
                    or set(rule) - {"scope", "source_instance_id"}
                    or "scope" not in rule
                ):
                    raise ValueError(f"{key}: invalid event subscription")
                contract = contracts.require(event)
                scope = rule["scope"]
                field = target = ""
                if scope == "package":
                    target = rule.get("source_instance_id")
                    if (
                        not exact(target)
                        or target not in instances
                        or event not in instances[target].event_schemas
                    ):
                        raise ValueError(
                            f"{key}: package subscription requires the actual installed publisher"
                        )
                    grant_key = target, event, key
                    if grant_key not in grants:
                        raise ValueError(
                            f"{key}: publisher has not granted process event access"
                        )
                    fields = grants[grant_key]
                    used.add(grant_key)
                else:
                    if "source_instance_id" in rule:
                        raise ValueError(
                            f"{key}: canonical subscription cannot select a package source"
                        )
                    field, target, fields = canonical_event_scope(
                        contract,
                        scope,
                        {
                            "operator_ref": definition["organization_ref"],
                            "actor_id": definition["organization_ref"],
                        },
                        label=key + "/" + event,
                    )
                if set(definition["event_scope"]) - set(fields):
                    raise ValueError(
                        f"{key}: event_scope must use fields exported to this process"
                    )
                for name, value in definition["event_scope"].items():
                    validate_value(
                        value,
                        {"type": list(contract.payload_schema.properties[name])},
                        path=f"{key}/event_scope/{name}",
                    )
                route = EventRoute(
                    key,
                    event,
                    tuple(fields),
                    scope,
                    field,
                    target,
                    {
                        name: [value]
                        for name, value in definition["event_scope"].items()
                    },
                )
                routes.setdefault(event, []).append(route)
                schema = contract.payload_schema
                filtered[key, event] = SimpleNamespace(
                    payload_schema=SimpleNamespace(
                        properties={
                            name: value
                            for name, value in schema.properties.items()
                            if name in fields
                        },
                        required=tuple(
                            name for name in schema.required if name in fields
                        ),
                        **{
                            name: {
                                k: v
                                for k, v in getattr(schema, name).items()
                                if k in fields
                            }
                            for name in (
                                "value_schemas",
                                "enums",
                                "minimums",
                                "maximums",
                            )
                        },
                    )
                )
        if set(grants) != used:
            raise ValueError(
                "every publisher process event grant must match a process subscription"
            )
    except (PluginError, ValueError, TypeError) as exc:
        raise AppPackageError(str(exc)) from exc
    return routes, filtered


class ProcessEventSchemas:
    def __init__(self, contracts, filtered, key):
        self.contracts, self.filtered, self.key = contracts, filtered, key

    def require(self, event):
        if event == "OrganizationProcessTimerFired":
            return self.contracts.require(event)
        return self.filtered[self.key, event]
