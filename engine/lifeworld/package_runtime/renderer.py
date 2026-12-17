"""Host-side renderer protocol; untrusted templates receive no Engine objects."""

from dataclasses import asdict
from copy import deepcopy
import inspect

from worldengine_sdk import PluginError
from worldengine_sdk._gui.surface import ActionOutcome
from .source import IsolatedSource, PackageExecutionError


def renderer_class(package):
    source = IsolatedSource(
        package.package_root, package.renderer, client_root=package.client_root()
    )

    class RemoteRenderer:
        app_id = package.app_id

        def __init__(self, world, service):
            self.package = self.manifest = package
            self._failures = world.renderer_failures
            with self._failures.execution(package):
                declaration = source.execute({"action": "renderer.describe"})
                if declaration != {"app_id": package.source_app_id or package.app_id}:
                    raise PackageExecutionError(
                        "Renderer identity disagrees with its package"
                    )
            self._protocol = service.renderer_protocol(package.app_id)
            self._timezone = world.clock.timezone.key
            self._state = {}
            from lifeworld.gui.products import get_product_bundle

            product = get_product_bundle(package.app_id, package)
            self._product = (
                None
                if product is None
                else {
                    key: getattr(product, key)
                    for key in ("template", "receipt_template", "metadata")
                }
            )

        def _invoke(self, method, args, kwargs):
            with self._failures.execution(package):
                return self._execute(method, args, kwargs)

        def _execute(self, method, args, kwargs):
            def dispatch(name, values, keywords):
                allowed = {
                    "operation_schemas",
                    "query",
                    "public_projection",
                    "observation",
                }
                if method == "action":
                    allowed.add("execute")
                if name not in allowed:
                    raise PluginError(
                        "sdk_operation_denied", "Renderer operation is not authorized"
                    )
                function = getattr(self._protocol, name)
                try:
                    inspect.signature(function).bind(*values, **keywords)
                except TypeError as exc:
                    raise PluginError("invalid_sdk_arguments", str(exc)) from exc
                result = function(*values, **keywords)
                return asdict(result) if name == "observation" else result

            response = source.execute(
                {
                    "action": "renderer.invoke",
                    "method": method,
                    "args": args,
                    "kwargs": kwargs,
                    "app_id": self.app_id,
                    "timezone": self._timezone,
                    "state": self._state,
                    "product": self._product,
                    "package": {
                        "collections": list(package.interaction.public_collections),
                        "operations": [
                            asdict(op) for op in package.interaction.operations
                        ],
                        "public": package.public_dict(),
                        "ui": package.ui,
                        "display_name": package.display_name,
                        "category": package.category,
                    },
                },
                dispatch,
            )
            if (
                type(response) is not dict
                or set(response) != {"value", "state"}
                or type(response["state"]) is not dict
            ):
                raise PackageExecutionError("Invalid renderer response")
            value = response["value"]
            if method == "action" and type(value) is dict and set(value) == {"outcome"}:
                try:
                    value = ActionOutcome(**value["outcome"])
                except (TypeError, ValueError) as exc:
                    raise PackageExecutionError(
                        "Invalid renderer action outcome"
                    ) from exc
                if (
                    type(value.redirect) is not str
                    or value.tool_name is not None
                    and type(value.tool_name) is not str
                ):
                    raise PackageExecutionError("Invalid renderer action outcome")
            elif method == "action" and (
                type(value) is not list or len(value) != 2 or type(value[1]) is not str
            ):
                raise PackageExecutionError("Invalid renderer action result")
            if method == "present_result":
                if type(value) is not dict:
                    raise PackageExecutionError(
                        "Renderer returned invalid presentation"
                    )
            elif method != "action" and type(value) is not str:
                raise PackageExecutionError("Renderer did not return HTML")
            self._state = deepcopy(response["state"])
            return value

        def render(self, page, **params):
            return self._invoke("render", [page], params)

        def action(self, method, form):
            return self._invoke("action", [method, form], {})

        def render_receipt(self, context):
            return self._invoke("render_receipt", [context], {})

        def present_result(self, result, *, interaction_kind="command"):
            return self._invoke(
                "present_result", [result], {"interaction_kind": interaction_kind}
            )

    return RemoteRenderer
