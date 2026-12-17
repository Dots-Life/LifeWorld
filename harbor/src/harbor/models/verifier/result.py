from typing import Any

from pydantic import BaseModel, Field

from harbor.models.trial.outcome import TrialFailure, TrialStatus


class VerifierResult(BaseModel):
    rewards: dict[str, Any] | None = None
    # Controller-side, post-agent scoring explanation. This is serialized into
    # trial/job result.json for evaluation users and is never mounted into the
    # evaluated agent runtime.
    score_breakdown: dict[str, Any] | None = None
    status: TrialStatus | None = None
    failures: list[TrialFailure] = Field(default_factory=list)
