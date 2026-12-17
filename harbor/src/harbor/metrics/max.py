from harbor.metrics.base import (
    BaseMetric,
    dimensioned_metric_result,
    reward_values_by_dimension,
)


class Max(BaseMetric[dict[str, float | int]]):
    def compute(
        self, rewards: list[dict[str, float | int] | None]
    ) -> dict[str, float | int]:
        values = reward_values_by_dimension(rewards)
        return dimensioned_metric_result(
            "max", {key: max(items) for key, items in values.items()}
        )
