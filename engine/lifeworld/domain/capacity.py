"""Generic capacity pools and reservation queues for institutions."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..core.business_truth import (
    BusinessRecordContract,
    BusinessProjection,
    scalar_field,
    STATELESS_LIFECYCLE,
)
from ..core.base_system import BaseSystem
from .capacity_queue import CapacityQueueMixin
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected


class CapacitySystem(CapacityQueueMixin, BaseSystem):
    name = "capacity"
    business_records = (
        BusinessRecordContract(
            "capacity.resource",
            "resource_id",
            tuple(
                scalar_field(
                    name,
                    "scalar.integer"
                    if name in {"capacity", "allocated", "available"}
                    else "scalar.identifier",
                )
                for name in [
                    "allocated",
                    "available",
                    "capacity",
                    "owner_ref",
                    "resource_id",
                ]
            ),
            STATELESS_LIFECYCLE,
            (
                BusinessProjection(
                    "capacity.resources.inspect",
                    "resources[]",
                    ("allocated", "available", "capacity", "owner_ref", "resource_id"),
                ),
            ),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.resources: dict[str, dict[str, Any]] = {}
        self.business_reference_resolvers = {
            "capacity": lambda key: self.get(key) is not None
        }

    def register(self) -> None:
        self.register_queue()
        for event_type, handler in (
            ("CapacityResourceRegistered", self._on_registered),
            ("CapacityReserved", self._on_reserved),
            ("CapacityReleased", self._on_released),
        ):
            self.ctx.bus.subscribe(
                event_type, handler, subscriber_name=self.name, priority=5
            )
        registry = self.ctx.kernel.registry
        registry.register_command("capacity.resource.register", self._plan_register)
        registry.register_command("capacity.reserve", self._plan_reserve)
        registry.register_command("capacity.release", self._plan_release)
        registry.register_query("capacity.read", self._query_read)
        registry.register_query("capacity.resources.inspect", self._inspect_resources)
        registry.register_invariant("capacity_allocations", self._check_invariants)

    def _inspect_resources(self, payload, actor_ref, resource_ref, constraints):
        """Private owner projection for verification, not a resident capability."""
        return {
            "resources": [
                {
                    "resource_id": key,
                    "owner_ref": row["owner_ref"],
                    "capacity": row["capacity"],
                    "allocated": sum(row["allocated"].values()),
                    "available": self.available(key),
                }
                for key, row in sorted(self.resources.items())
            ]
        }

    def add_resource(
        self,
        resource_id: str,
        owner_ref: str,
        kind: str,
        capacity: int,
        *,
        service_minutes: int = 15,
    ) -> None:
        normalized_capacity = max(1, int(capacity))
        self.resources[resource_id] = {
            "resource_id": resource_id,
            "owner_ref": owner_ref,
            "kind": kind,
            "capacity": normalized_capacity,
            "allocated": {},
            "allocation_principals": {},
            "queue": {},
            "service_minutes": max(1, int(service_minutes)),
        }
        self.ctx.get_system("resources").bootstrap_capacity_pool(
            self._typed_resource_id(resource_id), owner_ref, normalized_capacity
        )

    def get(self, resource_id: str) -> dict[str, Any] | None:
        """Read a detached resource record, including its canonical owner."""
        return deepcopy(self.resources.get(resource_id))

    def estimate_wait_minutes(self, resource_id: str) -> int:
        resource = self.resources.get(resource_id)
        if not resource:
            return 0
        active = sum(int(value) for value in resource["allocated"].values()) + sum(
            row["quantity"] for row in resource["queue"].values()
        )
        waves = active // resource["capacity"]
        return waves * resource["service_minutes"]

    def available(self, resource_id: str) -> int:
        resource = self.resources.get(resource_id)
        if not resource:
            return 0
        return self.ctx.get_system("resources").available(
            self._typed_resource_id(resource_id), resource["owner_ref"]
        )

    def _plan_register(self, command: CommandEnvelope) -> CommandPlan:
        payload = command.payload
        resource_id = str(payload.get("resource_id", "")).strip()
        owner_ref = str(payload.get("owner_ref", "")).strip()
        kind = str(payload.get("kind", "")).strip()
        if not resource_id or not owner_ref or not kind:
            raise CommandRejected("invalid_resource", "resource identity is required")
        if resource_id in self.resources:
            raise CommandRejected(
                "capacity_resource_exists", "capacity resource is already registered"
            )
        pool_events = self.ctx.get_system("resources").capacity_pool_events(
            self._typed_resource_id(resource_id),
            owner_ref,
            int(payload.get("capacity", 1)),
            command.source,
        )
        return CommandPlan(
            result={"resource_id": resource_id},
            events=(
                *pool_events,
                Event(
                    "CapacityResourceRegistered",
                    dict(payload),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=(f"resource:{resource_id}",),
        )

    def _plan_reserve(self, command: CommandEnvelope) -> CommandPlan:
        resource_id = str(command.payload.get("resource_id", ""))
        reservation_id = str(command.payload.get("reservation_id", ""))
        quantity = int(command.payload.get("quantity", 1))
        resource = self.resources.get(resource_id)
        if resource and resource["queue"]:
            raise CommandRejected(
                "capacity_queue_pending", "queued requests have priority"
            )
        return self._reserve_plan(command, resource_id, reservation_id, quantity)

    def _reserve_plan(
        self, command, resource_id, reservation_id, quantity, principal_ref=None
    ):
        resource = self.resources.get(resource_id)
        if not resource or not reservation_id or quantity <= 0:
            raise CommandRejected(
                "invalid_reservation", "valid resource and reservation required"
            )
        principal_ref = (
            principal_ref if principal_ref is not None else self._principal(command)
        )
        if reservation_id in resource["allocated"]:
            if (
                resource["allocation_principals"][reservation_id] != principal_ref
                or resource["allocated"][reservation_id] != quantity
            ):
                raise CommandRejected(
                    "capacity_request_conflict",
                    "reservation identity belongs to another request",
                )
            return CommandPlan(
                {
                    "resource_id": resource_id,
                    "reservation_id": reservation_id,
                    "wait_minutes": self.estimate_wait_minutes(resource_id),
                }
            )
        if quantity > self.available(resource_id):
            raise CommandRejected(
                "capacity_unavailable", "insufficient resource capacity"
            )
        events = []
        changed_refs = [f"resource:{resource_id}"]
        typed_id = self._typed_resource_id(resource_id)
        events.append(
            Event(
                "ResourceHeld",
                {
                    "hold_id": self._hold_id(resource_id, reservation_id),
                    "resource_id": typed_id,
                    "holder_ref": resource["owner_ref"],
                    "amount": quantity,
                    "beneficiary_ref": reservation_id,
                    "expires_at_sec": None,
                },
                command.source,
                CATEGORY_SYSTEM,
            )
        )
        changed_refs.append(f"resource-account:{typed_id}|{resource['owner_ref']}")
        events.append(
            Event(
                "CapacityReserved",
                {
                    "resource_id": resource_id,
                    "reservation_id": reservation_id,
                    "quantity": quantity,
                    "owner_ref": resource["owner_ref"],
                    "principal_ref": principal_ref,
                },
                command.source,
                CATEGORY_SYSTEM,
            )
        )
        return CommandPlan(
            result={
                "resource_id": resource_id,
                "reservation_id": reservation_id,
                "wait_minutes": self.estimate_wait_minutes(resource_id),
            },
            events=tuple(events),
            changed_refs=tuple(changed_refs),
        )

    def _plan_release(self, command: CommandEnvelope) -> CommandPlan:
        resource_id = str(command.payload.get("resource_id", ""))
        reservation_id = str(command.payload.get("reservation_id", ""))
        if resource_id not in self.resources or not reservation_id:
            raise CommandRejected(
                "invalid_release", "valid resource and reservation required"
            )
        resource = self.resources[resource_id]
        principal = resource["allocation_principals"].get(reservation_id)
        if reservation_id in resource["queue"]:
            principal = resource["queue"][reservation_id]["principal_ref"]
        if (
            principal is not None
            and self._principal(command) not in {principal, resource["owner_ref"]}
            and not (not command.actor_ref and command.source == "system:capacity")
        ):
            raise CommandRejected(
                "capacity_forbidden",
                "only the request principal or resource owner may release it",
            )
        events = []
        changed_refs = [f"resource:{resource_id}"]
        hold_id = self._hold_id(resource_id, reservation_id)
        hold = self.ctx.get_system("resources").holds.get(hold_id)
        if hold and hold["status"] == "held":
            events.append(
                Event(
                    "ResourceHoldReleased",
                    {"hold_id": hold_id},
                    command.source,
                    CATEGORY_SYSTEM,
                )
            )
            typed_id = self._typed_resource_id(resource_id)
            changed_refs.append(f"resource-account:{typed_id}|{resource['owner_ref']}")
        events.append(
            Event(
                "CapacityReleased",
                {"resource_id": resource_id, "reservation_id": reservation_id},
                command.source,
                CATEGORY_SYSTEM,
            )
        )
        return CommandPlan(
            result={"released": reservation_id},
            events=tuple(events),
            changed_refs=tuple(changed_refs),
        )

    def _on_registered(self, event: Event) -> None:
        self.add_resource(
            event.payload["resource_id"],
            event.payload["owner_ref"],
            event.payload["kind"],
            int(event.payload.get("capacity", 1)),
            service_minutes=int(event.payload.get("service_minutes", 15)),
        )

    def _on_reserved(self, event: Event) -> None:
        resource = self.resources[event.payload["resource_id"]]
        if event.payload["owner_ref"] != resource["owner_ref"]:
            raise ValueError("capacity event routing differs from its resource owner")
        resource["queue"].pop(event.payload["reservation_id"], None)
        resource["allocation_principals"][event.payload["reservation_id"]] = (
            event.payload["principal_ref"]
        )
        resource["allocated"][event.payload["reservation_id"]] = int(
            event.payload.get("quantity", 1)
        )

    def _on_released(self, event: Event) -> None:
        resource = self.resources[event.payload["resource_id"]]
        resource["allocated"].pop(event.payload["reservation_id"], None)
        resource["allocation_principals"].pop(event.payload["reservation_id"], None)
        resource["queue"].pop(event.payload["reservation_id"], None)
        if resource["queue"]:
            self._schedule_capacity(event.payload["resource_id"])

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        resource_id = str(payload.get("resource_id", ""))
        resource = self.get(resource_id)
        if resource:
            resource.pop("allocation_principals")
            resource["available"] = self.available(resource_id)
            resource["estimated_wait_minutes"] = self.estimate_wait_minutes(resource_id)
        return {"resource": resource}

    @staticmethod
    def _principal(command):
        return command.actor_ref or command.source

    @staticmethod
    def _typed_resource_id(resource_id: str) -> str:
        return f"capacity:{resource_id}"

    @staticmethod
    def _hold_id(resource_id: str, reservation_id: str) -> str:
        return f"capacity:{resource_id}:{reservation_id}"

    def _check_invariants(self) -> None:
        for resource_id, resource in self.resources.items():
            if set(resource["allocation_principals"]) != set(resource["allocated"]):
                raise ValueError("capacity allocations require matching principals")
            allocated = sum(int(value) for value in resource["allocated"].values())
            ledger = self.ctx.get_system("resources")
            for rid, quantity in resource["allocated"].items():
                hold = ledger.holds.get(self._hold_id(resource_id, rid))
                if not hold or hold["status"] != "held" or hold["amount"] != quantity:
                    raise ValueError("capacity allocation lacks its resource hold")
            if allocated < 0 or allocated > int(resource["capacity"]):
                raise ValueError(f"capacity exceeded for {resource_id}")

    def snapshot(self) -> dict[str, Any]:
        return {"resources": self.resources}

    def restore(self, state: dict[str, Any]) -> None:
        self.resources = deepcopy(state["resources"])
        if any(
            not {"queue", "allocation_principals"} <= set(row)
            for row in self.resources.values()
        ):
            raise ValueError(
                "capacity snapshot requires explicit queue and principal state"
            )
