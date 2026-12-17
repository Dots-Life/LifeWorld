"""Trusted state owners supervising package handlers and their deliveries.

The host is a regular state owner. Delivery acknowledgement, records and timers
are journaled facts; Python handlers run only after their input fact commits.
"""

from __future__ import annotations

from lifeworld.core.identifiers import new_identifier

from copy import deepcopy
import hashlib
import inspect
import json
import traceback

from worldengine_sdk import (
    Event as PluginEvent,
    Plugin,
    PluginError,
    Request,
    Timer,
    Response,
)
from lifeworld.authoring.schema import validate_schema, validate_value
from lifeworld.core.base_system import BaseSystem
from lifeworld.core.event_contracts import (
    AudienceContract,
    CAUSAL_ROLE_INTERNAL,
    EventContract,
    PayloadSchema,
)
from lifeworld.core.events import Event
from lifeworld.kernel.commands import CommandPlan
from lifeworld.kernel.registry import CommandRejected
from lifeworld.kernel.component_faults import ComponentUnavailable
from .context import PluginContext, QueryResponsePolicy
from .observations import compile_view_policies
from .process_commands import compile_process_grants, process_command_contract
from .actor_calls import compile_actor_grants, actor_contract
from .state import apply_changes
from .operation_authority import validate_operation_binding, authority_record
from .event_routing import compile_event_routes, DELIVERY_FIELDS
from lifeworld.core.rng import _to_tuples


class PluginHost(BaseSystem):
    name = "plugins"

    def __init__(self, world):
        super().__init__(world.ctx)
        self.world = world
        self.instances = {}
        self.event_declarations = {}
        self.event_routes = {}
        from .record_commits import CommittedRecords

        self.record_commits = CommittedRecords(world)

    def register(self):
        self.ctx.bus.contracts.register_extension_owner(self.name)
        for name, fields in {
            "PluginStateUpdated": {"instance_id": ("string",), "changes": ("array",)},
            "PluginTimerDue": {"instance_id": ("string",), "timer": ("object",)},
        }.items():
            self.ctx.bus.contracts.register_internal(
                name,
                required=tuple(fields),
                properties=fields,
                categories=("system",),
                producer_systems=("plugins",),
                consumer_systems=("plugins",),
                causal_role=CAUSAL_ROLE_INTERNAL,
                projectable=False,
                audience=AudienceContract(),
                allow_extra=False,
            )
        self.ctx.bus.subscribe(
            "PluginStateUpdated", self._on_state, subscriber_name="plugins"
        )
        self.ctx.bus.subscribe(
            "PluginTimerDue", self._on_timer, subscriber_name="plugins"
        )
        self.ctx.bus.subscribe_all(self._observe, subscriber_name="plugins")
        self.ctx.kernel.registry.register_command(
            "plugin.state.apply", self._state_plan
        )
        self.ctx.kernel.registry.register_command("plugin.timer.fire", self._timer_plan)
        self.ctx.kernel.registry.register_command(
            "plugin.delivery.wake", self._delivery_wake_plan
        )

    def _delivery_wake_plan(self, command):
        if command.payload["instance_id"] not in self.instances:
            raise CommandRejected("unknown_plugin", command.payload["instance_id"])
        return CommandPlan()

    def _state_plan(self, command):
        if command.payload["instance_id"] not in self.instances:
            raise CommandRejected("unknown_plugin", command.payload["instance_id"])
        return CommandPlan(
            events=(Event("PluginStateUpdated", command.payload),),
            changed_refs=("plugin:" + command.payload["instance_id"],),
        )

    def _on_state(self, event):
        runtime = self.instances[event.payload["instance_id"]]
        apply_changes(runtime.state, event.payload["changes"])
        if runtime.state["random_state"] is not None:
            self.world.rng.stream("plugin:" + runtime.instance_id).setstate(
                _to_tuples(runtime.state["random_state"])
            )

    def _timer_plan(self, command):
        instance_id, timer = command.payload["instance_id"], command.payload["timer"]
        runtime = self.instances[instance_id]
        if runtime.state["timers"].get(timer["key"]) != timer:
            raise CommandRejected("timer_cancelled", timer["key"])
        return CommandPlan(
            events=(Event("PluginTimerDue", command.payload),),
            changed_refs=("plugin:" + instance_id,),
        )

    def _on_timer(self, event):
        runtime = self.instances[event.payload["instance_id"]]
        timer = event.payload["timer"]
        runtime.state["timers"].pop(timer["key"], None)
        runtime._enqueue(
            "timer", timer["handler"], timer, "timer:" + timer["schedule_id"]
        )

    def _observe(self, event):
        for route in self.event_routes.get(event.type, ()):
            delivery = route.project(event)
            if delivery is not None:
                self.instances[route.instance_id]._enqueue(
                    "event", event.type, delivery, "event:" + str(event.event_id)
                )

    def event_route_report(self):
        return [
            route.describe()
            for name in sorted(self.event_routes)
            for route in self.event_routes[name]
        ]

    def poll(self, now_sec):
        del now_sec
        count = 0
        from .service_requests import dispatch
        from .deliveries import eligible

        for runtime in tuple(self.instances.values()):
            if runtime.failure is not None:
                continue
            count += dispatch(runtime)
            # Process an existing backlog in a bounded chunk. One callback may
            # enqueue later work, which the next observer round will settle.
            with self.world.kernel._write_lock:
                deliveries = deepcopy(
                    [
                        row
                        for row in runtime.state["pending"]
                        if eligible(runtime, row, self.world.clock.seconds())
                    ][:1000]
                )
            for delivery in deliveries:
                try:
                    runtime.deliver(delivery)
                except ComponentUnavailable:
                    if runtime.failure is not None:
                        break
                    continue
                count += 1
        return count

    def _owner(self, table, name, instance_id=None):
        candidates = [
            r
            for r in self.instances.values()
            if name in getattr(r.plugin, table)
            and (instance_id is None or r.instance_id == instance_id)
        ]
        if len(candidates) > 1:
            raise PluginError(
                "ambiguous_package_instance", f"{name}: specify instance_id"
            )
        return candidates[0] if candidates else None

    def query_owner(self, name, instance_id=None):
        return self._owner("queries", name, instance_id)

    def command_owner(self, name, instance_id=None):
        return self._owner("commands", name, instance_id)

    def transaction_participants(self, event):
        targets = set()
        if event.type in {"PluginStateUpdated", "PluginTimerDue"}:
            targets.add(event.payload["instance_id"])
        targets.update(
            route.instance_id for route in self.event_routes.get(event.type, ())
        )
        return tuple(self.instances[key] for key in sorted(targets))

    def snapshot(self):
        return {key: runtime.snapshot() for key, runtime in self.instances.items()}

    def restore(self, state):
        if set(state) != set(self.instances):
            raise ValueError(
                "Plugin snapshot requires the same installed package instances"
            )
        from .record_commits import CommittedRecords

        self.record_commits = CommittedRecords(self.world)
        for key, value in state.items():
            self.instances[key].restore(value)
        from .service_requests import validate_restored_requests

        validate_restored_requests(self)


