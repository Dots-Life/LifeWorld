"""Consumer-safe projections for delivery applications."""

from __future__ import annotations

from typing import Any


def delivery_observation(
    query_result: dict[str, Any], *, order_id: str
) -> dict[str, Any]:
    """Flatten kernel fulfillment truth into a stable App observation.

    Internal dispatch identifiers, raw paths, actor ids, and event history stay
    behind the App boundary. The consumer sees only fields a real delivery
    product can explain and keep current.
    """

    fulfillment = query_result.get("fulfillment")
    if not isinstance(fulfillment, dict):
        return {"error": "未找到该订单，请从订单列表重新选择"}
    return {
        "order_id": order_id,
        "status": fulfillment.get("status", "pending"),
        "eta_min": fulfillment.get("eta_min"),
        "eta_range_min": list(fulfillment.get("eta_range_min") or []),
        "forecast_updated_at": fulfillment.get("forecast_updated_at"),
    }


__all__ = ["delivery_observation"]
