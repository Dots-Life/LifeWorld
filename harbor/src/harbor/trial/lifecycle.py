"""Authoritative, controller-owned trial lifecycle records.

``result.json`` is intentionally terminal-only because job resume treats its
presence as completion. Live observability therefore has its own atomic
artifact. This module owns that artifact and its transition invariants; UI
consumers may classify it, but must never reconstruct phases from file mtimes.
"""

from __future__ import annotations

import math
import os
import threading
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from pathlib import Path
from typing import Self
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from harbor.models.trial.outcome import TrialStatus


class TrialLifecycleEventState(StrEnum):
    """Persisted controller transitions.

    ``hung`` and ``stale`` are observation-time classifications: a process that
    is hung or gone cannot be relied on to persist another transition.
    """

    RUNNING = "running"
    AGENT_COMPLETED = "agent_completed"
    TEARDOWN = "teardown"
    TERMINAL = "terminal"


class TrialLifecyclePhase(StrEnum):
    INITIALIZING = "initializing"
    ENVIRONMENT_SETUP = "environment_setup"
    AGENT_SETUP = "agent_setup"
    BEFORE_AGENT = "before_agent"
    AGENT_EXECUTION = "agent_execution"
    TERMINAL_OBSERVED = "terminal_observed"
    POST_AGENT_ENVIRONMENT = "post_agent_environment"
    AGENT_ARTIFACTS = "agent_artifacts"
    VERIFICATION = "verification"
    ARTIFACT_COLLECTION = "artifact_collection"
    BEFORE_CLEANUP_HOOK = "before_cleanup_hook"
    ENVIRONMENT_CLEANUP = "environment_cleanup"
    MODEL_EVIDENCE = "model_evidence"
    RESULT_PERSISTENCE = "result_persistence"
    END_HOOK = "end_hook"
    COMPLETE = "complete"


_PHASE_STATES: dict[TrialLifecyclePhase, TrialLifecycleEventState] = {
    TrialLifecyclePhase.INITIALIZING: TrialLifecycleEventState.RUNNING,
    TrialLifecyclePhase.ENVIRONMENT_SETUP: TrialLifecycleEventState.RUNNING,
    TrialLifecyclePhase.AGENT_SETUP: TrialLifecycleEventState.RUNNING,
    TrialLifecyclePhase.BEFORE_AGENT: TrialLifecycleEventState.RUNNING,
    TrialLifecyclePhase.AGENT_EXECUTION: TrialLifecycleEventState.RUNNING,
    TrialLifecyclePhase.TERMINAL_OBSERVED: TrialLifecycleEventState.AGENT_COMPLETED,
    TrialLifecyclePhase.POST_AGENT_ENVIRONMENT: (
        TrialLifecycleEventState.AGENT_COMPLETED
    ),
    TrialLifecyclePhase.AGENT_ARTIFACTS: TrialLifecycleEventState.AGENT_COMPLETED,
    TrialLifecyclePhase.VERIFICATION: TrialLifecycleEventState.AGENT_COMPLETED,
    TrialLifecyclePhase.ARTIFACT_COLLECTION: (TrialLifecycleEventState.AGENT_COMPLETED),
    TrialLifecyclePhase.BEFORE_CLEANUP_HOOK: TrialLifecycleEventState.TEARDOWN,
    TrialLifecyclePhase.ENVIRONMENT_CLEANUP: TrialLifecycleEventState.TEARDOWN,
    TrialLifecyclePhase.MODEL_EVIDENCE: TrialLifecycleEventState.TEARDOWN,
    TrialLifecyclePhase.RESULT_PERSISTENCE: TrialLifecycleEventState.TEARDOWN,
    TrialLifecyclePhase.END_HOOK: TrialLifecycleEventState.TEARDOWN,
    TrialLifecyclePhase.COMPLETE: TrialLifecycleEventState.TERMINAL,
}

