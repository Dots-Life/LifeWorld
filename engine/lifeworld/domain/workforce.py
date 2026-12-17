"""Workers, occupations, skills, credentials, calendars, and assignments."""

from __future__ import annotations

import hashlib
import re
import unicodedata
from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from .interruptions import OperationalInterruptionMixin
from .business_hours import opening_schedule
from ..simulation.regional_resources import RegionalResourceOwner
from ..core.events import CATEGORY_SYSTEM, Event, SystemEvents
from ..kernel import CommandPlan, CommandRejected


_HOME_SERVICE_GROUPS = {"care", "repair"}


def normalize_service_skill(value: str) -> str:
    text = unicodedata.normalize("NFKC", str(value)).strip().lower()
    return re.sub(r"[\s,，。;；:：/\\|·•_\-]+", "", text)


def match_service_skill(
    requested: str, available: list[str], *, aliases=()
) -> str | None:
    """Return the provider's canonical skill for a consumer phrase."""

    normalized = normalize_service_skill(requested)
    if not normalized:
        return ""
    by_normalized = {normalize_service_skill(skill): str(skill) for skill in available}
    if normalized in by_normalized:
        return by_normalized[normalized]
    for group in aliases:
        normalized_aliases = {normalize_service_skill(alias) for alias in group}
        if normalized not in normalized_aliases:
            continue
        for alias in normalized_aliases:
            if alias in by_normalized:
                return by_normalized[alias]
    generic = ("上门", "服务", "专业", "进行")
    requested_core = normalized
    for word in generic:
        requested_core = requested_core.replace(word, "")
    for candidate, original in by_normalized.items():
        candidate_core = candidate
        for word in generic:
            candidate_core = candidate_core.replace(word, "")
        if len(requested_core) >= 2 and (
            requested_core in candidate_core or candidate_core in requested_core
        ):
            return original
    return None


