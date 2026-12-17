"""Published, per-service customer terms shared by the directory and booking."""

from .commerce import money


def validate_service_terms(value):
    if type(value) is not dict or set(value) != {
        "hourly_rate",
        "minimum_hours",
        "maximum_hours",
        "currency",
        "cancellation_policy",
    }:
        raise ValueError(
            "service pricing requires hourly_rate, minimum_hours, maximum_hours, currency, cancellation_policy"
        )
    if (
        type(value["hourly_rate"]) not in {int, float}
        or money(value["hourly_rate"]) != value["hourly_rate"]
    ):
        raise ValueError("service hourly_rate must be a nonnegative amount in cents")
    if (
        type(value["minimum_hours"]) is not int
        or type(value["maximum_hours"]) is not int
        or not 1 <= value["minimum_hours"] <= value["maximum_hours"] <= 8
    ):
        raise ValueError("service duration bounds must be integers in 1..8")
    if (
        value["currency"] != "CNY"
        or value["cancellation_policy"] != "free_before_start"
    ):
        raise ValueError("unsupported service currency or cancellation policy")
    return value
