"""Compose fixed products without flattening authority or weakening contracts.

Only immutable package code selects an implementation. A task enables complete
typed service groups; absent groups remain unavailable. All calls still cross
the normal App permission, provider export and signed-in-person boundaries.
"""

from copy import deepcopy
import json

from ._base_app import BaseApp, tool
from . import PluginError


class ProductModuleContext:
    def __init__(self, parent, module_id, binding):
        self._parent = parent
        self._module_id = module_id
        self._binding = deepcopy(binding)

    def __getattr__(self, name):
        if name.startswith("_"):
            raise AttributeError(name)
        return getattr(self._parent, name)

    @property
    def binding(self):
        return deepcopy(self._binding)

    @property
    def configuration(self):
        return deepcopy(self._binding.get("configuration", {}))

    def service_instance(self, alias, *, instance_id=None):
        return self._parent.service_instance(
            self._module_id + "__" + alias, instance_id=instance_id
        )

    def service_instances(self, alias):
        return self._parent.service_instances(self._module_id + "__" + alias)


class ProfiledApplication(BaseApp):
    MODULES = {}
    FACTORIES = {}

    def __init__(self, ctx):
        super().__init__(ctx)
        config = ctx.configuration
        enabled = config.get("enabled_modules", [])
        if (
            type(enabled) is not list
            or not enabled
            or any(type(v) is not str or v not in self.MODULES for v in enabled)
            or len(enabled) != len(set(enabled))
        ):
            raise ValueError("Product installation must enable explicit known modules")
        bindings = json.loads(config.get("module_bindings_json", "{}"))
        if type(bindings) is not dict or set(bindings) != set(enabled):
            raise ValueError(
                "Module bindings must exactly match enabled product modules"
            )
        public_bindings = ctx.binding.get("service_bindings", {})
        for module_id in enabled:
            if type(bindings[module_id]) is not dict:
                raise ValueError("Module binding must be an object")
            expected = self.MODULES[module_id]["services"]
            original = bindings[module_id]
            model = self.MODULES[module_id]["operating_model"]
            operator = original.get("operator_ref")
            institutions = original.get("institution_refs")
            scope = original.get("provider_scope") or {}
            if type(scope) is not dict:
                raise ValueError("Product module provider_scope must be an object")
            if model == "local_personal" and (
                operator or institutions or any(scope.values())
            ):
                raise ValueError(
                    "A personal product module cannot declare another tenant"
                )
            if model == "provider_portal" and (not operator or any(scope.values())):
                raise ValueError(
                    "A provider module must select exactly its original operator"
                )
            installed = {
                name for name in public_bindings if name.startswith(module_id + "__")
            }
            if installed != {module_id + "__" + alias for alias in expected}:
                raise ValueError(
                    "Enabled product module must bind its complete service group"
                )
            declared = bindings[module_id].get("service_bindings", {})
            if declared != {
                name: public_bindings[module_id + "__" + name] for name in expected
            }:
                raise ValueError(
                    "Module cannot redirect a service outside its typed Task binding"
                )
        if any(name.split("__", 1)[0] not in enabled for name in public_bindings):
            raise ValueError("Disabled product module must not have service bindings")
        self._enabled = tuple(enabled)
        self._module_bindings = bindings
        self._modules = {}

    def _module(self, module_id):
        if module_id not in self._enabled:
            raise PluginError("feature_unavailable", "此账户未开通这项功能。")
        if module_id not in self._modules:
            cls = self.FACTORIES[module_id]
            context = ProductModuleContext(
                self.ctx, module_id, self._module_bindings[module_id]
            )
            child = cls(context)
            child.app_id = self.app_id
            child.set_user(self.current_user)
            self._modules[module_id] = child
        return self._modules[module_id]

    def set_user(self, user_id):
        super().set_user(user_id)
        for child in self._modules.values():
            child.set_user(user_id)

    def refresh_state(self):
        for module_id in self._enabled:
            self._module(module_id).refresh_state()

    @tool(description="查看本账户已经开通的产品功能")
    def product_modules(self):
        return {
            "modules": [
                {
                    "id": m,
                    "title": self.MODULES[m]["title"],
                    "url": "modules/" + m + "/index.html",
                }
                for m in self._enabled
                if self.MODULES[m]["gui"]
            ]
        }

    def _snapshot_runtime(self):
        return {
            "schema_id": self.STATE_SCHEMA_ID,
            "current_user": self.current_user,
            "owned": {
                "module_states": {
                    m: self._module(m)._snapshot_runtime() for m in self._enabled
                }
            },
            "client_state": deepcopy(self._client_state),
            "receipts": deepcopy(self._receipts),
        }

    def _restore_runtime(self, state):
        modules = state.get("owned", {}).get("module_states")
        if type(modules) is not dict or set(modules) != set(self._enabled):
            raise ValueError(
                "Product snapshot modules differ from the exact installed edition"
            )
        super()._restore_runtime(state)
        for module_id, saved in modules.items():
            self._module(module_id)._restore_runtime(saved)
