"""Published commerce policies; snapshots bind the rules at purchase time."""

from copy import deepcopy
from decimal import Decimal, InvalidOperation
from ..kernel import CommandRejected


def money(value, *, field="amount"):
    if isinstance(value, bool):
        raise CommandRejected(
            "invalid_amount", f"{field} must be a finite nonnegative amount"
        )
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0:
            raise InvalidOperation
        return float(number.quantize(Decimal("0.01")))
    except (InvalidOperation, ValueError, TypeError):
        raise CommandRejected(
            "invalid_amount", f"{field} must be a finite nonnegative amount"
        ) from None


POLICY_FIELDS = frozenset(
    {
        "price_protection_days",
        "return_days",
        "complaint_days",
        "cancel_states",
        "cancellation_fee_rate",
        "return_destination",
    }
)


def validate_policy(policy, *, partial=False):
    if (
        not isinstance(policy, dict)
        or set(policy) - POLICY_FIELDS
        or (not partial and set(policy) != POLICY_FIELDS)
    ):
        raise ValueError("commerce policy must use the published policy fields")
    for name in ("price_protection_days", "return_days", "complaint_days"):
        if name in policy and (
            type(policy[name]) is not int or not 0 <= policy[name] <= 365
        ):
            raise ValueError(f"commerce_policy.{name} must be an integer in 0..365")
    if "cancellation_fee_rate" in policy and (
        type(policy["cancellation_fee_rate"]) not in (int, float)
        or not 0 <= policy["cancellation_fee_rate"] <= 1
    ):
        raise ValueError("commerce_policy.cancellation_fee_rate must be in 0..1")
    if "cancel_states" in policy and (
        not isinstance(policy["cancel_states"], list)
        or not policy["cancel_states"]
        or set(policy["cancel_states"])
        - {
            "placed",
            "preparing",
            "awaiting_courier",
            "courier_to_merchant",
            "in_transit",
        }
    ):
        raise ValueError("commerce_policy.cancel_states is invalid")
    if "return_destination" in policy:
        target = policy["return_destination"]
        if not isinstance(target, dict) or not (
            target == {"kind": "order_origin"}
            or (
                set(target) == {"kind", "place_id"}
                and target["kind"] == "place"
                and isinstance(target["place_id"], str)
                and target["place_id"].strip()
            )
        ):
            raise ValueError("commerce policy requires an explicit return destination")
    return deepcopy(policy)


def policy_for(channel, organization, *, standards):
    overrides = (organization.get("attributes") or {}).get("commerce_policy", {})
    validate_policy(overrides, partial=True)
    if channel not in standards and not overrides:
        return None
    policy = {**deepcopy(standards.get(channel, {})), **deepcopy(overrides)}
    validate_policy(policy)
    return {
        "name": "商家售后条款" if overrides else "平台标准售后条款",
        "channel": channel,
        **policy,
    }
