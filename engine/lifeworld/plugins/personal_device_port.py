"""Publisher SDK access available only inside an authorized user Actor command."""

from worldengine_sdk import PluginError


class PersonalDevicePort:
    def __init__(self, context):
        self.context = context
        if context._actor_policy_id != "principal.llm":
            raise PluginError(
                "personal_device_denied",
                "this operation requires the user's own device approval",
            )
        self._service = context.runtime.world.ctx.personal_devices
        if self._service is None:
            raise PluginError(
                "personal_device_unavailable",
                "the user has no configured personal device",
            )

    def perform(self, operation: str, payload: dict, *, action_id: str):
        self.context.require_transaction()
        if not isinstance(action_id, str) or not action_id.strip():
            raise PluginError(
                "personal_action_invalid", "a business action identity is required"
            )

        def before_write():
            kernel = self.context.runtime.world.kernel
            kernel.enlist(self._service)
            kernel.enlist(self._service.documents)
            self.context._transaction.write_started = True

        extra = {}
        if operation == "offline_transaction":
            # I-18 B: the App's own declaration names the materials; the
            # verifier reads owner-verified evidence at the current World time.
            transaction = payload.get("transaction") if type(payload) is dict else None
            declared = getattr(self.context.runtime.plugin, "offline_transactions", {})
            registry = self.context.runtime.world.kernel.registry.evidence
            clock = self.context.runtime.world.clock

            def verify_evidence(requirements, references):
                return registry.verify(
                    requirements, references, at_sec=clock.seconds()
                )

            extra = {
                "declaration": declared.get(transaction),
                "verify_evidence": verify_evidence,
            }
        try:
            return self._service.perform(
                owner=self.context.actor_id,
                app_id=self.context.app_id,
                request_id=action_id,
                operation=operation,
                payload=payload,
                before_write=before_write,
                **extra,
            )
        except Exception as error:
            if isinstance(error, (ValueError, PermissionError, KeyError)):
                from lifeworld.kernel import CommandRejected

                self.context._transaction.failure = CommandRejected(
                    "personal_action_rejected", str(error)
                )
                raise PluginError("personal_action_rejected", str(error)) from error
            self.context._transaction.failure = error
            raise
