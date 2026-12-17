"""Order fulfillment, merchant preparation, courier dispatch, and movement."""

from __future__ import annotations
from copy import deepcopy
from typing import Any
from ..core.base_system import BaseSystem
from ..simulation.regional_resources import RegionalResourceOwner
from ..core.business_truth import (
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    scalar_field,
    BusinessStateEffect,
    event_trigger,
)
from ..core.events import CATEGORY_SYSTEM, Event, SystemEvents
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected, ScheduleRequest
from .stock_dispatch import StockDispatchMixin


class FulfillmentSystem(StockDispatchMixin, RegionalResourceOwner, BaseSystem):
    regional_driver_event_types = (SystemEvents.REGIONAL_LOGISTICS_THROUGHPUT_CHANGED,)
    name = "fulfillment"
    business_records = (
        BusinessRecordContract(
            "fulfillment.delivery",
            "order_id",
            (
                scalar_field("order_id", "scalar.identifier"),
                scalar_field("status", "scalar.state"),
                scalar_field("user", "scalar.identifier"),
            ),
            BusinessLifecycle(
                "status",
                (
                    "awaiting_courier",
                    "awaiting_merchant",
                    "cancelled",
                    "courier_to_merchant",
                    "delivered",
                    "in_transit",
                    "preparing",
                    "queued",
                ),
                ("awaiting_merchant",),
                ("cancelled", "delivered"),
                tuple(
                    sorted(
                        (
                            BusinessStateEffect(
                                event_trigger("StockDispatched"),
                                "",
                                "awaiting_merchant",
                                False,
                            ),
                            *(
                                BusinessStateEffect(
                                    event_trigger("StockDispatchCancelled"),
                                    state,
                                    "cancelled",
                                    False,
                                )
                                for state in (
                                    "awaiting_merchant",
                                    "queued",
                                    "preparing",
                                    "awaiting_courier",
                                    "courier_to_merchant",
                                )
                            ),
                            BusinessStateEffect(
                                event_trigger("CourierAssigned"),
                                "awaiting_courier",
                                "courier_to_merchant",
                                False,
                            ),
                            BusinessStateEffect(
                                event_trigger("MerchantAccepted"),
                                "awaiting_merchant",
                                "preparing",
                                False,
                            ),
                            BusinessStateEffect(
                                event_trigger("CapacityRequested"),
                                "awaiting_merchant",
                                "queued",
                                False,
                            ),
                            BusinessStateEffect(
                                event_trigger("OrderPickedUp"),
                                "courier_to_merchant",
                                "in_transit",
                                False,
                            ),
                            BusinessStateEffect(
                                event_trigger("OrderDelivered"),
                                "in_transit",
                                "delivered",
                                False,
                            ),
                            BusinessStateEffect(
                                event_trigger("PreparationCompleted"),
                                "preparing",
                                "awaiting_courier",
                                False,
                            ),
                            BusinessStateEffect(
                                event_trigger("MerchantAccepted"),
                                "queued",
                                "preparing",
                                False,
                            ),
                        ),
                        key=lambda effect: (
                            effect.source_state,
                            effect.target_state,
                            effect.trigger.kind,
                            effect.trigger.ref,
                        ),
                    )
                ),
            ),
            (
                BusinessProjection(
                    "fulfillment.list", "fulfillments[]", ("order_id", "status", "user")
                ),
            ),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.fulfillments: dict[str, dict[str, Any]] = {}

    def register(self) -> None:
        self.register_stock_dispatch()
        subscriptions = (
            ("CapacityRequested", self._on_capacity_requested),
            ("CapacityReserved", self._on_capacity_reserved),
            ("MerchantAccepted", self._on_merchant_accepted),
            ("PreparationCompleted", self._on_prepared),
            ("CourierAssigned", self._on_courier_assigned),
            ("OrderPickedUp", self._on_picked_up),
            ("CourierMoved", self._on_courier_moved),
            ("OrderDelivered", self._on_delivered),
            (SystemEvents.TRAFFIC_CHANGED, self._on_traffic_changed),
        )
        for event_type, handler in subscriptions:
            self.ctx.bus.subscribe(
                event_type, handler, subscriber_name=self.name, priority=20
            )
        registry = self.ctx.kernel.registry
        registry.register_command("fulfillment.merchant.accept", self._plan_accept)
        registry.register_command(
            "fulfillment.preparation.complete", self._plan_preparation_complete
        )
        registry.register_query("fulfillment.read", self._query_read)
        registry.register_query("fulfillment.list", self._query_list)

    def get(self, order_id: str) -> dict[str, Any] | None:
        value = self.fulfillments.get(order_id)
        return deepcopy(value) if value else None

    def _start_delivery(self, order):
        fulfillment_mode = str(order.get("fulfillment_mode", ""))
        if fulfillment_mode not in {"kernel-v2-local", "kernel-v2-network"}:
            return
        preferred_vehicle_mode = (
            "van" if fulfillment_mode == "kernel-v2-network" else "ebike"
        )
        order_id = order["order_id"]
        capacity = self.ctx.get_system("capacity")
        organization = (
            self.ctx.get_system("organizations").get(order["merchant_ref"]) or {}
        )
        attributes = organization.get("attributes", {})
        resource_id = str(
            attributes.get("fulfillment_resource", f"kitchen:{order['merchant_ref']}")
        )
        resource = capacity.get(resource_id)
        queue_wait = capacity.estimate_wait_minutes(resource_id)
        item_units = sum((int(row.get("quantity", 1)) for row in order["items"]))
        prep_minutes = int(attributes.get("base_prep_minutes", 8)) + item_units * int(
            attributes.get("per_item_prep_minutes", 3)
        )
        if fulfillment_mode == "kernel-v2-network":
            prep_minutes += 30
        base_prep_minutes = prep_minutes
        throughput = self.regional_value(
            order["merchant_place_id"], "logistics_throughput"
        )
        if throughput is not None:
            prep_minutes = round(prep_minutes / max(0.05, throughput), 2)
        route = self.ctx.get_system("mobility").estimate_route(
            order["merchant_place_id"],
            order["destination_place_id"],
            mode=preferred_vehicle_mode,
        )
        eta_min = round(2 + queue_wait + prep_minutes + 4 + route["duration_min"], 1)
        self.fulfillments[order_id] = {
            "fulfillment_id": f"ful:{order_id}",
            "order_id": order_id,
            "business_ref": order.get("business_ref", order_id),
            "user": order["user"],
            "merchant_ref": order["merchant_ref"],
            "merchant_place_id": order["merchant_place_id"],
            "destination_place_id": order["destination_place_id"],
            "fulfillment_mode": fulfillment_mode,
            "preferred_vehicle_mode": preferred_vehicle_mode,
            "status": "awaiting_merchant",
            "capacity_resource_id": resource_id if resource else "",
            "prep_minutes": prep_minutes,
            "base_prep_minutes": base_prep_minutes,
            "courier_id": "",
            "vehicle_mode": "",
            "current_place_id": order["merchant_place_id"],
            "eta_min": eta_min,
            "eta_range_min": [round(eta_min * 0.88, 1), round(eta_min * 1.22 + 2, 1)],
            "forecast_updated_at": self.ctx.clock.iso(),
            "history": [],
        }
        self._set_status(order_id, "awaiting_merchant")
        self._publish(
            Event(
                SystemEvents.DELIVERY_CREATED,
                {
                    "order_id": order_id,
                    "eta_min": eta_min,
                    "area": order["destination_place_id"],
                    "user": order["user"],
                },
                source=f"system:{self.name}",
                category=CATEGORY_SYSTEM,
            )
        )
        self._schedule(
            due_sec=self.ctx.clock.seconds() + 120,
            kind="fulfillment.merchant.accept",
            payload={"order_id": order_id},
            dedupe_key=f"merchant-accept:{order_id}",
        )

    def _plan_accept(self, command: CommandEnvelope) -> CommandPlan:
        order_id = str(command.payload.get("order_id", ""))
        fulfillment = self.fulfillments.get(order_id)
        if not fulfillment or fulfillment["status"] not in {
            "awaiting_merchant",
            "queued",
        }:
            raise CommandRejected("fulfillment_unavailable", "order cannot be accepted")
        capacity = self.ctx.get_system("capacity")
        resource_id = fulfillment["capacity_resource_id"]
        if resource_id and (not capacity.allocation(resource_id, f"order:{order_id}")):
            return capacity.request_plan(command, resource_id, f"order:{order_id}")
        throughput = self.regional_value(
            fulfillment["merchant_place_id"], "logistics_throughput"
        )
        prep_minutes = fulfillment["base_prep_minutes"] / max(
            0.05, throughput if throughput is not None else 1.0
        )
        due_sec = self.ctx.clock.seconds() + int(prep_minutes * 60)
        return CommandPlan(
            result={"order_id": order_id, "status": "preparing"},
            events=(
                Event(
                    "MerchantAccepted",
                    {"order_id": order_id, "prep_minutes": prep_minutes},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
                Event(
                    "OrderStatusChanged",
                    {"order_id": order_id, "status": "preparing"},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            schedules=(
                ScheduleRequest(
                    due_sec=due_sec,
                    command=CommandEnvelope(
                        "fulfillment.preparation.complete",
                        {"order_id": order_id},
                        source="system:fulfillment",
                        aggregate_ref=f"fulfillment:{order_id}",
                    ),
                    owner_system=self.name,
                    priority=30,
                    dedupe_key=f"preparation:{order_id}",
                ),
            ),
            changed_refs=(f"fulfillment:{order_id}", f"order:{order_id}"),
        )

    def _plan_preparation_complete(self, command: CommandEnvelope) -> CommandPlan:
        order_id = str(command.payload.get("order_id", ""))
        fulfillment = self.fulfillments.get(order_id)
        if not fulfillment or fulfillment["status"] != "preparing":
            raise CommandRejected("fulfillment_unavailable", "order is not preparing")
        events = [
            Event(
                "PreparationCompleted",
                {"order_id": order_id},
                command.source,
                CATEGORY_SYSTEM,
            ),
            Event(
                "DeliveryReadyForDispatch",
                {
                    "order_id": order_id,
                    "merchant_place_id": fulfillment["merchant_place_id"],
                    "destination_place_id": fulfillment["destination_place_id"],
                    "user": fulfillment["user"],
                    "preferred_vehicle_mode": fulfillment["preferred_vehicle_mode"],
                },
                command.source,
                CATEGORY_SYSTEM,
            ),
            Event(
                "OrderStatusChanged",
                {"order_id": order_id, "status": "awaiting_courier"},
                command.source,
                CATEGORY_SYSTEM,
            ),
        ]
        resource_id = fulfillment["capacity_resource_id"]
        if resource_id:
            events.append(
                self.ctx.get_system("capacity").release_request(
                    resource_id, f"order:{order_id}", command.source
                )
            )
        return CommandPlan(
            result={"order_id": order_id, "status": "awaiting_courier"},
            events=tuple(events),
            changed_refs=(f"fulfillment:{order_id}", f"order:{order_id}"),
        )

    def _on_capacity_requested(self, event):
        request = event.payload["reservation_id"]
        if request.startswith("order:") and request[6:] in self.fulfillments:
            self._set_status(request[6:], "queued")

    def _on_capacity_reserved(self, event):
        request = event.payload["reservation_id"]
        row = (
            self.fulfillments.get(request[6:]) if request.startswith("order:") else None
        )
        if not row:
            return
        if row["capacity_resource_id"] != event.payload["resource_id"]:
            raise ValueError("fulfillment capacity grant references another resource")
        if row["status"] == "cancelled":
            self._publish(
                self.ctx.get_system("capacity").release_request(
                    row["capacity_resource_id"], request, "system:fulfillment"
                )
            )
            return
        if row["status"] == "queued":
            self._schedule(
                self.ctx.clock.seconds(),
                "fulfillment.merchant.accept",
                {"order_id": row["order_id"]},
                f"merchant-granted:{row['order_id']}",
            )

    def _on_merchant_accepted(self, event: Event) -> None:
        self.fulfillments[event.payload["order_id"]]["prep_minutes"] = event.payload[
            "prep_minutes"
        ]
        self._set_status(event.payload["order_id"], "preparing")

    def _on_prepared(self, event: Event) -> None:
        self._set_status(event.payload["order_id"], "awaiting_courier")

    def _on_courier_assigned(self, event: Event) -> None:
        fulfillment = self.fulfillments.get(event.payload["order_id"])
        if not fulfillment:
            return
        fulfillment["courier_id"] = event.payload["courier_id"]
        fulfillment["vehicle_mode"] = event.payload["vehicle_mode"]
        fulfillment["eta_min"] = float(event.payload["eta_min"])
        fulfillment["eta_range_min"] = list(event.payload["eta_range_min"])
        fulfillment["forecast_updated_at"] = self.ctx.clock.iso()
        self._set_status(event.payload["order_id"], "courier_to_merchant")

    def _on_picked_up(self, event: Event) -> None:
        self._set_status(event.payload["order_id"], "in_transit")

    def _on_courier_moved(self, event: Event) -> None:
        fulfillment = self.fulfillments.get(event.payload["order_id"])
        if fulfillment:
            fulfillment["current_place_id"] = event.payload["place_id"]
            fulfillment["history"].append(
                {
                    "status": "courier_moved",
                    "place_id": event.payload["place_id"],
                    "at": self.ctx.clock.iso(),
                }
            )

    def _on_delivered(self, event: Event) -> None:
        fulfillment = self.fulfillments.get(event.payload["order_id"])
        if fulfillment:
            fulfillment["current_place_id"] = fulfillment["destination_place_id"]
            fulfillment["eta_min"] = 0
            fulfillment["eta_range_min"] = [0, 0]
        self._set_status(event.payload["order_id"], "delivered")

    def _on_cancelled(self, event: Event) -> None:
        if event.payload.get("order_id") in self.fulfillments:
            row = self.fulfillments[event.payload["order_id"]]
            self._set_status(event.payload["order_id"], "cancelled")
            if row["capacity_resource_id"]:
                self._publish(
                    self.ctx.get_system("capacity").release_request(
                        row["capacity_resource_id"],
                        f"order:{row['order_id']}",
                        "system:fulfillment",
                    )
                )

    def _on_traffic_changed(self, event: Event) -> None:
        area = str(event.payload.get("area", ""))
        mobility = self.ctx.get_system("mobility")
        for order_id, fulfillment in self.fulfillments.items():
            if fulfillment["status"] in {"delivered", "cancelled"}:
                continue
            if area not in {
                fulfillment["merchant_place_id"],
                fulfillment["destination_place_id"],
                fulfillment["current_place_id"],
            }:
                continue
            origin = fulfillment["current_place_id"]
            mode = fulfillment["vehicle_mode"] or "ebike"
            route = mobility.estimate_route(
                origin, fulfillment["destination_place_id"], mode=mode
            )
            remaining_prep = (
                fulfillment["prep_minutes"]
                if fulfillment["status"] in {"awaiting_merchant", "queued", "preparing"}
                else 0
            )
            revised = round(route["duration_min"] + remaining_prep + 4, 1)
            previous = float(fulfillment["eta_min"])
            fulfillment["eta_min"] = revised
            fulfillment["eta_range_min"] = route["eta_range_min"]
            fulfillment["forecast_updated_at"] = self.ctx.clock.iso()
            self._publish(
                Event(
                    "ETARevised",
                    {
                        "order_id": order_id,
                        "old_eta": previous,
                        "new_eta": revised,
                        "cause": event.payload.get("cause"),
                    },
                    source=f"system:{self.name}",
                    category=CATEGORY_SYSTEM,
                )
            )
            if revised > previous:
                self._publish(
                    Event(
                        SystemEvents.DELIVERY_DELAYED,
                        {
                            "order_id": order_id,
                            "old_eta": previous,
                            "new_eta": revised,
                            "area": area,
                            "user": fulfillment["user"],
                            "cause": event.payload.get("cause"),
                        },
                        source=f"system:{self.name}",
                        category=CATEGORY_SYSTEM,
                    )
                )

    def _set_status(self, order_id: str, status: str) -> None:
        fulfillment = self.fulfillments.get(order_id)
        if not fulfillment:
            return
        fulfillment["status"] = status
        fulfillment["history"].append(
            {
                "status": status,
                "at_sec": self.ctx.clock.seconds(),
                "at": self.ctx.clock.iso(),
            }
        )
        self._publish(
            Event(
                "FulfillmentStatusChanged",
                dict(
                    order_id=order_id,
                    business_ref=fulfillment["business_ref"],
                    user=fulfillment["user"],
                    merchant_ref=fulfillment["merchant_ref"],
                    status=status,
                    at_sec=self.ctx.clock.seconds(),
                ),
                source="system:fulfillment",
                category=CATEGORY_SYSTEM,
            )
        )

    def _schedule(
        self, due_sec: int, kind: str, payload: dict[str, Any], dedupe_key: str
    ) -> None:
        self.ctx.kernel.scheduler.schedule(
            ScheduleRequest(
                due_sec=due_sec,
                command=CommandEnvelope(
                    kind,
                    payload,
                    source="system:fulfillment",
                    aggregate_ref=f"fulfillment:{payload.get('order_id', '')}",
                ),
                owner_system=self.name,
                priority=30,
                dedupe_key=dedupe_key,
            )
        )

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        fulfillment = self.get(str(payload.get("order_id", "")))
        if fulfillment and actor_ref not in {
            fulfillment["user"],
            fulfillment["merchant_ref"],
        }:
            fulfillment = None
        return {"fulfillment": fulfillment}

    def _query_list(self, payload, actor_ref, resource_ref, constraints):
        del payload, resource_ref, constraints
        return {
            "fulfillments": [
                deepcopy(value)
                for value in self.fulfillments.values()
                if actor_ref in {value["user"], value["merchant_ref"]}
            ]
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "fulfillments": self.fulfillments,
            "regional_inputs": self.regional_snapshot(),
        }

    def restore(self, state: dict[str, Any]) -> None:
        self.regional_restore(state)
        self.fulfillments = deepcopy(state.get("fulfillments", {}))


class DispatchSystem(BaseSystem):
    name = "dispatch"

    def __init__(self, ctx):
        super().__init__(ctx)
        self.couriers: dict[str, dict[str, Any]] = {}
        self.trips: dict[str, dict[str, Any]] = {}

    def register(self) -> None:
        self.ctx.bus.subscribe(
            "StockDispatchCancelled",
            self._on_cancelled,
            subscriber_name=self.name,
            priority=30,
        )
        self.ctx.bus.subscribe(
            "DeliveryReadyForDispatch",
            self._on_ready,
            subscriber_name=self.name,
            priority=30,
        )
        self.ctx.bus.subscribe(
            "CourierAssigned", self._on_assigned, subscriber_name=self.name, priority=30
        )
        self.ctx.bus.subscribe(
            "OrderPickedUp", self._on_picked_up, subscriber_name=self.name, priority=30
        )
        self.ctx.bus.subscribe(
            "CourierMoved", self._on_moved, subscriber_name=self.name, priority=30
        )
        self.ctx.bus.subscribe(
            "OrderDelivered", self._on_delivered, subscriber_name=self.name, priority=30
        )
        registry = self.ctx.kernel.registry
        registry.register_command("dispatch.retry", self._plan_retry)
        registry.register_command("dispatch.pickup", self._plan_pickup)
        registry.register_command("dispatch.progress", self._plan_progress)
        registry.register_query("dispatch.couriers.read", self._query_couriers)

    def add_courier(
        self,
        courier_id: str,
        name: str,
        place_id: str,
        *,
        vehicle_mode: str = "ebike",
        shift_start_hour: int = 7,
        shift_end_hour: int = 23,
    ) -> None:
        self.couriers[courier_id] = {
            "courier_id": courier_id,
            "name": name,
            "place_id": place_id,
            "vehicle_mode": vehicle_mode,
            "shift_start_hour": shift_start_hour,
            "shift_end_hour": shift_end_hour,
            "available": True,
            "active_order_id": "",
        }

    def _on_ready(self, event: Event) -> None:
        delivery = self.ctx.get_system("fulfillment").get(event.payload["order_id"])
        if not delivery or delivery["status"] != "awaiting_courier":
            return
        if not self._assign(event.payload):
            self.ctx.kernel.scheduler.schedule(
                ScheduleRequest(
                    due_sec=self.ctx.clock.seconds() + 300,
                    command=CommandEnvelope(
                        "dispatch.retry",
                        dict(event.payload),
                        source="system:dispatch",
                        aggregate_ref=f"dispatch:{event.payload['order_id']}",
                    ),
                    owner_system=self.name,
                    priority=35,
                    dedupe_key=f"dispatch-retry:{event.payload['order_id']}",
                )
            )

    def _assign(self, payload: dict[str, Any]) -> bool:
        mobility = self.ctx.get_system("mobility")
        candidates = []
        moment = self.ctx.clock.now()
        current_hour = moment.hour + moment.minute / 60
        preferred_mode = str(payload.get("preferred_vehicle_mode", ""))
        for courier in self.couriers.values():
            if not courier["available"]:
                continue
            if (
                not courier["shift_start_hour"]
                <= current_hour
                < courier["shift_end_hour"]
            ):
                continue
            if preferred_mode and courier["vehicle_mode"] != preferred_mode:
                continue
            route = mobility.estimate_route(
                courier["place_id"],
                payload["merchant_place_id"],
                mode=courier["vehicle_mode"],
            )
            candidates.append((route["duration_min"], courier["courier_id"], route))
        if not candidates:
            return False
        _duration, courier_id, pickup_route = min(candidates)
        courier = self.couriers[courier_id]
        delivery_route = mobility.estimate_route(
            payload["merchant_place_id"],
            payload["destination_place_id"],
            mode=courier["vehicle_mode"],
        )
        eta_min = round(
            pickup_route["duration_min"] + 4 + delivery_route["duration_min"], 1
        )
        self._publish(
            Event(
                "CourierAssigned",
                {
                    **payload,
                    "courier_id": courier_id,
                    "courier_name": courier["name"],
                    "vehicle_mode": courier["vehicle_mode"],
                    "pickup_eta_min": pickup_route["duration_min"],
                    "eta_min": eta_min,
                    "eta_range_min": [
                        round(eta_min * 0.88, 1),
                        round(eta_min * 1.22 + 2, 1),
                    ],
                },
                source=f"system:{self.name}",
                category=CATEGORY_SYSTEM,
            )
        )
        self._publish(
            Event(
                "OrderStatusChanged",
                {"order_id": payload["order_id"], "status": "courier_to_merchant"},
                source=f"system:{self.name}",
                category=CATEGORY_SYSTEM,
            )
        )
        self.ctx.kernel.scheduler.schedule(
            ScheduleRequest(
                due_sec=self.ctx.clock.seconds()
                + max(60, int(pickup_route["duration_min"] * 60)),
                command=CommandEnvelope(
                    "dispatch.pickup",
                    {
                        **payload,
                        "courier_id": courier_id,
                        "vehicle_mode": courier["vehicle_mode"],
                    },
                    source="system:dispatch",
                    aggregate_ref=f"dispatch:{payload['order_id']}",
                ),
                owner_system=self.name,
                priority=40,
                dedupe_key=f"pickup:{payload['order_id']}",
            )
        )
        return True

    def _plan_retry(self, command: CommandEnvelope) -> CommandPlan:
        delivery = self.ctx.get_system("fulfillment").get(command.payload["order_id"])
        if not delivery or delivery["status"] != "awaiting_courier":
            return CommandPlan(dict(retrying=""))
        return CommandPlan(
            result={"retrying": command.payload["order_id"]},
            events=(
                Event(
                    "DeliveryReadyForDispatch",
                    dict(command.payload),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
        )

    def _plan_pickup(self, command: CommandEnvelope) -> CommandPlan:
        payload = command.payload
        order_id = str(payload.get("order_id", ""))
        courier_id = str(payload.get("courier_id", ""))
        delivery = self.ctx.get_system("fulfillment").get(order_id)
        if (
            not delivery
            or delivery["status"] != "courier_to_merchant"
            or delivery["courier_id"] != courier_id
        ):
            return CommandPlan(
                dict(
                    order_id=order_id,
                    status=delivery["status"] if delivery else "unavailable",
                )
            )
        if courier_id not in self.couriers:
            raise CommandRejected("courier_unavailable", "courier is unavailable")
        route = self.ctx.get_system("mobility").estimate_route(
            payload["merchant_place_id"],
            payload["destination_place_id"],
            mode=payload["vehicle_mode"],
        )
        path = route["path"]
        schedules = []
        elapsed = 0
        if len(path) < 2:
            path = [payload["merchant_place_id"], payload["destination_place_id"]]
        for index, place_id in enumerate(path[1:], start=1):
            previous = path[index - 1]
            leg = self.ctx.get_system("mobility").estimate_route(
                previous, place_id, mode=payload["vehicle_mode"]
            )
            elapsed += max(60, int(leg["duration_min"] * 60))
            schedules.append(
                ScheduleRequest(
                    due_sec=self.ctx.clock.seconds() + elapsed,
                    command=CommandEnvelope(
                        "dispatch.progress",
                        {
                            "order_id": order_id,
                            "courier_id": courier_id,
                            "place_id": place_id,
                            "destination_place_id": payload["destination_place_id"],
                            "is_final": index == len(path) - 1,
                        },
                        source="system:dispatch",
                        aggregate_ref=f"dispatch:{order_id}",
                    ),
                    owner_system=self.name,
                    priority=45,
                    dedupe_key=f"movement:{order_id}:{index}",
                )
            )
        return CommandPlan(
            result={"order_id": order_id, "status": "in_transit"},
            events=(
                Event(
                    "OrderPickedUp",
                    {
                        "order_id": order_id,
                        "courier_id": courier_id,
                        "place_id": payload["merchant_place_id"],
                    },
                    command.source,
                    CATEGORY_SYSTEM,
                ),
                Event(
                    "OrderStatusChanged",
                    {"order_id": order_id, "status": "in_transit"},
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            schedules=tuple(schedules),
            changed_refs=(f"dispatch:{order_id}", f"order:{order_id}"),
        )

    def _plan_progress(self, command: CommandEnvelope) -> CommandPlan:
        payload = command.payload
        events = [
            Event(
                "CourierMoved",
                {
                    "order_id": payload["order_id"],
                    "courier_id": payload["courier_id"],
                    "place_id": payload["place_id"],
                },
                command.source,
                CATEGORY_SYSTEM,
            )
        ]
        status = "in_transit"
        if payload.get("is_final"):
            status = "delivered"
            events.extend(
                [
                    Event(
                        "OrderDelivered",
                        {
                            "order_id": payload["order_id"],
                            "courier_id": payload["courier_id"],
                            "place_id": payload["place_id"],
                        },
                        command.source,
                        CATEGORY_SYSTEM,
                    ),
                    Event(
                        "OrderStatusChanged",
                        {"order_id": payload["order_id"], "status": "delivered"},
                        command.source,
                        CATEGORY_SYSTEM,
                    ),
                ]
            )
        return CommandPlan(
            result={"order_id": payload["order_id"], "status": status},
            events=tuple(events),
            changed_refs=(
                f"dispatch:{payload['order_id']}",
                f"order:{payload['order_id']}",
            ),
        )

    def _on_assigned(self, event: Event) -> None:
        courier = self.couriers[event.payload["courier_id"]]
        courier["available"] = False
        courier["active_order_id"] = event.payload["order_id"]
        self.trips[event.payload["order_id"]] = {
            "order_id": event.payload["order_id"],
            "courier_id": event.payload["courier_id"],
            "status": "to_merchant",
            "destination_place_id": event.payload["destination_place_id"],
        }

    def _on_picked_up(self, event: Event) -> None:
        trip = self.trips.get(event.payload["order_id"])
        if trip:
            trip["status"] = "in_transit"

    def _on_moved(self, event: Event) -> None:
        courier = self.couriers.get(event.payload["courier_id"])
        if courier:
            courier["place_id"] = event.payload["place_id"]

    def _on_delivered(self, event: Event) -> None:
        courier = self.couriers.get(event.payload["courier_id"])
        if courier:
            courier["place_id"] = event.payload["place_id"]
            courier["available"] = True
            courier["active_order_id"] = ""
        trip = self.trips.get(event.payload["order_id"])
        if trip:
            trip["status"] = "delivered"

    def _on_cancelled(self, event: Event) -> None:
        order_id = event.payload["order_id"]
        trip = self.trips.get(order_id)
        if trip:
            trip["status"] = "cancelled"
            courier = self.couriers[trip["courier_id"]]
            if courier["active_order_id"] == order_id:
                courier["available"] = True
                courier["active_order_id"] = ""

    def _query_couriers(self, payload, actor_ref, resource_ref, constraints):
        del payload, actor_ref, resource_ref, constraints
        return {"couriers": [deepcopy(value) for value in self.couriers.values()]}

    def snapshot(self) -> dict[str, Any]:
        return {"couriers": self.couriers, "trips": self.trips}

    def restore(self, state: dict[str, Any]) -> None:
        self.couriers = deepcopy(state.get("couriers", {}))
        self.trips = deepcopy(state.get("trips", {}))
