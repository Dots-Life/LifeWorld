"""Procurement, production, quality, shipment, disruption, and rework."""

from __future__ import annotations
from copy import deepcopy
from ..core.base_system import BaseSystem
from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    reference_field,
    scalar_field,
    BusinessStateEffect,
    command_trigger,
)
from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest

_STAGES = ("procurement", "production", "quality_check", "shipment", "delivered")


class SupplyChainSystem(BaseSystem):
    name = "supply_chain"
    business_records = (
        BusinessRecordContract(
            "supply_chain.work_order",
            "work_order_id",
            (
                reference_field(
                    "organization_ref", "organizations.organization", optional=True
                ),
                scalar_field("status", "scalar.state"),
                scalar_field("work_order_id", "scalar.identifier"),
            ),
            BusinessLifecycle(
                "status",
                (
                    "delivered",
                    "procurement",
                    "production",
                    "quality_check",
                    "shipment",
                ),
                ("procurement",),
                ("delivered",),
                (
                    BusinessStateEffect(
                        command_trigger("supply.work_order.create"),
                        "",
                        "procurement",
                        False,
                    ),
                    BusinessStateEffect(
                        command_trigger("supply.work_order.advance"),
                        "procurement",
                        "production",
                        False,
                    ),
                    BusinessStateEffect(
                        command_trigger("supply.work_order.advance"),
                        "production",
                        "quality_check",
                        False,
                    ),
                    BusinessStateEffect(
                        command_trigger("supply.work_order.advance"),
                        "quality_check",
                        "production",
                        False,
                    ),
                    BusinessStateEffect(
                        command_trigger("supply.work_order.advance"),
                        "quality_check",
                        "shipment",
                        False,
                    ),
                    BusinessStateEffect(
                        command_trigger("supply.work_order.advance"),
                        "shipment",
                        "delivered",
                        False,
                    ),
                ),
            ),
            (
                BusinessProjection(
                    "supply.work_order.list",
                    "work_orders[]",
                    ("organization_ref", "status", "work_order_id"),
                ),
            ),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.work_orders = {}

    def register(self):
        for t, h in (
            ("SupplyWorkOrderCreated", self._on_created),
            ("SupplyWorkStageChanged", self._on_stage),
            ("SupplyWorkDelayed", self._on_delayed),
        ):
            self.ctx.bus.subscribe(t, h, subscriber_name=self.name, priority=16)
        r = self.ctx.kernel.registry
        r.register_command("supply.work_order.create", self._plan_create)
        r.register_command("supply.work_order.advance", self._plan_advance)
        r.register_query("supply.work_order.read", self._query_read)
        r.register_query("supply.work_order.list", self._query_list)

    def _schedule(self, order_id, stage, delay, attempt):
        return ScheduleRequest(
            self.ctx.clock.seconds() + max(1, int(delay)),
            CommandEnvelope(
                "supply.work_order.advance",
                {
                    "work_order_id": order_id,
                    "expected_stage": stage,
                    "attempt": attempt,
                },
                source="system:supply_chain",
                aggregate_ref=f"supply-work:{order_id}",
            ),
            self.name,
            50,
            f"supply:{order_id}:{stage}:{attempt}",
        )

    def _plan_create(self, command):
        p = command.payload
        items = list(p.get("materials") or [])
        if not items:
            raise CommandRejected("invalid_work_order", "materials are required")
        inventory = self.ctx.get_system("inventory")
        quantities = {}
        for row in items:
            if not isinstance(row, dict):
                raise CommandRejected(
                    "invalid_work_order", "material rows must be objects"
                )
            ref, quantity = row.get("inventory_ref"), row.get("quantity", 1)
            if (
                not isinstance(ref, str)
                or not ref
                or type(quantity) is not int
                or quantity <= 0
            ):
                raise CommandRejected(
                    "invalid_work_order",
                    "materials require a reference and positive integer quantity",
                )
            quantities[ref] = quantities.get(ref, 0) + quantity
        for ref, quantity in quantities.items():
            if not inventory.is_available(ref, quantity):
                raise CommandRejected(
                    "material_unavailable", f"material unavailable: {ref}"
                )
        wid = str(p.get("work_order_id") or f"supply-{command.command_id[:12]}")
        if wid in self.work_orders:
            raise CommandRejected(
                "work_order_exists", "work order identity cannot be reused"
            )
        dur = dict(p.get("stage_seconds") or {})
        value = {
            "work_order_id": wid,
            "owner_ref": command.actor_ref,
            "organization_ref": str(p.get("organization_ref", "")),
            "product_name": str(p.get("product_name", "")),
            "materials": items,
            "destination_place_id": str(p.get("destination_place_id", "")),
            "stage_seconds": {
                stage: int(
                    dur.get(stage, self.model_parameters["stage_seconds"][stage])
                )
                for stage in _STAGES[:-1]
            },
            "quality_pass_rate": float(
                p.get("quality_pass_rate", self.model_parameters["quality_pass_rate"])
            ),
        }
        return CommandPlan(
            {"work_order_id": wid, "status": "procurement"},
            (Event("SupplyWorkOrderCreated", value, command.source, CATEGORY_SYSTEM),),
            (
                self._schedule(
                    wid, "procurement", value["stage_seconds"]["procurement"], 1
                ),
            ),
            changed_refs=(f"supply-work:{wid}",),
        )

    def _plan_advance(self, command):
        p = command.payload
        wid = str(p.get("work_order_id", ""))
        order = self.work_orders.get(wid)
        expected = str(p.get("expected_stage", ""))
        if not order or order["status"] != expected:
            raise CommandRejected(
                "work_order_state_changed", "work order stage changed"
            )
        risk_system = self.ctx.get_system("risk")
        risk_areas = [order.get("destination_place_id", "")]
        organization = (
            self.ctx.get_system("organizations").get(order.get("organization_ref", ""))
            or {}
        )
        if organization.get("place_id"):
            risk_areas.append(organization["place_id"])
        risks = []
        seen = set()
        for area in risk_areas:
            for incident in risk_system.active("supply_chain", area):
                if incident["incident_id"] not in seen:
                    risks.append(incident)
                    seen.add(incident["incident_id"])
        attempt = int(p.get("attempt", 1))
        if risks:
            return CommandPlan(
                {"work_order_id": wid, "status": "delayed"},
                (
                    Event(
                        "SupplyWorkDelayed",
                        {
                            "work_order_id": wid,
                            "stage": expected,
                            "reason": risks[0]["kind"],
                        },
                        command.source,
                        CATEGORY_SYSTEM,
                    ),
                ),
                (
                    self._schedule(
                        wid, expected, self.model_parameters["retry_sec"], attempt + 1
                    ),
                ),
                changed_refs=(f"supply-work:{wid}",),
            )
        index = _STAGES.index(expected)
        next_stage = _STAGES[index + 1]
        if expected == "quality_check":
            stream = self.ctx.rng.stream(f"supply-quality:{wid}")
            effective_pass_rate = min(
                self.model_parameters["maximum_quality_pass_rate"],
                order["quality_pass_rate"]
                + order["rework_count"] * self.model_parameters["rework_gain"],
            )
            if stream.random() > effective_pass_rate:
                next_stage = "production"
                event = Event(
                    "SupplyQualityFailed",
                    {"work_order_id": wid, "rework_count": order["rework_count"] + 1},
                    command.source,
                    CATEGORY_SYSTEM,
                )
                delay = order["stage_seconds"]["production"]
                return CommandPlan(
                    {"work_order_id": wid, "status": "rework"},
                    (
                        event,
                        Event(
                            "SupplyWorkStageChanged",
                            {
                                "work_order_id": wid,
                                "status": next_stage,
                                "rework": True,
                            },
                            command.source,
                            CATEGORY_SYSTEM,
                        ),
                    ),
                    (self._schedule(wid, next_stage, delay, attempt + 1),),
                    changed_refs=(f"supply-work:{wid}",),
                )
        events = [
            Event(
                "SupplyWorkStageChanged",
                {"work_order_id": wid, "status": next_stage},
                command.source,
                CATEGORY_SYSTEM,
            )
        ]
        schedules = (
            ()
            if next_stage == "delivered"
            else (
                self._schedule(wid, next_stage, order["stage_seconds"][next_stage], 1),
            )
        )
        return CommandPlan(
            {"work_order_id": wid, "status": next_stage},
            tuple(events),
            schedules,
            changed_refs=(f"supply-work:{wid}",),
        )

    def _on_created(self, event):
        self.work_orders[event.payload["work_order_id"]] = {
            **deepcopy(event.payload),
            "status": "procurement",
            "history": [{"status": "procurement", "at": self.ctx.clock.iso()}],
            "rework_count": 0,
            "delay_count": 0,
        }

    def _on_stage(self, event):
        order = self.work_orders[event.payload["work_order_id"]]
        order["status"] = event.payload["status"]
        order["rework_count"] += int(bool(event.payload.get("rework")))
        order["history"].append({"status": order["status"], "at": self.ctx.clock.iso()})

    def _on_delayed(self, event):
        order = self.work_orders[event.payload["work_order_id"]]
        order["delay_count"] += 1
        order["history"].append(
            {
                "status": "delayed",
                "reason": event.payload["reason"],
                "at": self.ctx.clock.iso(),
            }
        )

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        o = self.work_orders.get(str(payload.get("work_order_id", "")))
        return {
            "work_order": deepcopy(o) if o and o["owner_ref"] == actor_ref else None
        }

    def _query_list(self, payload, actor_ref, resource_ref, constraints):
        del payload, resource_ref, constraints
        return {
            "work_orders": [
                deepcopy(o)
                for o in self.work_orders.values()
                if o["owner_ref"] == actor_ref
            ]
        }

    def snapshot(self):
        return {"work_orders": self.work_orders}

    def restore(self, state):
        self.work_orders = deepcopy(state.get("work_orders", {}))
