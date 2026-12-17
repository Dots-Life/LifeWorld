"""Published notifications are delivered and read as separate owned facts."""

from copy import deepcopy
import hashlib

from ..core.events import Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest
from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    BusinessStateEffect,
    event_trigger,
    scalar_field,
)

NOTIFICATION_RECORD = BusinessRecordContract(
    "communication.notification",
    "notification_id",
    tuple(
        scalar_field(key, "scalar." + kind)
        for key, kind in sorted(
            dict(
                notification_id="identifier",
                subject_ref="identifier",
                issuer_ref="identifier",
                status="state",
            ).items()
        )
    ),
    BusinessLifecycle(
        "status",
        ("delivered", "expired", "published", "read"),
        ("published",),
        ("expired",),
        tuple(
            BusinessStateEffect(event_trigger(event), before, after, False)
            for before, after, event in sorted(
                (
                    ("", "published", "NotificationPublished"),
                    ("published", "delivered", "NotificationDelivered"),
                    ("published", "expired", "NotificationExpired"),
                    ("delivered", "read", "NotificationRead"),
                    ("delivered", "expired", "NotificationExpired"),
                    ("read", "expired", "NotificationExpired"),
                )
            )
        ),
    ),
    (
        BusinessProjection(
            "communication.notification.read",
            "notification",
            ("issuer_ref", "notification_id", "status", "subject_ref"),
        ),
        BusinessProjection(
            "communication.notifications.read",
            "notifications[]",
            ("issuer_ref", "notification_id", "status", "subject_ref"),
        ),
    ),
)