_ALLOWED_PHASE_TRANSITIONS: dict[
    TrialLifecyclePhase, frozenset[TrialLifecyclePhase]
] = {
    TrialLifecyclePhase.INITIALIZING: frozenset(
        {
            TrialLifecyclePhase.ENVIRONMENT_SETUP,
            TrialLifecyclePhase.BEFORE_CLEANUP_HOOK,
        }
    ),
    TrialLifecyclePhase.ENVIRONMENT_SETUP: frozenset(
        {
            TrialLifecyclePhase.AGENT_SETUP,
            TrialLifecyclePhase.BEFORE_AGENT,
            TrialLifecyclePhase.BEFORE_CLEANUP_HOOK,
        }
    ),
    TrialLifecyclePhase.AGENT_SETUP: frozenset(
        {
            TrialLifecyclePhase.BEFORE_AGENT,
            TrialLifecyclePhase.BEFORE_CLEANUP_HOOK,
        }
    ),
    TrialLifecyclePhase.BEFORE_AGENT: frozenset(
        {
            TrialLifecyclePhase.AGENT_EXECUTION,
            TrialLifecyclePhase.POST_AGENT_ENVIRONMENT,
            TrialLifecyclePhase.AGENT_ARTIFACTS,
            TrialLifecyclePhase.BEFORE_CLEANUP_HOOK,
        }
    ),
    TrialLifecyclePhase.AGENT_EXECUTION: frozenset(
        {
            TrialLifecyclePhase.TERMINAL_OBSERVED,
            TrialLifecyclePhase.POST_AGENT_ENVIRONMENT,
            TrialLifecyclePhase.BEFORE_CLEANUP_HOOK,
        }
    ),
    TrialLifecyclePhase.TERMINAL_OBSERVED: frozenset(
        {
            TrialLifecyclePhase.POST_AGENT_ENVIRONMENT,
            TrialLifecyclePhase.BEFORE_CLEANUP_HOOK,
        }
    ),
    TrialLifecyclePhase.POST_AGENT_ENVIRONMENT: frozenset(
        {
            TrialLifecyclePhase.AGENT_ARTIFACTS,
            TrialLifecyclePhase.BEFORE_CLEANUP_HOOK,
        }
    ),
    TrialLifecyclePhase.AGENT_ARTIFACTS: frozenset(
        {
            TrialLifecyclePhase.VERIFICATION,
            TrialLifecyclePhase.ARTIFACT_COLLECTION,
            TrialLifecyclePhase.BEFORE_CLEANUP_HOOK,
        }
    ),
    TrialLifecyclePhase.VERIFICATION: frozenset(
        {
            TrialLifecyclePhase.ARTIFACT_COLLECTION,
            TrialLifecyclePhase.BEFORE_CLEANUP_HOOK,
        }
    ),
    TrialLifecyclePhase.ARTIFACT_COLLECTION: frozenset(
        {TrialLifecyclePhase.BEFORE_CLEANUP_HOOK}
    ),
    TrialLifecyclePhase.BEFORE_CLEANUP_HOOK: frozenset(
        {TrialLifecyclePhase.ENVIRONMENT_CLEANUP}
    ),
    TrialLifecyclePhase.ENVIRONMENT_CLEANUP: frozenset(
        {TrialLifecyclePhase.MODEL_EVIDENCE, TrialLifecyclePhase.RESULT_PERSISTENCE}
    ),
    TrialLifecyclePhase.MODEL_EVIDENCE: frozenset(
        {TrialLifecyclePhase.RESULT_PERSISTENCE}
    ),
    TrialLifecyclePhase.RESULT_PERSISTENCE: frozenset({TrialLifecyclePhase.END_HOOK}),
    TrialLifecyclePhase.END_HOOK: frozenset({TrialLifecyclePhase.COMPLETE}),
    TrialLifecyclePhase.COMPLETE: frozenset(),
}


