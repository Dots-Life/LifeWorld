"""Capability boundary for package-authored work; state remains owned by async."""

from copy import deepcopy
from dataclasses import asdict, replace

from .async_actions import Interrupt, PendingAction
from .async_contracts import PUBLIC_REQUEST_SCHEMAS, READ_SCHEMA
from ..authoring.schema import validate_value
from ..kernel import CommandRejected


class AsyncRequestCommands:
    name = "async"

    def __init__(self, queue):
        self.queue = queue
        registry = queue.ctx.kernel.registry
        registry.register_command("async.request.submit", self.submit)
        registry.register_command("async.request.respond", self.respond)
        registry.register_command("async.request.cancel", self.cancel)
        registry.register_query("async.request.read", self.read)

    @staticmethod
    def principal(command):
        source, actor = command.source, command.actor_ref
        app = source.removeprefix("app:")
        if (
            not source.startswith("app:")
            or not app
            or app != app.strip()
            or not actor
            or actor != actor.strip()
            or actor.startswith(("organization:", "system:", "plugin:"))
        ):
            raise CommandRejected(
                "async_principal_required", "a signed-in App principal is required"
            )
        try:
            validate_value(
                command.payload, PUBLIC_REQUEST_SCHEMAS[command.kind], path=command.kind
            )
        except ValueError as exc:
            raise CommandRejected("invalid_async_request", str(exc)) from exc
        if (
            command.aggregate_ref
            and command.aggregate_ref != "async:" + command.payload["ref"]
        ):
            raise CommandRejected(
                "invalid_async_request", "async routing reference differs from payload"
            )
        return app

    def submit(self, command):
        app = self.principal(command)
        payload = deepcopy(command.payload)
        interrupt = payload.pop("interrupt")
        action = PendingAction(
            **payload,
            app_id=app,
            user_ref=command.actor_ref,
            submitted_at_sec=self.queue.ctx.clock.seconds(),
            interrupt=Interrupt(**interrupt) if interrupt is not None else None,
        )
        return self.queue._plan_submit(replace(command, payload=asdict(action)))

    def respond(self, command):
        app = self.principal(command)
        return self.queue._plan_respond(
            replace(
                command,
                kind="async.action.respond",
                payload={**command.payload, "app_id": app, "result_updates": {}},
            )
        )

    def cancel(self, command):
        app = self.principal(command)
        return self.queue._plan_cancel(
            replace(
                command,
                kind="async.action.cancel",
                payload={**command.payload, "app_id": app},
            )
        )

    def read(self, payload, actor, resource_ref, constraints):
        # A read grant permits other installed Apps of this resident to display
        # progress. Mutation still requires the original submitting App.
        del constraints
        try:
            validate_value(payload, READ_SCHEMA, path="async.request.read")
        except ValueError as exc:
            raise CommandRejected("invalid_async_request", str(exc)) from exc
        if resource_ref and resource_ref != "async:" + payload["ref"]:
            raise CommandRejected(
                "invalid_async_request", "async routing reference differs from payload"
            )
        action = self.queue.get(payload["ref"])
        if action is None or not actor or action.user_ref != actor:
            return {"action": None}
        interrupt = (
            action.active_interrupt(self.queue.ctx.clock.seconds())
            if action.status == "pending"
            else None
        )
        return {
            "action": {
                "ref": action.ref,
                "description": action.description,
                "status": action.status,
                "submitted_at_sec": action.submitted_at_sec,
                "revision": action.revision,
                "result": deepcopy(action.result),
                "interrupt": {"kind": interrupt.kind, "prompt": interrupt.prompt}
                if interrupt
                else None,
            }
        }
