"""Render author Python and templates only inside the package jail."""

from copy import deepcopy
import json
from pathlib import Path
from types import SimpleNamespace

from worldengine_sdk._gui.renderer import BaseRenderer
from worldengine_sdk._gui.surface import ActionOutcome


def execute(factory, request, rpc):
    if not isinstance(factory, type) or not issubclass(factory, BaseRenderer):
        raise TypeError("Renderer must implement the SDK renderer contract")
    if request["action"] == "renderer.describe":
        return {"app_id": factory.app_id}

    class Protocol:
        def __getattr__(self, method):
            return lambda *args, **kwargs: rpc(method, *args, **kwargs)

        def observation(self):
            return SimpleNamespace(**rpc("observation"))

    class Interaction:
        def __init__(self, value):
            self.public_collections = value["collections"]
            self.operations = [SimpleNamespace(**row) for row in value["operations"]]

        def operation(self, name):
            return next(op for op in self.operations if op.name == name)

    class Package:
        def __init__(self, value):
            self.interaction = Interaction(value)
            self.ui = value["ui"]
            self.display_name, self.category = value["display_name"], value["category"]
            self.value = value

        def public_dict(self):
            return deepcopy(self.value["public"])

        def client_root(self):
            return Path("/client")

        def client_file(self, name):
            path = (self.client_root() / name).resolve()
            if self.client_root() not in path.parents:
                raise ValueError("Client asset leaves its package")
            return path

    product = request["product"]
    renderer = factory(
        SimpleNamespace(
            protocol=Protocol(),
            package=Package(request["package"]),
            product=SimpleNamespace(**product) if product is not None else None,
            timezone_name=request["timezone"],
            template_roots=["/client", "/templates"],
        )
    )
    renderer.app_id = request["app_id"]
    # These are UI caches only. Every business action still uses the host's
    # product protocol and authorization; a cached result is not a business fact.
    for name, value in request["state"].items():
        if name in {"_form_grants", "_view_results", "_entity_options"}:
            setattr(renderer, name, value)
    method = request["method"]
    if method not in {"render", "action", "render_receipt", "present_result"}:
        raise ValueError("Unknown renderer invocation")
    result = getattr(renderer, method)(*request["args"], **request["kwargs"])
    if isinstance(result, ActionOutcome):
        from dataclasses import asdict

        result = {"outcome": asdict(result)}
    state = {
        name: getattr(renderer, name)
        for name in ("_form_grants", "_view_results", "_entity_options")
        if hasattr(renderer, name)
    }
    json.dumps(state, allow_nan=False)
    return {"value": result, "state": state}
