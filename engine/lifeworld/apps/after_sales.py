"""Shared customer operations for the centrally maintained commerce products."""

from ..core.base_app import tool

ERRORS = {
    "return_address_unavailable": "商家退货地址尚未配置，请先联系客服确认。",
    "after_sale_not_found": "没有找到该售后申请，请刷新订单。",
    "after_sale_not_authorized": "当前账户不能处理这份售后申请。",
    "after_sale_closed": "该申请已结束，可查看处理记录。",
    "after_sale_already_open": "这笔订单已有处理中的售后，请先查看现有申请。",
    "after_sale_window_closed": "该项服务的申请期限已过，请联系商家协商。",
    "after_sale_offer_changed": "商家方案已更新，请查看最新金额后重新确认。",
    "after_sale_offer_expired": "这份方案已过有效期，请联系商家更新。",
    "refund_exceeds_payment": "申请金额超过本单剩余可退金额。",
    "no_price_difference": "当前没有新增的可退差价。",
    "price_comparison_unavailable": "暂时无法核对同商家同规格商品的有效价格，请联系商家。",
    "promotion_not_eligible": "当前优惠不在这笔订单的价保范围内。",
    "delivery_required": "请在实际收到商品后申请此类售后。",
    "invalid_return_shipment": "请关联寄往商家指定地址、属于您的真实退货运单。",
    "after_sale_reason_required": "请填写问题描述及希望的处理方式。",
    "cancellation_requires_support": "订单已开始处理，无法直接取消，可申请售后或联系客服。",
}


class CustomerAfterSales:
    @property
    def after_sales(self):
        return {row["case_id"]: row for row in self.list_after_sales().get("cases", [])}

    def _sale_result(self, result):
        if result.ok:
            return result.result
        return {
            "status": result.error_code,
            "error": ERRORS.get(
                result.error_code, "申请暂未完成，请查看订单状态或联系客服。"
            ),
        }

    def _sale_order(self, order_id):
        result = self._kernel().query(
            "order.read", {"order_id": order_id}, resource_ref=f"order:{order_id}"
        )
        row = result.result.get("order") if result.ok else None
        return row if row and row.get("channel") == self.app_id else None

    @tool(description="联系本单商家绑定的在线客服，自动关联订单和售后申请")
    def contact_support(self, order_id: str, body: str) -> dict:
        if not self._sale_order(order_id):
            return {"status": "not_found", "error": "未找到本平台的订单。"}
        result = self._kernel().intent(
            "communication.order.contact",
            {"order_id": order_id, "body": body},
            resource_ref=f"order:{order_id}",
        )
        if not result.ok:
            return {
                "status": result.error_code,
                "error": "消息未发送：商家当前没有可接待的在线客服，或消息内容无效。请留意售后处理通知。",
            }
        return {
            **result.result,
            "order_id": order_id,
            "message": "咨询已发出，后续回复可在通信台查看。",
        }

    @tool(description="查看当前账户售后进度、商家方案及退款明细")
    def list_after_sales(self, order_id: str = "") -> dict:
        result = self._kernel().query(
            "order.after_sales.list",
            {"order_id": order_id},
            resource_ref="after-sale:list",
        )
        if not result.ok:
            return self._sale_result(result)
        rows = [
            row for row in result.result["cases"] if self._sale_order(row["order_id"])
        ]
        return {"status": "ok", "cases": rows}

    @tool(description="提交订单问题，等待商家处理；提交申请不会自动退款")
    def request_after_sale(
        self, order_id: str, kind: str, reason: str, amount: float = 0
    ) -> dict:
        if not self._sale_order(order_id):
            return {"status": "not_found", "error": "未找到当前账户的本平台订单。"}
        payload = {"order_id": order_id, "kind": kind, "reason": reason}
        if amount:
            payload["amount"] = amount
        return self._sale_result(
            self._kernel().intent(
                "order.after_sale.request", payload, resource_ref=f"order:{order_id}"
            )
        )

    @tool(description="核对本单同商家同规格商品的价保差额并生成待确认方案")
    def request_price_protection(self, order_id: str, item_index: int = 0) -> dict:
        if not self._sale_order(order_id):
            return {"status": "not_found", "error": "未找到当前账户的本平台订单。"}
        return self._sale_result(
            self._kernel().intent(
                "order.after_sale.request",
                {
                    "order_id": order_id,
                    "kind": "price_protection",
                    "reason": "申请同款商品价格保护",
                    "item_index": item_index,
                },
                resource_ref=f"order:{order_id}",
            )
        )

    @tool(description="确认已阅读的商家方案，按该方案办理退款；方案变更会要求重新确认")
    def accept_after_sale(self, case_id: str, offer_revision: int) -> dict:
        if case_id not in self.after_sales:
            return {"status": "not_found", "error": "未找到该售后申请。"}
        return self._sale_result(
            self._kernel().intent(
                "order.after_sale.accept",
                {"case_id": case_id, "offer_revision": offer_revision},
                resource_ref=f"after-sale:{case_id}",
            )
        )

    @tool(description="撤回尚未结束的售后申请，不会办理退款")
    def withdraw_after_sale(self, case_id: str) -> dict:
        if case_id not in self.after_sales:
            return {"status": "not_found", "error": "未找到该售后申请。"}
        return self._sale_result(
            self._kernel().intent(
                "order.after_sale.withdraw",
                {"case_id": case_id},
                resource_ref=f"after-sale:{case_id}",
            )
        )

    @tool(description="关联已寄往商家退货地址的运单，等待实际收件后处理")
    def submit_return(self, case_id: str, shipment_id: str) -> dict:
        if case_id not in self.after_sales:
            return {"status": "not_found", "error": "未找到该售后申请。"}
        return self._sale_result(
            self._kernel().intent(
                "order.after_sale.return",
                {"case_id": case_id, "shipment_id": shipment_id},
                resource_ref=f"after-sale:{case_id}",
            )
        )