def _require_aware(value: datetime, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware")
    return value


class _StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class TrialLifecycleIdentity(_StrictModel):
    result_id: UUID
    trial_name: str = Field(min_length=1)
    task_name: str = Field(min_length=1)
    source: str | None = None
    agent_name: str = Field(min_length=1)
    model_provider: str | None = None
    model_name: str | None = None


class TrialLifecycleEvent(_StrictModel):
    sequence: int = Field(ge=1)
    state: TrialLifecycleEventState
    phase: TrialLifecyclePhase
    occurred_at: datetime
    deadline_at: datetime | None = None

    @field_validator("occurred_at")
    @classmethod
    def _occurred_at_is_aware(cls, value: datetime) -> datetime:
        return _require_aware(value, "occurred_at")

    @field_validator("deadline_at")
    @classmethod
    def _deadline_at_is_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None:
            _require_aware(value, "deadline_at")
        return value

    @model_validator(mode="after")
    def _validate_event(self) -> Self:
        if _PHASE_STATES[self.phase] is not self.state:
            raise ValueError(
                f"phase {self.phase.value!r} cannot use state {self.state.value!r}"
            )
        if self.deadline_at is not None and self.deadline_at <= self.occurred_at:
            raise ValueError("deadline_at must be later than occurred_at")
        if self.state is TrialLifecycleEventState.TERMINAL and (
            self.deadline_at is not None
        ):
            raise ValueError("terminal events cannot have a deadline")
        return self


class TrialLifecycleTerminalResult(_StrictModel):
    status: TrialStatus | None
    failure_codes: list[str]
    finished_at: datetime

    @field_validator("finished_at")
    @classmethod
    def _finished_at_is_aware(cls, value: datetime) -> datetime:
        return _require_aware(value, "finished_at")

    @field_validator("failure_codes")
    @classmethod
    def _failure_codes_are_owned(cls, value: list[str]) -> list[str]:
        if any(not code for code in value):
            raise ValueError("failure_codes must not contain empty values")
        if len(set(value)) != len(value):
            raise ValueError("failure_codes must not contain duplicates")
        return value


class TrialLifecycleRecord(_StrictModel):
    """The complete lifecycle snapshot written to ``lifecycle.json``."""

    kind: str = Field(pattern=r"^trial_lifecycle$")
    identity: TrialLifecycleIdentity
    started_at: datetime
    stale_after_seconds: float = Field(gt=0)
    heartbeat_at: datetime
    heartbeat_expires_at: datetime | None
    events: list[TrialLifecycleEvent] = Field(min_length=1)
    terminal_result: TrialLifecycleTerminalResult | None = None

    @field_validator("started_at", "heartbeat_at")
    @classmethod
    def _timestamps_are_aware(cls, value: datetime) -> datetime:
        return _require_aware(value, "lifecycle timestamp")

    @field_validator("heartbeat_expires_at")
    @classmethod
    def _expiry_is_aware(cls, value: datetime | None) -> datetime | None:
        if value is not None:
            _require_aware(value, "heartbeat_expires_at")
        return value

    @model_validator(mode="after")
    def _validate_record(self) -> Self:
        if not math.isfinite(self.stale_after_seconds):
            raise ValueError("stale_after_seconds must be finite")
        if self.events[0].state is not TrialLifecycleEventState.RUNNING:
            raise ValueError("the first lifecycle event must be running")
        if self.events[0].phase is not TrialLifecyclePhase.INITIALIZING:
            raise ValueError("the first lifecycle phase must be initializing")
        if self.events[0].occurred_at != self.started_at:
            raise ValueError("the first lifecycle event must occur at started_at")

        ranks = {
            TrialLifecycleEventState.RUNNING: 0,
            TrialLifecycleEventState.AGENT_COMPLETED: 1,
            TrialLifecycleEventState.TEARDOWN: 2,
            TrialLifecycleEventState.TERMINAL: 3,
        }
        previous_at = self.started_at
        previous_rank = 0
        previous_phase: TrialLifecyclePhase | None = None
        for expected_sequence, event in enumerate(self.events, start=1):
            if event.sequence != expected_sequence:
                raise ValueError("lifecycle event sequences must be contiguous")
            if event.occurred_at < previous_at:
                raise ValueError("lifecycle event timestamps must be monotonic")
            rank = ranks[event.state]
            if rank < previous_rank:
                raise ValueError("lifecycle states cannot move backwards")
            if rank - previous_rank > 1 and not (previous_rank == 0 and rank == 2):
                raise ValueError("lifecycle states cannot skip an owned transition")
            if (
                previous_phase is not None
                and event.phase not in _ALLOWED_PHASE_TRANSITIONS[previous_phase]
            ):
                raise ValueError(
                    "illegal lifecycle phase transition: "
                    f"{previous_phase.value} -> {event.phase.value}"
                )
            previous_at = event.occurred_at
            previous_rank = rank
            previous_phase = event.phase

        current = self.events[-1]
        if self.heartbeat_at < current.occurred_at:
            raise ValueError("heartbeat_at cannot precede the current event")
        if current.state is TrialLifecycleEventState.TERMINAL:
            if self.heartbeat_expires_at is not None:
                raise ValueError("terminal lifecycle heartbeat cannot expire")
            if self.terminal_result is None:
                raise ValueError("terminal lifecycle requires terminal_result")
            if self.terminal_result.finished_at > current.occurred_at:
                raise ValueError(
                    "terminal result cannot finish after the terminal event"
                )
            if self.terminal_result.finished_at < self.started_at:
                raise ValueError("terminal result cannot finish before lifecycle start")
        else:
            if self.heartbeat_expires_at is None:
                raise ValueError("non-terminal lifecycle requires heartbeat expiry")
            if self.heartbeat_expires_at <= self.heartbeat_at:
                raise ValueError("heartbeat expiry must be later than heartbeat_at")
            if self.terminal_result is not None:
                raise ValueError("non-terminal lifecycle cannot have terminal_result")
        return self

    @property
    def current_event(self) -> TrialLifecycleEvent:
        return self.events[-1]


def _atomic_write_record(path: Path, record: TrialLifecycleRecord) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            stream.write(record.model_dump_json(indent=2) + "\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


class TrialLifecycleRecorder:
    """Thread-safe owner of one trial's lifecycle snapshot."""

    def __init__(
        self,
        path: Path,
        *,
        identity: TrialLifecycleIdentity,
        started_at: datetime,
        stale_after_seconds: float,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        if not math.isfinite(stale_after_seconds) or stale_after_seconds <= 0:
            raise ValueError("stale_after_seconds must be a positive finite number")
        self._path = path
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.Lock()
        started_at = _require_aware(started_at, "started_at")
        self._record = TrialLifecycleRecord(
            kind="trial_lifecycle",
            identity=identity,
            started_at=started_at,
            stale_after_seconds=stale_after_seconds,
            heartbeat_at=started_at,
            heartbeat_expires_at=started_at + timedelta(seconds=stale_after_seconds),
            events=[
                TrialLifecycleEvent(
                    sequence=1,
                    state=TrialLifecycleEventState.RUNNING,
                    phase=TrialLifecyclePhase.INITIALIZING,
                    occurred_at=started_at,
                )
            ],
        )
        _atomic_write_record(self._path, self._record)

    def transition(
        self,
        state: TrialLifecycleEventState,
        phase: TrialLifecyclePhase,
        *,
        timeout_seconds: float | None = None,
        terminal_result: TrialLifecycleTerminalResult | None = None,
        occurred_at: datetime | None = None,
    ) -> TrialLifecycleRecord:
        if timeout_seconds is not None and (
            not math.isfinite(timeout_seconds) or timeout_seconds <= 0
        ):
            raise ValueError("timeout_seconds must be a positive finite number")
        with self._lock:
            current = self._record.current_event
            if current.state is TrialLifecycleEventState.TERMINAL:
                raise RuntimeError("terminal lifecycle cannot transition")
            now = _require_aware(
                occurred_at if occurred_at is not None else self._clock(),
                "lifecycle clock",
            )
            if now < self._record.heartbeat_at:
                raise RuntimeError("lifecycle clock moved backwards")
            deadline = (
                now + timedelta(seconds=timeout_seconds)
                if timeout_seconds is not None
                else None
            )
            event = TrialLifecycleEvent(
                sequence=len(self._record.events) + 1,
                state=state,
                phase=phase,
                occurred_at=now,
                deadline_at=deadline,
            )
            expires = (
                None
                if state is TrialLifecycleEventState.TERMINAL
                else now + timedelta(seconds=self._record.stale_after_seconds)
            )
            candidate = self._record.model_copy(
                update={
                    "events": [*self._record.events, event],
                    "heartbeat_at": now,
                    "heartbeat_expires_at": expires,
                    "terminal_result": terminal_result,
                }
            )
            candidate = TrialLifecycleRecord.model_validate(candidate.model_dump())
            _atomic_write_record(self._path, candidate)
            self._record = candidate
            return candidate.model_copy(deep=True)

    def reconcile_terminal_result(
        self, terminal_result: TrialLifecycleTerminalResult
    ) -> None:
        """Publish late cleanup evidence without restarting a terminal lifecycle."""
        with self._lock:
            if (
                self._record.current_event.state
                is not TrialLifecycleEventState.TERMINAL
            ):
                raise RuntimeError(
                    "cleanup reconciliation requires a terminal lifecycle"
                )
            current = self._record.terminal_result
            if current is None or terminal_result.finished_at != current.finished_at:
                raise RuntimeError(
                    "cleanup reconciliation cannot change the Trial completion time"
                )
            if current == terminal_result:
                return
            candidate = self._record.model_copy(
                update={"terminal_result": terminal_result}
            )
            candidate = TrialLifecycleRecord.model_validate(candidate.model_dump())
            _atomic_write_record(self._path, candidate)
            self._record = candidate

    def heartbeat(self) -> TrialLifecycleRecord:
        with self._lock:
            if self._record.current_event.state is TrialLifecycleEventState.TERMINAL:
                return self._record.model_copy(deep=True)
            now = _require_aware(self._clock(), "lifecycle clock")
            if now < self._record.heartbeat_at:
                raise RuntimeError("lifecycle clock moved backwards")
            candidate = self._record.model_copy(
                update={
                    "heartbeat_at": now,
                    "heartbeat_expires_at": now
                    + timedelta(seconds=self._record.stale_after_seconds),
                }
            )
            candidate = TrialLifecycleRecord.model_validate(candidate.model_dump())
            _atomic_write_record(self._path, candidate)
            self._record = candidate
            return candidate.model_copy(deep=True)

    def snapshot(self) -> TrialLifecycleRecord:
        with self._lock:
            return self._record.model_copy(deep=True)
