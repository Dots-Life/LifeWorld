"""Closed declarative state machines owned by Organization Packages.

Organizations may have different service rhythms, customer-support behavior, and
scripted storylines.  They share only the World clock, event contracts, and the
Kernel single-writer path; this module deliberately does not impose one global
business state machine on Apps.
"""

from __future__ import annotations

from copy import deepcopy
from hashlib import sha256
from fnmatch import fnmatchcase
from typing import Any

from .apps.package_schema import AppPackageError
from .authoring.expressions import resolve
from .authoring.process_capabilities import permission_key, process_contract
from .authoring.event_bindings import validate_process_bindings
from .authoring.process_events import compile_process_routes, ProcessEventSchemas
from .core.base_system import BaseSystem
from .core.events import CATEGORY_SYSTEM, ENGINE_VERSION, Event
from .kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest


ORGANIZATION_PROCESS_SCHEMA_ID = "lifeworld.organization-process"
PROCESS_TRANSITIONED = "OrganizationProcessTransitioned"
PROCESS_TIMER_FIRED = "OrganizationProcessTimerFired"
PROCESS_EVENT_HANDLED = "OrganizationProcessEventHandled"


def _exact_fields(value: dict[str, Any], allowed: set[str], *, label: str) -> None:
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise AppPackageError(f"unknown {label} fields: {unknown}")


def _strings(value: Any, *, label: str, non_empty: bool = False) -> list[str]:
    if not isinstance(value, list) or not all(
        isinstance(item, str) and item.strip() for item in value
    ):
        raise AppPackageError(f"{label} must contain non-empty strings")
    result = [item.strip() for item in value]
    if non_empty and not result:
        raise AppPackageError(f"{label} must not be empty")
    if len(result) != len(set(result)):
        raise AppPackageError(f"{label} cannot contain duplicates")
    return result