class PluginRuntime:
    def __init__(
        self,
        host,
        plugin,
        package_id,
        instance_id,
        binding,
        record_schemas,
        event_schemas,
        operation_permissions=None,
        operation_binding=None,
        service_exports=None,
        service_requirements=None,
        initialize_after=None,
        component_owner=None,
        initialization_contracts=None,
        initial_facts=None,
    ):
        self.operation_permissions = operation_permissions
        self.operation_binding = deepcopy(operation_binding or {})
        self.host, self.world, self.plugin = host, host.world, plugin
        self.package_id, self.instance_id = package_id, instance_id
        self.binding = deepcopy(binding)
        self.service_exports = deepcopy(service_exports or {})
        self.service_requirements = deepcopy(service_requirements or {})
        self.initialize_after = list(initialize_after or [])
        self.component_owner = deepcopy(component_owner)
        from .initialization import validate_initial_facts

        self.initialization_contracts = deepcopy(
            {} if initialization_contracts is None else initialization_contracts
        )
        self.initial_facts = validate_initial_facts(
            self.initialization_contracts,
            [] if initial_facts is None else initial_facts,
        )
        if self.initial_facts and plugin.initializer is None:
            raise PluginError("initialization_handler_required", instance_id)
        if self.component_owner is not None:
            from lifeworld.composition.components import validate_owner

            try:
                validate_owner(self.component_owner)
            except ValueError as exc:
                raise PluginError("invalid_component_owner", str(exc)) from exc
            owner_field = {
                "person": "actor_id",
                "organization": "operator_ref",
                "app": "app_id",
            }[self.component_owner["kind"]]
            if self.binding.get(owner_field) != self.component_owner["ref"]:
                raise PluginError(
                    "component_owner_mismatch",
                    "component binding must identify its actual owner",
                )
        self.view_policies = compile_view_policies(plugin, self.binding)
        validate_operation_binding(self.binding)
        for kinds in self.binding.get("service_interfaces", {}).values():
            for kind, names in kinds.items():
                for name in names:
                    if self.service_exports.get(name, {}).get("kind") != kind:
                        raise PluginError(
                            "invalid_service_interface",
                            f"{kind} service is not exported: {name}",
                        )
        for kinds in self.binding.get("app_interfaces", {}).values():
            for kind, names in kinds.items():
                exports = self.plugin.views if kind == "query" else self.plugin.commands
                for name in names:
                    if name not in exports:
                        raise PluginError(
                            "invalid_app_interface",
                            f"{kind} interface is not exported: {name}",
                        )
                    spec = (
                        self.plugin.queries[name]
                        if kind == "query"
                        else self.plugin.commands[name]
                    )
                    if spec.input_schema is None or spec.output_schema is None:
                        raise PluginError(
                            "invalid_app_interface",
                            f"App interfaces require typed input and output: {name}",
                        )

        self.process_grants = compile_process_grants(plugin, self.binding)
        self.actor_grants = compile_actor_grants(plugin, self.binding, instance_id)
        # I-18 B: offline transactions are typed commands this App owns; grants
        # remain the ordinary principal Actor command grants.
        from worldengine_sdk.offline import validate_declaration

        for name, declaration in getattr(plugin, "offline_transactions", {}).items():
            if name not in plugin.commands:
                raise PluginError(
                    "invalid_offline_transaction",
                    f"offline transaction {name!r} is not a declared command",
                )
            try:
                validate_declaration(name, declaration)
            except ValueError as error:
                raise PluginError("invalid_offline_transaction", str(error)) from error
        self.record_schemas, self.event_schemas = record_schemas, event_schemas
        from .evidence import compile_record_evidence

        self.record_evidence = compile_record_evidence(self)
        self.diagnostics = []
        self.failure = None
        self.failure_history = []
        self.state = dict(
            records={},
            timers={},
            pending=[],
            processed={},
            requests={},
            id_counter=0,
            random_state=None,
            initialized=False,
            service_outbox={},
            service_inbox={},
            delegated_authority={},
            delivery_status={},
            initial_fact_receipts={},
        )

    def transaction_checkpoint(self):
        state = deepcopy(self.state)

        def restore():
            self.state = state

        return restore, None

    def snapshot(self):
        return dict(
            package_id=self.package_id,
            record_evidence=deepcopy(self.plugin.record_evidence),
            operation_authority=authority_record(
                self.operation_permissions, self.operation_binding
            ),
            binding=deepcopy(self.binding),
            services=self.service_descriptor(),
            failure=deepcopy(self.failure),
            failure_history=deepcopy(self.failure_history),
            initialization={
                "contracts": deepcopy(self.initialization_contracts),
                "facts": deepcopy(self.initial_facts),
            },
            state=deepcopy(self.state),
        )

    def service_descriptor(self):
        return dict(
            instance_id=self.instance_id,
            binding=deepcopy(self.binding),
            service_exports=deepcopy(self.service_exports),
            service_requirements=deepcopy(self.service_requirements),
            initialize_after=list(self.initialize_after),
            component_owner=deepcopy(self.component_owner),
        )

    def restore(self, snapshot):
        if (
            set(snapshot)
            != {
                "package_id",
                "binding",
                "state",
                "operation_authority",
                "record_evidence",
                "services",
                "failure",
                "failure_history",
                "initialization",
            }
            or snapshot["record_evidence"] != self.plugin.record_evidence
            or snapshot["package_id"] != self.package_id
            or snapshot["binding"] != self.binding
            or snapshot["services"] != self.service_descriptor()
            or snapshot["initialization"]
            != {
                "contracts": self.initialization_contracts,
                "facts": self.initial_facts,
            }
            or snapshot["operation_authority"]
            != authority_record(self.operation_permissions, self.operation_binding)
        ):
            raise ValueError("Plugin snapshot package or binding mismatch")
        if set(snapshot["state"]) != set(self.state):
            raise ValueError("Plugin snapshot requires current runtime state fields")
        from .initialization import receipt

        expected_receipts = (
            {fact["fact_id"]: receipt(fact) for fact in self.initial_facts}
            if snapshot["state"]["initialized"]
            else {}
        )
        if snapshot["state"]["initial_fact_receipts"] != expected_receipts:
            raise ValueError(
                "Plugin initialization receipts differ from its accepted facts"
            )
        from .deliveries import validate_status

        validate_status(self, snapshot["state"])
        for delivery in snapshot["state"]["pending"]:
            if delivery["kind"] == "event" and (
                delivery["handler"] not in self.plugin.events
                or set(delivery["payload"]) != DELIVERY_FIELDS
            ):
                raise ValueError(
                    "Plugin snapshot requires current scoped event deliveries"
                )
            if (
                delivery["kind"] == "response"
                and delivery["handler"] not in self.plugin.responses
            ):
                raise ValueError("Plugin snapshot response handler is not installed")
        for name, adapter in self.record_evidence.items():
            for row in snapshot["state"]["records"].get(name, {}).values():
                adapter.validate_history(row)
        from .record_commits import validate_committed

        validate_committed(self, records=snapshot["state"]["records"])
        self.host.record_commits.validate_initialization(self, snapshot["state"])
        self.state = deepcopy(snapshot["state"])
        failure = snapshot["failure"]
        if failure is not None and (
            not isinstance(failure, dict)
            or failure.get("instance_id") != self.instance_id
            or not failure.get("incident_id")
        ):
            raise ValueError("Plugin snapshot has invalid component failure")
        self.failure = deepcopy(failure)
        from lifeworld.kernel.component_faults import validate_history

        validate_history(
            snapshot["failure_history"],
            failure,
            identity_field="instance_id",
            identity=self.instance_id,
        )
        self.failure_history = deepcopy(snapshot["failure_history"])

    def ensure_available(self):
        if self.failure is not None:
            raise ComponentUnavailable(self.instance_id, self.failure["incident_id"])

    def retry_failed_execution(self, incident_id):
        """Trusted operator recovery; never an App or evaluated-agent capability.

        A retry keeps committed records and queued work, and runs a fresh worker.
        Restoring a snapshot alone does not silently clear a service failure.
        """
        with self.world.kernel._write_lock:
            if self.failure is None or self.failure["incident_id"] != incident_id:
                raise ValueError("Recovery requires the current service incident")
            self.diagnostics.append(
                dict(kind="execution_retry", incident_id=incident_id)
            )
            from .deliveries import retry_delivery

            for runtime in self.host.instances.values():
                for key, row in list(runtime.state["delivery_status"].items()):
                    if (
                        row["status"] == "stalled"
                        and row["last_error"].get("instance_id") == self.instance_id
                    ):
                        retry_delivery(runtime, key)
            self.failure_history = [
                *self.failure_history[:-1],
                {
                    **self.failure_history[-1],
                    "recovered_at_sec": self.world.clock.seconds(),
                },
            ]
            self.failure = None

    def _enqueue(self, kind, handler, payload, key):
        if key in self.state["processed"] or any(
            row["key"] == key for row in self.state["pending"]
        ):
            return
        self.state["pending"].append(
            dict(kind=kind, handler=handler, payload=deepcopy(payload), key=key)
        )

    def _diagnose(self, exc, handler, request_id):
        row = dict(
            kind="failure",
            package_id=self.package_id,
            instance_id=self.instance_id,
            handler=handler,
            request_id=request_id,
            world_time_sec=self.world.clock.seconds(),
            code=getattr(exc, "code", "plugin_exception"),
            message=str(exc),
            traceback="".join(
                traceback.format_exception(type(exc), exc, exc.__traceback__)
            ),
        )
        self.diagnostics.append(row)
        del self.diagnostics[:-1000]
        return row

    def _call(self, spec, context, value, name):
        from lifeworld.package_runtime.source import PackageExecutionError
        from lifeworld.package_runtime.plugin import RemoteHandler

        self.ensure_available()
        defect = (
            PackageExecutionError
            if isinstance(spec.handler, RemoteHandler)
            else RuntimeError
        )
        try:
            result = (
                spec.handler(context, value)
                if value is not None
                else spec.handler(context)
            )
            if inspect.isawaitable(result):
                if inspect.iscoroutine(result):
                    result.close()
                raise defect(
                    "async_handler_unsupported: handlers are synchronous; use world timers for delayed work"
                )
            if result is None:
                result = {}
            if not isinstance(result, dict):
                raise defect("invalid_output: handler output must be a JSON object")
            try:
                json.dumps(result, allow_nan=False)
            except (TypeError, ValueError) as exc:
                raise defect("invalid_output: result must contain JSON values") from exc
            if spec.output_schema is not None:
                try:
                    validate_value(result, spec.output_schema, path=name + "/output")
                except PluginError as error:
                    raise defect("invalid_output: " + str(error)) from error
            if context._initializing and set(self.state["initial_fact_receipts"]) != {
                fact["fact_id"] for fact in self.initial_facts
            }:
                raise defect(
                    "initial_facts_unaccepted: provider omitted selected initial facts"
                )
            return result
        except ComponentUnavailable:
            raise
        except PackageExecutionError as exc:
            row = self._diagnose(exc, name, context.request_id)
            self.failure = {
                **row,
                "incident_id": new_identifier(),
                "traceback": exc.traceback_text or row["traceback"],
            }
            self.failure_history = [
                *self.failure_history,
                {"incident": deepcopy(self.failure), "recovered_at_sec": None},
            ]
            raise ComponentUnavailable(
                self.instance_id, self.failure["incident_id"]
            ) from exc
        except PluginError as exc:
            self._diagnose(exc, name, context.request_id)
            raise CommandRejected(
                exc.code, exc.message, retryable=exc.retryable
            ) from exc
        except Exception as exc:
            self._diagnose(exc, name, context.request_id)
            raise

    def _run(
        self,
        spec,
        value,
        name,
        *,
        actor_id="",
        request_id="",
        acknowledge="",
        request_receipt=None,
        app_id="",
        service_authority=None,
        initializing=False,
    ):
        request_id = request_id or new_identifier()

        def callback(transaction):
            context = PluginContext(
                self,
                actor_id=actor_id,
                request_id=request_id,
                transaction=transaction,
                app_id=app_id,
                initializing=initializing,
            )
            if service_authority is not None:
                from .service_requests import invocation

                invocation(context, service_authority)
            output = self._call(spec, context, value, name)
            changes = []
            if acknowledge:
                from .deliveries import delivered

                changes.extend(
                    [
                        dict(
                            path=["processed", acknowledge], operation="set", value=True
                        ),
                        dict(
                            path=["pending"],
                            operation="set",
                            value=[
                                row
                                for row in self.state["pending"]
                                if row["key"] != acknowledge
                            ],
                        ),
                    ]
                )
                changes.append(
                    dict(
                        path=["delivery_status", acknowledge],
                        operation="set",
                        value=delivered(self, acknowledge),
                    )
                )
            if initializing:
                changes.append(dict(path=["initialized"], operation="set", value=True))
            if request_receipt is not None:
                key, fingerprint = request_receipt
                changes.append(
                    dict(
                        path=["requests", key],
                        operation="set",
                        value=dict(fingerprint=fingerprint, output=deepcopy(output)),
                    )
                )
            context._apply_changes(changes)
            return output

        result = self.world.kernel.execute_transaction(callback, request_id=request_id)
        if not result.ok:
            if result.result.get("failure_kind") == "component_fault":
                raise ComponentUnavailable(
                    result.result["instance_id"], result.result["incident_id"]
                )
            raise PluginError(
                result.error_code,
                result.result.get("message", "Package execution failed"),
                retryable=result.result.get("retryable", False),
                details=dict(
                    package_id=self.package_id,
                    handler=name,
                    request_id=request_id,
                    incident=self.world.kernel.fault,
                ),
            )
        return deepcopy(result.result)

    def query(
        self,
        name,
        payload,
        *,
        actor_id="",
        request_id="",
        app_id="",
        operation_ceilings=(),
        actor_policy_id="",
        response_policy=None,
        caller_instance_id="",
        call_path=(),
    ):
        self.world.kernel.ensure_healthy()
        if response_policy is None:
            response_policy = QueryResponsePolicy(allow_credentials=not actor_policy_id)
        self._check_identity(actor_id, app_id, caller_instance_id=caller_instance_id)
        request_id = request_id or new_identifier()
        spec = self.plugin.queries.get(name)
        if spec is None:
            raise PluginError("unknown_query", name)
        if spec.input_schema is not None:
            validate_value(payload, spec.input_schema, path=name + "/input")
        with self.world.kernel._write_lock:
            context = PluginContext(
                self,
                actor_id=actor_id,
                request_id=request_id,
                app_id=app_id,
                operation_ceilings=operation_ceilings,
                actor_policy_id=actor_policy_id,
                response_policy=response_policy,
                caller_instance_id=caller_instance_id,
                call_path=call_path,
            )
            try:
                return self._call(
                    spec,
                    context,
                    Request(name, deepcopy(payload), actor_id, request_id),
                    name,
                )
            except CommandRejected as exc:
                raise PluginError(exc.code, str(exc)) from exc
            except ComponentUnavailable:
                raise
            except Exception as exc:
                self.world.kernel.mark_fault(
                    "plugin_query_exception",
                    "query",
                    exc=exc,
                    details=dict(package_id=self.package_id, handler=name),
                )
                raise PluginError(
                    "plugin_exception",
                    str(exc),
                    details=dict(package_id=self.package_id, handler=name),
                ) from exc

    def observe(self, name, payload, *, actor_id, app_id):
        """Resident business read model; all App plugin queries enter here."""
        self.world.kernel.ensure_healthy()
        self._check_identity(actor_id, app_id)
        if name not in self.view_policies:
            raise PluginError(
                "backend_query_not_public",
                f"{name}: the package has not declared a resident view",
            )
        if not actor_id or not app_id:
            raise PluginError(
                "observation_consumer_required",
                "a signed-in person and App are required",
            )
        return self._observe(
            name, payload, actor_id=actor_id, app_id=app_id, consumer_id=app_id
        )

    def observe_actor(self, name, payload, *, actor_id, policy_id):
        self.world.kernel.ensure_healthy()
        self.authorize_actor(name, actor_id, policy_id, "query")
        return self._observe(
            name,
            payload,
            actor_id=actor_id,
            app_id="",
            consumer_id=f"actor:{policy_id}:{actor_id}",
            actor_policy_id=policy_id,
        )

    def _observe(
        self, name, payload, *, actor_id, app_id, consumer_id, actor_policy_id=""
    ):
        response_policy = QueryResponsePolicy(allow_credentials=not actor_policy_id)
        # Validate before returning any cache result; malformed requests cannot
        # acquire an entry through a pre-existing observation.
        spec = self.plugin.queries[name]
        if spec.input_schema is not None:
            validate_value(payload, spec.input_schema, path=name + "/input")
        with self.world.kernel._write_lock:
            result = self.world.kernel.projections.query(
                consumer_id=consumer_id,
                actor_id=actor_id,
                capability=f"plugin:{self.instance_id}:{name}",
                payload=deepcopy(payload),
                resource_ref=f"plugin:{self.instance_id}",
                constraints={"observation": self.view_policies[name]},
                loader=lambda: self.query(
                    name,
                    payload,
                    actor_id=actor_id,
                    app_id=app_id,
                    actor_policy_id=actor_policy_id,
                    response_policy=response_policy,
                ),
                cache_result=lambda: not response_policy.contains_credentials,
                truth_revision=sum(self.world.kernel.unit_of_work.revisions.values())
                + self.world.kernel.event_store.position
                + self.world.clock.seconds(),
            )
        if result.get("pending") is True and "available_at_sec" in result:
            return {
                "status": "updating",
                "expected_at": self.world.clock.iso_at(result["available_at_sec"]),
            }
        return deepcopy(result)

    def command(
        self,
        name,
        payload,
        *,
        actor_id="",
        request_id="",
        idempotency_key="",
        app_id="",
    ):
        self._check_identity(actor_id, app_id)
        request_id = request_id or new_identifier()
        spec = self.plugin.commands.get(name)
        if spec is None:
            raise PluginError("unknown_command", name)
        if spec.input_schema is not None:
            validate_value(payload, spec.input_schema, path=name + "/input")
        fingerprint = hashlib.sha256(
            json.dumps(payload, sort_keys=True, allow_nan=False).encode()
        ).hexdigest()
        receipt_key = json.dumps([actor_id, name, idempotency_key])
        with self.world.kernel._write_lock:
            self.world.kernel.ensure_healthy()
            existing = (
                self.state["requests"].get(receipt_key) if idempotency_key else None
            )
            if existing is not None:
                if existing["fingerprint"] != fingerprint:
                    raise PluginError(
                        "idempotency_conflict",
                        "The idempotency key was already used with different input",
                    )
                return deepcopy(existing["output"])
            return self._run(
                spec,
                Request(name, deepcopy(payload), actor_id, request_id, idempotency_key),
                name,
                actor_id=actor_id,
                request_id=request_id,
                request_receipt=(receipt_key, fingerprint) if idempotency_key else None,
                app_id=app_id,
            )

    def _check_identity(self, actor_id, app_id, *, caller_instance_id=""):
        if self.binding.get("actor_id") and actor_id != self.binding["actor_id"]:
            raise PluginError(
                "actor_binding_mismatch",
                "Call actor differs from the bound package actor",
            )
        if (
            app_id
            and not caller_instance_id
            and self.binding.get("app_id")
            and app_id != self.binding["app_id"]
            and app_id not in self.binding.get("app_interfaces", {})
        ):
            raise PluginError(
                "app_binding_mismatch", "Call App differs from the bound package App"
            )

    def actor_contract(self, name, kind):
        return actor_contract(self.plugin, name, self.instance_id, kind)

    def authorize_actor(self, name, actor_id, policy_id, kind):
        if (actor_id, policy_id, kind, name) not in self.actor_grants:
            raise PluginError(
                "actor_call_not_authorized",
                f"{name}: target package has not granted this Actor policy operation",
            )
        self._check_identity(actor_id, "")

    def invoke_actor_command(
        self,
        name,
        payload,
        *,
        actor_id,
        policy_id,
        transaction,
        request_id,
        idempotency_key,
        operation_guard=None,
    ):
        self.authorize_actor(name, actor_id, policy_id, "command")
        self.actor_contract(name, "command").validate_input(payload)
        context = PluginContext(
            self,
            actor_id=actor_id,
            request_id=request_id,
            transaction=transaction,
            operation_guard=operation_guard,
            actor_policy_id=policy_id,
        )
        return self._call(
            self.plugin.commands[name],
            context,
            Request(name, deepcopy(payload), actor_id, request_id, idempotency_key),
            name,
        )

    def process_command_contract(self, name):
        return process_command_contract(self.plugin, name, self.instance_id)

    def authorize_process(self, name, organization_ref, process_id):
        if (organization_ref, process_id, name) not in self.process_grants:
            raise PluginError(
                "process_call_not_authorized",
                "target package has not granted this organization process command",
            )
        self._check_identity(organization_ref, "")

    def invoke_process_command(
        self,
        name,
        payload,
        *,
        organization_ref,
        process_id,
        transaction,
        request_id,
        idempotency_key,
    ):
        self.authorize_process(name, organization_ref, process_id)
        self.process_command_contract(name).validate_input(payload)
        context = PluginContext(
            self,
            actor_id=organization_ref,
            request_id=request_id,
            transaction=transaction,
        )
        return self._call(
            self.plugin.commands[name],
            context,
            Request(
                name, deepcopy(payload), organization_ref, request_id, idempotency_key
            ),
            name,
        )

    def _background_actor_id(self):
        return str(
            self.binding.get("actor_id")
            or self.binding.get("operator_ref")
            or "plugin:" + self.instance_id
        )

    def initialize(self):
        if self.state["initialized"]:
            return
        if self.plugin.initializer is not None:
            self._run(
                self.plugin.initializer,
                None,
                "initialize",
                actor_id=self._background_actor_id(),
                initializing=True,
            )
        else:
            self.state["initialized"] = True

    def _inline_command(self, name, payload, parent_context):
        self._check_identity(
            parent_context.actor_id,
            parent_context.app_id,
            caller_instance_id=parent_context.instance_id,
        )
        spec = self.plugin.commands[name]
        if spec.input_schema is not None:
            validate_value(payload, spec.input_schema, path=name + "/input")
        context = PluginContext(
            self,
            actor_id=parent_context.actor_id,
            request_id=parent_context.request_id,
            transaction=parent_context._transaction,
            app_id=parent_context.app_id,
            actor_policy_id=parent_context._actor_policy_id,
            operation_ceilings=parent_context._operation_ceilings,
            operation_guard=parent_context._operation_guard,
            caller_instance_id=parent_context.instance_id,
            call_path=parent_context.call_path,
        )
        return self._call(
            spec,
            context,
            Request(name, deepcopy(payload), context.actor_id, context.request_id),
            name,
        )

    def deliver(self, delivery):
        with self.world.kernel._write_lock:
            from .deliveries import eligible, failed

            if not eligible(self, delivery, self.world.clock.seconds()):
                return None
            try:
                return self._deliver(delivery)
            except PluginError as exc:
                self.world.kernel.ensure_healthy()
                failed(
                    self,
                    delivery,
                    code=exc.code,
                    message=exc.message,
                    retryable=exc.retryable,
                )
                return None
            except ComponentUnavailable as exc:
                failed(
                    self,
                    delivery,
                    code=exc.code,
                    message=str(exc),
                    stalled_on=exc.instance_id,
                )
                raise

    def _deliver(self, delivery):
        if delivery["key"] in self.state["processed"]:
            return
        payload = delivery["payload"]
        authority = None
        actor_id = self._background_actor_id()
        app_id = ""
        if delivery["kind"] == "response":
            spec = self.plugin.responses[delivery["handler"]]
            value = Response(
                payload["request_id"],
                payload["key"],
                payload["provider_instance_id"],
                payload["operation"],
                payload["status"],
                deepcopy(payload["result"]),
                deepcopy(payload["error"]),
                payload["receiver_commit_seq"],
            )
            authority = payload
            actor_id, app_id = payload["actor_id"], payload["app_id"]
        elif delivery["kind"] == "timer":
            spec = self.plugin.timers[delivery["handler"]]
            value = Timer(
                payload["key"],
                payload["handler"],
                payload["payload"],
                payload["at_sec"],
            )
        else:
            spec = self.plugin.events[delivery["handler"]]
            value = PluginEvent(
                payload["type"],
                deepcopy(payload["payload"]),
                event_id=payload["event_id"],
                world_time_sec=payload["at_sec"],
                commit_seq=payload["commit_seq"],
                correlation_id=payload["correlation_id"],
                causation_id=payload["causation_id"],
                producer=payload["source"],
                producer_instance_id=payload["producer_instance_id"],
                delivery_id=delivery["key"],
                attempt=self.state["delivery_status"]
                .get(delivery["key"], {})
                .get("attempts", 0)
                + 1,
            )
        return self._run(
            spec,
            value,
            delivery["handler"],
            actor_id=actor_id,
            acknowledge=delivery["key"],
            app_id=app_id,
            service_authority=authority,
        )


