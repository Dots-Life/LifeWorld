"""Fresh interpreter entry point. Does not import the Engine package."""

import importlib
import inspect
import os
from pathlib import Path
import socket
import sys
import sysconfig
import traceback
import types

# -I -S excludes cwd, sitecustomize, user packages and inherited PYTHONPATH.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from confinement import enter

# Preload only the pure wire vocabulary so confinement failures can be reported.
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from protocol import ProtocolLimitError, receive, send


def main():
    root, fd = sys.argv[1], int(sys.argv[2])
    relocated = {
        sysconfig.get_path("stdlib"): "/stdlib",
        str(
            Path(__file__).resolve().parents[2] / "worldengine_sdk"
        ): "/sdk/worldengine_sdk",
    }
    channel = socket.socket(fileno=fd)
    try:
        enter(root, fd, profile=sys.argv[3])
    except BaseException as exc:
        send(channel, {"kind": "setup_error", "message": str(exc)})
        return
    sys.path[:] = [
        "/sdk",
        "/runtime",
        "/package",
        "/dependencies",
        "/stdlib",
        "/stdlib/lib-dynload",
    ]
    sys.dont_write_bytecode = True
    os.environ.clear()

    def relocate(path):
        for before, after in relocated.items():
            if isinstance(path, str) and (
                path == before or path.startswith(before + "/")
            ):
                return after + path[len(before) :]
        return path

    for module in tuple(sys.modules.values()):
        if hasattr(module, "__file__"):
            module.__file__ = relocate(module.__file__)
        if hasattr(module, "__path__"):
            module.__path__ = [relocate(path) for path in module.__path__]
        spec = getattr(module, "__spec__", None)
        if spec is not None:
            spec.origin = relocate(spec.origin)
            if spec.submodule_search_locations is not None:
                spec.submodule_search_locations = list(module.__path__)
            if hasattr(spec.loader, "path"):
                spec.loader.path = relocate(spec.loader.path)
    sys.path_importer_cache.clear()
    from worldengine_sdk import Plugin, PluginError
    from worldengine_sdk.app_contracts import CapabilityDenied
    from worldengine_sdk._identifiers import identifier_scope, new_identifier

    # This interpreter belongs exclusively to one invocation. Replacing its
    # module binding leaves the host and other worlds' UUID modules untouched.
    import uuid

    scoped_uuid = types.ModuleType("uuid")
    scoped_uuid.__dict__.update(vars(uuid))
    scoped_uuid.uuid4 = lambda: uuid.UUID(hex=new_identifier(), version=4)
    sys.modules["uuid"] = scoped_uuid

    def rpc(method, *args, **kwargs):
        send(
            channel,
            {"kind": "call", "method": method, "args": list(args), "kwargs": kwargs},
        )
        reply = receive(channel)
        if reply["kind"] == "denied":
            from worldengine_sdk.app_contracts import CapabilityDenied

            raise CapabilityDenied(reply["message"])
        if reply["kind"] == "rejected":
            raise PluginError(**reply["error"])
        if reply["kind"] != "return":
            raise RuntimeError("Invalid SDK response")
        return reply["value"]

    class Port:
        def __init__(self, prefix):
            self.prefix = prefix

        def __getattr__(self, name):
            return lambda *args, **kwargs: rpc(
                self.prefix + "." + name, *args, **kwargs
            )

    class Random(Port):
        def shuffle(self, x):
            x[:] = rpc("random.shuffle", x)

    class Dataset:
        def __init__(self, prefix, alias):
            self.prefix, self.alias = prefix, alias

        def __getattr__(self, name):
            return lambda *args, **kwargs: rpc(
                self.prefix + "." + name, self.alias, *args, **kwargs
            )

    class Datasets:
        def __init__(self, prefix):
            self.prefix = prefix

        def view(self, alias):
            rpc(self.prefix + ".view", alias)
            return Dataset(self.prefix, alias)

    class Transaction(Port):
        def __init__(self):
            super().__init__("tx")
            self.records = Port("tx.records")
            self.datasets = Datasets("tx.datasets")

        def __enter__(self):
            rpc("tx.open")
            return self

        def __exit__(self, exc_type, exc, tb):
            rpc("tx.close", aborted=exc_type is not None)

    class Context(Port):
        def __init__(self, metadata):
            super().__init__("ctx")
            for key, value in metadata.items():
                setattr(self, key, value)
            self.records = Port("records")
            self.datasets = Datasets("datasets")
            self.files = Port("files")
            self.authentication = Port("authentication")
            self.personal_device = Port("personal_device")
            self.random = Random("random")

        def transaction(self):
            return Transaction()

    try:
        request = receive(channel)
        with identifier_scope(request["identifier_namespace"]):
            if request["action"].startswith("build."):
                if sys.argv[3] != "build":
                    raise ValueError("Build execution needs its own workspace")
                from worker_build import execute

                send(channel, {"kind": "result", "value": execute(request)})
                return
            if request["action"] == "template.render":
                from worker_template import execute

                send(channel, {"kind": "result", "value": execute(request)})
                return
            module, separator, name = request["entrypoint"].partition(":")
            if (
                not separator
                or not name.isidentifier()
                or not all(p.isidentifier() for p in module.split("."))
            ):
                raise ValueError("Invalid package entrypoint")
            factory = getattr(importlib.import_module(module), name)
            if request["action"].startswith("renderer."):
                from worker_renderer import execute

                send(
                    channel, {"kind": "result", "value": execute(factory, request, rpc)}
                )
                return
            if request["action"].startswith("app."):
                from worker_app import execute

                send(
                    channel, {"kind": "result", "value": execute(factory, request, rpc)}
                )
                return
            plugin = factory()
            if not isinstance(plugin, Plugin):
                raise TypeError("Package factory must return Plugin")
            contract = {
                table: {
                    name: {
                        "input_schema": spec.input_schema,
                        "output_schema": spec.output_schema,
                    }
                    for name, spec in getattr(plugin, table).items()
                }
                for table in ("queries", "commands", "events", "timers", "responses")
            }
            contract.update(
                {
                    name: getattr(plugin, name)
                    for name in (
                        "views",
                        "records",
                        "record_evidence",
                        "event_schemas",
                        "event_options",
                        "offline_transactions",
                    )
                }
            )
            contract["initializer"] = plugin.initializer is not None
            if request["action"] == "describe":
                value = contract
            elif request["action"] == "invoke":
                if contract != request["contract"]:
                    raise RuntimeError(
                        "Package declarations changed between invocations"
                    )
                table = request["table"]
                if table not in (
                    "initializer",
                    "queries",
                    "commands",
                    "events",
                    "timers",
                    "responses",
                ):
                    raise ValueError("Unknown handler kind")
                spec = (
                    plugin.initializer
                    if table == "initializer"
                    else getattr(plugin, table)[request["handler"]]
                )
                ctx = Context(request["context"])
                value = (
                    spec.handler(ctx)
                    if table == "initializer"
                    else spec.handler(ctx, request["value"])
                )
                if inspect.isawaitable(value):
                    raise RuntimeError("Package handlers must be synchronous")
            else:
                raise ValueError("Unknown package worker action")
            send(channel, {"kind": "result", "value": value})
    except PluginError as exc:
        send(
            channel,
            {"kind": "error", "error": {"business": True, "value": exc.as_dict()}},
        )
    except CapabilityDenied as exc:
        send(
            channel,
            {
                "kind": "error",
                "error": {
                    "business": True,
                    "value": PluginError("capability_denied", str(exc)).as_dict(),
                },
            },
        )
    except BaseException as exc:
        send(
            channel,
            {
                "kind": "error",
                "error": {
                    "business": False,
                    "code": (
                        "package_transport_limit"
                        if isinstance(exc, ProtocolLimitError)
                        else "package_execution_failed"
                    ),
                    "message": str(exc),
                    "traceback": traceback.format_exc()[-16000:],
                },
            },
        )


if __name__ == "__main__":
    main()
