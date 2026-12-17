"""File handles participate in the caller's atomic publication boundary."""

from worldengine_sdk import PluginError
from worldengine_sdk.files import Files


class PluginFiles(Files):
    def __init__(self, context):
        self.context = context
        super().__init__(
            getattr(context.runtime.world.ctx, "documents", None),
            owner_id=context.actor_id,
            app_id=context.runtime.binding.get("app_id") or context.instance_id,
            clock=context.runtime.world.clock,
        )

    def _write(self, operation, callback, *args, **kwargs):
        context = self.context
        context.require_transaction()
        context.runtime.world.kernel.ensure_healthy()
        context.runtime.world.kernel.enlist(self._store)
        context._transaction.raise_if_failed()
        try:
            result = callback(*args, **kwargs)
            context._transaction.write_started = True
            return result
        except (ValueError, KeyError, PermissionError) as error:
            from lifeworld.kernel import CommandRejected

            context._transaction.failure = CommandRejected(
                "file_operation_rejected", str(error)
            )
            raise PluginError("file_operation_rejected", str(error)) from error
        except Exception as error:
            context._transaction.failure = error
            raise

    def put(self, display_name, content, mime="application/octet-stream"):
        return self._write("file_write", super().put, display_name, content, mime)

    def share(self, handle, target_app_id):
        return self._write(
            "file_share",
            super().share,
            handle,
            target_app_id,
            delivery_id=self.context.request_id + ":" + handle + ":" + target_app_id,
        )
