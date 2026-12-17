"""Deterministic discrete-event scheduler for future kernel commands."""

from __future__ import annotations

import heapq
from dataclasses import dataclass
from typing import Any

from .commands import CommandEnvelope, ScheduleRequest


@dataclass(frozen=True)
class ScheduledCommand:
    schedule_id: str
    due_sec: int
    priority: int
    sequence: int
    owner_system: str
    command: CommandEnvelope
    dedupe_key: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "schedule_id": self.schedule_id,
            "due_sec": self.due_sec,
            "priority": self.priority,
            "sequence": self.sequence,
            "owner_system": self.owner_system,
            "command": self.command.as_dict(),
            "dedupe_key": self.dedupe_key,
        }

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "ScheduledCommand":
        data = dict(value)
        data["command"] = CommandEnvelope.from_dict(data["command"])
        return cls(**data)


class TemporalScheduler:
    """A serializable priority queue with deterministic tie-breaking."""

    def __init__(self) -> None:
        self._heap: list[tuple[int, int, int, str]] = []
        self._scheduled: dict[str, ScheduledCommand] = {}
        self._dedupe: dict[str, str] = {}
        self._sequence = 0
        self._replaying = False
        self.before_change = None

    def schedule(self, request: ScheduleRequest) -> ScheduledCommand:
        if self.before_change is not None:
            self.before_change()
        if self._replaying:
            existing_id = (
                self._dedupe.get(request.dedupe_key) if request.dedupe_key else None
            )
            existing = self._scheduled.get(existing_id or "")
            if existing is not None:
                return existing
            return ScheduledCommand(
                request.schedule_id,
                request.due_sec,
                request.priority,
                self._sequence,
                request.owner_system,
                request.command,
                request.dedupe_key,
            )
        if request.dedupe_key:
            existing_id = self._dedupe.get(request.dedupe_key)
            existing = self._scheduled.get(existing_id or "")
            if existing is not None:
                return existing
        scheduled = ScheduledCommand(
            schedule_id=request.schedule_id,
            due_sec=request.due_sec,
            priority=request.priority,
            sequence=self._sequence,
            owner_system=request.owner_system,
            command=request.command,
            dedupe_key=request.dedupe_key,
        )
        self._sequence += 1
        self._scheduled[scheduled.schedule_id] = scheduled
        if scheduled.dedupe_key:
            self._dedupe[scheduled.dedupe_key] = scheduled.schedule_id
        heapq.heappush(
            self._heap,
            (
                scheduled.due_sec,
                scheduled.priority,
                scheduled.sequence,
                scheduled.schedule_id,
            ),
        )
        return scheduled

    def replay_add(self, value: dict[str, Any]) -> ScheduledCommand:
        scheduled = ScheduledCommand.from_dict(value)
        self._scheduled[scheduled.schedule_id] = scheduled
        if scheduled.dedupe_key:
            self._dedupe[scheduled.dedupe_key] = scheduled.schedule_id
        heapq.heappush(
            self._heap,
            (
                scheduled.due_sec,
                scheduled.priority,
                scheduled.sequence,
                scheduled.schedule_id,
            ),
        )
        self._sequence = max(self._sequence, scheduled.sequence + 1)
        return scheduled

    def begin_replay(self) -> None:
        self._replaying = True

    def end_replay(self) -> None:
        self._replaying = False

    def cancel(self, schedule_id: str) -> bool:
        if self.before_change is not None:
            self.before_change()
        scheduled = self._scheduled.pop(schedule_id, None)
        if scheduled is None:
            return False
        if scheduled.dedupe_key:
            self._dedupe.pop(scheduled.dedupe_key, None)
        return True

    def next_due_sec(self) -> int | None:
        self._discard_stale()
        return self._heap[0][0] if self._heap else None

    def due(self, now_sec: int) -> tuple[ScheduledCommand, ...]:
        """Return due work without consuming it; commit owns acknowledgement."""
        return tuple(item for item in self.pending() if item.due_sec <= now_sec)

    def pop_due(self, now_sec: int) -> list[ScheduledCommand]:
        due: list[ScheduledCommand] = []
        self._discard_stale()
        while self._heap and self._heap[0][0] <= now_sec:
            _due_sec, _priority, _sequence, schedule_id = heapq.heappop(self._heap)
            scheduled = self._scheduled.pop(schedule_id, None)
            if scheduled is None:
                continue
            if scheduled.dedupe_key:
                self._dedupe.pop(scheduled.dedupe_key, None)
            due.append(scheduled)
            self._discard_stale()
        return due

    def pending(self) -> tuple[ScheduledCommand, ...]:
        return tuple(
            sorted(
                self._scheduled.values(),
                key=lambda item: (item.due_sec, item.priority, item.sequence),
            )
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "sequence": self._sequence,
            "scheduled": [item.as_dict() for item in self.pending()],
        }

    def restore(self, state: dict[str, Any]) -> None:
        self._heap.clear()
        self._scheduled.clear()
        self._dedupe.clear()
        self._sequence = int(state.get("sequence", 0))
        for row in state.get("scheduled", []):
            scheduled = ScheduledCommand.from_dict(row)
            self._scheduled[scheduled.schedule_id] = scheduled
            if scheduled.dedupe_key:
                self._dedupe[scheduled.dedupe_key] = scheduled.schedule_id
            heapq.heappush(
                self._heap,
                (
                    scheduled.due_sec,
                    scheduled.priority,
                    scheduled.sequence,
                    scheduled.schedule_id,
                ),
            )
            self._sequence = max(self._sequence, scheduled.sequence + 1)

    def _discard_stale(self) -> None:
        while self._heap and self._heap[0][3] not in self._scheduled:
            heapq.heappop(self._heap)
