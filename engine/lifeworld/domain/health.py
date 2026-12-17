"""Patient records distinguish provider attestation from booking and payment.

Clinical content is authored by the provider package. This owner validates the
patient, consenting issuer and signed record; it does not infer a consultation
or diagnosis from an appointment, a clock boundary or an insurance payment.
"""

from __future__ import annotations

from typing import Any
from copy import deepcopy

from ..core.base_system import BaseSystem
from ..core.events import Event, SystemEvents
from ..kernel import CommandPlan, CommandRejected
from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    BusinessStateEffect,
    event_trigger,
    scalar_field,
)


class HealthSystem(BaseSystem):
    name = "health"
    business_records = (
        BusinessRecordContract(
            "health.visit",
            "visit_id",
            tuple(
                scalar_field(key, "scalar." + kind)
                for key, kind in sorted(
                    dict(
                        visit_id="identifier",
                        subject_ref="identifier",
                        issuer_ref="identifier",
                        status="state",
                    ).items()
                )
            ),
            BusinessLifecycle(
                "status",
                ("attested",),
                ("attested",),
                ("attested",),
                (
                    BusinessStateEffect(
                        event_trigger("VisitRecorded"), "", "attested", False
                    ),
                ),
            ),
            (
                BusinessProjection(
                    "health.visit.read",
                    "visit",
                    ("issuer_ref", "status", "subject_ref", "visit_id"),
                ),
            ),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        # health[user] = {conditions[], medications[], allergies[], visits[]}
        self.health: dict[str, dict[str, list]] = {}

    def register(self) -> None:
        self.ctx.bus.subscribe(
            SystemEvents.VISIT_RECORDED,
            self._on_visit_recorded,
            subscriber_name=self.name,
            priority=5,
        )
        self.ctx.kernel.registry.register_command(
            "health.visit.record", self._record_visit
        )
        self.ctx.kernel.registry.register_query("health.visit.read", self._read_visit)
        self.ctx.kernel.registry.register_query(
            "health.medication.check", self._query_medication_check
        )

    # ---- data gen / queries ----

    def define_health(
        self,
        user: str,
        conditions: list | None = None,
        medications: list | None = None,
        allergies: list | None = None,
    ) -> None:
        self.health[user] = {
            "conditions": conditions or [],
            "medications": medications or [],
            "allergies": allergies or [],
            "visits": [],
        }

    def get_health(self, user: str) -> dict[str, list]:
        return deepcopy(
            self.health.get(
                user,
                {"conditions": [], "medications": [], "allergies": [], "visits": []},
            )
        )

    def _medication_check(self, user: str, medication: str) -> dict[str, Any]:
        health = self.get_health(user)
        needle = medication.strip().casefold()
        allergies = {str(value).strip().casefold() for value in health["allergies"]}
        medications = {str(value).strip().casefold() for value in health["medications"]}
        allergic = needle in allergies
        conflict = needle in medications
        reasons = []
        if allergic:
            reasons.append("allergy")
        if conflict:
            reasons.append("already_taking")
        return {
            # Recorded-name checks cannot establish overall medication safety.
            "safe": False if reasons else None,
            "allergic": allergic,
            "conflict": conflict,
            "reasons": reasons or ["safety_not_assessed"],
        }

    def _query_medication_check(
        self, payload, actor_ref, resource_ref, constraints
    ) -> dict[str, Any]:
        del resource_ref
        medication = str(payload.get("medication", "")).strip()
        if not medication:
            return {
                "safe": False,
                "allergic": False,
                "conflict": False,
                "reasons": ["medication_required"],
            }
        if constraints.get("scope") not in {None, "", "current_user"}:
            return {
                "safe": False,
                "allergic": False,
                "conflict": False,
                "reasons": ["scope_denied"],
            }
        return self._medication_check(str(actor_ref), medication)

    def check_medication(self, user: str, medication: str) -> dict[str, Any]:
        """Check a proposed medication against allergies and current meds."""
        result = self._medication_check(user, medication)
        allergic = result["allergic"]
        conflict = result["conflict"]
        if allergic or conflict:
            self._publish(
                Event(
                    type=(
                        SystemEvents.HEALTH_ALERT
                        if allergic
                        else SystemEvents.MEDICATION_CONFLICT
                    ),
                    payload={
                        "user": user,
                        "medication": medication,
                        "reason": "allergy" if allergic else "already_taking",
                    },
                    source=f"system:{self.name}",
                    category="system",
                )
            )
        return result

    # ---- handlers ----

    def _record_visit(self, command):
        from ..authoring.contracts import capability

        try:
            capability(command.kind, kind="command").validate_input(command.payload)
        except ValueError as exc:
            raise CommandRejected("invalid_visit_record", str(exc)) from exc
        p = command.payload
        if any(
            (
                visit["visit_id"] == p["visit_id"]
                or visit["document_id"] == p["document_id"]
            )
            for row in self.health.values()
            for visit in row["visits"]
        ):
            raise CommandRejected(
                "visit_record_exists", "visit record identity already exists"
            )
        if (
            p["subject_ref"] not in self.health
            or not command.actor_ref
            or not self.ctx.get_system("authority").allows(
                command.actor_ref,
                "health.visit.record",
                "health:" + p["subject_ref"],
                principal_ref=p["subject_ref"],
            )
        ):
            raise CommandRejected(
                "health_consent_required",
                "patient must authorize the actual record issuer",
            )
        if p["reported_visit_sec"] > self.ctx.clock.seconds():
            raise CommandRejected(
                "invalid_visit_record",
                "future appointments cannot be recorded as past visits",
            )
        receipts = self.ctx.kernel.registry.evidence.verify(
            [
                dict(
                    key="record",
                    kind="document",
                    subject_ref=p["subject_ref"],
                    issuer_ref=command.actor_ref,
                    claims={"document_type": "medical_visit_record"},
                    current_version=True,
                )
            ],
            [dict(key="record", ref=p["document_id"], version=p["document_version"])],
            at_sec=self.ctx.clock.seconds(),
        )
        visit = dict(
            **deepcopy(p),
            issuer_ref=command.actor_ref,
            status="attested",
            recorded_at=self.ctx.clock.iso(),
            evidence=receipts[0],
        )
        return CommandPlan(
            dict(visit_id=p["visit_id"], status="attested"),
            (
                Event(
                    SystemEvents.VISIT_RECORDED,
                    dict(user=p["subject_ref"], visit=visit),
                    "system:health",
                ),
            ),
            changed_refs=(
                "health:" + p["subject_ref"],
                "health-visit:" + p["visit_id"],
            ),
        )

    def _on_visit_recorded(self, event):
        self.health[event.payload["user"]]["visits"].append(
            deepcopy(event.payload["visit"])
        )

    def _read_visit(self, payload, actor_ref, resource_ref, constraints):
        for row in self.health.values():
            for visit in row["visits"]:
                if visit["visit_id"] == payload["visit_id"] and actor_ref in {
                    visit["subject_ref"],
                    visit["issuer_ref"],
                }:
                    result = deepcopy(visit)
                    fact = self.ctx.get_system("documents").evidence(
                        visit["document_id"], visit["document_version"]
                    )
                    result["record_currently_valid"] = bool(
                        fact
                        and fact["valid"]
                        and fact["current_version"] == visit["document_version"]
                    )
                    return {"visit": result}
        return {"visit": None}

    # ---- snapshot ----

    def snapshot(self) -> dict[str, Any]:
        return {"health": deepcopy(self.health)}

    def restore(self, state: dict[str, Any]) -> None:
        self.health = deepcopy(state["health"])