def _event_contract(event_type, schema, *, options=None):
    validate_schema(schema, path="events/" + event_type)
    properties = schema.get("properties", {})
    if not properties:
        raise PluginError(
            "invalid_event_schema", "Events must declare their payload properties"
        )
    types = {
        name: tuple(field["type"])
        if isinstance(field["type"], list)
        else (field["type"],)
        for name, field in properties.items()
    }
    opts = options if isinstance(options, dict) else {}
    projectable = bool(opts.get("projectable", False))
    raw_audience = opts.get("audience") if isinstance(opts.get("audience"), dict) else {}
    audience = AudienceContract(
        classification=raw_audience.get("classification", "confidential"),
        public=bool(raw_audience.get("public", False)),
        subject_fields=tuple(raw_audience.get("subject_fields", ())),
        area_fields=tuple(raw_audience.get("area_fields", ())),
        jurisdiction_fields=tuple(raw_audience.get("jurisdiction_fields", ())),
        organization_fields=tuple(raw_audience.get("organization_fields", ())),
        institution_fields=tuple(raw_audience.get("institution_fields", ())),
        route_fields=tuple(raw_audience.get("route_fields", ())),
        resource_fields=tuple(raw_audience.get("resource_fields", ())),
        purpose=raw_audience.get("purpose", "event-projection"),
    )
    return EventContract(
        event_type,
        PayloadSchema(
            "lifeworld.plugin." + event_type.lower(),
            required=tuple(schema.get("required", [])),
            properties=types,
            value_schemas=properties,
            allow_extra=schema.get("additionalProperties", False),
            validator=lambda value: validate_value(
                value, schema, path="events/" + event_type
            ),
        ),
        ("system",),
        ("plugins",),
        (),
        CAUSAL_ROLE_INTERNAL,
        projectable,
        audience,
    )


