"""Strict lifecycle classification for viewer consumers."""

from __future__ import annotations

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Literal, Self

from pydantic import BaseModel, ConfigDict, field_validator, model_validator

from harbor.models.trial.outcome import TrialStatus
from harbor.models.trial.result import TrialResult
from harbor.trial.lifecycle import (
    TrialLifecycleEventState,
    TrialLifecyclePhase,
    TrialLifecycleRecord,
)


class LifecycleIntegrityError(ValueError):
    """A lifecycle/event/result set is missing, malformed, or contradictory."""


class TrialLifecycleClassification(StrEnum):
    RUNNING = "running"
    AGENT_COMPLETED = "agent_completed"
    TEARDOWN = "teardown"
    HUNG = "hung"
    STALE = "stale"
    TERMINAL = "terminal"


def _aware(value: datetime, name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{name} must be timezone-aware")
    return value


class DesktopRecordingHeartbeat(BaseModel):
    """The exact structured live-preview artifact; never a trial heartbeat."""

    model_config = ConfigDict(extra="forbid")

    schema_id: Literal["lifeworld.desktop-live-preview"]
    status: Literal["previewing", "recording", "complete", "partial", "failed"]
    updated_at: datetime
    image: str | None
    source_width: int | None
    source_height: int | None
    error: str | None

    @field_validator("updated_at")
    @classmethod
    def _updated_at_is_aware(cls, value: datetime) -> datetime:
        return _aware(value, "recording updated_at")

    @model_validator(mode="after")
    def _dimensions_are_owned(self) -> Self:
        for name in ("source_width", "source_height"):
            value = getattr(self, name)
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int) or value <= 0
            ):
                raise ValueError(f"{name} must be a positive integer or null")
        return self


class TrialLifecycleView(BaseModel):
    """Stable UI contract derived only from structured artifacts."""

    model_config = ConfigDict(extra="forbid")

    state: TrialLifecycleClassification
    phase: TrialLifecyclePhase
    event_at: datetime
    deadline_at: datetime | None
    heartbeat_at: datetime
    heartbeat_expires_at: datetime | None
    recording_heartbeat_at: datetime | None
    result_available: bool
    result_status: TrialStatus | None


def _result_mismatches(
    lifecycle: TrialLifecycleRecord, result: TrialResult
) -> list[str]:
    identity = lifecycle.identity
    model_info = result.agent_info.model_info
    actual_provider = model_info.provider if model_info is not None else None
    actual_model = model_info.name if model_info is not None else None
    expected = {
        "result_id": identity.result_id,
        "trial_name": identity.trial_name,
        "task_name": identity.task_name,
        "source": identity.source,
        "agent_name": identity.agent_name,
        "model_provider": identity.model_provider,
        "model_name": identity.model_name,
        "started_at": lifecycle.started_at,
    }
    actual = {
        "result_id": result.id,
        "trial_name": result.trial_name,
        "task_name": result.task_name,
        "source": result.source,
        "agent_name": result.agent_info.name,
        "model_provider": actual_provider,
        "model_name": actual_model,
        "started_at": result.started_at,
    }
    return [
        name
        for name, expected_value in expected.items()
        if actual[name] != expected_value
    ]


def classify_trial_lifecycle(
    lifecycle: TrialLifecycleRecord,
    *,
    result: TrialResult | None,
    recording: DesktopRecordingHeartbeat | None,
    observed_at: datetime,
) -> TrialLifecycleView:
    """Classify a snapshot without filesystem timestamp inference.

    A recording heartbeat is eligible only while the controller says the agent
    is running. Once agent completion is structured, only the controller
    heartbeat and owned phase deadline may establish teardown liveness.
    """

    try:
        _aware(observed_at, "observed_at")
        current = lifecycle.current_event
        if observed_at < lifecycle.started_at:
            raise LifecycleIntegrityError("observation time precedes lifecycle start")

        mismatches = _result_mismatches(lifecycle, result) if result is not None else []
        if mismatches:
            raise LifecycleIntegrityError(
                "lifecycle/result identity mismatch: " + ", ".join(mismatches)
            )

        if recording is not None:
            if recording.updated_at < lifecycle.started_at:
                raise LifecycleIntegrityError(
                    "recording heartbeat predates lifecycle start"
                )
            if recording.updated_at > observed_at:
                raise LifecycleIntegrityError(
                    "recording heartbeat is later than observation time"
                )

        if current.state is TrialLifecycleEventState.TERMINAL:
            if result is None:
                raise LifecycleIntegrityError(
                    "terminal lifecycle is missing result.json"
                )
            if result.finished_at is None:
                raise LifecycleIntegrityError("terminal result is missing finished_at")
            projection = lifecycle.terminal_result
            if projection is None:
                raise LifecycleIntegrityError(
                    "terminal lifecycle is missing result projection"
                )
            actual_codes = list(
                dict.fromkeys(failure.code for failure in result.failures)
            )
            if (
                projection.status != result.status
                or projection.failure_codes != actual_codes
                or projection.finished_at != result.finished_at
            ):
                raise LifecycleIntegrityError(
                    "terminal lifecycle/result projection mismatch"
                )
            return TrialLifecycleView(
                state=TrialLifecycleClassification.TERMINAL,
                phase=current.phase,
                event_at=current.occurred_at,
                deadline_at=None,
                heartbeat_at=lifecycle.heartbeat_at,
                heartbeat_expires_at=None,
                recording_heartbeat_at=(
                    recording.updated_at if recording is not None else None
                ),
                result_available=True,
                result_status=result.status,
            )

        if result is not None:
            if current.state is not TrialLifecycleEventState.TEARDOWN:
                raise LifecycleIntegrityError(
                    "result.json exists before structured teardown"
                )
            if result.finished_at is None:
                raise LifecycleIntegrityError(
                    "persisted teardown result is missing finished_at"
                )

        if current.deadline_at is not None and observed_at > current.deadline_at:
            classification = TrialLifecycleClassification.HUNG
        else:
            lifecycle_active = (
                lifecycle.heartbeat_expires_at is not None
                and observed_at <= lifecycle.heartbeat_expires_at
            )
            recording_active = (
                current.state is TrialLifecycleEventState.RUNNING
                and recording is not None
                and recording.status in {"previewing", "recording"}
                and observed_at
                <= recording.updated_at
                + timedelta(seconds=lifecycle.stale_after_seconds)
            )
            if not lifecycle_active and not recording_active:
                classification = TrialLifecycleClassification.STALE
            else:
                classification = TrialLifecycleClassification(current.state.value)

        return TrialLifecycleView(
            state=classification,
            phase=current.phase,
            event_at=current.occurred_at,
            deadline_at=current.deadline_at,
            heartbeat_at=lifecycle.heartbeat_at,
            heartbeat_expires_at=lifecycle.heartbeat_expires_at,
            recording_heartbeat_at=(
                recording.updated_at if recording is not None else None
            ),
            result_available=result is not None,
            result_status=result.status if result is not None else None,
        )
    except LifecycleIntegrityError:
        raise
    except (TypeError, ValueError) as error:
        raise LifecycleIntegrityError(str(error)) from error
