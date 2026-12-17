"""Authorized physical work, independent of a provider's booking and billing."""

from dataclasses import replace

from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandPlan, CommandRejected


class ServiceDispatchMixin:
    def register_dispatch(self):
        registry = self.ctx.kernel.registry
        registry.register_query("service.work.check", self._query_work_check)
        registry.register_command("service.work.schedule", self._schedule_work)
        registry.register_command("service.work.cancel", self._cancel_work)
        registry.register_command("service.work.reschedule", self._reschedule_work)

    def _work_context(self, payload):
        return {name: payload[name] for name in (
            "job_id", "worker_id", "asset_id", "customer_ref", "asset_right", "service_type",
            "start_sec", "end_sec",
        )}

    def _authorized_operator(self, actor, worker):
        return actor == worker["organization_ref"] or self.ctx.get_system("authority").allows(
            actor, "service.work.schedule", "worker:" + worker["worker_id"],
            principal_ref=worker["organization_ref"],
            context={"worker_id": worker["worker_id"]},
        )

    def _check_work(self, payload, actor, constraints):
        workers = self.ctx.get_system("workforce")
        worker = workers.get(payload["worker_id"])
        if not worker or not workers._provider_allowed(
            worker["organization_ref"], worker.get("attributes"), constraints
        ):
            raise CommandRejected("worker_unavailable", "所选人员不在本机构的服务范围。")
        if actor != payload["customer_ref"] and (
            not self._authorized_operator(actor, worker)
            or not self.ctx.get_system("authority").allows(
                actor, "service.work.schedule", "service-job:" + payload["job_id"],
                principal_ref=payload["customer_ref"], context=self._work_context(payload),
            )
        ):
            raise CommandRejected("service_consent_required", "此项上门工作尚未获得客户委托。")
        start, end = payload["start_sec"], payload["end_sec"]
        if start < self.ctx.clock.seconds() or end <= start:
            raise CommandRejected("service_time_invalid", "请选择尚未开始的有效工作时段。")
        assets = self.ctx.get_system("assets")
        asset = assets.get(payload["asset_id"])
        if not asset or not assets.covers(
            payload["asset_id"], payload["customer_ref"], payload["asset_right"], start, end
        ) or not assets.operational_available(payload["asset_id"], start, end):
            raise CommandRejected("service_asset_unavailable", "该时段缺少场所授权或现场暂不可用。")
        if asset["place_id"] not in {worker["place_id"], *worker["service_areas"]}:
            raise CommandRejected("service_area_unavailable", "服务地址不在该人员的服务范围内。")
        excluded = payload.get("exclude_job_id", "")
        if excluded:
            job = self._owned_work(excluded, actor, constraints)
            if job["worker_id"] != worker["worker_id"]:
                raise CommandRejected("service_work_changed", "改期不能更换作业人员。")
        if not workers.available_for(worker["worker_id"], start, end, exclude_assignment_id=excluded):
            raise CommandRejected("worker_unavailable", "该人员在所选时段无法到岗或已有工作安排。")
        from .workforce import match_service_skill

        if match_service_skill(payload["service_type"], worker["skills"],
                               aliases=workers.model_parameters["service_skill_aliases"]) is None:
            raise CommandRejected("service_not_offered", "该人员不具备所需技能。")
        return worker, asset

    def _query_work_check(self, payload, actor, resource, constraints):
        try:
            self._check_work(payload, actor, constraints)
        except CommandRejected as error:
            return {"available": False, "code": error.code, "reason": str(error)}
        return {"available": True, "code": "", "reason": ""}

    def _schedule_work(self, command):
        p = command.payload
        worker, asset = self._check_work(p, command.actor_ref, command.authorization)
        if not self._authorized_operator(command.actor_ref, worker):
            raise CommandRejected("service_dispatch_forbidden", "只有受委托的服务机构可以派发工作。")
        if p["job_id"] in self.jobs:
            raise CommandRejected("service_work_exists", "这份工作单已排入日程。")
        assignment = self.ctx.get_system("workforce")._plan_assign(replace(
            command, actor_ref=p["customer_ref"], payload=dict(
                assignment_id=p["job_id"], worker_id=p["worker_id"], task_ref=p["job_id"],
                start_sec=p["start_sec"], end_sec=p["end_sec"],
                required_skill=p["service_type"], place_id=asset["place_id"],
            ),
        ))
        record = {
            **p, "organization_ref": worker["organization_ref"],
            "operator_ref": command.actor_ref, "user": p["customer_ref"],
            "place_id": asset["place_id"], "schedule_revision": 1,
        }
        record.pop("customer_ref")
        return CommandPlan(
            {"job_id": p["job_id"], "status": "scheduled"},
            (Event("ServiceWorkScheduled", record, command.source, CATEGORY_SYSTEM), *assignment.events),
            changed_refs=(*assignment.changed_refs, "service-job:" + p["job_id"]),
        )

    def _owned_work(self, job_id, actor, constraints):
        job = self.jobs.get(job_id)
        if not job or actor not in {job["owner_ref"], job["operator_ref"]}:
            raise CommandRejected("service_work_not_found", "未找到这份工作单。")
        worker = self.ctx.get_system("workforce").get(job["worker_id"])
        if not worker or not self.ctx.get_system("workforce")._provider_allowed(
            worker["organization_ref"], worker.get("attributes"), constraints
        ):
            raise CommandRejected("service_work_not_found", "未找到这份工作单。")
        return job

    @staticmethod
    def _require_unstarted(job):
        if job["status"] not in {"scheduled", "delayed", "blocked"} or job.get("actual_started_at"):
            raise CommandRejected("service_visit_started", "工作已经开始或结束，请联系机构处理。")

    def _cancel_work(self, command):
        job = self._owned_work(command.payload["job_id"], command.actor_ref, command.authorization)
        if job["status"] == "cancelled":
            return CommandPlan({"job_id": job["job_id"], "status": "cancelled"})
        self._require_unstarted(job)
        release = self.ctx.get_system("workforce")._plan_release(replace(
            command, payload={"assignment_id": job["job_id"]},
        ))
        return CommandPlan(
            {"job_id": job["job_id"], "status": "cancelled"},
            (Event("ServiceWorkCancelled", {
                "job_id": job["job_id"], "business_ref": job["business_ref"],
                "user": job["owner_ref"], "organization_ref": job["organization_ref"],
                "operator_ref": job["operator_ref"],
            }, command.source, CATEGORY_SYSTEM), *release.events),
            changed_refs=(*release.changed_refs, "service-job:" + job["job_id"]),
        )

    def _reschedule_work(self, command):
        p = command.payload
        job = self._owned_work(p["job_id"], command.actor_ref, command.authorization)
        self._require_unstarted(job)
        if p["expected_start_sec"] != job["start_sec"]:
            raise CommandRejected("service_schedule_changed", "工作时间已变化，请刷新后重新确认。")
        if p["end_sec"] - p["start_sec"] != job["end_sec"] - job["start_sec"]:
            raise CommandRejected("service_work_changed", "改期需保留原定工作时长。")
        self._check_work({**job, **p, "customer_ref": job["owner_ref"],
                          "exclude_job_id": job["job_id"]}, command.actor_ref, command.authorization)
        record = dict(
            job_id=job["job_id"], business_ref=job["business_ref"], user=job["owner_ref"],
            organization_ref=job["organization_ref"], operator_ref=job["operator_ref"],
            start_sec=p["start_sec"], end_sec=p["end_sec"],
            schedule_revision=job["schedule_revision"] + 1,
        )
        return CommandPlan(
            {"job_id": job["job_id"], "status": "scheduled"},
            (Event("ServiceWorkRescheduled", record, command.source, CATEGORY_SYSTEM),),
            changed_refs=("service-job:" + job["job_id"], "worker:" + job["worker_id"],
                          "assignment:" + job["job_id"]),
        )
