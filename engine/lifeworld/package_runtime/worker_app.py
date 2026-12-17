"""App-side SDK adapters. Imported only inside the isolated interpreter."""

from types import SimpleNamespace

from worldengine_sdk.app import BaseApp


def execute(factory, request, rpc):
    if not isinstance(factory, type) or not issubclass(factory, BaseApp):
        raise TypeError("App runtime must implement BaseApp")
    methods = [
        name
        for name in dir(factory)
        if callable(getattr(factory, name))
        and getattr(getattr(factory, name), "_is_tool", False)
    ]
    contract = dict(
        app_id=factory.app_id,
        name=factory.name,
        description=factory.description,
        methods=methods,
        refreshes=factory.refresh_state is not BaseApp.refresh_state,
    )
    if request["action"] == "app.describe":
        return contract
    if contract != request["contract"]:
        raise RuntimeError("App declarations changed between invocations")

    class Port:
        def __init__(self, prefix):
            self.prefix = prefix

        def __getattr__(self, name):
            return lambda *args, **kwargs: rpc(
                self.prefix + "." + name, *args, **kwargs
            )

    class Clock(Port):
        @property
        def timezone(self):
            return rpc("clock.timezone")

        @property
        def epoch(self):
            return rpc("clock.epoch")

    class Dataset(Port):
        def __init__(self, alias):
            self.alias = alias

        def __getattr__(self, name):
            return lambda *args, **kwargs: rpc(
                "datasets." + name, self.alias, *args, **kwargs
            )

    class Datasets:
        def view(self, alias):
            rpc("datasets.view", alias)
            return Dataset(alias)

    class RandomStream:
        def __init__(self, name):
            self.name = name

        def __getattr__(self, name):
            return lambda *args, **kwargs: rpc(
                "rng.call", self.name, name, *args, **kwargs
            )

        def shuffle(self, x):
            x[:] = rpc("rng.call", self.name, "shuffle", x)

    class Random:
        def stream(self, name):
            return RandomStream(name)

    class Scheduling:
        def business_reply(self, rng, start, days):
            return rpc("scheduling.business_reply", rng.name, start, days)

    class Async(Port):
        @property
        def actions(self):
            return rpc("async_queue.actions")

    class KernelPort(Port):
        def __init__(self):
            super().__init__("kernel_port")
            self.binding = request["context"]["binding"]
            self.app_id = request["context"]["app_id"]
            self.actor_id = request["context"]["current_user"]

    class Context(Port):
        def __init__(self):
            super().__init__("ctx")
            for key, value in request["context"].items():
                setattr(self, key, value)
            self.clock = Clock("clock")
            self.plugins = Port("plugins")
            self.kernel_port = KernelPort()
            self.async_queue = Async("async_queue")
            self.datasets = Datasets()
            self.rng = Random()
            self.scheduling = Scheduling()

        @property
        def backend_instance(self):
            return rpc("ctx.backend_instance")

        def __getattr__(self, name):
            if name not in {"service_instance", "service_instances"}:
                raise AttributeError(name)
            return super().__getattr__(name)

    app = factory(Context())
    app.app_id = request["context"]["app_id"]
    app.name = request["name"]
    app.set_user(request["context"]["current_user"])
    app._organization_binding = request["context"]["binding"]
    package = request["package"]
    app._package_manifest = SimpleNamespace(
        interaction=SimpleNamespace(
            public_collections=package["collections"],
            operations=[SimpleNamespace(**row) for row in package["operations"]],
        )
    )
    if request["state"] is not None:
        app._restore_runtime(request["state"])
    app._organization_binding = request["context"]["binding"]
    app.set_user(request["context"]["current_user"])
    if request["action"] == "app.initialize":
        value = None
    else:
        method = request["method"]
        if method not in {*methods, "public_view", "refresh_state"}:
            raise ValueError("Undeclared App operation")
        value = getattr(app, method)(**request["payload"])
    return dict(value=value, state=app._snapshot_runtime())
