"""Calendar system — schedule, reminders, and conflict detection.

Writes calendar entries in reaction to bookings/appointments and detects when
two events overlap in time (ConflictDetected) — one of the core cognitive
challenges (time conflict) in the benchmark.
"""

from __future__ import annotations

from typing import Any
from copy import deepcopy
from datetime import datetime

from ..core.base_system import BaseSystem
from ..core.business_truth import (
    BusinessCorrelationContract,
    BusinessProjection,
    BusinessRecordContract,
    reference_field,
    scalar_field,
    STATELESS_LIFECYCLE,
)
from ..core.events import Event, SystemEvents, UserEvents
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest
from .calendar_meetings import MeetingsMixin, ATTENDANCE_RECORD
from .calendar_sources import SourcesMixin


class CalendarSystem(SourcesMixin, MeetingsMixin, BaseSystem):
    name = "calendar"
    business_records = (
        ATTENDANCE_RECORD,
        BusinessRecordContract(
            "calendar.event",
            "event_id",
            (
                scalar_field("end_sec", "scalar.integer"),
                scalar_field("event_id", "scalar.identifier"),
                scalar_field("kind", "scalar.text"),
                reference_field(
                    "source_record_id", "reservations.reservation", optional=True
                ),
                scalar_field("start_sec", "scalar.integer"),
                scalar_field("title", "scalar.text"),
            ),
            STATELESS_LIFECYCLE,
            (
                BusinessProjection(
                    "calendar.schedule.list",
                    "events[]",
                    (
                        "end_sec",
                        "event_id",
                        "kind",
                        "source_record_id",
                        "start_sec",
                        "title",
                    ),
                ),
            ),
        ),
    )
    business_correlations = (
        BusinessCorrelationContract(
            "calendar.event_source",
            "calendar.event",
            "source_record_id",
            "reservations.reservation",
            "reservation_id",
            "many_to_one",
            "optional",
            (),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        # calendars[user_id] = [{event_id, title, start_sec, end_sec, kind}]
        self.calendars: dict[str, list[dict[str, Any]]] = {}
        self._id = 0
        self.tasks: dict[str, dict[str, dict[str, Any]]] = {}

    def register(self) -> None:
        self.register_meetings()
        self.register_sources()
        for etype in ("ReservationCancelled", "ReservationRescheduled"):
            self.ctx.bus.subscribe(
                etype, self._on_booking_changed, subscriber_name=self.name, priority=20
            )
        for etype in (UserEvents.APPOINTMENT_MADE,):
            self.ctx.bus.subscribe(
                etype,
                self._on_scheduled_action,
                subscriber_name=self.name,
                priority=20,
            )
        self.ctx.kernel.registry.register_query(
            "calendar.schedule.list", self._query_schedule
        )

        registry = self.ctx.kernel.registry
        for name, handler in (
            ("calendar.event.create", self._plan_create),
            ("calendar.event.update", self._plan_update),
            ("calendar.event.cancel", self._plan_cancel),
            ("calendar.event.reminder", self._plan_event_reminder),
            ("calendar.task.create", self._plan_task_create),
            ("calendar.task.complete", self._plan_task_complete),
            ("calendar.reminder.fire", self._plan_reminder),
        ):
            registry.register_command(name, handler)
        for name in (
            "CalendarEventCreated",
            "CalendarEventUpdated",
            "CalendarEventCancelled",
            "CalendarTaskCreated",
            "CalendarTaskUpdated",
            "CalendarReminderDue",
        ):
            self.ctx.bus.subscribe(
                name, self._on_calendar_change, subscriber_name=self.name, priority=20
            )

    def _seconds(self, value, label):
        try:
            moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if moment.tzinfo is None:
                moment = moment.replace(tzinfo=self.ctx.clock.timezone)
            return self.ctx.clock.sec_of(moment)
        except (ValueError, TypeError) as exc:
            raise CommandRejected(
                "invalid_calendar_time",
                f"{label} must be an ISO date/time in the calendar timezone",
            ) from exc

    def _event(self, user, event_id):
        return next(
            (
                row
                for row in self.calendars.get(user, [])
                if row["event_id"] == event_id
            ),
            None,
        )

    def _reminder_schedule(self, user, record):
        if (record["status"] == "cancelled" or record["end_sec"] <= self.ctx.clock.seconds()
                or record.get("reminded_revision") == record["revision"]):
            return ()
        due = record["start_sec"] - record.get("reminder_minutes", 15) * 60
        return (ScheduleRequest(
            due_sec=max(self.ctx.clock.seconds(), due), owner_system=self.name,
            command=CommandEnvelope("calendar.reminder.fire", {"event_id": record["event_id"], "revision": record["revision"]}, actor_ref=user, source="system:calendar"),
            dedupe_key=f"calendar:{user}:{record['event_id']}:{record['revision']}",
        ),)

    def _event_plan(self, command, record, event_type, status):
        schedules = self._reminder_schedule(command.actor_ref, record)
        return CommandPlan(
            {"event_id": record["event_id"], "status": status},
            (
                Event(
                    event_type,
                    {**record, "user": command.actor_ref},
                    command.source,
                    "system",
                ),
            ),
            schedules=schedules,
            changed_refs=(f"calendar:user:{command.actor_ref}",),
        )

    def _plan_create(self, command):
        p = command.payload
        event_id = str(p.get("event_id") or f"evt-{command.command_id[:12]}")
        if self._event(command.actor_ref, event_id):
            raise CommandRejected(
                "calendar_event_conflict", "event identity already exists"
            )
        title = str(p.get("title", "")).strip()
        start = self._seconds(p.get("start_at"), "start_at")
        end = self._seconds(p.get("end_at"), "end_at")
        reminder = p.get("reminder_minutes", 15)
        if (
            not title
            or start < 0
            or end <= start
            or type(reminder) is not int
            or not 0 <= reminder <= 10080
        ):
            raise CommandRejected(
                "invalid_calendar_event",
                "title, positive duration and valid reminder required",
            )
        record = {
            "event_id": event_id,
            "title": title,
            "start_sec": start,
            "end_sec": end,
            "start_at": self.ctx.clock.iso_at(start),
            "end_at": self.ctx.clock.iso_at(end),
            "location": str(p.get("location", "")),
            "notes": str(p.get("notes", "")),
            "reminder_minutes": reminder,
            "kind": "personal",
            "status": "confirmed",
            "revision": 1,
        }
        return self._event_plan(command, record, "CalendarEventCreated", "created")

    def _plan_update(self, command):
        p = command.payload
        current = self._event(command.actor_ref, str(p.get("event_id", "")))
        if not current or current.get("status") == "cancelled":
            raise CommandRejected(
                "calendar_event_unavailable", "active owned event required"
            )
        if current.get("source_record_id") or current.get("source_service_id"):
            raise CommandRejected(
                "calendar_linked_event",
                "change the original booking to update this event",
            )
        if current.get("source_meeting_id"):
            raise CommandRejected("calendar_meeting_owned", "请通过会议邀请修改安排。")
        record = deepcopy(current)
        for field in ("title", "location", "notes", "reminder_minutes"):
            if field in p:
                record[field] = p[field]
        for field in ("start", "end"):
            if field + "_at" in p:
                record[field + "_sec"] = self._seconds(p[field + "_at"], field + "_at")
                record[field + "_at"] = self.ctx.clock.iso_at(record[field + "_sec"])
        if not str(record["title"]).strip() or record["end_sec"] <= record["start_sec"]:
            raise CommandRejected(
                "invalid_calendar_event", "title and positive duration required"
            )
        reminder = record["reminder_minutes"]
        if type(reminder) is not int or not 0 <= reminder <= 10080:
            raise CommandRejected("invalid_calendar_event", "invalid reminder_minutes")
        record["revision"] = record["revision"] + 1
        if (current.get("reminded_revision") == current["revision"]
                and record["start_sec"] == current["start_sec"]
                and record["reminder_minutes"] == current["reminder_minutes"]):
            record["reminded_revision"] = record["revision"]
        record["status"] = "confirmed"
        return self._event_plan(command, record, "CalendarEventUpdated", "updated")

    def _plan_cancel(self, command):
        current = self._event(
            command.actor_ref, str(command.payload.get("event_id", ""))
        )
        if not current:
            raise CommandRejected("calendar_event_unavailable", "owned event required")
        if current.get("source_record_id") or current.get("source_service_id"):
            raise CommandRejected(
                "calendar_linked_event",
                "cancel the original booking to cancel this event",
            )
        if current.get("source_meeting_id"):
            raise CommandRejected("calendar_meeting_owned", "请回复邀请，或由组织者取消会议。")
        record = {
            **deepcopy(current),
            "status": "cancelled",
            "revision": current["revision"] + 1,
        }
        return self._event_plan(command, record, "CalendarEventCancelled", "cancelled")

    def _plan_event_reminder(self, command):
        p=command.payload
        row=self._event(command.actor_ref,p['event_id'])
        if not row or row['status']=='cancelled':
            raise CommandRejected('calendar_event_unavailable','未找到这条有效日程。')
        if row['revision']!=p['expected_revision']:
            raise CommandRejected('calendar_revision_conflict','日程已有更新，请刷新后重试。')
        record={**deepcopy(row),'reminder_minutes':p['reminder_minutes'],'revision':row['revision']+1}
        if row.get('reminded_revision')==row['revision'] and row['reminder_minutes']==p['reminder_minutes']:
            record['reminded_revision']=record['revision']
        return self._event_plan(command,record,'CalendarEventUpdated','updated')

    def _plan_task_create(self, command):
        p = command.payload
        tid = str(p.get("task_id") or f"task-{command.command_id[:12]}")
        if tid in self.tasks.get(command.actor_ref, {}):
            raise CommandRejected(
                "calendar_task_conflict", "task identity already exists"
            )
        title = str(p.get("title", "")).strip()
        if not title:
            raise CommandRejected("invalid_calendar_task", "task title is required")
        due = str(p.get("due_at", ""))
        if due:
            due = self.ctx.clock.iso_at(self._seconds(due, "due_at"))
        record = {
            "task_id": tid,
            "user": command.actor_ref,
            "title": title,
            "due_at": due,
            "notes": str(p.get("notes", "")),
            "completed": False,
            "status": "open",
        }
        return CommandPlan(
            {"task_id": tid, "status": "created", "completed": False},
            (Event("CalendarTaskCreated", record, command.source, "system"),),
            changed_refs=(f"calendar:user:{command.actor_ref}",),
        )

    def _plan_task_complete(self, command):
        p = command.payload
        tid = str(p.get("task_id", ""))
        task = self.tasks.get(command.actor_ref, {}).get(tid)
        if not task:
            raise CommandRejected("calendar_task_unavailable", "owned task required")
        completed = p.get("completed", True)
        if type(completed) is not bool:
            raise CommandRejected("invalid_calendar_task", "completed must be boolean")
        record = {
            **deepcopy(task),
            "completed": completed,
            "status": "completed" if completed else "open",
        }
        return CommandPlan(
            {"task_id": tid, "completed": completed, "status": record["status"]},
            (Event("CalendarTaskUpdated", record, command.source, "system"),),
            changed_refs=(f"calendar:user:{command.actor_ref}",),
        )

    def _plan_reminder(self, command):
        row = self._event(command.actor_ref, command.payload["event_id"])
        if (
            not row
            or row.get("status") == "cancelled"
            or row.get("revision") != command.payload["revision"]
            or row.get("reminded_revision") == row.get("revision")
            or row["end_sec"] <= self.ctx.clock.seconds()
        ):
            return CommandPlan({"status": "superseded"})
        return CommandPlan(
            {"status": "due", "event_id": row["event_id"]},
            (
                Event(
                    "CalendarReminderDue",
                    {
                        "event_id": row["event_id"],
                        "user": command.actor_ref,
                        "title": row["title"],
                        "app_id": "calendar",
                        "at_sec": self.ctx.clock.seconds(),
                    },
                    command.source,
                    "system",
                ),
            ),
            changed_refs=(f"calendar:user:{command.actor_ref}",),
        )

    def _on_calendar_change(self, event):
        p = deepcopy(event.payload)
        user = p["user"]
        if event.type.startswith("CalendarTask"):
            self.tasks.setdefault(user, {})[p["task_id"]] = p
        elif event.type == "CalendarReminderDue":
            row = self._event(user, p["event_id"])
            row["reminded_at_sec"] = p["at_sec"]
            row["reminded_revision"] = row["revision"]
        else:
            existing = self._event(user, p["event_id"])
            if existing is not None:
                existing.update(p)
            else:
                self.calendars.setdefault(user, []).append(p)
            if p["status"] != "cancelled":
                for other in self.calendars[user]:
                    if (
                        other["event_id"] != p["event_id"]
                        and other.get("status") != "cancelled"
                        and p["start_sec"] < other["end_sec"]
                        and p["end_sec"] > other["start_sec"]
                    ):
                        self._publish(
                            Event(
                                SystemEvents.CONFLICT_DETECTED,
                                {"user": user, "new": p, "existing": deepcopy(other)},
                                "system:calendar",
                                "system",
                            )
                        )

    def add_entry(
        self, user: str, title: str, start_sec: int, end_sec: int, kind: str = "generic"
    ) -> dict[str, Any]:
        self._id += 1
        entry = {
            "event_id": f"cal_{self._id}",
            "title": title,
            "start_sec": start_sec,
            "end_sec": end_sec,
            "kind": kind,
            "revision": 1,
            "status": "confirmed",
            "reminder_minutes": 15,
        }
        cal = self.calendars.setdefault(user, [])
        # Conflict detection against existing entries.
        for other in cal:
            if other.get("status") != "cancelled" and start_sec < other["end_sec"] and end_sec > other["start_sec"]:
                self._publish(
                    Event(
                        type=SystemEvents.CONFLICT_DETECTED,
                        payload={"user": user, "new": entry, "existing": other},
                        source=f"system:{self.name}",
                        category="system",
                    )
                )
        cal.append(entry)
        for schedule in self._reminder_schedule(user, entry):
            self.ctx.kernel.scheduler.schedule(schedule)
        return entry

    def get_calendar(self, user: str) -> list[dict[str, Any]]:
        return self.calendars.get(user, [])

    def next_entry_sec(self, user: str, after_sec: int) -> int | None:
        """When this user next has to be somewhere, or None.

        The idle fast-forward asks this. Somewhere to be is as much a reason for
        time to move as an application under review: an agent that has booked a
        visa appointment for Tuesday and has nothing else left to do is waiting,
        and if the clock will not carry it to Tuesday the appointment can never
        be kept.
        """
        upcoming = [
            e["start_sec"]
            for e in self.calendars.get(user, [])
            if e.get("start_sec") is not None
            and e["start_sec"] > after_sec
            and e.get("status") != "cancelled"
        ]
        return min(upcoming) if upcoming else None

    def _on_booking_changed(self, event):
        p = event.payload
        rows = self.calendars.get(p["user"], [])
        if event.type == "ReservationCancelled":
            self.calendars[p["user"]] = [
                r for r in rows if r.get("source_record_id") != p["reservation_id"]
            ]
        else:
            for row in rows:
                if row.get("source_record_id") == p["reservation_id"]:
                    row.update(start_sec=p["start_sec"], end_sec=p["end_sec"], revision=row["revision"] + 1)
                    for schedule in self._reminder_schedule(p["user"], row):
                        self.ctx.kernel.scheduler.schedule(schedule)

    def _on_scheduled_action(self, event: Event) -> None:
        p = event.payload
        if "start_sec" not in p:
            return
        if p.get('reservation_id') and any(r.get('source_record_id') == p['reservation_id']
                for r in self.calendars.get(p['user'], [])):
            return
        entry = self.add_entry(
            user=p.get("user"),
            title=p.get("title", event.type),
            start_sec=int(p["start_sec"]),
            end_sec=int(p.get("end_sec", p["start_sec"] + 3600)),
            kind=p.get("kind", "booking"),
        )
        source_record_id = p.get("reservation_id")
        if source_record_id:
            entry["source_record_id"] = str(source_record_id)

    def _query_schedule(self, payload, actor_ref, resource_ref, constraints):
        del payload, constraints
        if resource_ref != f"calendar:user:{actor_ref}":
            raise CommandRejected(
                "calendar_scope_violation", "calendar resource does not match actor"
            )
        events = []
        for value in self.calendars.get(actor_ref, []):
            row = dict(value)
            row["start_at"] = self.ctx.clock.iso_at(int(row["start_sec"]))
            row["end_at"] = self.ctx.clock.iso_at(int(row["end_sec"]))
            row["status"] = row.get("status", "confirmed")
            events.append(row)
        return {
            "events": events,
            "tasks": deepcopy(list(self.tasks.get(actor_ref, {}).values())),
        }

    def snapshot(self) -> dict[str, Any]:
        return {"calendars": self.calendars, "id": self._id, "tasks": self.tasks,
                "meetings": deepcopy(self.meetings), "shares": deepcopy(self.shares), "sources": deepcopy(self.sources)}

    def restore(self, state: dict[str, Any]) -> None:
        self.calendars = state.get("calendars", {})
        self._id = state.get("id", 0)
        self.tasks = deepcopy(state["tasks"])
        self.meetings = deepcopy(state["meetings"])
        self.shares = deepcopy(state["shares"])
        self.sources = deepcopy(state["sources"])
