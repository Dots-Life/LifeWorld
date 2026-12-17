"""Physical dispatch authorization, atomic stock checks and uncollected returns."""

from collections import Counter
from copy import deepcopy

from ..core.events import CATEGORY_SYSTEM, Event
from ..kernel import CommandPlan, CommandRejected


class StockDispatchMixin:
    def register_stock_dispatch(self):
        registry = self.ctx.kernel.registry
        registry.register_query(
            "fulfillment.dispatch.check", self._query_dispatch_check
        )
        registry.register_command("fulfillment.dispatch", self._plan_stock_dispatch)
        registry.register_command(
            "fulfillment.dispatch.cancel", self._plan_stock_cancel
        )
        self.ctx.bus.subscribe(
            "StockDispatched",
            self._on_stock_dispatched,
            subscriber_name=self.name,
            priority=20,
        )
        self.ctx.bus.subscribe(
            "StockDispatchCancelled",
            self._on_cancelled,
            subscriber_name=self.name,
            priority=20,
        )

    def _check_stock_dispatch(self, payload, actor):
        merchant = payload["merchant_ref"]
        if actor != merchant:
            raise CommandRejected(
                "dispatch_operator_required", "只有发货机构可以安排出库。"
            )
        organization = self.ctx.get_system("organizations").get(merchant)
        if organization is None:
            raise CommandRejected("dispatch_operator_unavailable", "发货机构不存在。")
        if payload["order_id"] in self.fulfillments:
            raise CommandRejected(
                "dispatch_already_exists", "这份发货单已登记，请查看原记录。"
            )
        spatial = self.ctx.get_system("spatial")
        origin, destination = (
            spatial.place(payload["origin"]),
            spatial.place(payload["destination"]),
        )
        if origin is None or destination is None:
            raise CommandRejected("dispatch_address_invalid", "发货或收货地址不可用。")
        network = origin["city"] != destination["city"]
        if network != (payload["mode"] == "network"):
            raise CommandRejected(
                "dispatch_route_changed", "配送方式与发货、收货城市不符。"
            )
        inventory = self.ctx.get_system("inventory")
        required = Counter()
        for line in payload["items"]:
            required[line["inventory_ref"]] += line["quantity"]
        for reference, quantity in required.items():
            item = inventory.items.get(reference)
            if (
                item is None
                or item["facility_ref"] != merchant
                or item["area"] != payload["origin"]
            ):
                raise CommandRejected(
                    "dispatch_stock_forbidden", "发货单包含其他机构或其他仓库的库存。"
                )
            if inventory.get_available(reference) < quantity:
                raise CommandRejected(
                    "dispatch_stock_unavailable", "库存不足或暂时无法出库。"
                )
        self.ctx.get_system("mobility").estimate_route(
            payload["origin"],
            payload["destination"],
            mode="van" if network else "ebike",
        )
        return required

    def _query_dispatch_check(self, payload, actor, resource, constraints):
        del resource, constraints
        try:
            self._check_stock_dispatch(payload, actor)
        except CommandRejected as error:
            return dict(available=False, code=error.code, reason=str(error))
        return dict(available=True, code="", reason="")

    def _plan_stock_dispatch(self, command):
        payload = command.payload
        required = self._check_stock_dispatch(payload, command.actor_ref)
        return CommandPlan(
            dict(order_id=payload["order_id"], status="awaiting_merchant"),
            (
                Event(
                    "StockDispatched",
                    deepcopy(payload),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=("fulfillment:" + payload["order_id"], *required),
        )

    def _on_stock_dispatched(self, event):
        p = event.payload
        self._start_delivery(
            dict(
                order_id=p["order_id"],
                business_ref=p["business_ref"],
                user=p["customer_ref"],
                merchant_ref=p["merchant_ref"],
                merchant_place_id=p["origin"],
                destination_place_id=p["destination"],
                items=p["items"],
                fulfillment_mode="kernel-v2-" + p["mode"],
            )
        )

    def _plan_stock_cancel(self, command):
        key = command.payload["order_id"]
        row = self.fulfillments.get(key)
        if row is None or command.actor_ref not in {row["merchant_ref"], row["user"]}:
            raise CommandRejected("dispatch_not_found", "未找到这份发货单。")
        if row["status"] == "cancelled":
            return CommandPlan(dict(order_id=key, status="cancelled"))
        if row["status"] not in {
            "awaiting_merchant",
            "queued",
            "preparing",
            "awaiting_courier",
            "courier_to_merchant",
        }:
            raise CommandRejected(
                "dispatch_already_collected", "商品已被取走或已经送达，请另行办理退货。"
            )
        return CommandPlan(
            dict(order_id=key, status="cancelled"),
            (
                Event(
                    "StockDispatchCancelled",
                    dict(
                        order_id=key,
                        business_ref=row["business_ref"],
                        user=row["user"],
                        merchant_ref=row["merchant_ref"],
                        reason=command.payload["reason"],
                    ),
                    command.source,
                    CATEGORY_SYSTEM,
                ),
            ),
            changed_refs=("fulfillment:" + key, "dispatch:" + key),
        )
