"""Authoritative person-to-person messages and user notification projections."""

from __future__ import annotations

import hashlib
import re
from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from ..core.business_truth import (
    BusinessLifecycle,
    STATELESS_LIFECYCLE,
    BusinessProjection,
    BusinessRecordContract,
    reference_field,
    scalar_field,
    BusinessStateEffect,
    command_trigger,
)
from ..core.events import CATEGORY_SYSTEM, Event, SystemEvents
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest


from .notifications import NotificationMixin, NOTIFICATION_RECORD


_STABLE_THREAD_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]*")


class CommunicationSystem(NotificationMixin, BaseSystem):
    """Own message delivery; derive notifications from committed world events."""

    name = "communication"
    business_records = (
        NOTIFICATION_RECORD,
        BusinessRecordContract(
            "communication.message",
            "message_id",
            (
                scalar_field("message_id", "scalar.identifier"),
                reference_field(
                    "organization_ref", "organizations.organization", optional=True
                ),
                scalar_field("status", "scalar.state"),
                scalar_field("thread_id", "scalar.identifier"),
            ),
            BusinessLifecycle(
                "status",
                ("delivered", "queued", "read"),
                ("queued",),
                ("read",),
                (
                    BusinessStateEffect(
                        command_trigger("communication.message.send"),
                        "",
                        "queued",
                        False,
                    ),
                    BusinessStateEffect(
                        command_trigger("communication.message.read"),
                        "delivered",
                        "read",
                        False,
                    ),
                    BusinessStateEffect(
                        command_trigger("communication.message.deliver"),
                        "queued",
                        "delivered",
                        False,
                    ),
                ),
            ),
            (
                BusinessProjection(
                    "communication.inbox.read",
                    "messages[]",
                    ("message_id", "organization_ref", "status", "thread_id"),
                ),
                BusinessProjection(
                    "communication.replies.list",
                    "messages[]",
                    ("message_id", "organization_ref", "status", "thread_id"),
                ),
                BusinessProjection(
                    "communication.sent.list",
                    "messages[]",
                    ("message_id", "organization_ref", "status", "thread_id"),
                ),
            ),
        ),
        BusinessRecordContract(
            "communication.correspondence",
            "message_id",
            tuple(
                (
                    scalar_field(
                        key,
                        "scalar.identifier"
                        if key
                        in {"message_id", "recipient_ref", "sender_ref", "thread_id"}
                        else "scalar.text",
                        optional=key in {"organization_ref", "subject"},
                    )
                    for key in (
                        "body",
                        "message_id",
                        "organization_ref",
                        "recipient_ref",
                        "sender_ref",
                        "status",
                        "subject",
                        "thread_id",
                    )
                )
            ),
            STATELESS_LIFECYCLE,
            (
                BusinessProjection(
                    "communication.messages.inspect",
                    "messages[]",
                    (
                        "body",
                        "message_id",
                        "organization_ref",
                        "recipient_ref",
                        "sender_ref",
                        "status",
                        "subject",
                        "thread_id",
                    ),
                ),
            ),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.threads: dict[str, list[str]] = {}
        self.messages: dict[str, dict[str, Any]] = {}
        self.notifications: dict[str, list[dict[str, Any]]] = {}
        self._formatters = {
            SystemEvents.DELIVERY_DELAYED: (
                "配送延迟",
                lambda payload: f"订单{payload.get('order_id')}因{payload.get('cause')}延迟，预计{payload.get('new_eta')}分钟送达",
            ),
            "CommitmentBreached": (
                "承诺已逾期",
                lambda payload: f"承诺{payload.get('commitment_id')}中的义务{payload.get('obligation_id')}已到期，状态已更新为违约",
            ),
        }

    def register(self) -> None:
        self.register_notifications()
        for event_type, handler in (
            ("CommunicationMessageQueued", self._on_queued),
            ("CommunicationMessageDelivered", self._on_delivered),
            ("CommunicationMessageRead", self._on_read),
        ):
            self.ctx.bus.subscribe(
                event_type, handler, subscriber_name=self.name, priority=8
            )
        for event_type in self._formatters:
            self.ctx.bus.subscribe(
                event_type,
                self._on_notification_event,
                subscriber_name=self.name,
                priority=50,
            )
        for event_type, handler in (
            ("AsyncActionResolved", self._on_async_resolved),
            ("AsyncActionBlocked", self._on_async_blocked),
        ):
            self.ctx.bus.subscribe(
                event_type, handler, subscriber_name=self.name, priority=50
            )
        registry = self.ctx.kernel.registry
        registry.register_command("communication.message.send", self._plan_send)
        registry.register_command("communication.message.deliver", self._plan_deliver)
        registry.register_command("communication.message.read", self._plan_read)
        registry.register_query("communication.thread.read", self._query_thread)
        registry.register_query("communication.inbox.read", self._query_inbox)
        registry.register_query("communication.sent.list", self._query_sent)
        registry.register_query(
            "communication.messages.inspect", self._inspect_messages
        )
        registry.register_query("communication.replies.list", self._query_replies)
        registry.register_query(
            "communication.notifications.read", self._query_notifications
        )

    def get_notifications(
        self, user: str, unread_only: bool = False
    ) -> list[dict[str, Any]]:
        rows = [
            row
            for row in self.notifications.get(user, [])
            if row["status"] in {"delivered", "read"}
            and (
                row["expires_at_sec"] is None
                or self.ctx.clock.seconds() < row["expires_at_sec"]
            )
        ]
        selected = [row for row in rows if not row["read"]] if unread_only else rows
        return [self.present_notification(row) for row in selected]

    def _plan_send(self, command):
        payload = command.payload
        recipient = str(payload.get("recipient_ref", "")).strip()
        body = str(payload.get("body", "")).strip()
        if not recipient or not body:
            raise CommandRejected("invalid_message", "recipient and body required")
        command_digest = hashlib.sha256(command.command_id.encode("utf-8")).hexdigest()[
            :24
        ]
        message_id = str(payload.get("message_id") or f"msg-{command_digest}")
        if message_id in self.messages:
            raise CommandRejected("duplicate_message", "message_id already exists")
        if "thread_id" in payload:
            thread_id = payload["thread_id"]
            if (
                type(thread_id) is not str
                or thread_id != thread_id.strip()
                or (not _STABLE_THREAD_ID.fullmatch(thread_id))
            ):
                raise CommandRejected(
                    "invalid_thread_id",
                    "thread_id must be a canonical stable identifier",
                )
        else:
            participants = "\x1f".join(sorted((command.actor_ref, recipient)))
            digest = hashlib.sha256(participants.encode("utf-8")).hexdigest()[:24]
            thread_id = f"thread-{digest}"
        delay = max(1, int(payload.get("delivery_delay_sec", 2)))
        value = {
            "message_id": message_id,
            "organization_ref": str(payload.get("organization_ref") or ""),
            "thread_id": thread_id,
            "sender_ref": command.actor_ref,
            "sender_operation": "person" if command.source.startswith("actor:") or command.source == "app:actor-runtime" else "account_session" if command.source.startswith("app:") else "service",
            "recipient_ref": recipient,
            "channel": str(payload.get("channel", "message")),
            "subject": str(payload.get("subject", "")),
            "body": body,
        }
        return CommandPlan(
            {"status": "sending", "message_id": message_id, "thread_id": thread_id},
            (
                Event(
                    "CommunicationMessageQueued", value, command.source, CATEGORY_SYSTEM
                ),
            ),
            (
                ScheduleRequest(
                    self.ctx.clock.seconds() + delay,
                    CommandEnvelope(
                        "communication.message.deliver",
                        {"message_id": message_id},
                        source="system:communication",
                        aggregate_ref=f"message:{message_id}",
                    ),
                    self.name,
                    20,
                    f"deliver:{message_id}",
                ),
            ),
            changed_refs=(
                f"message:{message_id}",
                f"thread:{thread_id}",
                f"communication-mailbox:{command.actor_ref}",
                f"communication-mailbox:{recipient}",
            ),
        )

    def _plan_deliver(self, command):
        message_id = str(command.payload.get("message_id", ""))
        message = self.messages.get(message_id)
        if not message or message["status"] != "queued":
            raise CommandRejected("message_unavailable", "message cannot be delivered")
        return CommandPlan(
            {"message_id": message_id, "status": "delivered"},
            (
                Event(
                    "CommunicationMessageDelivered",
                    {
                        "message_id": message_id,
                        "thread_id": message["thread_id"],
                        "sender_ref": message["sender_ref"],
                        "sender_operation": message["sender_operation"],
                        "recipient_ref": message["recipient_ref"],
                        "channel": message["channel"],
                        "subject": message["subject"],
                        "body": message["body"],
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(
                f"message:{message_id}",
                f"thread:{message['thread_id']}",
                f"communication-mailbox:{message['sender_ref']}",
                f"communication-mailbox:{message['recipient_ref']}",
            ),
        )

    def _plan_read(self, command):
        message_id = str(command.payload.get("message_id", ""))
        message = self.messages.get(message_id)
        if (
            not message
            or message["recipient_ref"] != command.actor_ref
            or message["status"] not in {"delivered", "read"}
        ):
            raise CommandRejected("message_unavailable", "message unavailable")
        return CommandPlan(
            {"message_id": message_id, "status": "read"},
            (
                Event(
                    "CommunicationMessageRead",
                    {"message_id": message_id, "reader_ref": command.actor_ref},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(
                f"message:{message_id}",
                f"thread:{message['thread_id']}",
                f"communication-mailbox:{message['sender_ref']}",
                f"communication-mailbox:{message['recipient_ref']}",
            ),
        )

    def _on_queued(self, event):
        message = {
            **deepcopy(event.payload),
            "status": "queued",
            "sent_at": self.ctx.clock.iso(),
            "delivered_at": "",
            "read_at": "",
        }
        self.messages[message["message_id"]] = message
        self.threads.setdefault(message["thread_id"], []).append(message["message_id"])

    def _on_delivered(self, event):
        message = self.messages[event.payload["message_id"]]
        message["status"] = "delivered"
        message["delivered_at"] = self.ctx.clock.iso()

    def _on_read(self, event):
        message = self.messages[event.payload["message_id"]]
        message["status"] = "read"
        message["read_at"] = self.ctx.clock.iso()

    def _on_notification_event(self, event: Event) -> None:
        user = event.payload.get("user")
        if not user:
            return
        title, formatter = self._formatters[event.type]
        try:
            body = formatter(event.payload)
        except Exception:
            body = title
        source = str(event.source)
        app_id = str(event.payload.get("app_id", ""))
        if not app_id and source.startswith("app:"):
            app_id = source.removeprefix("app:").split(":", 1)[0]
        self._emit_derived_notice(event, user, title, body, event.type, app_id=app_id)

    def _on_async_resolved(self, event: Event) -> None:
        payload = event.payload
        if not payload["notify_on_resolve"]:
            return
        user = payload.get("user")
        if not user:
            return
        app_id = str(payload.get("app_id", ""))
        body = (
            payload.get("notification_text")
            or f"{payload.get('description', '操作')}已完成"
        )
        self._emit_derived_notice(
            event,
            user,
            f"[{app_id}] 操作完成",
            body,
            "AsyncActionResolved",
            deep_link=f"/gui/{app_id}/" if app_id else "",
            app_id=app_id,
        )

    def _on_async_blocked(self, event: Event) -> None:
        payload = event.payload
        user = payload.get("user")
        if not user:
            return
        app_id = str(payload.get("app_id", ""))
        self._emit_derived_notice(
            event,
            user,
            f"[{app_id}] 需要您处理",
            f"{payload.get('description', '申请')}（{payload.get('ref', '')}）：{payload.get('prompt', '')}",
            "AsyncActionBlocked",
            deep_link=f"/gui/{app_id}/" if app_id else "",
            app_id=app_id,
        )

    def _query_thread(self, payload, actor_ref, resource_ref, constraints):
        del constraints
        if set(payload) != {"thread_id"}:
            raise CommandRejected(
                "invalid_query", "thread query requires exactly thread_id"
            )
        thread_id = str(payload.get("thread_id", "")).strip()
        if not thread_id or resource_ref != f"thread:{thread_id}":
            raise CommandRejected(
                "invalid_query", "thread resource_ref does not match thread_id"
            )
        rows = [
            self.messages[message_id] for message_id in self.threads.get(thread_id, [])
        ]
        return {
            "thread_id": thread_id,
            "messages": [
                deepcopy(message)
                for message in rows
                if message["sender_ref"] == actor_ref
                and message["status"] in {"queued", "delivered", "read"}
                or (
                    message["recipient_ref"] == actor_ref
                    and message["status"] in {"delivered", "read"}
                )
            ],
        }

    def _query_inbox(self, payload, actor_ref, resource_ref, constraints):
        del constraints
        if resource_ref != f"communication-mailbox:{actor_ref}":
            raise CommandRejected(
                "invalid_query", "mailbox resource_ref does not match actor"
            )
        allowed = {"unread_only", "include_sent"}
        unknown = sorted(set(payload) - allowed)
        if unknown:
            raise CommandRejected(
                "invalid_query", f"unsupported inbox query fields: {', '.join(unknown)}"
            )
        for field in allowed:
            if field in payload and (not isinstance(payload[field], bool)):
                raise CommandRejected("invalid_query", f"{field} must be a boolean")
        unread_only = payload.get("unread_only", False)
        include_sent = payload.get("include_sent", False)

        def visible(message: dict[str, Any]) -> bool:
            received = message["recipient_ref"] == actor_ref and message["status"] in {
                "delivered",
                "read",
            }
            sent = (
                include_sent
                and message["sender_ref"] == actor_ref
                and (message["status"] in {"queued", "delivered", "read"})
            )
            if unread_only:
                return received and message["status"] == "delivered"
            return received or sent

        return {
            "messages": [
                deepcopy(message)
                for message in self.messages.values()
                if visible(message)
            ]
        }

    def _inspect_messages(self, payload, actor_ref, resource_ref, constraints):
        fields = (
            "body",
            "message_id",
            "organization_ref",
            "recipient_ref",
            "sender_ref",
            "status",
            "subject",
            "thread_id",
        )
        return {
            "messages": [
                {key: row.get(key, "") for key in fields}
                for row in self.messages.values()
                if actor_ref in {row["sender_ref"], row["recipient_ref"]}
            ]
        }

    def _query_sent(self, payload, actor_ref, resource_ref, constraints):
        return {
            "messages": [
                deepcopy(row)
                for row in self.messages.values()
                if row["sender_ref"] == actor_ref
                and row["status"] in {"delivered", "read"}
            ]
        }

    def _query_replies(self, payload, actor_ref, resource_ref, constraints):
        replies = []
        for ids in self.threads.values():
            contacted = set()
            for message_id in ids:
                row = self.messages[message_id]
                if row["status"] not in {"delivered", "read"}:
                    continue
                if row["sender_ref"] == actor_ref:
                    contacted.add(row["recipient_ref"])
                elif (
                    row["recipient_ref"] == actor_ref and row["sender_ref"] in contacted
                ):
                    replies.append(deepcopy(row))
        return {"messages": replies}

    def _query_notifications(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        return {
            "notifications": self.get_notifications(
                actor_ref, bool(payload.get("unread_only", False))
            )
        }

    def snapshot(self):
        return {
            "threads": deepcopy(self.threads),
            "messages": deepcopy(self.messages),
            "notifications": deepcopy(self.notifications),
        }

    def restore(self, state):
        self.threads = deepcopy(state.get("threads", {}))
        self.messages = deepcopy(state.get("messages", {}))
        self.notifications = deepcopy(state["notifications"])
        self.rebuild_notification_index()
