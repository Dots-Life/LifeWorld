"""Order-owned after-sales cases, offers and accepted financial remedies.

The customer can request and accept. Only the owning merchant (or its explicitly
bound service Actor) can make discretionary decisions. Claims are recorded as
claims; a complaint never becomes an automatic finding that an item was missing.
"""

from copy import deepcopy
from hashlib import sha256

from ..core.business_truth import (
    BusinessRecordContract,
    BusinessProjection,
    BusinessLifecycle,
    BusinessStateEffect,
    scalar_field,
    event_trigger,
)
from ..core.events import Event, CATEGORY_SYSTEM
from ..kernel import CommandPlan, CommandRejected
from ..products.commerce import money

_STATES = (
    "awaiting_return",
    "offer_made",
    "refunded",
    "rejected",
    "submitted",
    "withdrawn",
)
_TRANSITIONS = [("", "submitted"), ("", "offer_made")]
_TRANSITIONS += [
    (a, b) for a in ("submitted", "offer_made", "awaiting_return") for b in _STATES
]
AFTER_SALE_RECORDS = (
    BusinessRecordContract(
        "orders.after_sale",
        "case_id",
        tuple(
            scalar_field(n, t)
            for n, t in [
                ("amount", "scalar.number"),
                ("case_id", "scalar.identifier"),
                ("kind", "scalar.text"),
                ("order_id", "scalar.identifier"),
                ("organization_ref", "scalar.identifier"),
                ("status", "scalar.state"),
                ("user", "scalar.identifier"),
            ]
        ),
        BusinessLifecycle(
            "status",
            _STATES,
            ("offer_made", "submitted"),
            ("refunded", "rejected", "withdrawn"),
            tuple(
                BusinessStateEffect(event_trigger("AfterSaleUpdated"), a, b, a == b)
                for a, b in sorted(set(_TRANSITIONS))
            ),
        ),
        (
            BusinessProjection(
                "order.after_sales.list",
                "cases[]",
                (
                    "amount",
                    "case_id",
                    "kind",
                    "order_id",
                    "organization_ref",
                    "status",
                    "user",
                ),
            ),
        ),
    ),
)


