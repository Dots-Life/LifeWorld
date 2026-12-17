"""One atomic checkout across merchant orders, inventory and payment owners."""

from collections import defaultdict
from dataclasses import replace
from hashlib import sha256
from ..kernel import CommandPlan, CommandRejected
from ..products.commerce import money


class CommerceCheckoutMixin:
    def _checkout(self, command):
        p = command.payload
        lines = p.get("lines")
        user = command.actor_ref
        if not isinstance(lines, list) or not 1 <= len(lines) <= 100:
            raise CommandRejected("invalid_cart", "购物车须包含 1 至 100 项商品。")
        destination = self.ctx.get_system("spatial").places.get(
            p.get("destination_place_id")
        )
        if not destination:
            raise CommandRejected("invalid_destination", "请选择可配送地址。")
        catalog = self.ctx.get_system("catalog")
        inventory = self.ctx.get_system("inventory")
        organizations = self.ctx.get_system("organizations")
        payments = self.ctx.get_system("payments")
        available = {
            r["offer_id"]: r
            for r in catalog._query_search(
                {"channel": "shop"}, user, "", command.authorization
            )["offers"]
        }
        groups = defaultdict(list)
        needs = defaultdict(int)
        total = 0
        for line in lines:
            if not isinstance(line, dict):
                raise CommandRejected("invalid_cart", "购物车商品格式无效。")
            offer = available.get(line.get("offer_id"))
            qty = line.get("quantity")
            if not offer or type(qty) is not int or qty <= 0:
                raise CommandRejected("invalid_cart", "商品已下架或数量无效。")
            price = money(offer["price"])
            if money(line.get("expected_price")) != price:
                raise CommandRejected(
                    "cart_price_changed", "价格已变化，请重新确认购物车。"
                )
            ref = (offer.get("attributes") or {}).get("inventory_ref")
            if not ref or ref not in inventory.items:
                raise CommandRejected("invalid_inventory", "该商品没有可用库存来源。")
            needs[ref] += qty
            total += money(price * qty)
            groups[(offer["provider_ref"], inventory.items[ref]["area"])].append(
                {
                    "name": offer["name"],
                    "quantity": qty,
                    "unit_price": price,
                    "inventory_ref": ref,
                    "offer_ref": offer["offer_id"],
                    "sku_ref": offer.get("sku_ref", ""),
                }
            )
        for ref, qty in needs.items():
            if not inventory.is_available(ref, qty):
                raise CommandRejected(
                    "out_of_stock", "同批商品的合计数量超过当前库存。"
                )
        # All debits are validated together before any order is created.
        if total > 0:
            payments._plan_authorize(
                replace(
                    command,
                    payload={
                        "amount": money(total),
                        "merchant": "优选结算",
                        "ref": "checkout-" + command.command_id,
                    },
                )
            )
        plans = []
        rows = []
        for i, ((merchant, origin), items) in enumerate(sorted(groups.items())):
            org = organizations.get(merchant)
            if not org:
                raise CommandRejected("merchant_unavailable", "商家暂不可用。")
            source = self.ctx.get_system("spatial").places.get(origin)
            if not source:
                raise CommandRejected(
                    "fulfillment_origin_unavailable", "库存发货地址不可用，请联系商家。"
                )
            oid = f"shop_{user}_{sha256(command.command_id.encode()).hexdigest()[:16]}_{i}"
            price = money(sum(r["quantity"] * r["unit_price"] for r in items))
            payload = {
                "order_id": oid,
                "merchant_ref": merchant,
                "merchant_name": org["name"],
                "merchant_place_id": origin,
                "destination_place_id": destination["place_id"],
                "items": items,
                "total": price,
                "channel": "shop",
                "category": "commerce",
                "fulfillment_mode": "kernel-v2-network"
                if source.get("city") != destination.get("city")
                else "kernel-v2-local",
            }
            plans.append(self._plan_create(replace(command, payload=payload)))
            if price:
                plans.append(
                    payments._plan_authorize(
                        replace(
                            command,
                            payload={
                                "amount": price,
                                "merchant": org["name"],
                                "ref": oid,
                            },
                        )
                    )
                )
            rows.append(
                {
                    "order_id": oid,
                    "status": "placed",
                    "price": price,
                    "total": price,
                    "payment_ref": oid,
                }
            )
        return CommandPlan(
            {
                "status": "placed",
                "orders": rows,
                "order_count": len(rows),
                "total": money(total),
            },
            tuple(e for p in plans for e in p.events),
            changed_refs=tuple(sorted({r for p in plans for r in p.changed_refs})),
        )