def install_plugin(
    world,
    plugin: Plugin,
    *,
    package_id: str,
    binding=None,
    instance_id=None,
    record_schemas=None,
    event_schemas=None,
    operation_permissions=None,
    operation_binding=None,
    service_exports=None,
    service_requirements=None,
    initialize_after=None,
    component_owner=None,
    initialization_contracts=None,
    initial_facts=None,
    initialize=True,
):
    """Install one package; cross-package forward references use install_plugins."""
    return install_plugins(
        world,
        [
            dict(
                plugin=plugin,
                package_id=package_id,
                binding=binding,
                instance_id=instance_id,
                record_schemas=record_schemas,
                event_schemas=event_schemas,
                operation_permissions=operation_permissions,
                operation_binding=operation_binding,
                service_exports={} if service_exports is None else service_exports,
                service_requirements={}
                if service_requirements is None
                else service_requirements,
                initialize_after=[] if initialize_after is None else initialize_after,
                component_owner=component_owner,
                initialization_contracts=initialization_contracts,
                initial_facts=initial_facts,
            )
        ],
        initialize=initialize,
    )[0]


def install_plugins(world, descriptors, *, initialize=True):
    """Preflight the whole graph, then install all sources before initializing."""
    from lifeworld.core.event_contracts import EventContractRegistry

    with world.kernel._write_lock:
        host = (
            world.get_system("plugins")
            if world.ctx.has_system("plugins")
            else PluginHost(world)
        )
        candidates = dict(host.instances)
        declarations = deepcopy(host.event_declarations)
        candidate_contracts = EventContractRegistry()
        for contract in world.bus.contracts.catalog():
            candidate_contracts.register(contract)
        additions, runtimes = [], []
        for descriptor in descriptors:
            if type(descriptor) is not dict or set(descriptor) - {
                "plugin",
                "package_id",
                "instance_id",
                "binding",
                "record_schemas",
                "event_schemas",
                "operation_permissions",
                "operation_binding",
                "service_exports",
                "service_requirements",
                "initialize_after",
                "component_owner",
                "initialization_contracts",
                "initial_facts",
            }:
                raise PluginError(
                    "invalid_plugin_descriptor", "Unknown provider installation fields"
                )
            plugin, package_id = descriptor["plugin"], descriptor["package_id"]
            instance_id = descriptor.get("instance_id") or package_id
            if not isinstance(plugin, Plugin):
                raise PluginError(
                    "invalid_entrypoint", "factory must return worldengine_sdk.Plugin"
                )
            if not package_id or not instance_id:
                raise PluginError(
                    "invalid_package_id", "package and instance IDs are required"
                )
            if instance_id in candidates:
                raise PluginError("duplicate_plugin_instance", instance_id)
            for table, canonical in (
                ("queries", world.kernel.registry.query_capabilities()),
                ("commands", world.kernel.registry.command_kinds()),
            ):
                for name in getattr(plugin, table):
                    if name in canonical:
                        raise PluginError(
                            "duplicate_"
                            + ("query" if table == "queries" else "command"),
                            name,
                        )
            from .service_contracts import validate_service_implementation

            validate_service_implementation(
                plugin, descriptor.get("service_exports", {})
            )
            records = {**plugin.records, **(descriptor.get("record_schemas") or {})}
            events = {**plugin.event_schemas, **(descriptor.get("event_schemas") or {})}
            for name, schema in records.items():
                validate_schema(schema, path="records/" + name)
            event_options = getattr(plugin, "event_options", {}) or {}
            for name, schema in events.items():
                if name in {"PluginStateUpdated", "PluginTimerDue"}:
                    raise PluginError("duplicate_event", name)
                declaration = (package_id, schema)
                if name in declarations:
                    if declarations[name] != declaration:
                        raise PluginError("duplicate_event", name)
                else:
                    contract = _event_contract(
                        name, schema, options=event_options.get(name)
                    )
                    candidate_contracts.register(contract)
                    additions.append(contract)
                    declarations[name] = deepcopy(declaration)
            runtime = PluginRuntime(
                host,
                plugin,
                package_id,
                instance_id,
                descriptor.get("binding") or {},
                records,
                events,
                descriptor.get("operation_permissions"),
                descriptor.get("operation_binding"),
                descriptor.get("service_exports"),
                descriptor.get("service_requirements"),
                descriptor.get("initialize_after"),
                descriptor.get("component_owner"),
                descriptor.get("initialization_contracts"),
                descriptor.get("initial_facts"),
            )
            candidates[instance_id] = runtime
            runtimes.append(runtime)
        from .service_contracts import validate_component_graph

        try:
            order = validate_component_graph(
                [runtime.service_descriptor() for runtime in candidates.values()]
            )
        except ValueError as exc:
            raise PluginError("invalid_service_graph", str(exc)) from exc
        routes = compile_event_routes(
            candidates,
            {
                contract.event_type: contract
                for contract in candidate_contracts.catalog()
            },
            declarations,
        )
        evidence = world.kernel.registry.evidence
        exported = [
            adapter
            for runtime in runtimes
            for adapter in runtime.record_evidence.values()
        ]
        kinds = [adapter.kind for adapter in exported]
        if len(set(kinds)) != len(kinds) or set(kinds) & set(evidence.providers):
            raise PluginError(
                "duplicate_record_evidence", "evidence kinds must be instance-scoped"
            )
        for runtime in runtimes:
            for collection in runtime.record_schemas:
                kind = f"package.{runtime.instance_id}.{collection}"
                if kind in world.references.resolvers:
                    raise PluginError("duplicate_record_reference", kind)
        if not world.ctx.has_system("plugins"):
            world.register_system(host)
        for runtime in runtimes:
            for collection in runtime.record_schemas:
                world.references.register_kind(
                    f"package.{runtime.instance_id}.{collection}",
                    lambda key, owner=runtime, table=collection: (
                        key in owner.state["records"].get(table, {})
                    ),
                )
        for contract in additions:
            world.bus.contracts.register(contract)
        host.instances, host.event_declarations, host.event_routes = (
            candidates,
            declarations,
            routes,
        )
        for adapter in exported:
            evidence.register(adapter.kind, adapter.read, fields=adapter.fields)
        if initialize:
            for runtime in sorted(
                runtimes, key=lambda runtime: order.index(runtime.instance_id)
            ):
                runtime.initialize()
        return runtimes


def initialize_plugins(runtimes):
    """Initialize an installed set in its declared dependency order."""
    from .service_contracts import validate_component_graph

    if not runtimes:
        return
    instances = runtimes[0].host.instances
    order = validate_component_graph(
        [runtime.service_descriptor() for runtime in instances.values()]
    )
    for runtime in sorted(
        runtimes, key=lambda runtime: order.index(runtime.instance_id)
    ):
        runtime.initialize()