class AfterSalesMixin:
    def register_after_sales(self):
        self.after_sales = {}
        self.ctx.bus.subscribe(
            "AfterSaleUpdated",
            self._on_after_sale,
            subscriber_name=self.name,
            priority=5,
        )
        registry = self.ctx.kernel.registry
        registry.register_query("order.after_sales.list", self._query_after_sales)
        registry.register_command("order.after_sale.request", self._request_after_sale)
        registry.register_command("order.after_sale.respond", self._respond_after_sale)
        registry.register_command("order.after_sale.accept", self._accept_after_sale)
        registry.register_command(
            "order.after_sale.withdraw", self._withdraw_after_sale
        )
        registry.register_command("order.after_sale.return", self._attach_return)

    def _sale_case(self, case_id, actor, *, merchant=False, authorization=None):
        case = self.after_sales.get(str(case_id))
        if not case:
            raise CommandRejected(
                "after_sale_not_found", "after-sales case was not found"
            )
        auth = authorization or {}
        allowed = (
            (
                actor == case["organization_ref"]
                or auth.get("_actor_organization_ref") == case["organization_ref"]
            )
            if merchant
            else actor == case["user"]
        )
        if not allowed:
            raise CommandRejected(
                "after_sale_not_authorized", "this party cannot operate the case"
            )
        if case["status"] in {"refunded", "rejected", "withdrawn"}:
            raise CommandRejected("after_sale_closed", "case is already closed")
        return deepcopy(case)

    def _sale_plan(self, command, case, detail, *, refund=None):
        case["updated_at"] = self.ctx.clock.iso()
        case["history"].append(
            {
                "status": case["status"],
                "at": case["updated_at"],
                "detail": detail,
                "by": command.actor_ref,
            }
        )
        events = [
            Event(
                "AfterSaleUpdated",
                {
                    "case_id": case["case_id"],
                    "order_id": case["order_id"],
                    "user": case["user"],
                    "organization_ref": case["organization_ref"],
                    "status": case["status"],
                    "record": case,
                },
                "system:orders",
                CATEGORY_SYSTEM,
            )
        ]
        refs = [f"after-sale:{case['case_id']}", f"order:{case['order_id']}"]
        if refund:
            events.extend(refund.events)
            refs.extend(refund.changed_refs)
        return CommandPlan(
            {
                "status": case["status"],
                "case_id": case["case_id"],
                "amount": case["amount"],
            },
            tuple(events),
            changed_refs=tuple(refs),
        )

    def _request_after_sale(self, command):
        p = command.payload
        order = self.orders.get(str(p.get("order_id", "")))
        if not order or order["user"] != command.actor_ref:
            raise CommandRejected("order_not_found", "order is unavailable")
        policy = order.get("policy")
        if not policy:
            raise CommandRejected(
                "after_sale_unavailable",
                "this order has no commerce after-sales contract",
            )
        kind = p.get("kind")
        if kind not in {
            "price_protection",
            "refund",
            "return_refund",
            "missing_items",
            "damaged_items",
            "delivery_delay",
        }:
            raise CommandRejected(
                "invalid_after_sale_kind", "select an available after-sales request"
            )
        if order["status"] == "cancelled":
            raise CommandRejected(
                "after_sale_unavailable",
                "cancelled orders are handled by their cancellation refund",
            )
        if any(
            c["order_id"] == order["order_id"]
            and c["status"] not in {"refunded", "rejected", "withdrawn"}
            for c in self.after_sales.values()
        ):
            raise CommandRejected(
                "after_sale_already_open", "an open after-sales case already exists"
            )
        reason = str(p.get("reason", "")).strip()
        if not reason or len(reason) > 4000:
            raise CommandRejected(
                "after_sale_reason_required", "please describe the problem"
            )
        created_sec = self.ctx.clock.sec_of(
            self.ctx.clock.parse_datetime(order["created_at"])
        )
        deliveries = [
            h["at_sec"] for h in order["history"] if h["status"] == "delivered"
        ]
        anchor = deliveries[-1] if deliveries else created_sec
        days = (
            policy["price_protection_days"]
            if kind == "price_protection"
            else policy["return_days"]
            if kind == "return_refund"
            else policy["complaint_days"]
        )
        if (
            days == 0
            or self.ctx.clock.seconds()
            > (created_sec if kind == "price_protection" else anchor) + days * 86400
        ):
            raise CommandRejected(
                "after_sale_window_closed", "the published request window has closed"
            )
        if (
            kind in {"return_refund", "missing_items", "damaged_items"}
            and order["status"] != "delivered"
        ):
            raise CommandRejected(
                "delivery_required", "report received-goods issues after delivery"
            )
        balance = self.ctx.get_system("payments").refund_balance(
            order["user"], order["payment_ref"]
        )
        amount = money(p.get("amount", balance["remaining"]))
        if amount <= 0 or amount > balance["remaining"]:
            raise CommandRejected(
                "refund_exceeds_payment", "requested amount exceeds remaining payment"
            )
        case = {
            "case_id": "as-" + sha256(command.command_id.encode()).hexdigest()[:20],
            "order_id": order["order_id"],
            "user": order["user"],
            "organization_ref": order["merchant_ref"],
            "kind": kind,
            "status": "submitted",
            "amount": 0.0,
            "requested_amount": amount,
            "reason": reason,
            "policy": deepcopy(policy),
            "created_at": self.ctx.clock.iso(),
            "history": [],
            "offer_revision": 0,
            "return_shipment_id": "",
            "calculation": {},
        }
        detail = "申请已提交，等待商家处理；尚未退款。"
        if kind == "price_protection":
            index = p.get("item_index", 0)
            if type(index) is not int or not 0 <= index < len(order["items"]):
                raise CommandRejected("order_item_not_found", "choose a purchased item")
            item = order["items"][index]
            catalog = self.ctx.get_system("catalog")
            offer = (
                catalog._query_read(
                    {"offer_id": item["offer_ref"]}, order["user"], "", {}
                )["offer"]
                if item.get("offer_ref")
                else None
            )
            if (
                not offer
                or not catalog.active(offer)
                or offer["provider_ref"] != order["merchant_ref"]
                or offer.get("sku_ref", "") != item.get("sku_ref", "")
                or not offer.get("available", True)
            ):
                raise CommandRejected(
                    "price_comparison_unavailable",
                    "the same merchant and item are not currently offered",
                )
            excluded = bool(
                (offer.get("attributes") or {}).get("price_protection_excluded", False)
            )
            if excluded:
                raise CommandRejected(
                    "promotion_not_eligible",
                    "this promotion is excluded by the published price-protection terms",
                )
            previous = sum(
                c["amount"]
                for c in self.after_sales.values()
                if c["order_id"] == order["order_id"]
                and c["kind"] == kind
                and c["status"] == "refunded"
                and c.get("item_index") == index
            )
            difference = money(
                max(
                    0,
                    (item["unit_price"] - float(offer["price"])) * item["quantity"]
                    - previous,
                )
            )
            # Allocate the original order discount to this item; never claim a
            # difference against a price the customer did not actually pay.
            allocated = (
                order.get("discount", 0)
                * (item["unit_price"] * item["quantity"])
                / max(order.get("subtotal", 0), 0.01)
            )
            difference = money(max(0, difference - allocated))
            if difference <= 0:
                raise CommandRejected(
                    "no_price_difference", "no additional eligible price difference"
                )
            case.update(
                status="offer_made",
                amount=min(difference, balance["remaining"]),
                item_index=index,
                offer_revision=1,
                offer_expires_sec=self.ctx.clock.seconds() + 86400,
            )
            case["calculation"] = {
                "purchased_unit_price": item["unit_price"],
                "current_unit_price": offer["price"],
                "quantity": item["quantity"],
                "previous_price_refunds": previous,
                "allocated_discount": money(allocated),
            }
            detail = "同商家同规格商品价保审核通过，请确认退款方案。"
        return self._sale_plan(command, case, detail)

    def _respond_after_sale(self, command):
        p = command.payload
        case = self._sale_case(
            p.get("case_id"),
            command.actor_ref,
            merchant=True,
            authorization=command.authorization,
        )
        decision = p.get("decision")
        reason = str(p.get("reason", "")).strip()
        if not reason:
            raise CommandRejected(
                "after_sale_reason_required", "a decision reason is required"
            )
        if decision == "reject":
            case["status"] = "rejected"
        elif decision == "request_return" and case["kind"] == "return_refund":
            case["status"] = "awaiting_return"
            order = self.orders[case["order_id"]]
            destination = order["policy"]["return_destination"]
            case["return_place_id"] = (
                order["merchant_place_id"]
                if destination["kind"] == "order_origin"
                else destination["place_id"]
            )
            place = self.ctx.get_system("spatial").places.get(case["return_place_id"])
            if not place:
                raise CommandRejected(
                    "return_address_unavailable", "商家需补充有效退货地址。"
                )
            case["return_address"] = str(place.get("address") or place["name"])
        elif decision == "offer":
            if case["kind"] == "return_refund":
                shipment = self.orders.get(case["return_shipment_id"])
                if not shipment or shipment["status"] != "delivered":
                    raise CommandRejected(
                        "return_not_received",
                        "the return shipment has not been delivered",
                    )
            amount = money(p.get("amount", 0))
            order = self.orders[case["order_id"]]
            remaining = self.ctx.get_system("payments").refund_balance(
                case["user"], order["payment_ref"]
            )["remaining"]
            limit = float(command.authorization.get("max_amount", float("inf")))
            if amount <= 0 or amount > min(remaining, case["requested_amount"], limit):
                raise CommandRejected(
                    "refund_exceeds_payment",
                    "offer exceeds the request, original payment or staff authority",
                )
            case.update(
                status="offer_made",
                amount=amount,
                offer_revision=case["offer_revision"] + 1,
                offer_expires_sec=self.ctx.clock.seconds() + 86400,
            )
        else:
            raise CommandRejected(
                "invalid_after_sale_decision", "choose offer, reject or request_return"
            )
        return self._sale_plan(command, case, reason)

    def _accept_after_sale(self, command):
        case = self._sale_case(command.payload.get("case_id"), command.actor_ref)
        if (
            case["status"] != "offer_made"
            or command.payload.get("offer_revision") != case["offer_revision"]
        ):
            raise CommandRejected(
                "after_sale_offer_changed", "review the current offer before accepting"
            )
        if self.ctx.clock.seconds() > case["offer_expires_sec"]:
            raise CommandRejected(
                "after_sale_offer_expired", "ask the merchant for a new offer"
            )
        order = self.orders[case["order_id"]]
        refund = self.ctx.get_system("payments").plan_business_refund(
            command, user=case["user"], ref=order["payment_ref"], amount=case["amount"]
        )
        case["status"] = "refunded"
        return self._sale_plan(
            command, case, "已接受方案，款项已按原支付关联退回。", refund=refund
        )

    def _withdraw_after_sale(self, command):
        case = self._sale_case(command.payload.get("case_id"), command.actor_ref)
        case["status"] = "withdrawn"
        return self._sale_plan(command, case, "申请人撤回申请，未发生退款。")

    def _attach_return(self, command):
        case = self._sale_case(command.payload.get("case_id"), command.actor_ref)
        shipment = self.orders.get(str(command.payload.get("shipment_id", "")))
        if (
            case["status"] != "awaiting_return"
            or not shipment
            or shipment["user"] != case["user"]
            or shipment["channel"] != "parcel"
            or shipment["status"] == "cancelled"
            or shipment["destination_place_id"] != case["return_place_id"]
        ):
            raise CommandRejected(
                "invalid_return_shipment",
                "select your real parcel addressed to the merchant return location",
            )
        case["return_shipment_id"] = shipment["order_id"]
        return self._sale_plan(command, case, "退货运单已关联，等待商家收件检查。")

    def _on_after_sale(self, event):
        self.after_sales[event.payload["case_id"]] = deepcopy(event.payload["record"])

    def _query_after_sales(self, payload, actor_ref, resource_ref, constraints):
        return {
            "cases": [
                deepcopy(c)
                for c in self.after_sales.values()
                if (
                    c["user"] == actor_ref
                    or c["organization_ref"] == actor_ref
                    or constraints.get("_actor_organization_ref")
                    == c["organization_ref"]
                )
                and (
                    not payload.get("order_id") or c["order_id"] == payload["order_id"]
                )
            ]
        }
