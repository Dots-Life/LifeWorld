from abc import ABC, abstractmethod
from typing import Generic, TypeVar

T = TypeVar("T")


class BaseMetric(ABC, Generic[T]):
    @abstractmethod
    def compute(self, rewards: list[T | None]) -> dict[str, float | int]:
        pass


NumericReward = float | int
Reward = dict[str, NumericReward]


def reward_values_by_dimension(
    rewards: list[Reward | None],
) -> dict[str, list[NumericReward]]:
    """Project every trial onto each declared reward dimension.

    Missing trials and missing dimensions retain failure-as-zero behavior.
    The empty key preserves legacy output for an all-missing reward list.
    """

    dimensions = sorted(
        {key for reward in rewards if reward is not None for key in reward}
    )
    if not dimensions:
        return {"": [0 for _ in rewards]}
    return {
        dimension: [
            0 if reward is None else reward.get(dimension, 0) for reward in rewards
        ]
        for dimension in dimensions
    }


def dimensioned_metric_result(
    metric_name: str, values: dict[str, NumericReward]
) -> dict[str, NumericReward]:
    if len(values) == 1:
        return {metric_name: next(iter(values.values()))}
    return {f"{metric_name}:{key}": value for key, value in values.items()}