class NotificationMixin:
    def register_notifications(self):
        self.notification_index = {}
        registry = self.ctx.kernel.registry
        for suffix, handler in (
            ("publish", self._publish_notice),
            ("deliver", self._deliver_notice),
            ("expire", self._expire_notice),
            ("mark_read", self._read_notice),
        ):
            registry.register_command("communication.notification." + suffix, handler)
        registry.register_query("communication.notification.read", self._query_notice)
        for name in (
            "NotificationPublished",
            "NotificationDelivered",
            "NotificationRead",
            "NotificationExpired",
        ):
            self.ctx.bus.subscribe(
                name, self._reduce_notice, subscriber_name=self.name, priority=8
            )

    def rebuild_notification_index(self):
        self.notification_index = {
            row["notification_id"]: (user, index)
            for user, rows in self.notifications.items()
            for index, row in enumerate(rows)
        }

    def notification(self, ref):
        position = self.notification_index.get(ref)
        return (
            deepcopy(self.notifications[position[0]][position[1]]) if position else None
        )

    def _notice_event(self, name, row):
        content = (
            {key: row[key] for key in ("title", "body", "kind", "reference_ref")}
            if name == "NotificationDelivered"
            else {}
        )
        return Event(
            name,
            dict(
                notification_id=row["notification_id"],
                subject_ref=row["subject_ref"],
                issuer_ref=row["issuer_ref"],
                at_sec=self.ctx.clock.seconds(),
                **content,
            ),
            "system:communication",
        )

    def _notice_plan(self, row):
        if row["notification_id"] in self.notification_index:
            raise CommandRejected(
                "notification_exists", "notification identity already used"
            )
        return CommandPlan(
            dict(notification_id=row["notification_id"], status="published"),
            (
                Event(
                    "NotificationPublished",
                    dict(notification=deepcopy(row)),
                    "system:communication",
                ),
            ),
            changed_refs=(
                "notification:" + row["notification_id"],
                "notifications:" + row["subject_ref"],
            ),
        )

    def _publish_notice(self, command):
        from ..authoring.contracts import capability

        try:
            capability(command.kind, kind="command").validate_input(command.payload)
        except ValueError as exc:
            raise CommandRejected("invalid_notification", str(exc)) from exc
        if not command.actor_ref:
            raise CommandRejected("notification_forbidden", "actual publisher required")
        p, now = command.payload, self.ctx.clock.seconds()
        if p["expires_at_sec"] is not None and p["expires_at_sec"] <= now:
            raise CommandRejected(
                "invalid_notification", "notification expiry must be in the future"
            )
        row = dict(
            **deepcopy(p),
            subject_ref=p["recipient_ref"],
            issuer_ref=command.actor_ref,
            app_id=command.source.removeprefix("app:").split(":", 1)[0]
            if command.source.startswith("app:")
            else "",
            status="published",
            published_at_sec=now,
            delivery_due_sec=now + p["delivery_delay_sec"],
            delivered_at_sec=None,
            read_at_sec=None,
            expired_at_sec=None,
            at=self.ctx.clock.iso(),
            read=False,
            source_event_id="",
            deep_link="",
        )
        return self._notice_plan(row)

    def _emit_derived_notice(
        self, event, user, title, body, kind, *, app_id="", deep_link=""
    ):
        if not user:
            return
        ref = (
            "notice-"
            + hashlib.sha256(
                (event.event_id + "\x1f" + user + "\x1f" + kind).encode()
            ).hexdigest()[:24]
        )
        row = dict(
            notification_id=ref,
            recipient_ref=user,
            subject_ref=user,
            issuer_ref=event.source,
            title=title,
            body=body,
            kind=kind,
            reference_ref=event.aggregate_ref,
            app_id=app_id,
            status="published",
            published_at_sec=self.ctx.clock.seconds(),
            delivery_due_sec=self.ctx.clock.seconds(),
            delivery_delay_sec=0,
            expires_at_sec=None,
            delivered_at_sec=None,
            read_at_sec=None,
            expired_at_sec=None,
            at=self.ctx.clock.iso(),
            read=False,
            source_event_id=event.event_id,
            deep_link=deep_link,
        )
        for fact in self._notice_plan(row).events:
            self._publish(fact)

    def _deliver_notice(self, command):
        row = self.notification(command.payload["notification_id"])
        if (
            not row
            or row["status"] != "published"
            or self.ctx.clock.seconds() < row["delivery_due_sec"]
        ):
            return CommandPlan()
        if (
            row["expires_at_sec"] is not None
            and self.ctx.clock.seconds() >= row["expires_at_sec"]
        ):
            return self._expire_notice(command)
        return CommandPlan(
            events=(self._notice_event("NotificationDelivered", row),),
            changed_refs=(
                "notification:" + row["notification_id"],
                "notifications:" + row["subject_ref"],
            ),
        )

    def _expire_notice(self, command):
        row = self.notification(command.payload["notification_id"])
        if (
            not row
            or row["status"] == "expired"
            or row["expires_at_sec"] is None
            or self.ctx.clock.seconds() < row["expires_at_sec"]
        ):
            return CommandPlan()
        return CommandPlan(
            events=(self._notice_event("NotificationExpired", row),),
            changed_refs=(
                "notification:" + row["notification_id"],
                "notifications:" + row["subject_ref"],
            ),
        )

    def _read_notice(self, command):
        row = self.notification(command.payload.get("notification_id", ""))
        if (
            not row
            or row["subject_ref"] != command.actor_ref
            or row["status"] not in {"delivered", "read"}
            or row["expires_at_sec"] is not None
            and self.ctx.clock.seconds() >= row["expires_at_sec"]
        ):
            raise CommandRejected(
                "notification_unavailable",
                "a delivered notification for this recipient is required",
            )
        return CommandPlan(
            dict(notification_id=row["notification_id"], status="read"),
            ()
            if row["status"] == "read"
            else (self._notice_event("NotificationRead", row),),
            changed_refs=(
                "notification:" + row["notification_id"],
                "notifications:" + row["subject_ref"],
            ),
        )

    def present_notification(self, row):
        result = {
            key: deepcopy(row[key])
            for key in (
                "notification_id",
                "subject_ref",
                "issuer_ref",
                "title",
                "body",
                "kind",
                "reference_ref",
                "app_id",
                "status",
                "at",
                "read",
                "deep_link",
            )
        }
        for name in ("published", "delivered", "read", "expired"):
            seconds = row[name + "_at_sec"]
            result[name + "_at"] = (
                self.ctx.clock.iso_at(seconds) if seconds is not None else None
            )
        result["expires_at"] = (
            self.ctx.clock.iso_at(row["expires_at_sec"])
            if row["expires_at_sec"] is not None
            else None
        )
        return result

    def _query_notice(self, payload, actor_ref, resource_ref, constraints):
        row = self.notification(payload["notification_id"])
        if (
            not row
            or actor_ref not in {row["subject_ref"], row["issuer_ref"]}
            or actor_ref != row["issuer_ref"]
            and row["delivered_at_sec"] is None
        ):
            return {"notification": None}
        return {"notification": self.present_notification(row)}

    def _reduce_notice(self, event):
        p = event.payload
        if event.type == "NotificationPublished":
            row = deepcopy(p["notification"])
            rows = self.notifications.setdefault(row["subject_ref"], [])
            self.notification_index[row["notification_id"]] = (
                row["subject_ref"],
                len(rows),
            )
            rows.append(row)
            for suffix, due in (
                ("deliver", row["delivery_due_sec"]),
                ("expire", row["expires_at_sec"]),
            ):
                if due is not None:
                    self.ctx.kernel.scheduler.schedule(
                        ScheduleRequest(
                            due,
                            CommandEnvelope(
                                "communication.notification." + suffix,
                                dict(notification_id=row["notification_id"]),
                                source="system:communication",
                            ),
                            self.name,
                            21 if suffix == "expire" else 22,
                            f"notification:{row['notification_id']}:{suffix}",
                        )
                    )
            return
        user, index = self.notification_index[p["notification_id"]]
        row = self.notifications[user][index]
        if (row["subject_ref"], row["issuer_ref"]) != (
            p["subject_ref"],
            p["issuer_ref"],
        ):
            raise ValueError("notification audience differs")
        status = {
            "NotificationDelivered": "delivered",
            "NotificationRead": "read",
            "NotificationExpired": "expired",
        }[event.type]
        row.update(status=status)
        row[status + "_at_sec"] = p["at_sec"]
        if status == "read":
            row["read"] = True
