"""Plugin declarations and calls cross the process boundary as plain values."""

from copy import deepcopy

from worldengine_sdk import HandlerSpec, Plugin, PluginError

from .source import IsolatedSource, PackageExecutionError
from .arguments import validate, random_call


class PluginDispatcher:
    """Allowlist of public SDK operations bound to this invocation's context.

    No path traversal, generic object handles or caller-selected identities.
    Package code never supplies the owning Context or transaction reference.
    """

    def __init__(self, context):
        self.context = context
        self.transaction = None

    def __call__(self, method, args, kwargs):
        if (
            type(method) is not str
            or type(args) is not list
            or type(kwargs) is not dict
        ):
            raise PackageExecutionError("Malformed SDK call")
        ctx = self.context
        if method == "tx.open" and not args and not kwargs:
            self.transaction = ctx.transaction()
            self.transaction.__enter__()
            return None
        if (
            method == "tx.close"
            and not args
            and set(kwargs) == {"aborted"}
            and type(kwargs["aborted"]) is bool
        ):
            if self.transaction is None or ctx._active is None:
                raise PluginError("transaction_required", "No transaction is active")
            if kwargs["aborted"]:
                from lifeworld.kernel import CommandRejected

                ctx._transaction.failure = CommandRejected(
                    "transaction_aborted", "Package abandoned its transaction"
                )
            self.transaction.__exit__(
                PluginError if kwargs["aborted"] else None, None, None
            )
            return None

        path = method.split(".")
        if path[0] == "tx":
            if self.transaction is None:
                raise PluginError("transaction_required", "No transaction is active")
            ctx.require_transaction()
            target = self.transaction
            path = path[1:]
            allowed = {
                "command",
                "request",
                "emit",
                "schedule",
                "cancel_timer",
                "finish",
                "accept_initial_fact",
            }
        else:
            target = ctx
            allowed = set()
        if len(path) == 2 and path[0] == "ctx" and target is ctx:
            allowed = {
                "query",
                "service_instance",
                "service_instances",
                "service_request",
                "initial_facts",
                "new_id",
                "log",
                "verify_document_signature",
            }
            path = path[1:]
        elif len(path) == 2 and path[0] == "records":
            allowed = {"get", "list", "evidence"}
            if target is self.transaction:
                allowed |= {"insert", "update", "upsert", "delete"}
            target, path = target.records, path[1:]
        elif len(path) == 2 and path[0] == "datasets":
            allowed = {"get", "list", "count", "read_asset"}
            if target is self.transaction:
                allowed |= {"insert", "update", "delete"}
            if not args or type(args[0]) is not str:
                raise PluginError(
                    "dataset_alias_required", "A dataset alias is required"
                )
            target, args, path = target.datasets.view(args[0]), args[1:], path[1:]
            if path == ["view"] and not args and not kwargs:
                return None
        elif len(path) == 2 and target is ctx:
            ports = {
                "files": {"put", "read", "get", "share"},
                "authentication": {
                    "configure",
                    "begin",
                    "inspect",
                    "qr_image",
                    "cancel",
                    "session",
                    "authorize",
                },
                "personal_device": {"perform"},
                "random": {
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
                },
            }
            if path[0] in ports and path[1] in ports[path[0]]:
                allowed = ports[path[0]]
                target, path = getattr(ctx, path[0]), path[1:]
        if len(path) != 1 or path[0] not in allowed:
            raise PluginError(
                "sdk_operation_denied", f"SDK operation is not exposed: {method}"
            )
        if method.startswith("random."):
            return random_call(target, path[0], args, kwargs)
        function = getattr(target, path[0])
        validate(function, args, kwargs)
        return function(*args, **kwargs)


class RemoteHandler:
    def __init__(self, source, contract, table, name):
        self.source, self.contract, self.table, self.name = (
            source,
            contract,
            table,
            name,
        )

    def __call__(self, ctx, value=None):
        dispatcher = PluginDispatcher(ctx)
        output = self.source.execute(
            {
                "action": "invoke",
                "contract": self.contract,
                "table": self.table,
                "handler": self.name,
                "value": value,
                "context": {
                    key: getattr(ctx, key)
                    for key in (
                        "instance_id",
                        "actor_id",
                        "app_id",
                        "request_id",
                        "caller_instance_id",
                        "call_path",
                        "binding",
                        "now_sec",
                    )
                },
            },
            dispatcher,
        )
        if ctx._active is not None:
            raise PackageExecutionError(
                "Package returned without closing its transaction"
            )
        return output


def load_plugin(root, entrypoint):
    source = IsolatedSource(root, entrypoint)
    contract = source.execute({"action": "describe"})
    tables = ("queries", "commands", "events", "timers", "responses")
    metadata = (
        "views",
        "records",
        "record_evidence",
        "event_schemas",
        "event_options",
        "offline_transactions",
    )
    if type(contract) is not dict or set(contract) != {
        *tables,
        *metadata,
        "initializer",
    }:
        raise PackageExecutionError("Invalid package declarations")
    plugin = Plugin()
    for table in tables:
        for name, schema in contract[table].items():
            getattr(plugin, table)[name] = HandlerSpec(
                RemoteHandler(source, contract, table, name), **schema
            )
    for name in metadata:
        setattr(plugin, name, deepcopy(contract[name]))
    if contract["initializer"]:
        plugin.initializer = HandlerSpec(
            RemoteHandler(source, contract, "initializer", "initialize")
        )
    return plugin
