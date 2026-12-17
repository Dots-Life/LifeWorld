from harbor.metrics.base import (
    BaseMetric,
    dimensioned_metric_result,
    reward_values_by_dimension,
)


class Mean(BaseMetric[dict[str, float | int]]):
    def compute(
        self, rewards: list[dict[str, float | int] | None]
    ) -> dict[str, float | int]:
        values = reward_values_by_dimension(rewards)
        return dimensioned_metric_result(
            "mean",
            {key: sum(items) / len(items) for key, items in values.items()},
        )