def validate_organization_processes(
    value: dict[str, Any], *, reference: str
) -> dict[str, Any]:
    """Validate and normalize a non-executable Organization process document."""

    if not isinstance(value, dict):
        raise AppPackageError(f"{reference}: processes must be an object")
    _exact_fields(
        value,
        {
            "schema_id",
            "engine_version",
            "organization_ref",
            "permissions",
            "processes",
        },
        label=f"{reference} processes",
    )
    if value.get("schema_id") != ORGANIZATION_PROCESS_SCHEMA_ID:
        raise AppPackageError(f"{reference}: invalid Organization process schema_id")
    if value.get("engine_version") != ENGINE_VERSION:
        raise AppPackageError(
            f"{reference}: invalid Organization process engine_version"
        )
    organization_ref = str(value.get("organization_ref", "")).strip()
    if not organization_ref:
        raise AppPackageError(f"{reference}: processes require organization_ref")

    permissions = value.get("permissions")
    if not isinstance(permissions, list):
        raise AppPackageError(f"{reference}: process permissions must be a list")
    permission_scopes: dict[str, list[str]] = {}
    for index, permission in enumerate(permissions):
        if not isinstance(permission, dict):
            raise AppPackageError(
                f"{reference}: process permission {index} must be an object"
            )
        _exact_fields(
            permission,
            {"capability", "resource_patterns", "instance_id"},
            label=f"{reference} process permission {index}",
        )
        capability = str(permission.get("capability", "")).strip()
        patterns = _strings(
            permission.get("resource_patterns"),
            label=f"{reference} process permission {index}.resource_patterns",
            non_empty=True,
        )
        if "instance_id" in permission:
            instance = permission["instance_id"]
            if (
                type(instance) is not str
                or not instance
                or instance != instance.strip()
            ):
                raise AppPackageError(
                    f"{reference}: permission requires exact instance_id"
                )
        if not capability or permission_key(permission) in permission_scopes:
            raise AppPackageError(
                f"{reference}: process capabilities must be non-empty and unique"
            )
        permission_scopes[permission_key(permission)] = patterns

    processes = value.get("processes")
    if not isinstance(processes, list) or not processes:
        raise AppPackageError(f"{reference}: processes must be a non-empty list")
    process_ids: set[str] = set()
    for process_index, process in enumerate(processes):
        if not isinstance(process, dict):
            raise AppPackageError(
                f"{reference}: process {process_index} must be an object"
            )
        _exact_fields(
            process,
            {
                "process_id",
                "initial_state",
                "states",
                "rules",
                "instance_key",
                "event_scope",
                "event_subscriptions",
            },
            label=f"{reference} process {process_index}",
        )
        instance = process.get("instance_key")
        if not (
            (type(instance) is str and instance and not instance.startswith("$"))
            or (
                type(instance) is dict
                and set(instance) == {"$ref"}
                and type(instance["$ref"]) is str
            )
        ):
            raise AppPackageError(
                f"{reference}: explicit literal or event reference instance_key required"
            )
        if type(process.get("event_subscriptions")) is not dict:
            raise AppPackageError(f"{reference}: explicit event_subscriptions required")
        scope = process.get("event_scope")
        if (
            type(scope) is not dict
            or not scope
            or any(
                type(k) is not str or not k or type(v) not in (str, int, bool)
                for k, v in scope.items()
            )
        ):
            raise AppPackageError(
                f"{reference}: non-empty event_scope must match declared event fields"
            )
        process_id = str(process.get("process_id", "")).strip()
        if not process_id or process_id in process_ids:
            raise AppPackageError(f"{reference}: process_id values must be unique")
        process_ids.add(process_id)
        states = _strings(
            process.get("states"),
            label=f"{reference} process {process_id}.states",
            non_empty=True,
        )
        if str(process.get("initial_state", "")) not in states:
            raise AppPackageError(
                f"{reference}: process {process_id} has invalid initial_state"
            )
        rules = process.get("rules")
        if not isinstance(rules, list) or not rules:
            raise AppPackageError(
                f"{reference}: process {process_id}.rules must not be empty"
            )
        rule_ids: set[str] = set()
        for rule_index, rule in enumerate(rules):
            if not isinstance(rule, dict):
                raise AppPackageError(
                    f"{reference}: process rule {rule_index} must be an object"
                )
            _exact_fields(
                rule,
                {
                    "rule_id",
                    "from_state",
                    "trigger",
                    "to_state",
                    "effects",
                    "timers",
                },
                label=f"{reference} process {process_id} rule {rule_index}",
            )
            rule_id = str(rule.get("rule_id", "")).strip()
            if not rule_id or rule_id in rule_ids:
                raise AppPackageError(
                    f"{reference}: rule_id values must be unique per process"
                )
            rule_ids.add(rule_id)
            if (
                rule.get("from_state") not in states
                or rule.get("to_state") not in states
            ):
                raise AppPackageError(
                    f"{reference}: rule {rule_id} references an unknown state"
                )
            trigger = rule.get("trigger")
            if not isinstance(trigger, dict):
                raise AppPackageError(
                    f"{reference}: rule {rule_id}.trigger must be an object"
                )
            kind = str(trigger.get("kind", ""))
            if kind == "event":
                _exact_fields(
                    trigger,
                    {"kind", "event_type", "payload_equals"},
                    label=f"{reference} rule {rule_id} event trigger",
                )
                if not str(trigger.get("event_type", "")).strip():
                    raise AppPackageError(
                        f"{reference}: rule {rule_id} requires event_type"
                    )
                if not isinstance(trigger.get("payload_equals") or {}, dict):
                    raise AppPackageError(
                        f"{reference}: rule {rule_id}.payload_equals must be an object"
                    )
            elif kind == "timer":
                _exact_fields(
                    trigger,
                    {"kind", "timer_id"},
                    label=f"{reference} rule {rule_id} timer trigger",
                )
                if not str(trigger.get("timer_id", "")).strip():
                    raise AppPackageError(
                        f"{reference}: rule {rule_id} requires timer_id"
                    )
            else:
                raise AppPackageError(
                    f"{reference}: rule {rule_id} has invalid trigger kind"
                )

            effects = rule.get("effects") or []
            if not isinstance(effects, list):
                raise AppPackageError(
                    f"{reference}: rule {rule_id}.effects must be a list"
                )
            for effect_index, effect in enumerate(effects):
                if not isinstance(effect, dict):
                    raise AppPackageError(
                        f"{reference}: rule {rule_id} effect must be an object"
                    )
                _exact_fields(
                    effect,
                    {"capability", "payload", "resource_ref", "instance_id"},
                    label=f"{reference} rule {rule_id} effect {effect_index}",
                )
                capability = str(effect.get("capability", "")).strip()
                if "instance_id" in effect:
                    instance = effect["instance_id"]
                    if (
                        type(instance) is not str
                        or not instance
                        or instance != instance.strip()
                    ):
                        raise AppPackageError(
                            f"{reference}: effect requires exact instance_id"
                        )
                if permission_key(effect) not in permission_scopes:
                    raise AppPackageError(
                        f"{reference}: rule {rule_id} uses undeclared capability "
                        f"{capability!r}"
                    )
                if not isinstance(effect.get("payload"), dict):
                    raise AppPackageError(
                        f"{reference}: rule {rule_id} effect payload must be an object"
                    )
                if not str(effect.get("resource_ref", "")).strip():
                    raise AppPackageError(
                        f"{reference}: rule {rule_id} effect requires resource_ref"
                    )

            timers = rule.get("timers") or []
            if not isinstance(timers, list):
                raise AppPackageError(
                    f"{reference}: rule {rule_id}.timers must be a list"
                )
            timer_ids: set[str] = set()
            for timer in timers:
                if not isinstance(timer, dict):
                    raise AppPackageError(
                        f"{reference}: rule {rule_id} timer must be an object"
                    )
                _exact_fields(
                    timer,
                    {"timer_id", "after_seconds"},
                    label=f"{reference} rule {rule_id} timer",
                )
                timer_id = str(timer.get("timer_id", "")).strip()
                delay = timer.get("after_seconds")
                if (
                    not timer_id
                    or timer_id in timer_ids
                    or isinstance(delay, bool)
                    or not isinstance(delay, int)
                    or delay <= 0
                ):
                    raise AppPackageError(
                        f"{reference}: rule {rule_id} has invalid timer"
                    )
                timer_ids.add(timer_id)
    return deepcopy(value)


