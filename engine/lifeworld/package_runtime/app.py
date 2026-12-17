"""Application supervisors expose product methods without importing their code."""

from copy import deepcopy
import json

from worldengine_sdk.app import BaseApp, tool
from worldengine_sdk import PluginError

from lifeworld.core.identifiers import new_identifier
from lifeworld.kernel.component_faults import ComponentUnavailable
from .source import IsolatedSource, PackageExecutionError
from .arguments import random_call, validate


class AppDispatcher:
    def __init__(self, context, *, writable):
        self.context, self.writable = context, writable

    def __call__(self, method, args, kwargs):
        if (
            type(method) is not str
            or type(args) is not list
            or type(kwargs) is not dict
        ):
            raise PackageExecutionError("Malformed App SDK call")
        ctx = self.context
        groups = {
            "ctx": {"service_instance", "service_instances"},
            "clock": {
                "now",
                "seconds",
                "iso",
                "at",
                "iso_at",
                "sec_of",
                "parse_datetime",
            },
            "plugins": {"query", "command"},
            "kernel_port": {"query", "intent", "submit", "admit", "request_app"},
            "async_queue": {"get", "submit", "respond", "cancel"},
        }
        writes = {
            "plugins.command",
            "kernel_port.intent",
            "kernel_port.submit",
            "kernel_port.admit",
            "kernel_port.request_app",
            "async_queue.submit",
            "async_queue.respond",
            "async_queue.cancel",
            "rng.call",
            "scheduling.business_reply",
        }
        if method in writes and not self.writable:
            raise PluginError(
                "read_only", "App queries and projections cannot change business state"
            )
        if (
            method
            in {
                "ctx.backend_instance",
                "clock.epoch",
                "clock.timezone",
                "async_queue.actions",
            }
            and not args
            and not kwargs
        ):
            prefix, name = method.split(".")
            return getattr(ctx if prefix == "ctx" else getattr(ctx, prefix), name)
        path = method.split(".")
        if len(path) != 2:
            raise PluginError("sdk_operation_denied", method)
        prefix, name = path
        if (
            prefix == "datasets"
            and name in {"view", "get", "list", "count", "read_asset"}
            and args
            and type(args[0]) is str
        ):
            target, args = ctx.datasets.view(args[0]), args[1:]
            if name == "view" and not args and not kwargs:
                return None
        elif method == "rng.call" and len(args) >= 2:
            from lifeworld.plugins.context import RecordedRandom

            stream, name, *args = args
            if name not in RecordedRandom._METHODS:
                raise PluginError("sdk_operation_denied", method)
            if type(stream) is not str:
                raise PluginError(
                    "invalid_sdk_arguments", "random stream must be a string"
                )
            target = ctx.rng.stream(stream)
            return random_call(target, name, args, kwargs)
        elif method == "scheduling.business_reply" and len(args) == 3 and not kwargs:
            return ctx.scheduling.business_reply(
                ctx.rng.stream(args[0]), args[1], args[2]
            )
        elif prefix in groups and name in groups[prefix]:
            target = ctx if prefix == "ctx" else getattr(ctx, prefix)
        else:
            raise PluginError("sdk_operation_denied", method)
        function = getattr(target, name)
        validate(function, args, kwargs)
        return function(*args, **kwargs)


