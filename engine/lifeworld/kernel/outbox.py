"""Transactional outbox for post-commit external effects."""

from __future__ import annotations

from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict, dataclass
from typing import Any

from .commands import EffectRequest


@dataclass
class OutboxMessage:
    effect_id: str
    kind: str
    payload: dict[str, Any]
    destination: str
    dedupe_key: str
    not_before_sec: int
    status: str = "pending"
    delivered_at_sec: int | None = None


class TransactionalOutbox:
    def __init__(self) -> None:
        self._messages: dict[str, OutboxMessage] = {}
        self._dedupe: dict[str, str] = {}
        self._handlers: dict[str, Callable[[OutboxMessage], None]] = {}

    def register_handler(
        self, destination: str, handler: Callable[[OutboxMessage], None]
    ) -> None:
        if destination in self._handlers:
            raise ValueError(f"outbox destination already registered: {destination}")
        self._handlers[destination] = handler

    def enqueue(self, request: EffectRequest) -> OutboxMessage:
        message = OutboxMessage(
            request.effect_id,
            request.kind,
            deepcopy(request.payload),
            request.destination,
            request.dedupe_key,
            request.not_before_sec,
        )
        existing = self._messages.get(message.effect_id)
        if existing is not None:
            if asdict(existing) != asdict(message):
                raise ValueError(
                    f"outbox effect_id identity conflict: {message.effect_id}"
                )
            return deepcopy(existing)
        if message.dedupe_key and message.dedupe_key in self._dedupe:
            existing_id = self._dedupe[message.dedupe_key]
            existing = self._messages[existing_id]
            if asdict(existing) != asdict(message):
                raise ValueError(
                    f"outbox dedupe identity conflict: {message.dedupe_key}"
                )
            return deepcopy(existing)
        self._messages[message.effect_id] = message
        if message.dedupe_key:
            self._dedupe[message.dedupe_key] = message.effect_id
        return deepcopy(message)

    def next_due_sec(self) -> int | None:
        values = [
            message.not_before_sec
            for message in self._messages.values()
            if message.status == "pending"
        ]
        return min(values) if values else None

    def deliver_due(self, now_sec: int) -> list[OutboxMessage]:
        delivered: list[OutboxMessage] = []
        pending = sorted(
            (
                message
                for message in self._messages.values()
                if message.status == "pending" and message.not_before_sec <= now_sec
            ),
            key=lambda item: (item.not_before_sec, item.effect_id),
        )
        for message in pending:
            handler = self._handlers.get(message.destination)
            if handler is None:
                raise RuntimeError(
                    f"unregistered outbox destination: {message.destination}"
                )
            handler(deepcopy(message))
            message.status = "delivered"
            message.delivered_at_sec = now_sec
            delivered.append(deepcopy(message))
        return delivered

    def snapshot(self) -> dict[str, Any]:
        return {
            "messages": [asdict(message) for message in self._messages.values()],
            "dedupe": dict(self._dedupe),
        }

    def restore(self, state: dict[str, Any]) -> None:
        if type(state) is not dict or set(state) != {"messages", "dedupe"}:
            raise ValueError("invalid outbox snapshot fields")
        if type(state["messages"]) is not list or type(state["dedupe"]) is not dict:
            raise ValueError("invalid outbox snapshot collections")
        messages: dict[str, OutboxMessage] = {}
        expected_fields = {
            "effect_id",
            "kind",
            "payload",
            "destination",
            "dedupe_key",
            "not_before_sec",
            "status",
            "delivered_at_sec",
        }
        for row in state["messages"]:
            if type(row) is not dict or set(row) != expected_fields:
                raise ValueError("invalid outbox message snapshot")
            for field_name in (
                "effect_id",
                "kind",
                "destination",
                "dedupe_key",
                "status",
            ):
                if type(row[field_name]) is not str:
                    raise ValueError(f"outbox {field_name} must be an exact string")
            if type(row["payload"]) is not dict:
                raise ValueError("outbox payload must be an exact object")
            not_before_sec = row["not_before_sec"]
            if type(not_before_sec) is not int or not_before_sec < 0:
                raise ValueError("outbox not_before_sec must be non-negative")
            delivered_at_sec = row["delivered_at_sec"]
            if delivered_at_sec is not None and (
                type(delivered_at_sec) is not int or delivered_at_sec < 0
            ):
                raise ValueError("outbox delivered_at_sec must be non-negative")
            message = OutboxMessage(**deepcopy(row))
            if not message.effect_id or message.effect_id in messages:
                raise ValueError("outbox effect_id must be unique and non-empty")
            if message.status not in {"pending", "delivered"}:
                raise ValueError("invalid outbox delivery status")
            if (message.status == "pending") != (message.delivered_at_sec is None):
                raise ValueError("outbox delivery status/time mismatch")
            messages[message.effect_id] = message
        dedupe: dict[str, str] = {}
        for key, effect_id in state["dedupe"].items():
            if type(key) is not str or not key or type(effect_id) is not str:
                raise ValueError("invalid outbox dedupe receipt")
            if effect_id not in messages or messages[effect_id].dedupe_key != key:
                raise ValueError("outbox dedupe receipt does not match its effect")
            dedupe[key] = effect_id
        expected_dedupe = {
            message.dedupe_key: message.effect_id
            for message in messages.values()
            if message.dedupe_key
        }
        if dedupe != expected_dedupe:
            raise ValueError("outbox dedupe receipts are incomplete")
        self._messages = messages
        self._dedupe = dedupe