class WorkforceSystem(OperationalInterruptionMixin, RegionalResourceOwner, BaseSystem):
    regional_driver_event_types = (
        SystemEvents.REGIONAL_WORKFORCE_ATTENDANCE_PRESSURE_CHANGED,
    )
    name = "workforce"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.workers: dict[str, dict[str, Any]] = {}
        self.employments: dict[str, dict[str, Any]] = {}
        self.assignments: dict[str, dict[str, Any]] = {}

    def register(self) -> None:
        self.register_interruptions()
        for event_type, handler in (
            ("WorkerRegistered", self._on_worker),
            ("WorkAssigned", self._on_assigned),
            ("WorkReleased", self._on_released),
            ("WorkforceAvailabilityChanged", self._on_availability_changed),
            (SystemEvents.TRAFFIC_CHANGED, self._on_traffic),
        ):
            self.ctx.bus.subscribe(
                event_type, handler, subscriber_name=self.name, priority=12
            )
        self.ctx.bus.subscribe(
            "ServiceWorkRescheduled",
            self._on_rescheduled,
            subscriber_name=self.name,
            priority=10,
        )
        registry = self.ctx.kernel.registry
        registry.register_command("workforce.worker.register", self._plan_worker)
        registry.register_command("workforce.assign", self._plan_assign)
        registry.register_command("workforce.release", self._plan_release)
        registry.register_query("workforce.search", self._query_search)
        registry.register_query("workforce.assignments.read", self._query_assignments)

    def add_worker(
        self,
        worker_id: str,
        name: str,
        organization_ref: str,
        skills: list[str],
        place_id: str = "",
        shift_start_hour: int = 8,
        shift_end_hour: int = 18,
        *,
        occupation: str = "",
        credentials: list[str] | None = None,
        service_areas: list[str] | None = None,
        employment_ref: str = "",
        hourly_rate: float = 0,
        currency: str = "CNY",
        attributes: dict[str, Any] | None = None,
        active: bool = True,
    ) -> None:
        opening_schedule(
            self.ctx,
            (attributes or {}).get(
                "opening_hours", {"default": [[shift_start_hour, shift_end_hour]]}
            ),
        )
        self.workers[worker_id] = {
            "worker_id": worker_id,
            "name": name,
            "organization_ref": organization_ref,
            "skills": list(skills),
            "place_id": place_id,
            "shift_start_hour": int(shift_start_hour),
            "shift_end_hour": int(shift_end_hour),
            "occupation": occupation,
            "credentials": list(credentials or []),
            "service_areas": list(service_areas or ([place_id] if place_id else [])),
            "employment_ref": employment_ref,
            "hourly_rate": float(hourly_rate),
            "currency": currency,
            "attributes": deepcopy(attributes or {}),
            "active": bool(active),
            "delay_minutes": 0,
        }

    def add_employment(
        self,
        employment_id: str,
        worker_ref: str,
        organization_ref: str,
        role: str,
        status: str,
        *,
        place_id: str = "",
        start_date: str = "",
        end_date: str = "",
        employment_type: str = "",
        attributes: dict[str, Any] | None = None,
    ) -> None:
        """Install the canonical employment relation owned by Workforce."""

        self.employments[employment_id] = {
            "employment_id": employment_id,
            "worker_ref": worker_ref,
            "organization_ref": organization_ref,
            "role": role,
            "status": status,
            "place_id": place_id,
            "start_date": start_date,
            "end_date": end_date,
            "employment_type": employment_type,
            "attributes": deepcopy(attributes or {}),
        }

    def _provider_allowed(
        self,
        organization_ref: str,
        attributes: dict[str, Any] | None,
        constraints: dict[str, Any],
    ) -> bool:
        """Check worker provider against portal identity or marketplace scope."""
        organization_ref = str(organization_ref or "").strip()
        attrs = attributes or {}
        mode = str(constraints.get("_tenant_mode", "")).strip()
        operator_ref = str(constraints.get("_tenant_operator_ref", "")).strip()
        institution_refs = {
            str(item) for item in constraints.get("_tenant_institution_refs", [])
        }
        institution_ref = str(attrs.get("institution_ref", "")).strip()
        if mode == "provider_portal":
            return bool(operator_ref) and (
                organization_ref == operator_ref
                or organization_ref in institution_refs
                or institution_ref in institution_refs
            )
        scope = constraints.get("_tenant_provider_scope") or {}
        refs = {str(item) for item in scope.get("organization_refs", [])}
        kinds = {str(item) for item in scope.get("organization_kinds", [])}
        scoped_institutions = {str(item) for item in scope.get("institution_refs", [])}
        if not refs and not kinds and not scoped_institutions:
            return True
        if organization_ref in refs or institution_ref in scoped_institutions:
            return True
        organization = self.ctx.get_system("organizations").get(organization_ref)
        return bool(organization and organization.get("kind") in kinds)

    def _plan_worker(self, command):
        payload = command.payload
        if (
            not str(payload.get("worker_id", "")).strip()
            or not str(payload.get("name", "")).strip()
        ):
            raise CommandRejected("invalid_worker", "worker identity required")
        if not self._provider_allowed(
            payload.get("organization_ref", ""),
            payload.get("attributes"),
            command.authorization,
        ):
            raise CommandRejected(
                "workforce_tenant_violation", "worker is outside the app tenant"
            )
        try:
            opening_schedule(
                self.ctx,
                (payload.get("attributes") or {}).get(
                    "opening_hours",
                    {
                        "default": [
                            [
                                payload.get("shift_start_hour", 8),
                                payload.get("shift_end_hour", 18),
                            ]
                        ]
                    },
                ),
            )
        except ValueError as exc:
            raise CommandRejected("invalid_worker", str(exc)) from exc
        return CommandPlan(
            {"worker_id": payload["worker_id"]},
            (
                Event(
                    "WorkerRegistered",
                    dict(payload),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"worker:{payload['worker_id']}",),
        )

    def apply_regional_drivers(self, events):
        receipts = super().apply_regional_drivers(events)
        for event in events:
            self._publish(
                Event(
                    "WorkforceAvailabilityChanged",
                    {"area": event.payload["area"], "source_event_ref": event.event_id},
                    "system:workforce",
                    CATEGORY_SYSTEM,
                )
            )
        return receipts

    def _on_availability_changed(self, event):
        row = self.regional_inputs.get("workforce_attendance_pressure", {}).get(
            event.payload["area"]
        )
        if not row or row["event_id"] != event.payload["source_event_ref"]:
            raise ValueError(
                "workforce availability signal lacks its owned regional input"
            )

    def attendance_available(self, worker):
        pressure = self.regional_value(
            worker["place_id"], "workforce_attendance_pressure"
        )
        if pressure is None:
            return True
        # Stable ranking models a synthetic attendance assumption; it is not a
        # claim about a particular real worker. New workers join automatically.
        rank = (
            int.from_bytes(
                hashlib.sha256(worker["worker_id"].encode()).digest()[:8], "big"
            )
            / 2**64
        )
        return rank >= pressure

    def _conflict(
        self, worker_id: str, start: int, end: int, *, exclude_assignment_id=""
    ) -> bool:
        return any(
            assignment["worker_id"] == worker_id
            and assignment["assignment_id"] != exclude_assignment_id
            and assignment["status"] == "assigned"
            and start < assignment["end_sec"]
            and assignment["start_sec"] < end
            for assignment in self.assignments.values()
        )

    def get(self, worker_id):
        return deepcopy(self.workers.get(worker_id))

    def available_for(self, worker_id, start, end, *, exclude_assignment_id=""):
        worker = self.workers.get(worker_id)
        if (
            not worker
            or not worker["active"]
            or not self.attendance_available(worker)
            or start < self.ctx.clock.seconds()
            or end <= start
        ):
            return False
        if self.ctx.has_system("organizations"):
            organizations = self.ctx.get_system("organizations")
            if organizations.get(
                worker["organization_ref"]
            ) and not organizations.operational_available(
                worker["organization_ref"], start, end
            ):
                return False
        hours = worker["attributes"].get(
            "opening_hours",
            {"default": [[worker["shift_start_hour"], worker["shift_end_hour"]]]},
        )
        return (
            self.operational_available(worker_id, start, end)
            and opening_schedule(self.ctx, hours).covers(
                self.ctx.clock.at(start), self.ctx.clock.at(end)
            )
            and not self._conflict(
                worker_id, start, end, exclude_assignment_id=exclude_assignment_id
            )
        )

    def _plan_assign(self, command):
        payload = command.payload
        worker_id = str(payload.get("worker_id", ""))
        worker = self.workers.get(worker_id)
        if not worker or not self._provider_allowed(
            worker.get("organization_ref", ""),
            worker.get("attributes"),
            command.authorization,
        ):
            raise CommandRejected(
                "workforce_tenant_violation", "worker is outside the app tenant"
            )
        start = int(payload.get("start_sec", -1))
        end = int(payload.get("end_sec", -1))
        skill = str(payload.get("required_skill", ""))
        matched_skill = (
            match_service_skill(
                skill,
                worker["skills"],
                aliases=self.model_parameters["service_skill_aliases"],
            )
            if worker and skill
            else ""
        )
        if (skill and matched_skill is None) or not self.available_for(
            worker_id, start, end
        ):
            raise CommandRejected(
                "worker_unavailable", "worker does not satisfy assignment"
            )
        assignment_id = str(
            payload.get("assignment_id") or f"work-{command.command_id[:12]}"
        )
        value = {
            "assignment_id": assignment_id,
            "organization_ref": worker["organization_ref"],
            "user": command.actor_ref,
            "worker_id": worker_id,
            "owner_ref": command.actor_ref,
            "task_ref": str(payload.get("task_ref", "")),
            "required_skill": matched_skill or skill,
            "start_sec": start,
            "end_sec": end,
            "place_id": str(payload.get("place_id", "")),
        }
        return CommandPlan(
            {"assignment_id": assignment_id, "status": "assigned"},
            (Event("WorkAssigned", value, command.source, CATEGORY_SYSTEM),),
            changed_refs=(f"worker:{worker_id}", f"assignment:{assignment_id}"),
        )

    def _plan_release(self, command):
        assignment_id = str(command.payload.get("assignment_id", ""))
        assignment = self.assignments.get(assignment_id)
        if not assignment or assignment["status"] != "assigned":
            raise CommandRejected("assignment_not_found", "assignment unavailable")
        worker = self.workers.get(assignment["worker_id"])
        if not worker or not self._provider_allowed(
            worker.get("organization_ref", ""),
            worker.get("attributes"),
            command.authorization,
        ):
            raise CommandRejected(
                "workforce_tenant_violation", "worker is outside the app tenant"
            )
        return CommandPlan(
            {"assignment_id": assignment_id, "status": "released"},
            (
                Event(
                    "WorkReleased",
                    {"assignment_id": assignment_id},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(
                f"worker:{assignment['worker_id']}",
                f"assignment:{assignment_id}",
            ),
        )

    def _on_rescheduled(self, event):
        p = event.payload
        if p["job_id"] in self.assignments:
            self.assignments[p["job_id"]].update(
                start_sec=p["start_sec"], end_sec=p["end_sec"]
            )

    def _on_worker(self, event):
        payload = event.payload
        self.add_worker(
            worker_id=payload["worker_id"],
            name=payload["name"],
            organization_ref=payload.get("organization_ref", ""),
            skills=payload.get("skills", []),
            place_id=payload.get("place_id", ""),
            shift_start_hour=payload.get("shift_start_hour", 8),
            shift_end_hour=payload.get("shift_end_hour", 18),
            occupation=payload.get("occupation", ""),
            credentials=payload.get("credentials", []),
            service_areas=payload.get("service_areas", []),
            employment_ref=payload.get("employment_ref", ""),
            hourly_rate=payload.get("hourly_rate", 0),
            currency=payload.get("currency", "CNY"),
            attributes=payload.get("attributes", {}),
            active=payload.get("active", True),
        )

    def _on_assigned(self, event):
        self.assignments[event.payload["assignment_id"]] = {
            **deepcopy(event.payload),
            "status": "assigned",
            "created_at": self.ctx.clock.iso(),
        }

    def _on_released(self, event):
        self.assignments[event.payload["assignment_id"]]["status"] = "released"

    def _on_traffic(self, event):
        area = str(event.payload.get("area", ""))
        delay = int(float(event.payload.get("congestion", 0)) * 20)
        for worker in self.workers.values():
            if area in {worker["place_id"], *worker.get("service_areas", [])}:
                worker["delay_minutes"] = delay

    def _query_search(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref
        skill = str(payload.get("skill", ""))
        requested_organization = str(payload.get("organization_ref", "")).strip()
        organization_ref = requested_organization
        organization_kind = str(payload.get("organization_kind", ""))
        occupation = str(payload.get("occupation", ""))
        worker_kind = str(payload.get("worker_kind", ""))
        area = str(payload.get("area", ""))
        authorized_kind = str(constraints.get("worker_kind", ""))
        if authorized_kind:
            worker_kind = authorized_kind
        authorized_org_kind = str(constraints.get("organization_kind", ""))
        organization_kind = authorized_org_kind or organization_kind
        workers = []
        for worker in self.workers.values():
            if (
                not worker["active"]
                or not self.attendance_available(worker)
                or (organization_ref and worker["organization_ref"] != organization_ref)
                or not self._provider_allowed(
                    worker.get("organization_ref", ""),
                    worker.get("attributes"),
                    constraints,
                )
            ):
                continue
            organization = self.ctx.get_system("organizations").get(
                worker["organization_ref"]
            )
            if organization_kind and (
                not organization or organization.get("kind") != organization_kind
            ):
                continue
            if occupation and worker.get("occupation") != occupation:
                continue
            if (
                worker_kind
                and worker.get("attributes", {}).get("worker_kind") != worker_kind
            ):
                continue
            if area and area not in {
                worker.get("place_id", ""),
                *worker.get("service_areas", []),
            }:
                continue
            offerings = None
            if organization and organization.get("kind") == "home_service":
                offerings = self._home_service_offerings(worker, organization)
                searchable_services = [
                    offering["display_name"] for offering in offerings
                ]
                matched = (
                    match_service_skill(
                        skill,
                        searchable_services,
                        aliases=self.model_parameters["service_skill_aliases"],
                    )
                    if skill
                    else ""
                )
            else:
                matched = (
                    match_service_skill(
                        skill,
                        worker["skills"],
                        aliases=self.model_parameters["service_skill_aliases"],
                    )
                    if skill
                    else ""
                )
            if skill and matched is None:
                continue
            row = deepcopy(worker)
            if organization:
                row["organization_name"] = organization["name"]
                if offerings is not None:
                    row["services"] = offerings
            if matched:
                row["matched_skill"] = matched
            workers.append(row)
        return {"workers": workers}

    @staticmethod
    def _home_service_offerings(
        worker: dict[str, Any], organization: dict[str, Any]
    ) -> list[dict[str, str]]:
        """Resolve worker service refs through its organization's public catalog."""

        organization_ref = str(worker.get("organization_ref", "")).strip()
        worker_id = str(worker.get("worker_id", "")).strip()
        catalog = (organization.get("attributes") or {}).get("service_catalog")
        if not isinstance(catalog, dict) or not catalog:
            raise CommandRejected(
                "invalid_home_service_catalog",
                f"home-service organization {organization_ref!r} has no public service catalog",
            )
        service_refs = (worker.get("attributes") or {}).get("service_refs")
        if (
            not isinstance(service_refs, list)
            or not service_refs
            or any(not isinstance(ref, str) or not ref.strip() for ref in service_refs)
        ):
            raise CommandRejected(
                "invalid_home_service_worker_services",
                f"home-service worker {worker_id!r} must declare non-empty service_refs",
            )
        if len(set(service_refs)) != len(service_refs):
            raise CommandRejected(
                "invalid_home_service_worker_services",
                f"home-service worker {worker_id!r} has duplicate service_refs",
            )

        offerings: list[dict[str, str]] = []
        for service_ref in service_refs:
            service = catalog.get(service_ref)
            if not isinstance(service, dict):
                raise CommandRejected(
                    "invalid_home_service_worker_services",
                    f"home-service worker {worker_id!r} references unknown service {service_ref!r}",
                )
            display_name = str(service.get("display_name", "")).strip()
            group = str(service.get("group", "")).strip()
            capability_ref = str(service.get("capability_ref", "")).strip()
            if not display_name or group not in _HOME_SERVICE_GROUPS:
                raise CommandRejected(
                    "invalid_home_service_catalog",
                    f"home-service catalog entry {service_ref!r} must declare display_name and a closed group",
                )
            offering = {
                "service_ref": service_ref,
                "display_name": display_name,
                "group": group,
                "pricing": deepcopy(service["pricing"]),
            }
            if capability_ref:
                offering["capability_ref"] = capability_ref
            offerings.append(offering)
        return offerings

    def _query_assignments(self, payload, actor_ref, resource_ref, constraints):
        del payload, resource_ref
        return {
            "assignments": [
                deepcopy(assignment)
                for assignment in self.assignments.values()
                if assignment["owner_ref"] == actor_ref
                and self._provider_allowed(
                    (self.workers.get(assignment["worker_id"]) or {}).get(
                        "organization_ref", ""
                    ),
                    (self.workers.get(assignment["worker_id"]) or {}).get("attributes"),
                    constraints,
                )
            ]
        }

    def snapshot(self):
        return {
            "interruptions": deepcopy(self.interruptions),
            "workers": deepcopy(self.workers),
            "employments": deepcopy(self.employments),
            "assignments": deepcopy(self.assignments),
            "regional_inputs": self.regional_snapshot(),
        }

    def restore(self, state):
        self.interruptions = deepcopy(state["interruptions"])
        self.regional_restore(state)
        self.workers = deepcopy(state.get("workers", {}))
        self.employments = deepcopy(state.get("employments", {}))
        self.assignments = deepcopy(state.get("assignments", {}))
