"""Owned physical stock, commitments, and independently removable sale blockers.

Quantity changes and sale eligibility are distinct. Effective availability is
zero while any blocker remains; market feedback consumes explicit transitions.
"""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from ..core.events import Event, SystemEvents, WorldEvents


class InventorySystem(BaseSystem):
    name = "inventory"

    def __init__(self, ctx):
        super().__init__(ctx)
        # inventory[entity_id] = {type, area, category, total, available, reserved{}}
        self.items: dict[str, dict[str, Any]] = {}
        self._resolved_disruptions: set[str] = set()

    def register(self) -> None:
        self.ctx.bus.subscribe(
            "StockDispatched",
            self._on_stock_dispatched,
            subscriber_name=self.name,
            priority=10,
        )
        self.ctx.bus.subscribe(
            "StockDispatchCancelled",
            self._on_domain_cancel,
            subscriber_name=self.name,
            priority=10,
        )
        self.ctx.bus.subscribe(
            "SupplyWorkOrderCreated",
            self._on_supply_work_order,
            subscriber_name=self.name,
            priority=10,
        )
        self.ctx.bus.subscribe(
            WorldEvents.SUPPLY_SHOCK,
            self._on_supply_shock,
            subscriber_name=self.name,
            priority=10,
        )
        self.ctx.bus.subscribe(
            WorldEvents.SUPPLY_RECOVERED,
            self._on_explicit_supply_recovered,
            subscriber_name=self.name,
            priority=10,
        )
        self.ctx.bus.subscribe(
            "RiskIncidentResolved",
            self._on_supply_recovered,
            subscriber_name=self.name,
            priority=10,
        )
        self.ctx.kernel.registry.register_query("inventory.item.read", self._query_item)
        self.ctx.bus.subscribe(
            "BackgroundInventoryConsumed",
            self._on_background_consume,
            subscriber_name=self.name,
            priority=10,
        )
        self.ctx.bus.subscribe(
            "InventoryRestocked",
            self._on_restock,
            subscriber_name=self.name,
            priority=10,
        )
        registry = self.ctx.kernel.registry
        registry.register_command(
            "inventory.background.consume", self._plan_background_consume
        )
        registry.register_command("inventory.restock", self._plan_restock)

    # ---- data gen / queries ----

    def define_item(
        self,
        entity_id: str,
        item_type: str,
        total: int,
        area: str = "",
        category: str = "",
        *,
        available: int | None = None,
        sku_ref: str = "",
        facility_ref: str = "",
        unit: str = "unit",
        attributes: dict[str, Any] | None = None,
        low_stock_threshold: int = 0,
        public_listing: bool = False,
    ) -> None:
        if type(public_listing) is not bool:
            raise ValueError("public_listing must be boolean")
        total = max(0, int(total))
        if (
            type(low_stock_threshold) is not int
            or not 0 <= low_stock_threshold <= total
        ):
            raise ValueError("low_stock_threshold must be an integer within [0, total]")
        available = total if available is None else max(0, min(total, int(available)))
        self.items[entity_id] = {
            "type": item_type,
            "area": area,
            "category": category,
            "public_listing": public_listing,
            "total": total,
            "available": available,
            "reserved": {},
            "blocked_by": {},
            "sku_ref": sku_ref,
            "facility_ref": facility_ref,
            "unit": unit,
            "attributes": dict(attributes or {}),
            "low_stock_threshold": low_stock_threshold,
        }

    def get_available(self, entity_id: str) -> int:
        item = self.items.get(entity_id)
        if not item or item.get("blocked_by"):
            return 0
        return int(item["available"])

    def is_available(self, entity_id: str, qty: int = 1) -> bool:
        return self.get_available(entity_id) >= qty

    def _query_item(self, payload, actor_ref, resource_ref, constraints):
        del actor_ref, resource_ref, constraints
        entity_id = str(payload.get("item_id", payload.get("entity_id", "")))
        item = self.items.get(entity_id)
        available_quantity = self.get_available(entity_id)
        result = {
            "item_id": entity_id,
            "available": available_quantity > 0,
            "available_quantity": available_quantity,
            "stock_quantity": int(item["available"]) if item else 0,
            "temporarily_unavailable": bool(item and item.get("blocked_by")),
        }
        if item:
            result.update(
                {
                    "total_quantity": int(item["total"]),
                    "sku_ref": item.get("sku_ref", ""),
                    "facility_ref": item.get("facility_ref", ""),
                    "area": item.get("area", ""),
                    "category": item.get("category", ""),
                    "unit": item.get("unit", "unit"),
                }
            )
        return result

    # ---- handlers ----

    def _plan_background_consume(self, command):
        from ..kernel import CommandPlan, CommandRejected

        entity_id = str(command.payload.get("entity_id", ""))
        quantity = int(command.payload.get("quantity", 0))
        item = self.items.get(entity_id)
        if item is None:
            raise CommandRejected(
                "inventory_item_not_found", "inventory item unavailable"
            )
        if quantity <= 0:
            raise CommandRejected(
                "invalid_inventory_quantity", "quantity must be positive"
            )
        consumed = min(quantity, self.get_available(entity_id))
        if consumed == 0:
            return CommandPlan(
                {"entity_id": entity_id, "requested": quantity, "consumed": 0},
                changed_refs=(),
            )
        return CommandPlan(
            {"entity_id": entity_id, "requested": quantity, "consumed": consumed},
            (
                Event(
                    "BackgroundInventoryConsumed",
                    {
                        "entity_id": entity_id,
                        "quantity": consumed,
                        "requested": quantity,
                        "process_id": str(command.payload.get("process_id", "")),
                    },
                    command.source,
                    "system",
                ),
            ),
            changed_refs=(f"inventory:{entity_id}",),
        )

    def _plan_restock(self, command):
        from ..kernel import CommandPlan, CommandRejected

        entity_id = str(command.payload.get("entity_id", ""))
        quantity = int(command.payload.get("quantity", 0))
        if entity_id not in self.items:
            raise CommandRejected(
                "inventory_item_not_found", "inventory item unavailable"
            )
        if quantity <= 0:
            raise CommandRejected(
                "invalid_inventory_quantity", "quantity must be positive"
            )
        return CommandPlan(
            {"entity_id": entity_id, "quantity": quantity},
            (
                Event(
                    "InventoryRestocked",
                    {
                        "entity_id": entity_id,
                        "quantity": quantity,
                        "process_id": str(command.payload.get("process_id", "")),
                    },
                    command.source,
                    "system",
                ),
            ),
            changed_refs=(f"inventory:{entity_id}",),
        )

    def _on_background_consume(self, event: Event) -> None:
        entity_id = str(event.payload["entity_id"])
        item = self.items[entity_id]
        before = self.get_available(entity_id)
        item["available"] = max(
            0, int(item["available"]) - int(event.payload["quantity"])
        )
        self._notify_stock_transition(entity_id, before)

    def _on_restock(self, event: Event) -> None:
        entity_id = str(event.payload["entity_id"])
        item = self.items[entity_id]
        before = self.get_available(entity_id)
        item["available"] = min(
            int(item["total"]), int(item["available"]) + int(event.payload["quantity"])
        )
        self._notify_stock_transition(entity_id, before)

    def _on_stock_dispatched(self, event: Event) -> None:
        from collections import Counter

        required = Counter()
        for row in event.payload["items"]:
            required[row["inventory_ref"]] += row["quantity"]
        if any(
            self.get_available(ref) < quantity for ref, quantity in required.items()
        ):
            raise ValueError("Committed dispatch exceeds physical stock")
        for ref, quantity in required.items():
            item = self.items[ref]
            before = self.get_available(ref)
            item["available"] -= quantity
            item["reserved"][event.payload["order_id"]] = quantity
            self._notify_stock_transition(ref, before)

    def _on_supply_work_order(self, event: Event) -> None:
        work_order_id = event.payload.get("work_order_id")
        for row in event.payload.get("materials", []):
            inventory_ref = row.get("inventory_ref")
            quantity = int(row.get("quantity", 1))
            item = self.items.get(inventory_ref)
            before = self.get_available(inventory_ref)
            if item is None or quantity <= 0 or before < quantity:
                raise ValueError("committed work order exceeds its material stock")
            item["available"] -= quantity
            item["reserved"][work_order_id] = (
                item["reserved"].get(work_order_id, 0) + quantity
            )
            self._notify_stock_transition(inventory_ref, before)

    def _on_domain_cancel(self, event: Event) -> None:
        order_id = event.payload.get("order_id")
        for entity_id, item in self.items.items():
            before = self.get_available(entity_id)
            quantity = int(item["reserved"].pop(order_id, 0))
            if not quantity:
                continue
            item["available"] = min(item["total"], item["available"] + quantity)
            self._notify_stock_transition(entity_id, before)

    def _on_supply_shock(self, event: Event) -> None:
        """Temporarily block procurement without destroying physical stock."""
        area = str(event.payload.get("area", ""))
        category = str(event.payload["category"])
        incident_id = f"supply_disruption:{event.payload['disruption_ref']}"
        if incident_id in self._resolved_disruptions:
            return  # A redelivery cannot reopen a completed disruption.
        reason = str(event.payload.get("reason", "供应暂时中断"))
        for entity_id, item in self.items.items():
            if item["category"] != category:
                continue
            if area and item["area"] and item["area"] != area:
                continue
            before = self.get_available(entity_id)
            item["blocked_by"][incident_id] = reason
            self._notify_stock_transition(entity_id, before, reason=reason)

    def _on_explicit_supply_recovered(self, event: Event) -> None:
        # The stable root identifies its applied footprint. Revised display
        # metadata cannot erase other roots or leave part of this root behind.
        self._release_supply_blocker(
            f"supply_disruption:{event.payload['disruption_ref']}"
        )

    def _on_supply_recovered(self, event: Event) -> None:
        incident_id = str(event.payload["incident_id"])
        if incident_id.startswith("supply_disruption:"):
            self._release_supply_blocker(incident_id)

    def _release_supply_blocker(self, incident_id: str) -> None:
        for entity_id, item in self.items.items():
            if incident_id not in item["blocked_by"]:
                continue
            before = self.get_available(entity_id)
            del item["blocked_by"][incident_id]
            self._resolved_disruptions.add(incident_id)
            self._notify_stock_transition(entity_id, before)

    def _notify_stock_transition(
        self, entity_id: str, before: int, *, reason: str = ""
    ) -> None:
        item = self.items[entity_id]
        available = self.get_available(entity_id)
        if available == before:
            return
        if item["public_listing"] and (available > 0) != (before > 0):
            self._publish(
                Event(
                    "InventoryAvailabilityPublished",
                    dict(
                        entity_id=entity_id, area=item["area"], available=available > 0
                    ),
                    "system:inventory",
                    "system",
                )
            )
        threshold = item["low_stock_threshold"]
        payload = {
            "entity_id": entity_id,
            "area": item["area"],
            "category": item["category"],
            "available": available,
            "threshold": threshold,
        }
        if available == 0:
            event_type = SystemEvents.OUT_OF_STOCK
            payload.update(temporary=bool(item["blocked_by"]), reason=reason)
        elif before == 0 or before <= threshold < available:
            # Positive stock can still be below the scarcity threshold. The
            # quantity and threshold let consumers distinguish these outcomes.
            event_type = SystemEvents.STOCK_RESTORED
        elif available <= threshold:
            event_type = SystemEvents.STOCK_LOW
        else:
            return
        self._publish(Event(event_type, payload, f"system:{self.name}", "system"))

    # ---- snapshot ----

    def snapshot(self) -> dict[str, Any]:
        return {
            "items": self.items,
            "resolved_disruptions": sorted(self._resolved_disruptions),
        }

    def restore(self, state: dict[str, Any]) -> None:
        self.items = deepcopy(state.get("items", {}))
        self._resolved_disruptions = set(state["resolved_disruptions"])
        for item in self.items.values():
            item.setdefault("blocked_by", {})
