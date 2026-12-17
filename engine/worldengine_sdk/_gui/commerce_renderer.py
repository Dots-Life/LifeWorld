"""Customer order pages: contextual controls backed only by public App queries."""

from .business_renderer import BusinessRenderer
from .business_presentation import format_business_time

ORDER_STATUS = {
    "placed": "待商家处理",
    "preparing": "商家准备中",
    "awaiting_courier": "等待取件",
    "courier_to_merchant": "配送员前往商家",
    "in_transit": "配送中",
    "delivered": "已送达",
    "cancelled": "已取消",
}
CASE_STATUS = {
    "submitted": "等待商家处理",
    "offer_made": "待您确认方案",
    "awaiting_return": "等待退回商品",
    "refunded": "退款已入账",
    "rejected": "商家未同意",
    "withdrawn": "已撤回",
}
KINDS = {
    "price_protection": "价格保护",
    "refund": "退款协商",
    "return_refund": "退货退款",
    "missing_items": "缺少商品",
    "damaged_items": "商品损坏",
    "delivery_delay": "配送延误",
}


class CommerceRenderer(BusinessRenderer):
    def render_index(self, **params):
        orders_result = self.read_query("list_orders")
        cases_result = self.read_query("list_after_sales")
        orders = orders_result.get("orders", [])
        cases = cases_result.get("cases", [])
        self._remember_entity_options(orders)
        self._remember_entity_options(cases)
        context = super().render_index(**params)
        actions = {a["operation"]: a for s in context["sections"] for a in s["actions"]}
        for order in orders:
            order["status_label"] = ORDER_STATUS.get(order["status"], order["status"])
            order["can_cancel"] = order["status"] in (order.get("policy") or {}).get(
                "cancel_states", []
            )
            order["cases"] = [
                dict(
                    c,
                    status_label=CASE_STATUS[c["status"]],
                    kind_label=KINDS[c["kind"]],
                )
                for c in cases
                if c["order_id"] == order["order_id"]
            ]
            order["can_apply"] = order["status"] != "cancelled" and not any(
                c["status"] in ["submitted", "offer_made", "awaiting_return"]
                for c in order["cases"]
            )
            for h in order.get("history", []):
                h["status_label"] = ORDER_STATUS.get(h["status"], h["status"])
                h["time_label"] = format_business_time(
                    h.get("at", ""), timezone_name=self.timezone_name
                )
        context.update(
            commerce_orders=orders,
            commerce_actions=actions,
            commerce_kinds=KINDS,
            commerce_error=orders_result.get("error") or cases_result.get("error"),
            commerce_feedback=context.get("product_update"),
            commerce_app=self.app_id,
        )
        return context
