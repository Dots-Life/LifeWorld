"""The public SDK context backed by the one active World Kernel transaction."""

from copy import deepcopy
from dataclasses import dataclass
import json

from worldengine_sdk import PluginError
from lifeworld.authoring.contracts import capability
from lifeworld.authoring.schema import validate_value
from lifeworld.kernel.commands import CommandEnvelope, ScheduleRequest
from .state import Records


@dataclass
class QueryResponsePolicy:
    """Shared by nested reads; transient client credentials must not be cached."""

    allow_credentials: bool = False
    contains_credentials: bool = False


class PluginContext:
    def __init__(
        self,
        runtime,
        *,
        actor_id="",
        request_id="",
        transaction=None,
        app_id="",
        operation_ceilings=(),
        operation_guard=None,
        actor_policy_id="",
        initializing=False,
        response_policy=None,
        caller_instance_id="",
        call_path=(),
    ):
        self.runtime = runtime
        self.actor_id, self.request_id = actor_id, request_id
        self.app_id = app_id or str(runtime.binding.get("app_id", runtime.instance_id))
        self._initializing = initializing
        self.caller_instance_id = caller_instance_id
        self.call_path = tuple(call_path) + (runtime.instance_id,)
        self._response_policy = response_policy or QueryResponsePolicy()
        self._actor_policy_id = actor_policy_id
        self._operation_guard = operation_guard
        self._operation_ceilings = tuple(operation_ceilings)
        if runtime.operation_permissions is not None:
            self._operation_ceilings += (
                (runtime.operation_permissions, runtime.operation_binding),
            )
        self._transaction = transaction
        self._active = None
        self._used_transaction = False
        self.records = Records(self)

    @property
    def instance_id(self):
        return self.runtime.instance_id

    def initial_facts(self, contract):
        if not self._initializing or self.runtime.state["initialized"]:
            raise PluginError(
                "initialization_closed",
                "Initial facts are only available during provider initialization",
            )
        if contract not in self.runtime.initialization_contracts:
            raise PluginError("initialization_contract_unknown", str(contract))
        return [
            deepcopy(fact)
            for fact in self.runtime.initial_facts
            if fact["contract"] == contract
        ]

    @property
    def dataset_owner(self):
        binding = self.runtime.binding
        default = "package:" + self.runtime.instance_id
        owner = binding.get("dataset_owner", default)
        allowed = {default}
        component_owner = self.runtime.component_owner
        if component_owner and component_owner["kind"] == "person":
            allowed.add("person:" + component_owner["ref"])
        for field in ("operator_ref", "organization_ref", "organization_id"):
            if binding.get(field):
                allowed.add("organization:" + binding[field])
        if binding.get("app_id"):
            allowed.add("app:" + binding["app_id"])
        if owner not in allowed:
            raise PluginError(
                "dataset_owner_binding",
                "Dataset owner must match this package's actual organization or app binding",
            )
        return owner

    @property
    def datasets(self):
        from worldengine_sdk.datasets import Datasets

        return Datasets(self.runtime.world.ctx, owner_key=self.dataset_owner)

    @property
    def binding(self):
        return deepcopy(self.runtime.binding)

    @property
    def files(self):
        from .file_port import PluginFiles

        return PluginFiles(self)

    def verify_document_signature(
        self, *, document_id, signature_id, signer_id, signature_context
    ):
        """Public-key verification using the trusted identity registry."""
        from lifeworld.personal_devices.signatures import verify

        service = self.runtime.world.ctx.personal_devices
        if service is None or signer_id not in service.identities:
            raise PluginError(
                "signature_identity_unknown",
                "signer has no registered digital identity",
            )
        return verify(
            self.files.read(document_id),
            self.files.read(signature_id),
            public_key=service.identities[signer_id]["public_key"],
            owner=signer_id,
            context=signature_context,
        )

    @property
    def authentication(self):
        from .authentication_port import AuthenticationPort

        return AuthenticationPort(self)

    @property
    def personal_device(self):
        from .personal_device_port import PersonalDevicePort

        return PersonalDevicePort(self)

    @property
    def now_sec(self):
        return self.runtime.world.clock.seconds()

    @property
    def random(self):
        self.require_transaction()
        return RecordedRandom(self)

    def new_id(self, prefix="record"):
        self.require_transaction()
        number = self.runtime.state["id_counter"] + 1
        self._apply_changes([dict(path=["id_counter"], operation="set", value=number)])
        return f"{self.runtime.instance_id}:{prefix}:{number}"

    def log(self, message, **fields):
        json.dumps(fields, allow_nan=False)
        self.runtime.diagnostics.append(
            dict(
                kind="log",
                message=str(message),
                fields=deepcopy(fields),
                world_time_sec=self.now_sec,
                request_id=self.request_id,
            )
        )
        del self.runtime.diagnostics[:-1000]

    def query(self, name, payload, *, instance_id=None, resource_ref=""):
        if instance_id is None and name in self.runtime.plugin.queries:
            instance_id = self.runtime.instance_id
        other = self.runtime.host.query_owner(name, instance_id)
        if other is not None:
            if instance_id is None:
                raise PluginError(
                    "service_instance_required",
                    f"{name}: select a bound service instance",
                )
            self.authorize_peer(other, name, "query")
            return other.query(
                name,
                payload,
                actor_id=self.actor_id,
                request_id=self.request_id,
                app_id=self.app_id,
                operation_ceilings=self._operation_ceilings,
                actor_policy_id=self._actor_policy_id,
                response_policy=self._response_policy,
                caller_instance_id=self.instance_id,
                call_path=self.call_path,
            )
        if instance_id is not None:
            raise PluginError("unknown_package_operation", f"{instance_id}: {name}")
        contract = capability(name)
        if contract.kind != "query":
            raise PluginError("invalid_query", name)
        contract.validate_input(payload)
        if not resource_ref:
            from lifeworld.authoring.contracts import public_resource_ref

            resource_ref = public_resource_ref(name, payload, self.actor_id)
        constraints = self.operation_constraints(name, "query", payload, resource_ref)
        result = self.runtime.world.kernel.registry.query(
            name, deepcopy(payload), self.actor_id, resource_ref, constraints
        )
        contract.validate_output(result)
        return deepcopy(result)

    def authorize_peer(self, runtime, name, kind, *, asynchronous=False):
        if runtime.instance_id == self.instance_id:
            return
        from .operation_authority import bound_grant, enforce_resources

        aliases = [
            alias
            for alias, contract in self.runtime.service_requirements.items()
            if alias in self.binding.get("service_bindings", {})
            and contract["operation"] == name
            and contract["kind"] == kind
            and runtime.instance_id in self.service_instances(alias)
        ]
        if not aliases:
            raise PluginError(
                "service_not_bound",
                f"{name}: no declared dependency on {runtime.instance_id}",
            )
        if name not in runtime.binding.get("service_interfaces", {}).get(
            self.instance_id, {}
        ).get(kind, []):
            raise PluginError(
                "service_call_not_authorized",
                f"{name}: provider has not granted this caller",
            )
        if not asynchronous and runtime.instance_id in self.call_path:
            raise PluginError(
                "recursive_service_call", f"{name}: synchronous service cycle"
            )
        if (
            not asynchronous
            and self._initializing
            and not any(alias in self.runtime.initialize_after for alias in aliases)
        ):
            raise PluginError(
                "initialization_dependency_required",
                f"{name}: declare initialize_after",
            )

        enforce_resources(
            bound_grant(self.binding, name, kind),
            name,
            ["plugin:" + runtime.instance_id],
        )
        from lifeworld.apps.kernel_protocol import CapabilityDenied

        for permissions, binding in self._operation_ceilings:
            try:
                grant = permissions.kernel_grant_for(
                    name, "plugin:" + runtime.instance_id
                )
            except CapabilityDenied as exc:
                raise PluginError(
                    "app_operation_not_granted",
                    f"{name}: outside the installed App authority",
                ) from exc
            enforce_resources(grant, name, ["plugin:" + runtime.instance_id])

    def service_instances(self, alias):
        from .service_contracts import bound_service_instances

        return bound_service_instances(
            self.runtime.service_requirements, self.binding.get("service_bindings", {}), alias
        )

    def service_instance(self, alias, *, instance_id=None):
        from .service_contracts import select_service_instance

        return select_service_instance(
            self.runtime.service_requirements, self.binding.get("service_bindings", {}), alias,
            instance_id=instance_id,
        )

    def service_request(self, request_id):
        from .service_requests import read

        return read(self, request_id)

    def operation_constraints(self, name, kind, payload, resource_ref):
        from .operation_authority import operation_constraints

        return operation_constraints(self, name, kind, payload, resource_ref)

    def transaction(self):
        if self._transaction is None:
            raise PluginError("read_only", "Queries cannot start transactions")
        if self._used_transaction:
            raise PluginError(
                "transaction_already_used", "Use one transaction per handler invocation"
            )
        self._used_transaction = True
        return PluginTransaction(self)

    def require_transaction(self):
        if self._active is None or self._active.finished:
            raise PluginError(
                "transaction_required",
                "This operation requires an unfinished ctx.transaction()",
            )

    def _apply_changes(self, changes):
        """Commit explicit record/metadata paths without cloning all package rows."""
        if not changes:
            return
        self._transaction.command(
            CommandEnvelope(
                "plugin.state.apply",
                {"instance_id": self.runtime.instance_id, "changes": changes},
                actor_ref=self.actor_id,
                source="system:plugins",
                correlation_id=self.request_id,
                aggregate_ref="plugin:" + self.runtime.instance_id,
            )
        )