def _path_value(value: dict[str, Any], path: str) -> Any:
    current: Any = value
    for part in path.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


class OrganizationProcessHost(BaseSystem):
    """Event-driven, instance-isolated processes with revision-bound timers."""

    name = "organization_processes"

    def __init__(self, ctx):
        super().__init__(ctx)
        self._definitions = {}
        self._states = {}
        self._pending = []
        self._handled = []
        self._handled_set = set()
        self._event_types = set()
        self._event_routes = {}
        self._pending_ids = set()
        self._failures = []
        self._coverage = {}

    def register(self):
        self.ctx.kernel.registry.register_command(
            "organization.process.advance", self._plan_advance
        )
        self.ctx.kernel.registry.register_command(
            "organization.process.timer.fire", self._plan_timer
        )
        self.ctx.kernel.registry.register_command(
            "organization.process.event.ack", self._plan_ack
        )
        self.ctx.bus.subscribe(
            PROCESS_EVENT_HANDLED,
            self._apply_ack,
            priority=0,
            subscriber_name=self.name,
        )
        self.ctx.bus.subscribe_all(
            self._observe, priority=9000, subscriber_name=self.name
        )
        self.ctx.bus.subscribe(
            PROCESS_TRANSITIONED,
            self._apply_transition,
            priority=0,
            subscriber_name=self.name,
        )

    @staticmethod
    def _key(organization_ref, process_id):
        return f"{organization_ref}|{process_id}"

    @staticmethod
    def _instance_key(key, instance_id):
        # JSON tuple encoding avoids collisions in author-supplied record IDs.
        import json

        return json.dumps([key, instance_id], ensure_ascii=False, separators=(",", ":"))

    def _state(self, key, instance_id):
        return self._states.get(
            self._instance_key(key, instance_id),
            {
                "state": self._definitions[key]["initial_state"],
                "revision": 0,
                "origin": {},
                "last_trigger_id": "",
            },
        )

    def configure(self, declarations):
        if self._definitions:
            raise AppPackageError("Organization processes are already configured")
        definitions, event_types, coverage = {}, set(), {}
        for declaration in declarations:
            value = validate_organization_processes(
                declaration, reference=str(declaration.get("organization_ref", ""))
            )
            org = value["organization_ref"]
            permissions = {
                permission_key(row): tuple(row["resource_patterns"])
                for row in value["permissions"]
            }
            for permission in value["permissions"]:
                process_contract(self.ctx, permission)
            for process in value["processes"]:
                key = self._key(org, process["process_id"])
                if key in definitions:
                    raise AppPackageError(f"duplicate Organization process {key}")
                definition = deepcopy(process)
                definition.update(organization_ref=org, permissions=permissions)
                for rule in process["rules"]:
                    trigger = rule["trigger"]
                    if trigger["kind"] == "event":
                        contract = self.ctx.bus.contracts.require(trigger["event_type"])
                        fields = contract.payload_schema.properties
                        for field in process["event_scope"]:
                            if field not in fields:
                                raise AppPackageError(
                                    f"{key}: event scope {field!r} is not declared by {trigger['event_type']}"
                                )
                        instance = process["instance_key"]
                        if type(instance) is dict:
                            path = instance.get("$ref", "")
                            if (
                                not path.startswith("event.payload.")
                                or path.removeprefix("event.payload.") not in fields
                            ):
                                raise AppPackageError(
                                    f"{key}: instance_key must select a declared top-level event payload field"
                                )
                        event_types.add(trigger["event_type"])
                    for effect in rule.get("effects", []):
                        process_contract(
                            self.ctx,
                            effect,
                            organization_ref=org,
                            process_id=process["process_id"],
                        )
                        resource = effect["resource_ref"]
                        if (
                            "instance_id" in effect
                            and resource != "plugin:" + effect["instance_id"]
                        ):
                            raise AppPackageError(
                                f"{org}: package process resource must name its exact target instance"
                            )
                        if type(resource) is str and not any(
                            fnmatchcase(resource, p)
                            for p in permissions[permission_key(effect)]
                        ):
                            raise AppPackageError(
                                f"{org}: process effect resource {resource!r} is outside its declared scope"
                            )
                definitions[key] = definition
                coverage[key] = {rule["rule_id"]: 0 for rule in process["rules"]}
        instances = (
            self.ctx.get_system("plugins").instances
            if self.ctx.has_system("plugins")
            else {}
        )
        routes, schemas = compile_process_routes(
            definitions, self.ctx.bus.contracts, instances
        )
        for key, definition in definitions.items():
            for event in definition["event_subscriptions"]:
                instance = definition["instance_key"]
                if (
                    type(instance) is dict
                    and instance["$ref"].removeprefix("event.payload.")
                    not in schemas[key, event].payload_schema.properties
                ):
                    raise AppPackageError(
                        f"{key}: instance_key must use a field exported to this process"
                    )
            validate_process_bindings(
                definition,
                ProcessEventSchemas(self.ctx.bus.contracts, schemas, key),
                resolve_contract=lambda effect: process_contract(self.ctx, effect),
            )
        self._event_routes = routes
        if definitions:
            event_types.add(PROCESS_TIMER_FIRED)
        self._definitions, self._event_types, self._coverage = (
            definitions,
            event_types,
            coverage,
        )

    def _observe(self, event):
        if (
            not event.event_id
            or event.event_id in self._handled_set
            or event.event_id in self._pending_ids
        ):
            return
        deliveries = []
        if event.type == PROCESS_TIMER_FIRED:
            key = self._key(
                event.payload["organization_ref"], event.payload["process_id"]
            )
            if key in self._definitions:
                deliveries.append(
                    dict(process_key=key, event=deepcopy(event.to_dict()))
                )
        else:
            for route in self._event_routes.get(event.type, ()):
                projected = route.project(event)
                if projected is not None:
                    deliveries.append(
                        dict(process_key=route.instance_id, event=projected)
                    )
        if deliveries:
            self._pending.append(dict(event_id=event.event_id, deliveries=deliveries))
            self._pending_ids.add(event.event_id)

    def _apply_transition(self, event):
        p = event.payload
        key = self._key(p["organization_ref"], p["process_id"])
        if key not in self._definitions:
            raise RuntimeError(f"transition references unknown process {key}")
        current = self._state(key, p["instance_id"])
        if (
            current["state"] != p["from_state"]
            or current["revision"] + 1 != p["revision"]
        ):
            raise RuntimeError(f"process {key} transition revision mismatch")
        self._states[self._instance_key(key, p["instance_id"])] = {
            "state": p["to_state"],
            "revision": p["revision"],
            "origin": deepcopy(p["origin"]),
            "last_trigger_id": p["trigger_id"],
        }
        self._coverage[key][p["rule_id"]] += 1

    def poll(self, now_sec):
        decisions = 0
        while self._pending:
            pending = deepcopy(self._pending[0])
            event_id = pending["event_id"]
            failures = []
            for delivery in pending["deliveries"]:
                key, event = delivery["process_key"], delivery["event"]
                definition = self._definitions[key]
                payload = event["payload"]
                timer = event["type"] == PROCESS_TIMER_FIRED
                if timer:
                    if (
                        payload["organization_ref"] != definition["organization_ref"]
                        or payload["process_id"] != definition["process_id"]
                    ):
                        continue
                    instance_id = payload["instance_id"]
                else:
                    candidates = [
                        r
                        for r in definition["rules"]
                        if r["trigger"]["kind"] == "event"
                        and r["trigger"]["event_type"] == event["type"]
                    ]
                    if not candidates or not all(
                        payload.get(field) == expected
                        for field, expected in definition["event_scope"].items()
                    ):
                        continue
                    instance_id = resolve(definition["instance_key"], {"event": event})
                    if type(instance_id) is not str or not instance_id:
                        raise AppPackageError(
                            f"{key}: event instance key must resolve to a non-empty string"
                        )
                current = self._state(key, instance_id)
                if current["last_trigger_id"] == event_id:
                    continue
                if timer and current["revision"] != payload["revision"]:
                    continue
                matches = [
                    r
                    for r in definition["rules"]
                    if r["from_state"] == current["state"]
                    and self._matches(r["trigger"], event)
                ]
                if len(matches) > 1:
                    raise AppPackageError(f"{key}: ambiguous rules for {event_id}")
                if matches:
                    rejection = self._execute_rule(
                        definition, matches[0], event, instance_id, current, now_sec
                    )
                    if rejection is not None:
                        failures.append(rejection)
                    decisions += 1
            acknowledged = self.ctx.kernel.execute_batch(
                (
                    CommandEnvelope(
                        "organization.process.event.ack",
                        {"trigger_id": event_id, "failures": failures},
                        source="system:organization_processes",
                        aggregate_ref="organization-process-event:" + event_id,
                    ),
                )
            )
            if not acknowledged.ok:
                self.ctx.kernel.ensure_healthy()
                raise RuntimeError(
                    f"organization process acknowledgement rejected: {acknowledged.error_code}"
                )
            decisions += 1
        return decisions

    @staticmethod
    def _matches(trigger, event):
        if trigger["kind"] == "timer":
            return (
                event["type"] == PROCESS_TIMER_FIRED
                and trigger["timer_id"] == event["payload"]["timer_id"]
            )
        return event["type"] == trigger["event_type"] and all(
            _path_value(event["payload"], path) == expected
            for path, expected in trigger.get("payload_equals", {}).items()
        )

    def _execute_rule(self, definition, rule, event, instance_id, current, now_sec):
        org, process_id, trigger_id = (
            definition["organization_ref"],
            definition["process_id"],
            event["event_id"],
        )
        origin = current["origin"] or event
        context = {
            "event": event,
            "origin": origin,
            "organization_ref": org,
            "process_id": process_id,
            "instance_id": instance_id,
            "now_sec": now_sec,
        }
        commands = []
        for index, effect in enumerate(rule.get("effects", [])):
            name = effect["capability"]
            resource = resolve(effect["resource_ref"], context)
            if type(resource) is not str or not any(
                fnmatchcase(resource, p)
                for p in definition["permissions"][permission_key(effect)]
            ):
                raise AppPackageError(
                    f"{org}/{process_id}: effect resource is outside declared scope"
                )
            inputs = resolve(effect["payload"], context)
            contract = process_contract(
                self.ctx, effect, organization_ref=org, process_id=process_id
            )
            contract.validate_input(inputs)
            from .authoring.access import payload_resource_refs

            for derived_ref in (
                () if "instance_id" in effect else payload_resource_refs(name, inputs)
            ):
                if not any(
                    fnmatchcase(alias, pattern)
                    for alias in self.ctx.kernel.resource_aliases(derived_ref)
                    for pattern in definition["permissions"][permission_key(effect)]
                ):
                    raise AppPackageError(
                        f"{org}/{process_id}: payload resource is outside declared scope"
                    )
            commands.append(
                (
                    effect.get("instance_id"),
                    contract,
                    CommandEnvelope(
                        name,
                        inputs,
                        actor_ref=org,
                        source=f"organization:{org}:process:{process_id}",
                        aggregate_ref=resource,
                        authorization={
                            "_tenant_mode": "provider_portal",
                            "_tenant_operator_ref": org,
                            "_organization_process_id": process_id,
                        },
                        idempotency_key=f"{trigger_id}:{process_id}:{instance_id}:{index}",
                        correlation_id=trigger_id,
                    ),
                )
            )
        instance_ref = self._instance_key(self._key(org, process_id), instance_id)
        advance = CommandEnvelope(
            "organization.process.advance",
            {
                "organization_ref": org,
                "process_id": process_id,
                "rule_id": rule["rule_id"],
                "instance_id": instance_id,
                "from_state": current["state"],
                "to_state": rule["to_state"],
                "revision": current["revision"] + 1,
                "origin": deepcopy(origin),
                "trigger_id": trigger_id,
                "timers": deepcopy(rule.get("timers", [])),
            },
            actor_ref=org,
            source=f"organization:{org}:process:{process_id}",
            aggregate_ref="organization-process:" + instance_ref,
            idempotency_key=f"{trigger_id}:{process_id}:{instance_id}",
            correlation_id=trigger_id,
        )

        def execute(transaction):
            from worldengine_sdk import PluginError

            for instance_id, contract, command in commands:
                if instance_id is None:
                    output = transaction.command(command)
                else:
                    runtime = self.ctx.get_system("plugins").instances[instance_id]
                    try:
                        output = runtime.invoke_process_command(
                            command.kind,
                            command.payload,
                            organization_ref=org,
                            process_id=process_id,
                            transaction=transaction,
                            request_id=trigger_id,
                            idempotency_key=command.idempotency_key,
                        )
                    except PluginError as exc:
                        raise CommandRejected(exc.code, exc.message) from exc
                contract.validate_output(output)
            return transaction.command(advance)

        result = self.ctx.kernel.execute_transaction(
            execute,
            request_id=f"organization-process:{trigger_id}:{sha256(instance_ref.encode()).hexdigest()}",
        )
        if not result.ok:
            if self.ctx.kernel.faulted:
                self.ctx.kernel.ensure_healthy()
            # A business rejection leaves the process unchanged. The author
            # acceptance report must account for it; never fabricate completion.
            return {
                "organization_ref": org,
                "process_id": process_id,
                "instance_id": instance_id,
                "rule_id": rule["rule_id"],
                "trigger_id": trigger_id,
                "error_code": result.error_code,
                "at_sec": now_sec,
            }
        return None

    def _plan_ack(self, command):
        p = command.payload
        if p["trigger_id"] not in self._pending_ids:
            raise CommandRejected(
                "process_event_not_pending", "process input is not pending"
            )
        if any(row["trigger_id"] != p["trigger_id"] for row in p["failures"]):
            raise CommandRejected(
                "process_failure_identity", "failure does not belong to this input"
            )
        return CommandPlan(
            {"handled": p["trigger_id"]},
            (
                Event(
                    PROCESS_EVENT_HANDLED,
                    deepcopy(p),
                    "system:organization_processes",
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(command.aggregate_ref,),
        )

    def _apply_ack(self, event):
        trigger_id = event.payload["trigger_id"]
        self._pending = [row for row in self._pending if row["event_id"] != trigger_id]
        self._pending_ids.discard(trigger_id)
        if trigger_id not in self._handled_set:
            self._remember(trigger_id)
            self._failures.extend(deepcopy(event.payload["failures"]))

    def _plan_advance(self, command):
        p = command.payload
        key = self._key(p["organization_ref"], p["process_id"])
        if key not in self._definitions:
            raise CommandRejected(
                "organization_process_not_found", "Organization process unavailable"
            )
        current = self._state(key, p["instance_id"])
        if (
            current["state"] != p["from_state"]
            or current["revision"] + 1 != p["revision"]
        ):
            raise CommandRejected(
                "organization_process_state_conflict",
                "Process state changed before transition",
            )
        rule = next(
            (
                r
                for r in self._definitions[key]["rules"]
                if r["rule_id"] == p["rule_id"]
            ),
            None,
        )
        if (
            rule is None
            or rule["from_state"] != p["from_state"]
            or rule["to_state"] != p["to_state"]
            or rule.get("timers", []) != p["timers"]
        ):
            raise CommandRejected(
                "organization_process_rule_mismatch",
                "Transition does not match declared rule",
            )
        timer_payload = {
            k: deepcopy(p[k])
            for k in (
                "organization_ref",
                "process_id",
                "instance_id",
                "revision",
                "origin",
            )
        }
        timer_payload["expected_state"] = p["to_state"]
        schedules = tuple(
            ScheduleRequest(
                due_sec=self.ctx.clock.seconds() + timer["after_seconds"],
                command=CommandEnvelope(
                    "organization.process.timer.fire",
                    {**timer_payload, "timer_id": timer["timer_id"]},
                    actor_ref=p["organization_ref"],
                    source=command.source,
                    aggregate_ref=command.aggregate_ref,
                    correlation_id=p["trigger_id"],
                ),
                owner_system=self.name,
                dedupe_key=f"{command.aggregate_ref}:{p['revision']}:{timer['timer_id']}",
            )
            for timer in p["timers"]
        )
        transition = {k: deepcopy(v) for k, v in p.items() if k != "timers"}
        return CommandPlan(
            {
                "process_id": p["process_id"],
                "state": p["to_state"],
                "instance_id": p["instance_id"],
            },
            (
                Event(
                    PROCESS_TRANSITIONED,
                    transition,
                    f"system:{self.name}",
                    CATEGORY_SYSTEM,
                ),
            ),
            schedules=schedules,
            changed_refs=(command.aggregate_ref,),
        )

    def _plan_timer(self, command):
        p = command.payload
        key = self._key(p["organization_ref"], p["process_id"])
        if key not in self._definitions:
            raise CommandRejected(
                "organization_process_not_found", "Organization process unavailable"
            )
        current = self._state(key, p["instance_id"])
        if (
            current["state"] != p["expected_state"]
            or current["revision"] != p["revision"]
        ):
            return CommandPlan(
                {"process_id": p["process_id"], "ignored": True}, changed_refs=()
            )
        return CommandPlan(
            {"process_id": p["process_id"], "timer_id": p["timer_id"]},
            (
                Event(
                    PROCESS_TIMER_FIRED,
                    deepcopy(p),
                    f"system:{self.name}",
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(),
        )

    def _remember(self, trigger_id):
        self._handled.append(trigger_id)
        self._handled_set.add(trigger_id)
        if len(self._handled) > 10000:
            self._handled_set.discard(self._handled.pop(0))

    def state(self, organization_ref, process_id, instance_id=None):
        key = self._key(organization_ref, process_id)
        if instance_id is None:
            instance_id = self._definitions[key]["instance_key"]
            if type(instance_id) is not str:
                raise ValueError("per-record processes require instance_id")
        return self._state(key, instance_id)["state"]

    def report(self):
        return {
            "instances": deepcopy(self._states),
            "rule_coverage": deepcopy(self._coverage),
            "event_routes": [
                route.describe()
                for event in sorted(self._event_routes)
                for route in self._event_routes[event]
            ],
            "rejections": deepcopy(self._failures),
        }

    def snapshot(self):
        return {
            "states": deepcopy(self._states),
            "pending": deepcopy(self._pending),
            "handled": list(self._handled),
            "coverage": deepcopy(self._coverage),
            "failures": deepcopy(self._failures),
        }

    def _validate_stored_delivery(self, key, event):
        if event.get("type") == PROCESS_TIMER_FIRED:
            payload = event.get("payload", {})
            if (
                self._key(
                    payload.get("organization_ref", ""), payload.get("process_id", "")
                )
                != key
            ):
                raise ValueError("process timer audience differs")
            return
        routes = [
            route
            for route in self._event_routes.get(event.get("type"), ())
            if route.instance_id == key
        ]
        payload = event.get("payload")
        if len(routes) != 1 or type(payload) is not dict:
            raise ValueError("process input has no declared event route")
        route = routes[0]
        if (
            set(payload) - set(route.fields)
            or route.field
            and payload.get(route.field) != route.target
            or any(
                payload.get(name) not in values for name, values in route.where.items()
            )
            or route.scope == "package"
            and (
                event.get("source") != "system:plugins"
                or event.get("producer_instance_id") != route.target
            )
        ):
            raise ValueError(
                "process input exceeds its declared event audience or fields"
            )

    def restore(self, state):
        import json

        required = {"states", "pending", "handled", "coverage", "failures"}
        if set(state) != required:
            raise ValueError("invalid organization process snapshot fields")
        for encoded, row in state["states"].items():
            key, instance = json.loads(encoded)
            if (
                key not in self._definitions
                or type(instance) is not str
                or not instance
                or set(row) != {"state", "revision", "origin", "last_trigger_id"}
                or type(row["last_trigger_id"]) is not str
                or not row["last_trigger_id"]
            ):
                raise ValueError("invalid organization process instance snapshot")
            self._validate_stored_delivery(key, row["origin"])
            if (
                row["state"] not in self._definitions[key]["states"]
                or type(row["revision"]) is not int
                or row["revision"] < 1
            ):
                raise ValueError("invalid organization process state/revision")
        for pending in state["pending"]:
            if (
                type(pending) is not dict
                or set(pending) != {"event_id", "deliveries"}
                or not pending["event_id"]
                or not pending["deliveries"]
            ):
                raise ValueError("invalid organization process input snapshot")
            for delivery in pending["deliveries"]:
                if (
                    set(delivery) != {"process_key", "event"}
                    or delivery["process_key"] not in self._definitions
                    or delivery["event"]["event_id"] != pending["event_id"]
                ):
                    raise ValueError("invalid organization process delivery snapshot")
                self._validate_stored_delivery(
                    delivery["process_key"], delivery["event"]
                )
        self._states = deepcopy(state["states"])
        self._pending = deepcopy(state["pending"])
        self._pending_ids = {row["event_id"] for row in self._pending}
        if len(self._pending_ids) != len(self._pending):
            raise ValueError("duplicate organization process input snapshot")
        self._handled = list(state["handled"])
        self._handled_set = set(self._handled)
        self._coverage = deepcopy(state["coverage"])
        self._failures = deepcopy(state["failures"])
