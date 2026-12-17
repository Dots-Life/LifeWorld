"""Application-facing calls to installed organization Python interfaces."""

from worldengine_sdk import PluginError
from ..apps.kernel_protocol import CapabilityDenied
from lifeworld.kernel.projection_safety import strip_engine_internal_projection


class PluginPort:
    def __init__(self, world_context, app_id):
        self._context, self._app_id = world_context, app_id

    def _runtime(self, instance_id, actor_id, name, kind):
        actor = self._context.current_user
        if actor_id is not None and actor_id != actor:
            raise PluginError(
                "actor_binding_mismatch",
                "The App must use its current signed-in person",
            )
        if not self._context.has_system("plugins"):
            raise PluginError(
                "plugin_unavailable",
                "This world has no installed organization Python packages",
            )
        runtime = self._context.get_system("plugins").instances.get(instance_id)
        if runtime is None:
            raise PluginError("plugin_unavailable", instance_id)
        try:
            caller = self._context.get_app(self._app_id)
        except KeyError as exc:
            raise PluginError(
                "app_binding_mismatch", "the calling App is not installed"
            ) from exc
        scope = caller._organization_binding.get("instance_refs", [])
        own_deployment = runtime.instance_id == self._app_id
        if (scope and instance_id not in scope) or (
            runtime.instance_id != runtime.package_id
            and not scope
            and not own_deployment
        ):
            raise PluginError(
                "app_instance_not_granted",
                "the App installation has not selected this backend instance",
            )
        owner = runtime.operation_permissions
        if owner is not None and owner.app_id == self._app_id:
            return runtime, actor
        from .service_contracts import bound_service_instances

        requirements = caller._package_manifest.service_requirements
        bindings = caller._organization_binding.get("service_bindings", {})
        if not any(
            alias in bindings and spec["operation"] == name and spec["kind"] == kind
            and instance_id in bound_service_instances(requirements, bindings, alias)
            for alias, spec in requirements.items()
        ):
            raise PluginError(
                "service_not_bound", f"{name}: no declared dependency on {instance_id}"
            )
        allowed = runtime.binding.get("app_interfaces", {})
        if name not in allowed.get(self._app_id, {}).get(kind, []):
            raise PluginError(
                "app_call_not_authorized",
                "target package has not exported this operation to the App",
            )
        caller = self._context.get_app(self._app_id)
        try:
            caller._permission_profile.kernel_grant_for(name, "plugin:" + instance_id)
        except CapabilityDenied as exc:
            raise PluginError(
                "app_call_not_granted",
                "the installed App has no grant for this package operation",
            ) from exc
        return runtime, actor

    def query(self, instance_id, name, payload, *, actor_id=None):
        runtime, actor = self._runtime(instance_id, actor_id, name, "query")
        return runtime.observe(name, payload, actor_id=actor, app_id=self._app_id)

    def command(self, instance_id, name, payload, *, actor_id=None, idempotency_key=""):
        runtime, actor = self._runtime(instance_id, actor_id, name, "command")
        result = runtime.command(
            name,
            payload,
            actor_id=actor,
            app_id=self._app_id,
            idempotency_key=idempotency_key,
        )

        # A transaction receipt stays immediate; it still cannot carry engine-only data.
        return strip_engine_internal_projection(result)