class PluginTransaction:
    def __init__(self, context):
        self.context = context
        self.finished = False
        self.output = None
        self.records = Records(context, writable=True)
        from worldengine_sdk.datasets import Datasets

        self.datasets = Datasets(
            context.runtime.world.ctx,
            owner_key=context.dataset_owner,
            transaction=context._transaction,
            require_transaction=context.require_transaction,
        )

    def __enter__(self):
        self.context._active = self
        return self

    def __exit__(self, exc_type, exc, tb):
        self.context._active = None
        if exc_type is None and not self.finished:
            raise PluginError(
                "transaction_unfinished",
                "Call tx.finish() before leaving the transaction",
            )
        return False

    def command(self, name, payload, *, resource_ref="", instance_id=None):
        self.context.require_transaction()
        if instance_id is None and name in self.context.runtime.plugin.commands:
            instance_id = self.context.runtime.instance_id
        owner = self.context.runtime.host.command_owner(name, instance_id)
        if owner is not None:
            if instance_id is None:
                raise PluginError(
                    "service_instance_required",
                    f"{name}: select a bound service instance",
                )
            self.context.authorize_peer(owner, name, "command")
            if owner is not self.context.runtime:
                raise PluginError(
                    "independent_service_transaction",
                    "use tx.request for an independently committed service command",
                )
            return owner._inline_command(name, payload, self.context)
        if instance_id is not None:
            raise PluginError("unknown_package_operation", f"{instance_id}: {name}")
        contract = capability(name)
        if contract.kind != "command":
            raise PluginError("invalid_command", name)
        contract.validate_input(payload)
        if not resource_ref:
            from lifeworld.authoring.contracts import public_resource_ref

            resource_ref = public_resource_ref(name, payload, self.context.actor_id)
        if self.context._operation_guard is not None:
            from ..apps.kernel_protocol import KernelIntent

            self.context._operation_guard(KernelIntent(name, payload, resource_ref))
        output = self.context._transaction.command(
            CommandEnvelope(
                name,
                deepcopy(payload),
                actor_ref=self.context.actor_id,
                source=("actor:" + self.context.actor_id if self.context._actor_policy_id else "app:" + self.context.app_id),
                aggregate_ref=resource_ref,
                authorization=self.context.operation_constraints(
                    name, "command", payload, resource_ref
                ),
                correlation_id=self.context.request_id,
            )
        )
        contract.validate_output(output)
        return output

    def request(self, alias, payload, *, key, response_handler="", provider_instance_id=None):
        from .service_requests import submit

        return submit(
            self.context, alias, payload, key=key, response_handler=response_handler,
            provider_instance_id=provider_instance_id,
        )

    def emit(self, event_type, payload):
        self.context.require_transaction()
        runtime = self.context.runtime
        if event_type not in runtime.event_schemas:
            raise PluginError("undeclared_event", event_type)
        validate_value(
            payload, runtime.event_schemas[event_type], path="events/" + event_type
        )
        return self.context._transaction.command(
            CommandEnvelope(
                "kernel.publish_event",
                {
                    "event_type": event_type,
                    "payload": payload,
                    "source": "system:plugins",
                },
                source="system:plugins",
                aggregate_ref="plugin:" + runtime.instance_id,
                correlation_id=self.context.request_id,
            )
        )

    def schedule(self, *, key, at_sec, handler, payload=None, replace=False):
        self.context.require_transaction()
        runtime = self.context.runtime
        if handler not in runtime.plugin.timers:
            raise PluginError("unknown_timer_handler", handler)
        if (
            not isinstance(key, str)
            or not key
            or type(at_sec) is not int
            or at_sec < self.context.now_sec
        ):
            raise PluginError(
                "invalid_timer",
                "Timer key and a future integer world time are required",
            )
        payload = deepcopy(payload or {})
        json.dumps(payload, allow_nan=False)
        existing = runtime.state["timers"].get(key)
        if existing is not None:
            if all(
                existing.get(k) == v
                for k, v in dict(
                    at_sec=at_sec, handler=handler, payload=payload
                ).items()
            ):
                return deepcopy(existing)
            if not replace:
                raise PluginError(
                    "timer_conflict", f"Timer {key!r} already exists; use replace=True"
                )
            self.cancel_timer(key)
        schedule_id = self.context.new_id("timer")
        row = dict(
            key=key,
            at_sec=at_sec,
            handler=handler,
            payload=payload,
            schedule_id=schedule_id,
        )
        self.context._apply_changes(
            [dict(path=["timers", key], operation="set", value=row)]
        )
        self.context._transaction.schedule(
            ScheduleRequest(
                at_sec,
                CommandEnvelope(
                    "plugin.timer.fire",
                    {"instance_id": runtime.instance_id, "timer": row},
                    source="system:plugins",
                ),
                owner_system="plugins",
                dedupe_key=schedule_id,
                schedule_id=schedule_id,
            )
        )
        return deepcopy(row)

    def cancel_timer(self, key):
        self.context.require_transaction()
        row = self.context.runtime.state["timers"].get(key)
        if row is None:
            raise PluginError("timer_not_found", key)
        self.context._transaction.cancel_schedule(row["schedule_id"])
        self.context._apply_changes([dict(path=["timers", key], operation="delete")])

    def accept_initial_fact(self, fact_id):
        self.context.require_transaction()
        runtime = self.context.runtime
        if not self.context._initializing or runtime.state["initialized"]:
            raise PluginError(
                "initialization_closed",
                "Initial facts cannot be accepted after handoff",
            )
        fact = next(
            (fact for fact in runtime.initial_facts if fact["fact_id"] == fact_id), None
        )
        if fact is None:
            raise PluginError(
                "initial_fact_unknown", "The fact was not selected for this provider"
            )
        from .initialization import receipt

        self.context._apply_changes(
            [
                dict(
                    path=["initial_fact_receipts", fact_id],
                    operation="set",
                    value=receipt(fact),
                )
            ]
        )

    def finish(self, output=None):
        self.context.require_transaction()
        output = {} if output is None else deepcopy(output)
        if not isinstance(output, dict):
            raise PluginError("invalid_output", "Handler output must be a JSON object")
        json.dumps(output, allow_nan=False)
        self.finished, self.output = True, output
        return output


class RecordedRandom:
    """Persist SDK random draws so snapshot-plus-tail recovery preserves them."""

    _METHODS = frozenset(
        {
            "random",
            "uniform",
            "randint",
            "randrange",
            "choice",
            "choices",
            "sample",
            "shuffle",
            "getrandbits",
            "gauss",
            "normalvariate",
            "expovariate",
        }
    )

    def __init__(self, context):
        self.context = context

    def __getattr__(self, name):
        if name not in self._METHODS:
            raise AttributeError(name)

        def draw(*args, **kwargs):
            self.context.require_transaction()
            runtime = self.context.runtime
            stream = runtime.world.rng.stream("plugin:" + runtime.instance_id)
            result = getattr(stream, name)(*args, **kwargs)
            self.context._apply_changes(
                [
                    dict(
                        path=["random_state"],
                        operation="set",
                        value=json.loads(json.dumps(stream.getstate())),
                    )
                ]
            )
            return result

        return draw
