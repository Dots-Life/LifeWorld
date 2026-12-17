from harbor.metrics.base import (
    BaseMetric,
    dimensioned_metric_result,
    reward_values_by_dimension,
)


class Min(BaseMetric[dict[str, float | int]]):
    def compute(
        self, rewards: list[dict[str, float | int] | None]
    ) -> dict[str, float | int]:
        values = reward_values_by_dimension(rewards)
        return dimensioned_metric_result(
            "min", {key: min(items) for key, items in values.items()}
        )
