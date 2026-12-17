"""Durable asynchronous work on the shared World clock.

Apps submit an owned record, then respond to declared interruptions or cancel
it through queue commands. At each due moment the queue commits its terminal
state and completion fact together. Notifications consume the fact separately.
No lookup resolves work, samples an outcome, or changes the record. Business
outcomes belong to the submitting package; they are opaque JSON to this owner.
"""

from __future__ import annotations

from copy import deepcopy
from dataclasses import asdict

from .events import Event, CATEGORY_SYSTEM
from .async_contracts import ACTION_SCHEMA, REQUEST_SCHEMAS
from ..authoring.schema import validate_value


from worldengine_sdk.async_records import Interrupt, PendingAction


class AsyncActionQueue:
    """Single owner of durable asynchronous records; reads return detached copies.

    Bound once to a World Kernel. Commands and admitted domain requests change
    this state; completion facts are independent of notification preferences.
    """

    name = "async"

    def __init__(self):
        self._actions: dict[str, PendingAction] = {}
        self._pending_refs: dict[str, None] = {}
        self.ctx = None

    def bind(self, context):
        if self.ctx is not None:
            raise RuntimeError("async queue is already bound")
        self.ctx = context
        from .async_requests import AsyncRequestCommands

        AsyncRequestCommands(self)
        for kind, planner in (
            ("submit", self._plan_submit),
            ("respond", self._plan_respond),
            ("cancel", self._plan_cancel),
            ("settle", self._plan_settle),
        ):
            context.kernel.registry.register_command("async.action." + kind, planner)
        context.bus.subscribe(
            "AsyncActionChanged",
            self._apply_changed,
            priority=0,
            subscriber_name=self.name,
        )
        context.bus.subscribe(
            "AsyncActionDisruptionRequested",
            self._apply_disruption,
            priority=0,
            subscriber_name=self.name,
        )

    @staticmethod
    def _decode(row):
        validate_value(row, ACTION_SCHEMA, path="async/action")
        if any(row[key] != row[key].strip() for key in ("ref", "app_id", "user_ref")):
            raise ValueError("async identities must be exact nonempty strings")
        if row["resolve_at_sec"] < row["submitted_at_sec"]:
            raise ValueError("async resolution precedes submission")
        if row["status"] == "pending" and row["result"] is not None:
            raise ValueError("pending async action cannot have a result")
        if row["status"] != "pending" and type(row["result"]) is not dict:
            raise ValueError("terminal async action requires a result")
        value = deepcopy(row)
        interrupt = value.pop("interrupt")
        return PendingAction(
            **value, interrupt=Interrupt(**interrupt) if interrupt is not None else None
        )

    def _command(self, kind, payload, *, actor_ref=""):
        from ..kernel import CommandEnvelope, CommandRejected

        if self.ctx is None:
            raise RuntimeError("async queue requires a World Kernel")
        result = self.ctx.kernel.execute_batch(
            (
                CommandEnvelope(
                    "async.action." + kind,
                    payload,
                    actor_ref=actor_ref,
                    source="system:async",
                    aggregate_ref="async:" + payload["ref"],
                ),
            )
        )
        if not result.ok:
            self.ctx.kernel.ensure_healthy()
            raise CommandRejected(
                result.error_code,
                result.result.get("message", "async operation rejected"),
            )
        return self.get(payload["ref"])

    @property
    def actions(self):
        return deepcopy(self._actions)

    def get(self, ref):
        return deepcopy(self._actions.get(ref))

    def submit(self, action):
        return self._command("submit", asdict(action), actor_ref=action.user_ref)

    def respond(
        self,
        ref,
        *,
        app_id,
        user_ref,
        token="",
        result_updates=None,
        expected_revision=None,
    ):
        action = self.get(ref)
        return self._command(
            "respond",
            dict(
                ref=ref,
                app_id=app_id,
                token=token,
                result_updates=deepcopy(
                    {} if result_updates is None else result_updates
                ),
                expected_revision=expected_revision
                if expected_revision is not None
                else (action.revision if action else 0),
            ),
            actor_ref=user_ref,
        )

    def cancel(self, ref, *, app_id, user_ref):
        action = self.get(ref)
        if (
            action is None
            or action.app_id != app_id
            or action.user_ref != user_ref
            or action.status != "pending"
        ):
            return False
        self._command(
            "cancel",
            dict(ref=ref, app_id=app_id, expected_revision=action.revision),
            actor_ref=user_ref,
        )
        return True

    @staticmethod
    def _plan_change(action, operation, *events):
        from ..kernel import CommandPlan

        previous = action.revision
        action.revision += 1
        return CommandPlan(
            {"ref": action.ref, "status": action.status},
            (
                Event(
                    "AsyncActionChanged",
                    {
                        "action": asdict(action),
                        "previous_revision": previous,
                        "operation": operation,
                    },
                    "system:async",
                    CATEGORY_SYSTEM,
                ),
                *events,
            ),
            changed_refs=("async:" + action.ref,),
        )

    def _plan_submit(self, command):
        from ..kernel import CommandRejected

        try:
            action = self._decode(command.payload)
        except ValueError as exc:
            raise CommandRejected("invalid_async_action", str(exc)) from exc
        if action.ref in self._actions:
            raise CommandRejected(
                "async_reference_exists", "async reference is already in use"
            )
        if action.status != "pending" or action.revision != 0:
            raise CommandRejected(
                "invalid_async_action", "new action must be pending at revision zero"
            )
        if action.interrupt and (
            action.interrupt.satisfied or action.interrupt.notified
        ):
            raise CommandRejected(
                "invalid_async_action",
                "new interrupt must be unanswered and unannounced",
            )
        if command.actor_ref != action.user_ref:
            raise CommandRejected(
                "async_owner_mismatch",
                "action recipient differs from submitting principal",
            )
        return self._plan_change(action, "submit")

    def _pending(self, command, *, app_owned=True):
        from ..kernel import CommandRejected

        try:
            validate_value(
                command.payload, REQUEST_SCHEMAS[command.kind], path="async/request"
            )
        except ValueError as exc:
            raise CommandRejected("invalid_async_request", str(exc)) from exc
        action = self.get(command.payload["ref"])
        if action is None:
            raise CommandRejected("async_not_found", "async action does not exist")
        if app_owned and (
            action.app_id != command.payload["app_id"]
            or command.actor_ref != action.user_ref
        ):
            raise CommandRejected(
                "async_owner_mismatch", "action belongs to another App or user"
            )
        if action.status != "pending":
            raise CommandRejected(
                "async_not_pending", "async action is already terminal"
            )
        if command.payload["expected_revision"] != action.revision:
            raise CommandRejected(
                "async_revision_conflict", "async action changed before the request"
            )
        return action

    def _plan_respond(self, command):
        from ..kernel import CommandRejected

        action = self._pending(command)
        now = self.ctx.clock.seconds()
        interrupt = action.active_interrupt(now)
        if interrupt is None:
            raise CommandRejected(
                "async_not_blocked", "no active request awaits a response"
            )
        if interrupt.accepts and command.payload["token"] not in interrupt.accepts:
            raise CommandRejected(
                "async_response_not_accepted",
                "response does not meet the declared request",
            )
        updates = command.payload["result_updates"]
        if type(updates) is not dict or set(updates) - set(action.resolve_payload):
            raise CommandRejected(
                "invalid_async_response",
                "response may update only existing result fields",
            )
        action.resolve_payload.update(deepcopy(updates))
        interrupt.satisfied = True
        action.resolve_at_sec = max(action.resolve_at_sec, now) + interrupt.delay_sec
        return self._plan_change(action, "respond")

    def _plan_cancel(self, command):
        action = self._pending(command)
        action.status, action.result = (
            "cancelled",
            {"status": "cancelled", "ref": action.ref},
        )
        return self._plan_change(action, "cancel")

    def _plan_settle(self, command):
        from ..kernel import CommandRejected

        action = self._pending(command, app_owned=False)
        now = self.ctx.clock.seconds()
        interrupt = action.active_interrupt(now)
        common = dict(
            ref=action.ref,
            app_id=action.app_id,
            description=action.description,
            user=action.user_ref,
        )
        if interrupt is not None:
            if interrupt.notified:
                raise CommandRejected(
                    "async_not_due", "active interruption was already announced"
                )
            interrupt.notified = True
            notice = Event(
                "AsyncActionBlocked",
                {
                    **common,
                    "kind": interrupt.kind,
                    "prompt": interrupt.prompt,
                    "notification_text": interrupt.prompt,
                },
                "system:async",
                CATEGORY_SYSTEM,
            )
            return self._plan_change(action, "blocked", notice)
        if action.resolve_at_sec > now:
            raise CommandRejected("async_not_due", "async completion is not due")
        action.status, action.result = "resolved", deepcopy(action.resolve_payload)
        completed = Event(
            "AsyncActionResolved",
            {
                **common,
                "result": deepcopy(action.result),
                "notification_text": action.notification_text,
                "notify_on_resolve": action.notify_on_resolve,
            },
            "system:async",
            CATEGORY_SYSTEM,
        )
        return self._plan_change(action, "resolve", completed)

    def _apply_changed(self, event):
        row, previous = event.payload["action"], event.payload["previous_revision"]
        action = self._decode(row)
        current = self._actions.get(action.ref)
        if (
            current.revision if current else 0
        ) != previous or action.revision != previous + 1:
            raise ValueError("async action revision mismatch")
        if current and (
            current.app_id != action.app_id or current.user_ref != action.user_ref
        ):
            raise ValueError("async action ownership cannot change")
        self._actions[action.ref] = action
        if action.status == "pending":
            self._pending_refs.setdefault(action.ref, None)
        else:
            self._pending_refs.pop(action.ref, None)

    def _apply_disruption(self, event):
        p = event.payload
        action = self._actions.get(p["ref"])
        if (
            action is None
            or action.status != "pending"
            or (action.interrupt and not action.interrupt.satisfied)
        ):
            return
        # Stored records are replaced, never mutated: an in-flight Kernel
        # Readers may retain a detached view of the previous record.
        action = deepcopy(action)
        action.interrupt = Interrupt(**deepcopy(p["interrupt"]))
        action.revision += 1
        self._actions[action.ref] = action
        self.ctx.kernel.event_port.publish(
            Event(
                "AsyncActionDisrupted",
                {
                    "ref": action.ref,
                    "kind": action.interrupt.kind,
                    "cause": p["cause"],
                    "entity_id": p["entity_id"],
                },
                "system:async",
                CATEGORY_SYSTEM,
            )
        )

    def settle(self, now_sec):
        if now_sec != self.ctx.clock.seconds():
            raise ValueError("async settlement must use the current world moment")
        resolved = []
        for ref in tuple(self._pending_refs):
            action = self._actions[ref]
            if action.status != "pending":
                continue
            interrupt = action.active_interrupt(now_sec)
            due = (interrupt is not None and not interrupt.notified) or (
                interrupt is None and action.resolve_at_sec <= now_sec
            )
            if not due:
                continue
            final = self._command(
                "settle", {"ref": action.ref, "expected_revision": action.revision}
            )
            if final.status == "resolved":
                resolved.append(final)
        return resolved

    def pending_for(self, app_id):
        return [
            deepcopy(a)
            for a in (self._actions[ref] for ref in self._pending_refs)
            if a.app_id == app_id
        ]

    def all_pending(self):
        return [deepcopy(self._actions[ref]) for ref in self._pending_refs]

    def next_resolve_sec(self):
        return min(
            (self._actions[ref].resolve_at_sec for ref in self._pending_refs),
            default=None,
        )

    def next_event_sec(self, now):
        return min(
            (
                a.barrier_sec()
                for a in (self._actions[ref] for ref in self._pending_refs)
                if not a.active_interrupt(now) and a.barrier_sec() > now
            ),
            default=None,
        )

    def pending_depending_on(self, entity_id):
        return [a for a in self.all_pending() if entity_id in a.depends_on]

    def snapshot(self):
        return [asdict(a) for a in self._actions.values()]

    def restore(self, data):
        if type(data) is not list:
            raise ValueError("async snapshot must be a list")
        restored = {}
        for row in data:
            action = self._decode(row)
            if action.ref in restored or action.revision < 1:
                raise ValueError("duplicate or uncommitted async snapshot record")
            restored[action.ref] = action
        self._actions = restored
        self._pending_refs = {
            ref: None for ref, a in restored.items() if a.status == "pending"
        }

    def has_due(self, now_sec):
        for ref in self._pending_refs:
            action = self._actions[ref]
            interrupt = action.active_interrupt(now_sec)
            if interrupt is not None:
                if not interrupt.notified:
                    return True
            elif action.resolve_at_sec <= now_sec:
                return True
        return False
