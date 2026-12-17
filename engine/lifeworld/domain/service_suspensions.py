"""Execution pauses retain work already performed and await concrete recovery."""

from copy import deepcopy
from dataclasses import replace

from ..core.events import Event, CATEGORY_SYSTEM
from ..core.operational_contracts import interruption_events
from ..kernel import CommandEnvelope, CommandPlan, ScheduleRequest


class ServiceSuspensionMixin:
    def register_suspensions(self):
        for name in (
            *interruption_events(),
            "AssetRightGranted",
            "AssetRightHandedOver",
            "AssetRightRevoked",
            "WorkforceAvailabilityChanged",
        ):
            self.ctx.bus.subscribe(
                name,
                self._on_operational_change,
                subscriber_name=self.name,
                priority=18,
            )
        self.ctx.bus.subscribe(
            "ServiceVisitSuspended",
            self._on_suspended,
            subscriber_name=self.name,
            priority=18,
        )
        self.ctx.kernel.registry.register_command(
            "service.visit.reassess", self._plan_reassess
        )

    def _service_blockers(self, job):
        now = self.ctx.clock.seconds()
        blockers = []
        for owner, entity_id in (
            ("assets", job["asset_id"]),
            ("workforce", job["worker_id"]),
            ("organizations", job["organization_ref"]),
        ):
            if not entity_id:
                continue
            system = self.ctx.get_system(owner)
            blockers.extend(
                f"{owner}:{entity_id}:{row['root_cause_id']}"
                for row in system.interruptions_during(entity_id, now, now + 1)
            )
        workers = self.ctx.get_system("workforce")
        worker = workers.get(job["worker_id"])
        if worker and (
            not worker["active"] or not workers.attendance_available(worker)
        ):
            blockers.append(f"workforce:{job['worker_id']}:attendance")
        if job["asset_id"]:
            remaining = self._remaining_work(job)
            if not self.ctx.get_system("assets").covers(
                job["asset_id"],
                job["owner_ref"],
                job["asset_right"],
                now,
                now + max(1, remaining),
                handed_over=True,
            ):
                blockers.append(f"assets:{job['asset_id']}:required-right")
        return sorted(set(blockers))

    def _remaining_work(self, job):
        remaining = job["remaining_work_sec"]
        if job["status"] == "in_progress":
            remaining -= max(0, self.ctx.clock.seconds() - job["last_started_sec"])
        return max(0, remaining)

    def _suspend_visit(self, command, job, blockers):
        remaining = self._remaining_work(job)
        if (
            not remaining
            or job["status"] == "blocked"
            and blockers == job["blocking_refs"]
        ):
            return CommandPlan({"job_id": job["job_id"], "status": job["status"]})
        value = dict(
            job_id=job["job_id"],
            organization_ref=job["organization_ref"],
            user=job["owner_ref"],
            business_ref=job["business_ref"],
            remaining_work_sec=remaining,
            blocking_refs=blockers,
            execution_revision=job["execution_revision"] + 1,
        )
        return CommandPlan(
            {"job_id": job["job_id"], "status": "blocked"},
            (Event("ServiceVisitSuspended", value, command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"service-job:{job['job_id']}",),
        )

    def _on_operational_change(self, event):
        entity_id = event.payload.get("entity_id", event.payload.get("asset_id", ""))
        for job in self.jobs.values():
            if job["status"] not in {"in_progress", "blocked"}:
                continue
            if event.type.startswith("Asset") and job["asset_id"] != entity_id:
                continue
            if event.type.startswith("Worker") and job["worker_id"] != entity_id:
                continue
            if (
                event.type.startswith("Organization")
                and job["organization_ref"] != entity_id
            ):
                continue
            self.ctx.kernel.scheduler.schedule(
                ScheduleRequest(
                    self.ctx.clock.seconds(),
                    CommandEnvelope(
                        "service.visit.reassess",
                        {"job_id": job["job_id"]},
                        source="system:service_execution",
                        aggregate_ref=f"service-job:{job['job_id']}",
                    ),
                    self.name,
                    32,
                    f"service-reassess:{job['job_id']}",
                )
            )

    def _plan_reassess(self, command):
        job = self.jobs.get(command.payload["job_id"])
        if not job or job["status"] not in {"in_progress", "blocked"}:
            return CommandPlan({"status": "superseded"})
        blockers = self._service_blockers(job)
        if blockers:
            return self._suspend_visit(command, job, blockers)
        if job["status"] == "blocked":
            return self._plan_start(
                replace(
                    command,
                    payload={
                        "job_id": job["job_id"],
                        "schedule_revision": job["schedule_revision"],
                    },
                )
            )
        return CommandPlan({"status": job["status"]})

    def _on_suspended(self, event):
        p = event.payload
        job = self.jobs[p["job_id"]]
        if (p["organization_ref"], p["user"], p["business_ref"]) != (
            job["organization_ref"],
            job["owner_ref"],
            job["business_ref"],
        ) or p["execution_revision"] != job["execution_revision"] + 1:
            raise ValueError("service suspension identity or revision mismatch")
        job.update(
            status="blocked",
            remaining_work_sec=p["remaining_work_sec"],
            blocking_refs=deepcopy(p["blocking_refs"]),
            execution_revision=p["execution_revision"],
        )
        job.pop("expected_start_sec", None)
        job["history"].append(
            {
                "status": "blocked",
                "at": self.ctx.clock.iso(),
                "remaining_work_sec": p["remaining_work_sec"],
                "blocking_refs": deepcopy(p["blocking_refs"]),
            }
        )
        self._wake_waiting(job["worker_id"])
