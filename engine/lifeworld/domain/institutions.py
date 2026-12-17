"""Capacity-constrained institutions with queues, policies, SLAs, and escalation."""

from __future__ import annotations

from copy import deepcopy
from typing import Any
from math import ceil

from ..core.base_system import BaseSystem
from ..core.business_time import validate_opening_hours
from .business_hours import opening_schedule
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest


class InstitutionSystem(BaseSystem):
    name = "institutions"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.institutions: dict[str, dict[str, Any]] = {}
        self.requests: dict[str, dict[str, Any]] = {}

    def register(self) -> None:
        for event_type, handler in (
            ("InstitutionRegistered", self._on_registered),
            ("InstitutionPolicyChanged", self._on_policy_changed),
            ("InstitutionRequestSubmitted", self._on_submitted),
            ("InstitutionRequestStarted", self._on_started),
            ("InstitutionRequestReviewRequired", self._on_review_required),
            ("InstitutionRequestCompleted", self._on_completed),
            ("InstitutionRequestEscalated", self._on_escalated),
            ("InstitutionWorkloadAdjusted", self._on_workload_adjusted),
        ):
            self.ctx.bus.subscribe(
                event_type, handler, subscriber_name=self.name, priority=7
            )
        registry = self.ctx.kernel.registry
        registry.register_command("institution.register", self._plan_register)
        registry.register_command("institution.policy.change", self._plan_policy_change)
        registry.register_command("institution.request.submit", self._plan_submit)
        registry.register_command("institution.request.process", self._plan_process)
        registry.register_command("institution.request.complete", self._plan_complete)
        registry.register_command("institution.request.escalate", self._plan_escalate)
        registry.register_command(
            "institution.workload.adjust", self._plan_workload_adjust
        )
        registry.register_query("institution.read", self._query_read)
        registry.register_query("institution.service.search", self._query_services)
        registry.register_query("institution.request.read", self._query_request)
        registry.register_query("institution.queue.read", self._query_queue)
        registry.register_invariant("institution_capacity", self._check_invariants)

    def add(
        self,
        institution_id: str,
        name: str,
        kind: str,
        *,
        place_id: str = "",
        regions: list[str] | None = None,
        opening_hours: dict[str, list[list[int]]] | None = None,
        services: dict[str, dict[str, Any]] | None = None,
        policies: dict[str, Any] | None = None,
        quality: float = 0.95,
        operator_refs: list[str] | None = None,
    ) -> None:
        normalized = {}
        for service_id, value in (services or {}).items():
            normalized[service_id] = {
                "service_id": service_id,
                "name": str(value.get("name", service_id)),
                "capacity": max(1, int(value.get("capacity", 1))),
                "duration_sec": max(1, int(value.get("duration_sec", 3600))),
                "sla_sec": max(1, int(value.get("sla_sec", 7 * 86400))),
                "error_rate": max(0.0, min(1.0, float(value.get("error_rate", 0.0)))),
                "requirements": list(value.get("requirements") or []),
                "active": bool(value.get("active", True)),
                "background_queue": max(0, int(value.get("background_queue", 0))),
            }
        self.institutions[institution_id] = {
            "institution_id": institution_id,
            "name": name,
            "kind": kind,
            "place_id": place_id,
            "regions": list(regions or []),
            "operator_refs": list(dict.fromkeys(operator_refs or [])),
            "opening_hours": validate_opening_hours(
                {"default": [[0, 24]]} if opening_hours is None else opening_hours
            ),
            "services": normalized,
            "policies": deepcopy(policies or {}),
            "quality": max(0.0, min(1.0, float(quality))),
            "active": True,
        }

    def is_open(self, institution_id: str, at_sec: int | None = None) -> bool:
        value = self.institutions.get(institution_id)
        if not value or not value["active"]:
            return False
        moment = self.ctx.clock.at(
            self.ctx.clock.seconds() if at_sec is None else at_sec
        )
        return opening_schedule(self.ctx, value["opening_hours"]).is_open(moment)

    def next_open_sec(self, institution_id: str, from_sec: int) -> int:
        value = self.institutions.get(institution_id)
        if not value or not value["active"]:
            raise CommandRejected(
                "institution_service_unavailable", "institution unavailable"
            )
        opening = opening_schedule(self.ctx, value["opening_hours"]).next_open(
            self.ctx.clock.at(from_sec)
        )
        if opening is None:
            raise CommandRejected(
                "institution_no_opening", "no opening within the next 366 days"
            )
        return self.ctx.clock.sec_of(opening)

    def _tenant_allows_data(
        self, institution: dict[str, Any], constraints: dict[str, Any]
    ) -> bool:
        mode = str(constraints.get("_tenant_mode", "")).strip()
        operator_ref = str(constraints.get("_tenant_operator_ref", "")).strip()
        institution_refs = {
            str(item) for item in constraints.get("_tenant_institution_refs", [])
        }
        operators = {str(item) for item in institution.get("operator_refs", [])}
        institution_id = str(institution.get("institution_id", ""))
        if mode == "provider_portal":
            return (
                bool(operator_ref)
                and operator_ref in operators
                and (not institution_refs or institution_id in institution_refs)
            )
        scope = constraints.get("_tenant_provider_scope") or {}
        refs = {str(item) for item in scope.get("organization_refs", [])}
        kinds = {str(item) for item in scope.get("organization_kinds", [])}
        scoped_institutions = {str(item) for item in scope.get("institution_refs", [])}
        if not refs and not kinds and not scoped_institutions:
            return True
        return bool(
            institution_id in refs
            or institution_id in scoped_institutions
            or institution.get("kind") in kinds
            or operators.intersection(refs)
        )

    def _tenant_allows(self, institution_id: str, constraints: dict[str, Any]) -> bool:
        institution = self.institutions.get(institution_id)
        return bool(institution and self._tenant_allows_data(institution, constraints))

    def _plan_register(self, command):
        payload = command.payload
        institution_id = str(payload.get("institution_id", "")).strip()
        if (
            not institution_id
            or not str(payload.get("name", "")).strip()
            or not str(payload.get("kind", "")).strip()
        ):
            raise CommandRejected(
                "invalid_institution", "institution identity required"
            )
        candidate = {
            "institution_id": institution_id,
            "kind": str(payload.get("kind", "")),
            "operator_refs": [str(item) for item in payload.get("operator_refs", [])],
        }
        auth_scoped = bool(
            str(command.authorization.get("_tenant_mode", "")).strip()
            or command.authorization.get("_tenant_operator_ref")
            or command.authorization.get("_tenant_institution_refs")
            or command.authorization.get("_tenant_provider_scope")
        )
        if auth_scoped and not self._tenant_allows_data(
            candidate, command.authorization
        ):
            raise CommandRejected(
                "institution_tenant_violation",
                "institution is outside the app tenant",
            )
        if not command.source.startswith("system:") and not command.authorization.get(
            "register"
        ):
            raise CommandRejected(
                "institution_forbidden", "institution registration requires authority"
            )
        try:
            opening_schedule(
                self.ctx, payload.get("opening_hours", {"default": [[0, 24]]})
            )
        except ValueError as exc:
            raise CommandRejected("invalid_opening_hours", str(exc)) from exc
        return CommandPlan(
            {"institution_id": institution_id},
            (
                Event(
                    "InstitutionRegistered",
                    dict(payload),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"institution:{institution_id}",),
        )

    def _plan_policy_change(self, command):
        institution_id = str(command.payload.get("institution_id", ""))
        if not self._tenant_allows(institution_id, command.authorization):
            raise CommandRejected(
                "institution_tenant_violation", "institution is outside the app tenant"
            )
        if institution_id not in self.institutions:
            raise CommandRejected("institution_not_found", "institution unavailable")
        if not command.source.startswith("system:") and not command.authorization.get(
            "manage_policy"
        ):
            raise CommandRejected(
                "institution_forbidden", "policy management requires authority"
            )
        changes = command.payload.get("changes") or {}
        if "opening_hours" in changes:
            try:
                opening_schedule(self.ctx, changes["opening_hours"])
            except ValueError as exc:
                raise CommandRejected("invalid_opening_hours", str(exc)) from exc
        return CommandPlan(
            {"institution_id": institution_id, "status": "updated"},
            (
                Event(
                    "InstitutionPolicyChanged",
                    {
                        "institution_id": institution_id,
                        "changes": dict(command.payload.get("changes") or {}),
                        "reason": str(command.payload.get("reason", "")),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"institution:{institution_id}",),
        )

    def _plan_submit(self, command):
        payload = command.payload
        institution_id = str(payload.get("institution_id", ""))
        if not self._tenant_allows(institution_id, command.authorization):
            raise CommandRejected(
                "institution_tenant_violation", "institution is outside the app tenant"
            )
        service_id = str(payload.get("service_id", ""))
        institution = self.institutions.get(institution_id)
        service = (
            institution.get("services", {}).get(service_id) if institution else None
        )
        region = str(payload.get("region", ""))
        if (
            not institution
            or not institution["active"]
            or not service
            or not service["active"]
        ):
            raise CommandRejected(
                "institution_service_unavailable", "service unavailable"
            )
        if institution["regions"] and region not in institution["regions"]:
            raise CommandRejected(
                "institution_out_of_area", "service does not cover this region"
            )
        supplied = set(payload.get("documents") or [])
        missing = [item for item in service["requirements"] if item not in supplied]
        if missing:
            raise CommandRejected(
                "institution_requirements_missing",
                f"missing requirements: {', '.join(missing)}",
            )
        request_id = str(
            payload.get("request_id")
            or f"institution-request-{command.command_id[:12]}"
        )
        priority = int(payload.get("priority", 0))
        max_priority = command.authorization.get("max_priority")
        if max_priority is not None:
            priority = min(priority, int(max_priority))
        value = {
            "request_id": request_id,
            "institution_id": institution_id,
            "service_id": service_id,
            "requester_ref": command.actor_ref,
            "region": region,
            "priority": priority,
            "payload": dict(payload.get("payload") or {}),
            "documents": list(payload.get("documents") or []),
            "deadline_sec": self.ctx.clock.seconds() + service["sla_sec"],
        }
        process_at = self.next_open_sec(institution_id, self.ctx.clock.seconds() + 1)
        background_queue = max(0, int(service.get("background_queue", 0)))
        if background_queue:
            waves = ceil(background_queue / max(1, int(service["capacity"])))
            process_at += waves * int(service["duration_sec"])
            process_at = self.next_open_sec(institution_id, process_at)
        events = [
            Event("InstitutionRequestSubmitted", value, command.source, CATEGORY_SYSTEM)
        ]
        schedules = [
            ScheduleRequest(
                process_at,
                CommandEnvelope(
                    "institution.request.process",
                    {"request_id": request_id},
                    source="system:institutions",
                    aggregate_ref=f"institution-request:{request_id}",
                ),
                self.name,
                priority=60 - min(50, priority),
                dedupe_key=f"institution-process:{request_id}",
            )
        ]
        commitment_id = f"institution-request:{request_id}"
        if self.ctx.has_system("commitments"):
            obligation_id = "deliver-service"
            events.append(
                Event(
                    "CommitmentCreated",
                    {
                        "commitment_id": commitment_id,
                        "kind": "institution_service",
                        "title": service["name"],
                        "participants": [command.actor_ref, institution_id],
                        "accepted_by": [command.actor_ref, institution_id],
                        "obligations": [
                            {
                                "obligation_id": obligation_id,
                                "kind": "deliver_service",
                                "obligor_ref": institution_id,
                                "obligee_ref": command.actor_ref,
                                "due_sec": value["deadline_sec"],
                                "description": service["name"],
                                "preconditions": [],
                                "evidence_requirements": [],
                                "resource_claim": {},
                                "breach_policy": dict(
                                    institution["policies"].get("breach_policy") or {}
                                ),
                                "remedies": list(
                                    institution["policies"].get(
                                        "service_remedies", ["escalation"]
                                    )
                                ),
                                "status": "pending",
                                "evidence": [],
                            }
                        ],
                        "evidence": [],
                        "linked_refs": [f"institution-request:{request_id}"],
                        "status": "active",
                    },
                    "system:institutions",
                    CATEGORY_SYSTEM,
                )
            )
            schedules.append(
                ScheduleRequest(
                    value["deadline_sec"],
                    CommandEnvelope(
                        "commitment.deadline.evaluate",
                        {
                            "commitment_id": commitment_id,
                            "obligation_id": obligation_id,
                        },
                        source="system:commitments",
                        aggregate_ref=f"commitment:{commitment_id}",
                    ),
                    "commitments",
                    priority=70,
                    dedupe_key=f"commitment-deadline:{commitment_id}:{obligation_id}",
                )
            )
        return CommandPlan(
            {
                "request_id": request_id,
                "status": "queued",
                "deadline_sec": value["deadline_sec"],
            },
            tuple(events),
            tuple(schedules),
            changed_refs=(
                f"institution-request:{request_id}",
                f"institution:{institution_id}",
                *(
                    (f"commitment:{commitment_id}",)
                    if self.ctx.has_system("commitments")
                    else ()
                ),
            ),
        )

    def _plan_process(self, command):
        request = self._request(command)
        if request["status"] not in {"queued", "escalated"}:
            return CommandPlan(
                {"request_id": request["request_id"], "status": request["status"]}
            )
        institution = self.institutions[request["institution_id"]]
        service = institution["services"][request["service_id"]]
        now = self.ctx.clock.seconds()
        if not self.is_open(request["institution_id"], now):
            retry = self.next_open_sec(request["institution_id"], now + 60)
            return self._retry_plan(request, retry, "closed")
        queued = sorted(
            (
                row
                for row in self.requests.values()
                if row["institution_id"] == request["institution_id"]
                and row["service_id"] == request["service_id"]
                and row["status"] in {"queued", "escalated"}
            ),
            key=lambda row: (
                -int(row["priority"]),
                int(row["submitted_at_sec"]),
                row["request_id"],
            ),
        )
        if queued and queued[0]["request_id"] != request["request_id"]:
            return self._retry_plan(request, now + 60, "queue_order")
        active = [
            row
            for row in self.requests.values()
            if row["institution_id"] == request["institution_id"]
            and row["service_id"] == request["service_id"]
            and row["status"] == "processing"
        ]
        if len(active) >= service["capacity"]:
            retry = min(int(row["expected_complete_sec"]) for row in active)
            return self._retry_plan(request, max(now + 1, retry), "capacity")
        attempt = int(request.get("attempts", 0)) + 1
        stream = self.ctx.rng.stream(
            f"institution:{request['institution_id']}:{request['request_id']}:{attempt}"
        )
        if stream.random() < service["error_rate"]:
            return CommandPlan(
                {"request_id": request["request_id"], "status": "needs_review"},
                (
                    Event(
                        "InstitutionRequestReviewRequired",
                        {
                            "request_id": request["request_id"],
                            "reason": "processing_exception",
                            "attempt": attempt,
                        },
                        command.source,
                        CATEGORY_SYSTEM,
                    ),
                ),
                changed_refs=(f"institution-request:{request['request_id']}",),
            )
        complete_at = now + service["duration_sec"]
        return CommandPlan(
            {
                "request_id": request["request_id"],
                "status": "processing",
                "expected_complete_sec": complete_at,
            },
            (
                Event(
                    "InstitutionRequestStarted",
                    {
                        "request_id": request["request_id"],
                        "attempt": attempt,
                        "expected_complete_sec": complete_at,
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            (
                ScheduleRequest(
                    complete_at,
                    CommandEnvelope(
                        "institution.request.complete",
                        {"request_id": request["request_id"]},
                        source="system:institutions",
                        aggregate_ref=f"institution-request:{request['request_id']}",
                    ),
                    self.name,
                    priority=60,
                    dedupe_key=f"institution-complete:{request['request_id']}:{attempt}",
                ),
            ),
            changed_refs=(
                f"institution-request:{request['request_id']}",
                f"institution:{request['institution_id']}",
            ),
        )

    def _retry_plan(self, request, due_sec, reason):
        return CommandPlan(
            {
                "request_id": request["request_id"],
                "status": "queued",
                "retry_at_sec": due_sec,
                "reason": reason,
            },
            schedules=(
                ScheduleRequest(
                    due_sec,
                    CommandEnvelope(
                        "institution.request.process",
                        {"request_id": request["request_id"]},
                        source="system:institutions",
                        aggregate_ref=f"institution-request:{request['request_id']}",
                    ),
                    self.name,
                    priority=60 - min(50, int(request["priority"])),
                    dedupe_key=f"institution-process:{request['request_id']}:{due_sec}",
                ),
            ),
        )

    def _plan_complete(self, command):
        request = self._request(command)
        if request["status"] != "processing":
            raise CommandRejected(
                "institution_request_state", "request is not processing"
            )
        now = self.ctx.clock.seconds()
        if now < int(request["expected_complete_sec"]):
            raise CommandRejected(
                "institution_request_not_due", "request is not complete"
            )
        late = now > int(request["deadline_sec"])
        events = [
            Event(
                "InstitutionRequestCompleted",
                {
                    "request_id": request["request_id"],
                    "late": late,
                    "result": dict(command.payload.get("result") or {}),
                },
                command.source,
                CATEGORY_SYSTEM,
            )
        ]
        commitment_id = f"institution-request:{request['request_id']}"
        if (
            self.ctx.has_system("commitments")
            and commitment_id in self.ctx.get_system("commitments").commitments
        ):
            events.append(
                Event(
                    "CommitmentObligationSatisfied",
                    {
                        "commitment_id": commitment_id,
                        "obligation_id": "deliver-service",
                        "evidence": [
                            {
                                "kind": "institution_result",
                                "request_id": request["request_id"],
                            }
                        ],
                    },
                    "system:institutions",
                    CATEGORY_SYSTEM,
                )
            )
        changed_refs = [
            f"institution-request:{request['request_id']}",
            f"institution:{request['institution_id']}",
        ]
        if len(events) > 1:
            changed_refs.append(f"commitment:{commitment_id}")
        return CommandPlan(
            {
                "request_id": request["request_id"],
                "status": "completed",
                "late": late,
            },
            tuple(events),
            changed_refs=tuple(changed_refs),
        )

    def _plan_escalate(self, command):
        request = self._request(command)
        if request[
            "requester_ref"
        ] != command.actor_ref and not command.source.startswith("system:"):
            raise CommandRejected(
                "institution_forbidden", "only requester may escalate"
            )
        if request["status"] in {"completed", "cancelled"}:
            raise CommandRejected(
                "institution_request_state", "request cannot be escalated"
            )
        return CommandPlan(
            {"request_id": request["request_id"], "status": "escalated"},
            (
                Event(
                    "InstitutionRequestEscalated",
                    {
                        "request_id": request["request_id"],
                        "reason": str(command.payload.get("reason", "")),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            (
                ScheduleRequest(
                    self.ctx.clock.seconds() + 1,
                    CommandEnvelope(
                        "institution.request.process",
                        {"request_id": request["request_id"]},
                        source="system:institutions",
                        aggregate_ref=f"institution-request:{request['request_id']}",
                    ),
                    self.name,
                    priority=1,
                    dedupe_key=f"institution-escalated:{request['request_id']}",
                ),
            ),
            changed_refs=(f"institution-request:{request['request_id']}",),
        )

    def background_service_window(self, institution_id, service_id, start_sec, end_sec):
        """Integrate shared capacity left after explicit work over opening windows."""
        from datetime import timedelta

        institution = self.institutions[institution_id]
        service = institution["services"][service_id]
        if end_sec <= start_sec or not institution.get("active", True):
            return {"open_seconds": 0, "capacity_seconds": 0}
        schedule = opening_schedule(self.ctx, institution["opening_hours"])
        first = self.ctx.clock.at(start_sec).astimezone(schedule.zone).date()
        last = self.ctx.clock.at(end_sec).astimezone(schedule.zone).date()
        occupied = []
        for request in self.requests.values():
            if (
                request["institution_id"] != institution_id
                or request["service_id"] != service_id
            ):
                continue
            for item in request["history"]:
                if item["status"] == "processing":
                    occupied.append(
                        (
                            int(item["at_sec"]),
                            int(request.get("completed_at_sec", end_sec)),
                        )
                    )
        open_seconds = capacity_seconds = 0
        day = first - timedelta(days=1)
        while day <= last:
            for left, right in schedule.windows_on(day):
                low = max(start_sec, self.ctx.clock.sec_of(left))
                high = min(end_sec, self.ctx.clock.sec_of(right))
                if high <= low:
                    continue
                boundaries = sorted(
                    {
                        low,
                        high,
                        *(
                            point
                            for span in occupied
                            for point in span
                            if low < point < high
                        ),
                    }
                )
                for begin, finish in zip(boundaries, boundaries[1:]):
                    active = sum(a <= begin < b for a, b in occupied)
                    open_seconds += finish - begin
                    capacity_seconds += (finish - begin) * max(
                        0, service["capacity"] - active
                    )
            day += timedelta(days=1)
        return {"open_seconds": open_seconds, "capacity_seconds": capacity_seconds}

    def _plan_workload_adjust(self, command):
        payload = command.payload
        institution_id = str(payload.get("institution_id", ""))
        service_id = str(payload.get("service_id", ""))
        if not self._tenant_allows(institution_id, command.authorization):
            raise CommandRejected(
                "institution_tenant_violation", "institution is outside the app tenant"
            )
        institution = self.institutions.get(institution_id)
        service = (
            institution.get("services", {}).get(service_id) if institution else None
        )
        arrivals = int(payload.get("arrivals", 0))
        completions = int(payload.get("completions", 0))
        if service is None:
            raise CommandRejected(
                "institution_service_unavailable", "service unavailable"
            )
        if arrivals < 0 or completions < 0:
            raise CommandRejected(
                "invalid_institution_workload", "workload counts cannot be negative"
            )
        before = int(service.get("background_queue", 0))
        after = max(0, before + arrivals - completions)
        return CommandPlan(
            {
                "institution_id": institution_id,
                "service_id": service_id,
                "background_queue": after,
            },
            (
                Event(
                    "InstitutionWorkloadAdjusted",
                    {
                        "institution_id": institution_id,
                        "service_id": service_id,
                        "before": before,
                        "arrivals": arrivals,
                        "completions": completions,
                        "after": after,
                        "process_id": str(payload.get("process_id", "")),
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"institution:{institution_id}",),
        )

    def _request(self, command):
        request = self.requests.get(str(command.payload.get("request_id", "")))
        if request is None:
            raise CommandRejected(
                "institution_request_not_found", "request unavailable"
            )
        if not self._tenant_allows(request["institution_id"], command.authorization):
            raise CommandRejected(
                "institution_tenant_violation", "institution is outside the app tenant"
            )
        return request

    def _on_registered(self, event):
        self.add(**event.payload)

    def _on_policy_changed(self, event):
        value = self.institutions[event.payload["institution_id"]]
        for key, change in event.payload["changes"].items():
            if key == "services":
                for service_id, service_change in change.items():
                    value["services"].setdefault(service_id, {}).update(
                        deepcopy(service_change)
                    )
            elif key in {"opening_hours", "regions", "quality", "active"}:
                value[key] = deepcopy(change)
            else:
                value["policies"][key] = deepcopy(change)

    def _on_workload_adjusted(self, event):
        payload = event.payload
        service = self.institutions[payload["institution_id"]]["services"][
            payload["service_id"]
        ]
        service["background_queue"] = int(payload["after"])

    def _on_submitted(self, event):
        self.requests[event.payload["request_id"]] = {
            **deepcopy(event.payload),
            "status": "queued",
            "submitted_at_sec": event.at_sec,
            "attempts": 0,
            "expected_complete_sec": None,
            "history": [{"status": "queued", "at_sec": event.at_sec}],
        }

    def _on_started(self, event):
        value = self.requests[event.payload["request_id"]]
        value["status"] = "processing"
        value["attempts"] = int(event.payload["attempt"])
        value["expected_complete_sec"] = int(event.payload["expected_complete_sec"])
        value["history"].append({"status": "processing", "at_sec": event.at_sec})

    def _on_review_required(self, event):
        value = self.requests[event.payload["request_id"]]
        value["status"] = "needs_review"
        value["attempts"] = int(event.payload["attempt"])
        value["history"].append(
            {
                "status": "needs_review",
                "reason": event.payload["reason"],
                "at_sec": event.at_sec,
            }
        )

    def _on_completed(self, event):
        value = self.requests[event.payload["request_id"]]
        value["status"] = "completed"
        value["completed_at_sec"] = event.at_sec
        value["result"] = deepcopy(event.payload.get("result", {}))
        value["late"] = bool(event.payload.get("late"))
        value["history"].append(
            {"status": "completed", "at_sec": event.at_sec, "late": value["late"]}
        )

    def _on_escalated(self, event):
        value = self.requests[event.payload["request_id"]]
        value["status"] = "escalated"
        value["priority"] = max(int(value["priority"]), 100)
        value["history"].append(
            {
                "status": "escalated",
                "at_sec": event.at_sec,
                "reason": event.payload.get("reason", ""),
            }
        )

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref
        institution_id = str(payload.get("institution_id", ""))
        if not self._tenant_allows(institution_id, constraints):
            return {"institution": None}
        value = self.institutions.get(institution_id)
        return {"institution": deepcopy(value) if value else None}

    def _query_services(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref
        kind = str(payload.get("kind", ""))
        region = str(payload.get("region", ""))
        rows = []
        for institution in self.institutions.values():
            if not institution["active"] or (kind and institution["kind"] != kind):
                continue
            if not self._tenant_allows(institution["institution_id"], constraints):
                continue
            if (
                institution["regions"]
                and region
                and region not in institution["regions"]
            ):
                continue
            for service in institution["services"].values():
                if service["active"]:
                    rows.append(
                        {
                            "institution_id": institution["institution_id"],
                            "institution_name": institution["name"],
                            **deepcopy(service),
                            "open_now": self.is_open(institution["institution_id"]),
                        }
                    )
        return {"services": rows}

    def _query_request(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref
        value = self.requests.get(str(payload.get("request_id", "")))
        if value and not self._tenant_allows(value["institution_id"], constraints):
            value = None
        return {
            "request": deepcopy(value)
            if value and value["requester_ref"] == actor_ref
            else None
        }

    def _query_queue(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref
        if not constraints.get("read_queue"):
            return {"queue": []}
        institution_id = str(payload.get("institution_id", ""))
        if not self._tenant_allows(institution_id, constraints):
            return {"queue": [], "background_queue": 0}
        institution = self.institutions.get(institution_id) or {}
        service_id = str(payload.get("service_id", ""))
        background = int(
            (institution.get("services", {}).get(service_id) or {}).get(
                "background_queue", 0
            )
        )
        return {
            "queue": [
                deepcopy(row)
                for row in self.requests.values()
                if row["institution_id"] == institution_id
                and row["status"] in {"queued", "processing", "escalated"}
            ],
            "background_queue": background,
        }

    def _check_invariants(self):
        organizations = (
            self.ctx.get_system("organizations").organizations
            if self.ctx.has_system("organizations")
            else {}
        )
        for institution in self.institutions.values():
            missing_operators = [
                ref
                for ref in institution.get("operator_refs", [])
                if ref not in organizations
            ]
            if missing_operators:
                raise ValueError(
                    f"institution has unknown operators: "
                    f"{institution['institution_id']}:"
                    f"{','.join(missing_operators)}"
                )
            for service_id, service in institution["services"].items():
                active = sum(
                    1
                    for row in self.requests.values()
                    if row["institution_id"] == institution["institution_id"]
                    and row["service_id"] == service_id
                    and row["status"] == "processing"
                )
                if active > int(service["capacity"]):
                    raise ValueError(
                        f"institution capacity exceeded: {institution['institution_id']}:{service_id}"
                    )

    def snapshot(self):
        return {
            "institutions": deepcopy(self.institutions),
            "requests": deepcopy(self.requests),
        }

    def restore(self, state):
        self.institutions = deepcopy(state.get("institutions", {}))
        self.requests = deepcopy(state.get("requests", {}))
        for institution in self.institutions.values():
            institution.setdefault("operator_refs", [])
            for service in institution.get("services", {}).values():
                service.setdefault("background_queue", 0)
