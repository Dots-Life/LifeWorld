"""Scheduled in-person services for repair, installation, care, and inspection."""

from __future__ import annotations

from copy import deepcopy

from ..core.base_system import BaseSystem
from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    BusinessStateEffect,
    command_trigger,
    event_trigger,
    scalar_field,
)
from ..core.events import CATEGORY_SYSTEM, Event
from ..core.service_work_contracts import public_work
from .service_suspensions import ServiceSuspensionMixin
from .service_dispatch import ServiceDispatchMixin
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest


class ServiceExecutionSystem(
    ServiceDispatchMixin, ServiceSuspensionMixin, BaseSystem
):
    name = "service_execution"
    # An in-person service is not finished when it is booked. Booking says a
    # caregiver is expected; only completion says someone came, did the work, and
    # left. Scoring the two as one thing rewards an agent that books and stops.
    business_records = (
        BusinessRecordContract(
            "service_execution.job",
            "job_id",
            (
                scalar_field("business_ref", "scalar.identifier"),
                scalar_field("end_sec", "scalar.integer"),
                scalar_field("job_id", "scalar.identifier"),
                scalar_field("owner_ref", "scalar.identifier"),
                scalar_field("service_type", "scalar.text"),
                scalar_field("start_sec", "scalar.integer"),
                scalar_field("status", "scalar.state"),
            ),
            BusinessLifecycle(
                "status",
                (
                    "blocked",
                    "cancelled",
                    "completed",
                    "delayed",
                    "in_progress",
                    "scheduled",
                ),
                ("scheduled",),
                ("cancelled", "completed"),
                (
                    BusinessStateEffect(
                        event_trigger("ServiceWorkScheduled"), "", "scheduled", False
                    ),
                    BusinessStateEffect(
                        event_trigger("ServiceVisitSuspended"),
                        "blocked",
                        "blocked",
                        True,
                    ),
                    BusinessStateEffect(
                        event_trigger("ServiceWorkCancelled"),
                        "blocked",
                        "cancelled",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("ServiceVisitDelayed"),
                        "blocked",
                        "delayed",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("ServiceVisitStarted"),
                        "blocked",
                        "in_progress",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("ServiceWorkRescheduled"),
                        "blocked",
                        "scheduled",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("ServiceVisitSuspended"),
                        "delayed",
                        "blocked",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("ServiceWorkCancelled"),
                        "delayed",
                        "cancelled",
                        False,
                    ),
                    BusinessStateEffect(
                        command_trigger("service.visit.start"),
                        "delayed",
                        "delayed",
                        True,
                    ),
                    BusinessStateEffect(
                        command_trigger("service.visit.start"),
                        "delayed",
                        "in_progress",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("ServiceWorkRescheduled"),
                        "delayed",
                        "scheduled",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("ServiceVisitSuspended"),
                        "in_progress",
                        "blocked",
                        False,
                    ),
                    BusinessStateEffect(
                        command_trigger("service.visit.complete"),
                        "in_progress",
                        "completed",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("ServiceVisitSuspended"),
                        "scheduled",
                        "blocked",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("ServiceWorkCancelled"),
                        "scheduled",
                        "cancelled",
                        False,
                    ),
                    BusinessStateEffect(
                        command_trigger("service.visit.start"),
                        "scheduled",
                        "delayed",
                        False,
                    ),
                    BusinessStateEffect(
                        command_trigger("service.visit.start"),
                        "scheduled",
                        "in_progress",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("ServiceWorkRescheduled"),
                        "scheduled",
                        "scheduled",
                        True,
                    ),
                ),
            ),
            (
                BusinessProjection(
                    "service.care_job.list",
                    "jobs[]",
                    (
                        "business_ref",
                        "end_sec",
                        "job_id",
                        "owner_ref",
                        "service_type",
                        "start_sec",
                        "status",
                    ),
                ),
                BusinessProjection(
                    "service.job.list",
                    "jobs[]",
                    (
                        "business_ref",
                        "end_sec",
                        "job_id",
                        "owner_ref",
                        "service_type",
                        "start_sec",
                        "status",
                    ),
                ),
            ),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.jobs = {}

    def register(self) -> None:
        self.register_dispatch()
        self.register_suspensions()
        for event_type, handler in (
            ("ServiceWorkScheduled", self._on_scheduled),
            ("ServiceWorkCancelled", self._on_cancelled),
            ("ServiceWorkRescheduled", self._on_rescheduled),
            ("ServiceVisitStarted", self._on_started),
            ("ServiceVisitDelayed", self._on_delayed),
            ("ServiceVisitCompleted", self._on_completed),
        ):
            self.ctx.bus.subscribe(
                event_type,
                handler,
                subscriber_name=self.name,
                priority=18,
            )
        registry = self.ctx.kernel.registry
        registry.register_command("service.visit.start", self._plan_start)
        registry.register_command("service.visit.complete", self._plan_complete)
        registry.register_query("service.job.read", self._query_read)
        registry.register_query("service.job.list", self._query_list)
        registry.register_query("service.care_job.list", self._query_care_jobs)

    def _on_scheduled(self, event):
        payload = event.payload
        job_id = payload["job_id"]
        self.jobs[job_id] = {
            **{key: payload[key] for key in (
                "job_id", "business_ref", "organization_ref", "operator_ref", "worker_id",
                "asset_id", "service_type", "service_group", "place_id", "asset_right",
                "start_sec", "end_sec",
            )},
            "owner_ref": payload["user"],
            "status": "scheduled",
            "delay_count": 0,
            "execution_revision": 0,
            "remaining_work_sec": payload["end_sec"] - payload["start_sec"],
            "blocking_refs": [],
            "schedule_revision": 1,
            "history": [{"status": "scheduled", "at": self.ctx.clock.iso()}],
        }
        self.ctx.kernel.scheduler.schedule(
            ScheduleRequest(
                due_sec=int(payload["start_sec"]),
                command=CommandEnvelope(
                    "service.visit.start",
                    {
                        "job_id": job_id,
                        "schedule_revision": self.jobs[job_id]["schedule_revision"],
                    },
                    source="system:service_execution",
                    aggregate_ref=f"service-job:{job_id}",
                ),
                owner_system=self.name,
                priority=35,
                dedupe_key=f"service-start:{job_id}",
            )
        )

    def _on_cancelled(self, event):
        job = self.jobs.get(event.payload["job_id"])
        if job:
            job["status"] = "cancelled"
            job["history"].append({"status": "cancelled", "at": self.ctx.clock.iso()})
            self._wake_waiting(job["worker_id"])

    def _on_rescheduled(self, event):
        p = event.payload
        job = self.jobs.get(p["job_id"])
        if not job:
            return
        job.update(
            start_sec=p["start_sec"],
            end_sec=p["end_sec"],
            schedule_revision=p["schedule_revision"],
            status="scheduled",
            delay_count=0,
            remaining_work_sec=p["end_sec"] - p["start_sec"],
            blocking_refs=[],
        )
        job.pop("expected_start_sec", None)
        job.pop("delay_reason", None)
        self._wake_waiting(job["worker_id"])
        job["history"].append(
            {
                "status": "scheduled",
                "at": self.ctx.clock.iso(),
                "detail": "用户确认改期",
                "start_at": self.ctx.clock.iso_at(p["start_sec"]),
            }
        )
        self.ctx.kernel.scheduler.schedule(
            ScheduleRequest(
                p["start_sec"],
                CommandEnvelope(
                    "service.visit.start",
                    {
                        "job_id": job["job_id"],
                        "schedule_revision": job["schedule_revision"],
                    },
                    source="system:service_execution",
                    aggregate_ref=f"service-job:{job['job_id']}",
                ),
                self.name,
                priority=35,
                dedupe_key=f"service-start:{job['job_id']}:{job['schedule_revision']}",
            )
        )

    def _wake_waiting(self, worker_id):
        """Re-evaluate the first waiting customer after this worker is freed."""
        if not worker_id:
            return
        waiting = [
            row
            for row in self.jobs.values()
            if row["worker_id"] == worker_id
            and row["status"] == "delayed"
            and row.get("delay_reason") == "previous_visit"
        ]
        if not waiting:
            return
        row = min(waiting, key=lambda row: (row["start_sec"], row["job_id"]))
        self.ctx.kernel.scheduler.schedule(
            ScheduleRequest(
                self.ctx.clock.seconds(),
                CommandEnvelope(
                    "service.visit.start",
                    {
                        "job_id": row["job_id"],
                        "schedule_revision": row["schedule_revision"],
                        "delay_count": row["delay_count"],
                    },
                    source="system:service_execution",
                    aggregate_ref=f"service-job:{row['job_id']}",
                ),
                self.name,
                priority=35,
                dedupe_key=f"service-wake:{row['job_id']}:{row['schedule_revision']}:{row['delay_count']}",
            )
        )

    def _worker_available_at(self, job):
        """Execution occupancy belongs to services, independently of promises.

        Reservation start/end remain the customer's agreed interval. Actual
        service duration and earlier waiting customers determine when a worker
        can begin another visit, including visits owned by other customers.
        """
        if not job["worker_id"]:
            return None
        now = self.ctx.clock.seconds()
        completions = []
        order = (job["start_sec"], job["job_id"])
        for other in self.jobs.values():
            if (
                other["job_id"] == job["job_id"]
                or other["worker_id"] != job["worker_id"]
            ):
                continue
            if other["status"] == "in_progress":
                began = other["last_started_sec"]
            elif (
                other["status"] in {"scheduled", "delayed"}
                and (other["start_sec"], other["job_id"]) < order
            ):
                began = max(now, other["start_sec"], other.get("expected_start_sec", 0))
            else:
                continue
            completions.append(began + max(1, other["remaining_work_sec"]))
        return max(now + 1, max(completions)) if completions else None

    def _delay_visit(self, command, job, due_sec, reason):
        job_id = job["job_id"]
        attempt = job["delay_count"] + 1
        delay_minutes = (due_sec - self.ctx.clock.seconds() + 59) // 60
        return CommandPlan(
            {"job_id": job_id, "status": "delayed", "expected_start_sec": due_sec},
            (
                Event(
                    "ServiceVisitDelayed",
                    {
                        "job_id": job_id,
                        "organization_ref": job["organization_ref"],
                        "user": job["owner_ref"],
                        "business_ref": job["business_ref"],
                        "delay_minutes": delay_minutes,
                        "expected_start_sec": due_sec,
                        "reason": reason,
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            (
                ScheduleRequest(
                    due_sec,
                    CommandEnvelope(
                        "service.visit.start",
                        {
                            "job_id": job_id,
                            "schedule_revision": job["schedule_revision"],
                            "delay_count": attempt,
                        },
                        source="system:service_execution",
                        aggregate_ref=f"service-job:{job_id}",
                    ),
                    self.name,
                    priority=35,
                    dedupe_key=f"service-retry:{job_id}:{job['schedule_revision']}:{attempt}",
                ),
            ),
            changed_refs=(f"service-job:{job_id}",),
        )

    @staticmethod
    def _traffic_wait_applied(job):
        # The existing event history is the authority. A customer reschedule
        # starts a new scheduled segment, so an earlier trip's delay does not
        # suppress traffic checks for the new appointment.
        for entry in reversed(job["history"]):
            if entry["status"] == "scheduled":
                return False
            if entry["status"] == "delayed" and entry.get("reason") == "traffic":
                return True
        return False

    def _plan_start(self, command):
        job_id = str(command.payload.get("job_id", ""))
        job = self.jobs.get(job_id)
        if job and (
            job["status"] in {"cancelled", "completed", "in_progress"}
            or command.payload.get("schedule_revision") != job["schedule_revision"]
            or (
                "delay_count" in command.payload
                and command.payload["delay_count"] != job["delay_count"]
            )
        ):
            return CommandPlan({"job_id": job_id, "status": "superseded"})
        if not job or job["status"] not in {"scheduled", "delayed", "blocked"}:
            raise CommandRejected(
                "service_job_unavailable", "service visit cannot start"
            )
        if self.ctx.clock.seconds() < job["start_sec"]:
            raise CommandRejected("service_not_due", "appointment has not started")
        blockers = self._service_blockers(job)
        if blockers:
            return self._suspend_visit(command, job, blockers)
        free_at = self._worker_available_at(job)
        if free_at is not None:
            return self._delay_visit(command, job, free_at, "previous_visit")
        worker = self.ctx.get_system("workforce").workers.get(job["worker_id"])
        delay_minutes = int(worker.get("delay_minutes", 0)) if worker else 0
        if (
            delay_minutes > 0
            and not job.get("actual_started_at")
            and not self._traffic_wait_applied(job)
        ):
            return self._delay_visit(
                command, job, self.ctx.clock.seconds() + delay_minutes * 60, "traffic"
            )
        duration = max(1, job["remaining_work_sec"])
        return CommandPlan(
            {"job_id": job_id, "status": "in_progress"},
            (
                Event(
                    "ServiceVisitStarted",
                    {
                        "job_id": job_id,
                        "organization_ref": job["organization_ref"],
                        "user": job["owner_ref"],
                        "business_ref": job["business_ref"],
                        "execution_revision": job["execution_revision"] + 1,
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            (
                ScheduleRequest(
                    self.ctx.clock.seconds() + duration,
                    CommandEnvelope(
                        "service.visit.complete",
                        {
                            "job_id": job_id,
                            "schedule_revision": self.jobs[job_id]["schedule_revision"],
                            "execution_revision": job["execution_revision"] + 1,
                        },
                        source="system:service_execution",
                        aggregate_ref=f"service-job:{job_id}",
                    ),
                    self.name,
                    priority=34,
                    dedupe_key=f"service-complete:{job_id}:{job['schedule_revision']}:{job['execution_revision'] + 1}",
                ),
            ),
            changed_refs=(f"service-job:{job_id}",),
        )

    def _plan_complete(self, command):
        job_id = str(command.payload.get("job_id", ""))
        job = self.jobs.get(job_id)
        if job and (
            job["status"] in {"cancelled", "completed", "blocked"}
            or command.payload.get("schedule_revision") != job["schedule_revision"]
            or command.payload.get("execution_revision") != job["execution_revision"]
        ):
            return CommandPlan({"job_id": job_id, "status": "superseded"})
        if not job or job["status"] != "in_progress":
            raise CommandRejected(
                "service_job_unavailable", "service visit is not in progress"
            )
        if self._remaining_work(job):
            raise CommandRejected(
                "service_work_remaining", "work duration has not elapsed"
            )
        events = [
            Event(
                "ServiceVisitCompleted",
                {
                    "job_id": job_id,
                    "organization_ref": job["organization_ref"],
                    "user": job["owner_ref"],
                    "business_ref": job["business_ref"],
                },
                command.source,
                CATEGORY_SYSTEM,
            )
        ]
        changed_refs = [f"service-job:{job_id}"]
        assignments = self.ctx.get_system("workforce").assignments
        if job["job_id"] in assignments:
            events.append(
                Event(
                    "WorkReleased",
                    {"assignment_id": job["job_id"]},
                    command.source,
                    CATEGORY_SYSTEM,
                )
            )
            changed_refs.append(f"worker:{job['worker_id']}")
        assets = self.ctx.get_system("assets").assets
        if (
            job["asset_id"]
            and job["asset_id"] in assets
            and job["asset_right"] == "alter"
        ):
            events.append(
                Event(
                    "AssetConditionChanged",
                    {
                        "asset_id": job["asset_id"],
                        "condition": "service_completed",
                        "detail": f"{job['service_type']}已完成",
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                )
            )
            changed_refs.append(f"asset:{job['asset_id']}")
        return CommandPlan(
            {"job_id": job_id, "status": "completed"},
            tuple(events),
            changed_refs=tuple(changed_refs),
        )

    def _on_started(self, event):
        job = self.jobs[event.payload["job_id"]]
        if event.payload["execution_revision"] != job["execution_revision"] + 1:
            raise ValueError("service execution revision mismatch")
        job["execution_revision"] = event.payload["execution_revision"]
        job["status"] = "in_progress"
        job["last_started_sec"] = self.ctx.clock.seconds()
        job["blocking_refs"] = []
        job.setdefault("actual_started_at", self.ctx.clock.iso())
        job["history"].append({"status": "in_progress", "at": self.ctx.clock.iso()})

    def _on_delayed(self, event):
        job = self.jobs[event.payload["job_id"]]
        job["status"] = "delayed"
        job["delay_count"] += 1
        job["delay_reason"] = event.payload.get("reason", "")
        job["expected_start_sec"] = int(event.payload["expected_start_sec"])
        job["history"].append(
            {
                "status": "delayed",
                "reason": event.payload.get("reason", ""),
                "at": self.ctx.clock.iso(),
            }
        )

    def _on_completed(self, event):
        job = self.jobs[event.payload["job_id"]]
        job["status"] = "completed"
        job["remaining_work_sec"] = 0
        job["actual_completed_at"] = self.ctx.clock.iso()
        job["history"].append({"status": "completed", "at": self.ctx.clock.iso()})
        self._wake_waiting(job["worker_id"])

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref
        job = self.jobs.get(str(payload.get("job_id", "")))
        return {"job": public_work(job) if job and self._visible_job(job, actor_ref, constraints) else None}

    def _visible_job(self, job, actor_ref, constraints):
        workers = self.ctx.get_system("workforce")
        worker = workers.get(job["worker_id"])
        return actor_ref in {job["owner_ref"], job["operator_ref"]} and worker and workers._provider_allowed(
            worker["organization_ref"], worker.get("attributes"), constraints
        )

    def _query_list(self, payload, actor_ref, resource_ref, constraints):
        del payload, resource_ref
        return {
            "jobs": [
                public_work(job)
                for job in self.jobs.values()
                if self._visible_job(job, actor_ref, constraints)
            ]
        }

    def _query_care_jobs(self, payload, actor_ref, resource_ref, constraints):
        return {
            "jobs": [
                public_work(row)
                for row in self.jobs.values()
                if row["owner_ref"] == actor_ref and row["service_group"] == "care"
                and self._visible_job(row, actor_ref, constraints)
            ]
        }

    def snapshot(self):
        return {"jobs": deepcopy(self.jobs)}

    def restore(self, state):
        self.jobs = deepcopy(state["jobs"])
        required = {
            "business_ref",
            "operator_ref",
            "execution_revision",
            "remaining_work_sec",
            "blocking_refs",
            "asset_right",
        }
        if any(
            not required.issubset(row)
            or row["status"] == "in_progress"
            and "last_started_sec" not in row
            for row in self.jobs.values()
        ):
            raise ValueError(
                "service snapshot requires explicit execution progress and asset rights"
            )
