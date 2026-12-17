"""Generic order aggregate shared by commerce and service applications."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from ..core.base_system import BaseSystem
from ..core.business_truth import (
    BusinessCorrelationContract,
    BusinessLifecycle,
    BusinessProjection,
    BusinessRecordContract,
    reference_field,
    scalar_field,
    BusinessStateEffect,
    event_trigger,
)
from ..core.events import CATEGORY_SYSTEM, Event, SystemEvents, UserEvents
from ..kernel import CommandEnvelope, CommandPlan, CommandRejected
from .commerce_checkout import CommerceCheckoutMixin
from ..products.commerce import money, policy_for
from .after_sales import AfterSalesMixin, AFTER_SALE_RECORDS


class OrderSystem(AfterSalesMixin, CommerceCheckoutMixin, BaseSystem):
    name = "orders"
    business_records = (
        BusinessRecordContract(
            "orders.order",
            "order_id",
            (
                reference_field(
                    "fulfillment_id", "fulfillment.delivery", optional=True
                ),
                scalar_field("order_id", "scalar.identifier"),
                reference_field("payment_ref", "payments.settlement", optional=True),
                reference_field(
                    "reservation_id", "reservations.reservation", optional=True
                ),
                scalar_field("status", "scalar.state"),
                scalar_field("user", "scalar.identifier"),
            ),
            BusinessLifecycle(
                "status",
                (
                    "awaiting_courier",
                    "cancelled",
                    "courier_to_merchant",
                    "delivered",
                    "in_transit",
                    "placed",
                    "preparing",
                ),
                ("placed",),
                ("cancelled", "delivered"),
                (
                    BusinessStateEffect(
                        event_trigger("OrderCreated"), "", "placed", False
                    ),
                    BusinessStateEffect(
                        event_trigger(SystemEvents.ORDER_CANCELLATION_COMPLETED),
                        "awaiting_courier",
                        "cancelled",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("OrderStatusChanged"),
                        "awaiting_courier",
                        "courier_to_merchant",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger(SystemEvents.ORDER_CANCELLATION_COMPLETED),
                        "courier_to_merchant",
                        "cancelled",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("OrderStatusChanged"),
                        "courier_to_merchant",
                        "in_transit",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger(SystemEvents.ORDER_CANCELLATION_COMPLETED),
                        "in_transit",
                        "cancelled",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("OrderStatusChanged"),
                        "in_transit",
                        "delivered",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger(SystemEvents.ORDER_CANCELLATION_COMPLETED),
                        "placed",
                        "cancelled",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("OrderStatusChanged"),
                        "placed",
                        "preparing",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger("OrderStatusChanged"),
                        "preparing",
                        "awaiting_courier",
                        False,
                    ),
                    BusinessStateEffect(
                        event_trigger(SystemEvents.ORDER_CANCELLATION_COMPLETED),
                        "preparing",
                        "cancelled",
                        False,
                    ),
                ),
            ),
            (
                BusinessProjection(
                    "order.food.list",
                    "orders[]",
                    (
                        "fulfillment_id",
                        "order_id",
                        "payment_ref",
                        "reservation_id",
                        "status",
                        "user",
                    ),
                ),
                BusinessProjection(
                    "order.food.pending.list",
                    "orders[]",
                    (
                        "fulfillment_id",
                        "order_id",
                        "payment_ref",
                        "reservation_id",
                        "status",
                        "user",
                    ),
                ),
                BusinessProjection(
                    "order.list",
                    "orders[]",
                    (
                        "fulfillment_id",
                        "order_id",
                        "payment_ref",
                        "reservation_id",
                        "status",
                        "user",
                    ),
                ),
            ),
        ),
    )
    business_records = business_records + AFTER_SALE_RECORDS
    business_correlations = (
        BusinessCorrelationContract(
            "orders.fulfillment",
            "orders.order",
            "fulfillment_id",
            "fulfillment.delivery",
            "order_id",
            "one_to_one",
            "optional",
            (),
        ),
        BusinessCorrelationContract(
            "orders.payment",
            "orders.order",
            "payment_ref",
            "payments.settlement",
            "payment_ref",
            "one_to_one",
            "optional",
            (),
        ),
        BusinessCorrelationContract(
            "orders.reservation",
            "orders.order",
            "reservation_id",
            "reservations.reservation",
            "reservation_id",
            "one_to_one",
            "optional",
            (),
        ),
    )

    def __init__(self, ctx):
        super().__init__(ctx)
        self.orders: dict[str, dict[str, Any]] = {}

    def register(self) -> None:
        self.register_after_sales()
        for event_type, handler in (
            ("OrderCreated", self._on_created),
            ("OrderStatusChanged", self._on_status),
            (SystemEvents.ORDER_CANCELLATION_COMPLETED, self._on_cancelled),
        ):
            self.ctx.bus.subscribe(
                event_type, handler, subscriber_name=self.name, priority=5
            )
        registry = self.ctx.kernel.registry
        registry.register_command("order.create", self._plan_create)
        registry.register_command("order.checkout", self._checkout)
        registry.register_command("order.cancel", self._plan_cancel)
        registry.register_query("order.read", self._query_read)
        registry.register_query("order.list", self._query_list)
        registry.register_query("order.food.list", self._query_food)
        registry.register_query("order.food.pending.list", self._query_pending_food)

    def get(self, order_id: str) -> dict[str, Any] | None:
        order = self.orders.get(order_id)
        return deepcopy(order) if order else None

    def _plan_create(self, command: CommandEnvelope) -> CommandPlan:
        payload = command.payload
        merchant_ref = str(payload.get("merchant_ref", "")).strip()
        destination_ref = str(payload.get("destination_place_id", "")).strip()
        items = payload.get("items")
        if not command.actor_ref or not merchant_ref or not destination_ref:
            raise CommandRejected(
                "invalid_order", "actor, merchant, and destination required"
            )
        if not isinstance(items, list) or not items:
            raise CommandRejected("invalid_order", "order requires at least one item")
        destination = self.ctx.get_system("spatial").require_place(
            destination_ref, actor_ref=command.actor_ref
        )

        organizations = self.ctx.get_system("organizations")
        if organizations.get(merchant_ref) and not organizations.is_open(merchant_ref):
            raise CommandRejected("merchant_closed", "merchant is currently closed")

        inventory = self.ctx.get_system("inventory")
        normalized_items = []
        quantities = {}
        for row in items:
            if not isinstance(row, dict):
                raise CommandRejected("invalid_order", "order items must be objects")
            quantity = row.get("quantity", 1)
            if type(quantity) is not int:
                raise CommandRejected("invalid_order", "quantity must be an integer")
            inventory_ref = str(row.get("inventory_ref", ""))
            if quantity <= 0:
                raise CommandRejected("invalid_order", "item quantity must be positive")
            quantities[inventory_ref] = quantities.get(inventory_ref, 0) + quantity
            if inventory_ref and not inventory.is_available(
                inventory_ref, quantities[inventory_ref]
            ):
                raise CommandRejected(
                    "out_of_stock", f"item unavailable: {inventory_ref}"
                )
            normalized_items.append(
                {
                    "name": str(row.get("name", "")),
                    "quantity": quantity,
                    "unit_price": money(row.get("unit_price", 0), field="unit_price"),
                    "inventory_ref": inventory_ref,
                    "offer_ref": str(row.get("offer_ref") or row.get("offer_id") or ""),
                    "sku_ref": str(row.get("sku_ref", "")),
                }
            )

        subtotal = round(
            sum(row["quantity"] * row["unit_price"] for row in normalized_items), 2
        )
        delivery_fee = money(payload.get("delivery_fee", 0), field="delivery_fee")
        discount = money(payload.get("discount", 0), field="discount")
        total = round(subtotal + delivery_fee - discount, 2)
        if total < 0 or ("total" in payload and money(payload["total"]) != total):
            raise CommandRejected(
                "order_total_mismatch", "order total differs from its itemized quote"
            )
        order_id = str(payload.get("order_id") or f"ord_{command.command_id[:12]}")
        if order_id in self.orders:
            raise CommandRejected(
                "order_already_exists", "order identifier already exists"
            )
        policy = policy_for(
            str(payload.get("channel", "")),
            organizations.get(merchant_ref) or {},
            standards=self.model_parameters["channel_policies"],
        )
        event_payload = {
            "order_id": order_id,
            "user": command.actor_ref,
            "merchant_ref": merchant_ref,
            "merchant_name": str(payload.get("merchant_name", merchant_ref)),
            "merchant_place_id": str(payload.get("merchant_place_id", "")),
            "destination_place_id": destination,
            "items": normalized_items,
            "total": total,
            "subtotal": subtotal,
            "delivery_fee": delivery_fee,
            "discount": discount,
            "policy": policy,
            "booking_terms": deepcopy(payload.get("booking_terms", {})),
            "promised_by_sec": payload.get("promised_by_sec"),
            "category": str(payload.get("category", "commerce")),
            "created_at": self.ctx.clock.iso(),
            "fulfillment_mode": str(payload.get("fulfillment_mode", "")),
            "channel": str(payload.get("channel", "")),
            "payment_ref": str(payload.get("payment_ref") or order_id),
            "reservation_id": str(payload.get("reservation_id", "")),
            "fulfillment_id": str(payload.get("fulfillment_id") or order_id),
        }
        return CommandPlan(
            result={"order_id": order_id, "total": total, "status": "placed"},
            events=(
                Event("OrderCreated", event_payload, command.source, CATEGORY_SYSTEM),
                Event(
                    UserEvents.ORDER_PLACED,
                    {
                        "user": command.actor_ref,
                        "order_id": order_id,
                        "entity_id": merchant_ref,
                        "qty": 1,
                        "price": 0
                        if event_payload["fulfillment_mode"] == "kernel-v2-local"
                        else total,
                        "merchant": event_payload["merchant_name"],
                        "area": destination,
                        "from_area": event_payload["merchant_place_id"],
                        "fulfillment_mode": event_payload["fulfillment_mode"],
                    },
                    command.source,
                    "user",
                ),
            ),
            changed_refs=(f"order:{order_id}",),
        )

    def _plan_cancel(self, command: CommandEnvelope) -> CommandPlan:
        order_id = str(command.payload.get("order_id", ""))
        order = self.orders.get(order_id)
        if not order or order["user"] != command.actor_ref:
            raise CommandRejected("order_not_found", "order is unavailable")
        if order["status"] in {"delivered", "cancelled"}:
            raise CommandRejected("order_not_cancellable", "order cannot be cancelled")
        policy = order.get("policy")
        if policy and order["status"] not in policy["cancel_states"]:
            raise CommandRejected(
                "cancellation_requires_support",
                "processing has begun; apply for after-sales assistance",
            )
        fees = float((policy or {}).get("cancellation_fee_rate", 0))
        terms = order.get("booking_terms") or {}
        if terms:
            if (
                not terms.get("cancellable", False)
                or self.ctx.clock.seconds() >= terms["cancel_before_sec"]
            ):
                raise CommandRejected(
                    "booking_not_cancellable", "booking cancellation window has closed"
                )
            fees = float(terms["cancellation_fee_rate"])
        events = [
            Event(
                UserEvents.ORDER_CANCELLATION_REQUESTED,
                {
                    "order_id": order_id,
                    "user": command.actor_ref,
                    "reason": str(command.payload.get("reason", "")),
                },
                command.source,
                "user",
            ),
            Event(
                SystemEvents.ORDER_CANCELLATION_COMPLETED,
                {
                    "order_id": order_id,
                    "user": command.actor_ref,
                    "reason": str(command.payload.get("reason", "")),
                },
                "system:orders",
                CATEGORY_SYSTEM,
            ),
        ]
        refs = [f"order:{order_id}"]
        payments = self.ctx.get_system("payments")
        balance = payments.refund_balance(command.actor_ref, order["payment_ref"])
        refund = round(max(0, balance["remaining"] - money(balance["paid"] * fees)), 2)
        if type(command.payload.get("refund", True)) is not bool:
            raise CommandRejected("invalid_refund_option", "refund must be boolean")
        events[1].payload["cancellation_fee"] = money(balance["paid"] * fees)
        events[1].payload["refund_entitlement"] = round(
            max(0, balance["paid"] - money(balance["paid"] * fees)), 2
        )
        if command.payload.get("refund", True) and refund > 0:
            plan = payments.plan_business_refund(
                command, user=command.actor_ref, ref=order["payment_ref"], amount=refund
            )
            events.extend(plan.events)
            refs.extend(plan.changed_refs)
        else:
            refund = 0.0
        for current in self.after_sales.values():
            if current["order_id"] != order_id or current["status"] in {
                "refunded",
                "rejected",
                "withdrawn",
            }:
                continue
            case = deepcopy(current)
            case["status"] = "withdrawn"
            plan = self._sale_plan(
                command, case, "订单已取消，本次售后关闭；退费以取消结算为准。"
            )
            events.extend(plan.events)
            refs.extend(plan.changed_refs)
        return CommandPlan(
            {
                "order_id": order_id,
                "status": "cancelled",
                "refund_amount": refund,
                "refund_status": "posted" if refund else "not_required",
                "cancellation_fee": money(balance["paid"] * fees),
            },
            tuple(events),
            changed_refs=tuple(refs),
        )

    def _on_created(self, event: Event) -> None:
        self.orders[event.payload["order_id"]] = {
            **deepcopy(event.payload),
            "status": "placed",
            "history": [
                {
                    "status": "placed",
                    "at_sec": self.ctx.clock.seconds(),
                    "at": self.ctx.clock.iso(),
                }
            ],
        }

    def _on_status(self, event: Event) -> None:
        order = self.orders.get(event.payload.get("order_id"))
        if not order or order["status"] in {"cancelled", "delivered"}:
            return
        order["status"] = event.payload["status"]
        order["history"].append(
            {
                "status": event.payload["status"],
                "at_sec": self.ctx.clock.seconds(),
                "at": self.ctx.clock.iso(),
                "detail": event.payload.get("detail", ""),
            }
        )

    def _on_cancelled(self, event: Event) -> None:
        order = self.orders.get(event.payload.get("order_id"))
        if order:
            order["status"] = "cancelled"
            order["cancellation_fee"] = event.payload["cancellation_fee"]
            order["refund_entitlement"] = event.payload["refund_entitlement"]
            order["history"].append(
                {
                    "status": "cancelled",
                    "at_sec": self.ctx.clock.seconds(),
                    "at": self.ctx.clock.iso(),
                }
            )

    def _query_read(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        order = self.get(str(payload.get("order_id", "")))
        if order and order["user"] != actor_ref:
            order = None
        return {"order": order}

    def _query_list(self, payload, actor_ref, resource_ref, constraints):
        del resource_ref, constraints
        channel = str(payload.get("channel", ""))
        return {
            "orders": [
                deepcopy(order)
                for order in self.orders.values()
                if order["user"] == actor_ref
                and (not channel or order.get("channel") == channel)
            ]
        }

    def _query_food(self, payload, actor_ref, resource_ref, constraints):
        result = self._query_list(payload, actor_ref, resource_ref, constraints)
        return {
            "orders": [row for row in result["orders"] if row["category"] == "food"]
        }

    def _query_pending_food(self, payload, actor_ref, resource_ref, constraints):
        result = self._query_food(payload, actor_ref, resource_ref, constraints)
        return {
            "orders": [
                row
                for row in result["orders"]
                if row["status"] not in {"delivered", "cancelled"}
            ]
        }

    def snapshot(self) -> dict[str, Any]:
        return {"orders": self.orders, "after_sales": self.after_sales}

    def restore(self, state: dict[str, Any]) -> None:
        self.orders = deepcopy(state["orders"])
        self.after_sales = deepcopy(state["after_sales"])