def runtime_class(package):
    source = IsolatedSource(package.package_root, package.runtime.entrypoint)
    contract = source.execute({"action": "app.describe"})
    if type(contract) is not dict or set(contract) != {
        "app_id",
        "name",
        "description",
        "methods",
        "refreshes",
    }:
        raise PackageExecutionError("Invalid App declarations")
    if type(contract["methods"]) is not list or any(
        type(name) is not str or not name.isidentifier() or name.startswith("_")
        for name in contract["methods"]
    ):
        raise PackageExecutionError("Invalid App method declaration")
    kinds = {op.name: op.interaction_kind for op in package.interaction.operations}

    class RemoteApp(BaseApp):
        def __init__(self, ctx):
            super().__init__(ctx)
            self._worker_state = None
            self._failure = None
            self._failure_history = []
            self.current_user = ctx.current_user
            self._execute("app.initialize")

        def _execute(self, action, method="", payload=None):
            if self._failure is not None:
                raise ComponentUnavailable(self.app_id, self._failure["incident_id"])
            writable = (
                action == "app.invoke" and method in kinds and kinds[method] != "query"
            )
            context = {
                key: getattr(self.ctx, key)
                for key in (
                    "app_id",
                    "current_user",
                    "current_user_name",
                    "binding",
                    "configuration",
                )
            }
            with self.ctx._world_context.kernel._write_lock:
                try:
                    result = source.execute(
                        {
                            "action": action,
                            "contract": contract,
                            "method": method,
                            "context": context,
                            "name": package.display_name,
                            "payload": {} if payload is None else payload,
                            "state": None
                            if self._worker_state is None
                            else {
                                **self._worker_state,
                                "client_state": deepcopy(self._client_state),
                                "current_user": self.current_user,
                            },
                            "package": {
                                "collections": list(
                                    package.interaction.public_collections
                                ),
                                "operations": [
                                    dict(
                                        name=op.name,
                                        interaction_kind=op.interaction_kind,
                                        input_schema=op.input_schema,
                                        ui=op.ui,
                                    )
                                    for op in package.interaction.operations
                                ],
                            },
                        },
                        AppDispatcher(self.ctx, writable=writable),
                    )
                    if type(result) is not dict or set(result) != {"value", "state"}:
                        raise PackageExecutionError("Malformed App result")
                    state = result["state"]
                    try:
                        BaseApp._validate_runtime_state(self, state)
                        json.dumps(result, allow_nan=False)
                    except (ValueError, TypeError) as exc:
                        raise PackageExecutionError(
                            "App returned invalid local state or output"
                        ) from exc
                    # Only product-local state crosses back. Session identity and
                    # transport receipts always remain controlled by the host.
                    self._client_state = deepcopy(state["client_state"])
                    self._worker_state = {
                        "schema_id": self.STATE_SCHEMA_ID,
                        "owned": deepcopy(state["owned"]),
                        "current_user": self.current_user,
                        "client_state": deepcopy(self._client_state),
                        "receipts": {},
                    }
                    return result["value"]
                except PackageExecutionError as exc:
                    self._failure = dict(
                        incident_id=new_identifier(),
                        app_id=self.app_id,
                        code=exc.code,
                        message=str(exc),
                        traceback=exc.traceback_text,
                        world_time_sec=self.ctx._world_context.clock.seconds(),
                    )
                    self._failure_history = [
                        *self._failure_history,
                        {"incident": deepcopy(self._failure), "recovered_at_sec": None},
                    ]
                    raise ComponentUnavailable(
                        self.app_id, self._failure["incident_id"]
                    ) from exc

        def public_view(self):
            return self._execute("app.invoke", "public_view")

        def refresh_state(self):
            if not contract["refreshes"]:
                return None
            return self._execute("app.invoke", "refresh_state")

        def retry_failed_execution(self, incident_id):
            with self.ctx._world_context.kernel._write_lock:
                if self._failure is None or self._failure["incident_id"] != incident_id:
                    raise ValueError("Recovery requires the current App incident")
                self._failure_history = [
                    *self._failure_history[:-1],
                    {
                        **self._failure_history[-1],
                        "recovered_at_sec": self.ctx._world_context.clock.seconds(),
                    },
                ]
                self._failure = None

        def _snapshot_runtime(self):
            return dict(
                schema_id=self.STATE_SCHEMA_ID,
                current_user=self.current_user,
                owned=deepcopy(self._worker_state["owned"]),
                client_state=deepcopy(self._client_state),
                receipts=deepcopy(self._receipts),
                failure=deepcopy(self._failure),
                failure_history=deepcopy(self._failure_history),
            )

        def _restore_runtime(self, state):
            BaseApp._validate_runtime_state(self, state)
            if set(state) != {
                "schema_id",
                "current_user",
                "owned",
                "client_state",
                "receipts",
                "failure",
                "failure_history",
            }:
                raise ValueError(
                    "App snapshot must use the current isolated runtime contract"
                )
            failure = state["failure"]
            if failure is not None and (
                type(failure) is not dict
                or failure.get("app_id") != self.app_id
                or not failure.get("incident_id")
            ):
                raise ValueError("Invalid App failure state")
            self._worker_state = {
                k: deepcopy(v)
                for k, v in state.items()
                if k not in {"failure", "failure_history"}
            }
            from lifeworld.kernel.component_faults import validate_history

            validate_history(
                state["failure_history"],
                failure,
                identity_field="app_id",
                identity=self.app_id,
            )
            self._failure_history = deepcopy(state["failure_history"])
            self._failure = deepcopy(failure)
            self.current_user = state["current_user"]
            self._client_state = deepcopy(state["client_state"])
            self._receipts = deepcopy(state["receipts"])

    def operation(name):
        @tool()
        def invoke(self, **payload):
            return self._execute("app.invoke", name, payload)

        return invoke

    RemoteApp.app_id = contract["app_id"]
    RemoteApp.name = contract["name"]
    RemoteApp.description = contract["description"]
    for name in contract["methods"]:
        if name in kinds:
            setattr(RemoteApp, name, operation(name))
    return RemoteApp
