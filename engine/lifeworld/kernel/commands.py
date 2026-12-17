"""Typed command, scheduling, and effect envelopes used by the World Kernel."""

from __future__ import annotations

from lifeworld.core.identifiers import new_identifier

import json
from copy import deepcopy
from dataclasses import asdict, dataclass, field
from typing import Any

from ..core.events import Event


COMMAND_SCHEMA_ID = "lifeworld.command"


def _json_object(value: dict[str, Any], label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise TypeError(f"{label} must be an object")
    try:
        json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{label} must be JSON-serializable") from exc
    return deepcopy(value)


@dataclass(frozen=True)
class CommandEnvelope:
    kind: str
    payload: dict[str, Any]
    actor_ref: str = ""
    source: str = "kernel"
    aggregate_ref: str = ""
    authorization: dict[str, Any] = field(default_factory=dict)
    expected_revision: int | None = None
    command_id: str = field(default_factory=lambda: new_identifier())
    idempotency_key: str = ""
    causal_chain_id: str = ""
    correlation_id: str = ""
    schema_id: str = COMMAND_SCHEMA_ID

    def __post_init__(self) -> None:
        if self.schema_id != COMMAND_SCHEMA_ID:
            raise ValueError("unsupported command schema")
        if not self.kind:
            raise ValueError("command kind is required")
        object.__setattr__(
            self, "payload", _json_object(self.payload, "command payload")
        )
        object.__setattr__(
            self, "authorization", _json_object(self.authorization, "authorization")
        )
        if self.expected_revision is not None and self.expected_revision < 0:
            raise ValueError("expected_revision cannot be negative")

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, value: dict[str, Any]) -> "CommandEnvelope":
        return cls(**dict(value))


@dataclass(frozen=True)
class ScheduleRequest:
    due_sec: int
    command: CommandEnvelope
    owner_system: str
    priority: int = 100
    dedupe_key: str = ""
    schedule_id: str = field(default_factory=lambda: new_identifier())

    def __post_init__(self) -> None:
        if self.due_sec < 0:
            raise ValueError("due_sec cannot be negative")
        if not self.owner_system:
            raise ValueError("owner_system is required")


@dataclass(frozen=True)
class EffectRequest:
    """A post-commit request delivered through the transactional outbox."""

    kind: str
    payload: dict[str, Any]
    destination: str
    dedupe_key: str = ""
    not_before_sec: int = 0
    effect_id: str = field(default_factory=lambda: new_identifier())

    def __post_init__(self) -> None:
        if not self.kind or not self.destination:
            raise ValueError("effect kind and destination are required")
        if self.not_before_sec < 0:
            raise ValueError("not_before_sec cannot be negative")
        object.__setattr__(
            self, "payload", _json_object(self.payload, "effect payload")
        )


@dataclass(frozen=True)
class CommandPlan:
    result: dict[str, Any] = field(default_factory=dict)
    events: tuple[Event, ...] = ()
    schedules: tuple[ScheduleRequest, ...] = ()
    changed_refs: tuple[str, ...] = ()
    effects: tuple[EffectRequest, ...] = ()

    def __post_init__(self) -> None:
        object.__setattr__(self, "result", _json_object(self.result, "command result"))
        object.__setattr__(self, "events", tuple(self.events))
        object.__setattr__(self, "schedules", tuple(self.schedules))
        object.__setattr__(self, "changed_refs", tuple(self.changed_refs))
        object.__setattr__(self, "effects", tuple(self.effects))
