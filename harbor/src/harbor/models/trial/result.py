import traceback
from datetime import datetime
from uuid import UUID, uuid4

from pydantic import BaseModel, Field, model_validator

from harbor.models.agent.context import AgentContext
from harbor.models.task.id import GitTaskId, LocalTaskId, PackageTaskId
from harbor.models.trial.config import TrialConfig
from harbor.models.verifier.result import VerifierResult
from harbor.models.trial.outcome import TrialFailure, TrialStatus


class TimingInfo(BaseModel):
    """Timing information for a phase of trial execution."""

    started_at: datetime | None = None
    finished_at: datetime | None = None


class ExceptionInfo(BaseModel):
    """Information about an exception that occurred during trial execution."""

    exception_type: str
    exception_message: str
    exception_traceback: str
    occurred_at: datetime

    @classmethod
    def from_exception(cls, e: BaseException) -> "ExceptionInfo":
        return cls(
            exception_type=type(e).__name__,
            exception_message=str(e),
            exception_traceback="".join(traceback.format_exception(e)),
            occurred_at=datetime.now(),
        )


class ModelInfo(BaseModel):
    """Information about a model that participated in a trial."""

    name: str
    provider: str


class AgentInfo(BaseModel):
    """Information about an agent that participated in a trial."""

    name: str
    version: str
    model_info: ModelInfo | None = None


class TrialResult(BaseModel):
    id: UUID = Field(default_factory=uuid4)
    task_name: str
    trial_name: str
    trial_uri: str
    task_id: LocalTaskId | GitTaskId | PackageTaskId
    source: str | None = None
    task_checksum: str
    config: TrialConfig
    agent_info: AgentInfo
    interaction_mode: str = "agent"
    agent_result: AgentContext | None = None
    verifier_result: VerifierResult | None = None
    exception_info: ExceptionInfo | None = None
    status: TrialStatus | None = None
    failures: list[TrialFailure] = Field(default_factory=list)
    # Evidence export can continue after business execution has been sealed.
    # This is an obligation of this same attempt, never a new world execution.
    model_evidence_pending: bool = Field(default=False, strict=True)
    # Resource release is independent of the committed execution/scoring result.
    # Preserve the exact UID so cold recovery cannot delete a replacement Pod.
    cleanup_pending: bool = Field(default=False, strict=True)
    cleanup_error: str | None = None
    cleanup_resource_uid: str | None = None
    cleanup_finished_at: datetime | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    environment_setup: TimingInfo | None = None
    agent_setup: TimingInfo | None = None
    agent_execution: TimingInfo | None = None
    verifier: TimingInfo | None = None

    @model_validator(mode="after")
    def cleanup_receipt_requires_owned_resource(self):
        if self.cleanup_pending and (
            not self.cleanup_resource_uid or not self.cleanup_error
        ):
            raise ValueError(
                "pending cleanup requires the exact resource UID and cause"
            )
        return self
