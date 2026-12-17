"""Authoritative commit journal and immutable domain event history."""

from __future__ import annotations

from copy import deepcopy
import json
from typing import Any

from ..core.commit_envelope import KernelCommitCandidate
from ..core.events import Event


def _copy_json_rows(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    # Published envelopes have already crossed KernelCommitCandidate's finite
    # JSON boundary. A JSON round-trip detaches this large homogeneous history
    # without deepcopy's per-object Python traversal and memo table.
    return json.loads(json.dumps(rows, ensure_ascii=False, allow_nan=False, separators=(",", ":")))


class EventStore:
    """Authoritative commit journal.

    Commit envelopes are the sole persisted copy of events. Snapshots use the
    one current project schema and are rejected if their contract differs.
    """

    schema_id = "lifeworld.event-store"

    def __init__(self) -> None:
        self._commits: list[dict[str, Any]] = []
        # Rebuilt from the authoritative journal on restore; never persisted.
        self._commit_ids: set[str] = set()
        self._staged: list[dict[str, Any]] | None = None
        self._active_commit_id = ""
        self._active_commit_seq = -1
        self._next_commit_seq = 0

    def begin(self, commit_id: str) -> int:
        if self._staged is not None:
            raise RuntimeError("nested event-store transaction")
        self._active_commit_id = commit_id
        self._active_commit_seq = self._next_commit_seq
        self._staged = []
        return self._active_commit_seq

    def record(self, event: Event) -> None:
        row = event.to_dict()
        if self._staged is not None:
            self._staged.append(row)
            return
        commit_seq = self._next_commit_seq
        row["commit_id"] = row.get("commit_id") or f"external:{row.get('event_id')}"
        row["commit_seq"] = commit_seq
        candidate = KernelCommitCandidate.from_mapping(
            {
                "commit_id": row["commit_id"],
                "commit_seq": commit_seq,
                "events": [deepcopy(row)],
                "schedules": [],
                "effects": [],
                "revision_updates": {},
                "receipt": None,
                "consumed_schedule_ids": [],
                "world_sec": int(row.get("at_sec", 0)),
            },
            expected_commit_seq=commit_seq,
        )
        if candidate.commit_id in self._commit_ids:
            raise RuntimeError("EventStore commit_id must be globally unique")
        self._commits.append(candidate.as_dict())
        self._commit_ids.add(candidate.commit_id)
        self._next_commit_seq += 1

    def prepare_commit(
        self,
        *,
        schedules: list[dict[str, Any]],
        effects: list[dict[str, Any]],
        revision_updates: dict[str, int],
        receipt: dict[str, Any] | None,
        consumed_schedule_ids: tuple[str, ...] = (),
        world_sec: int = 0,
    ) -> KernelCommitCandidate:
        """Build a detached commit without changing any authoritative index."""
        if self._staged is None:
            raise RuntimeError("event-store transaction not active")
        return KernelCommitCandidate.from_mapping(
            {
                "commit_id": self._active_commit_id,
                "commit_seq": self._active_commit_seq,
                "events": deepcopy(self._staged),
                "schedules": deepcopy(schedules),
                "effects": deepcopy(effects),
                "revision_updates": dict(revision_updates),
                "receipt": deepcopy(receipt),
                "consumed_schedule_ids": list(consumed_schedule_ids),
                "world_sec": world_sec,
            },
            expected_commit_id=self._active_commit_id,
            expected_commit_seq=self._active_commit_seq,
        )

    def install(self, candidate: KernelCommitCandidate) -> dict[str, Any]:
        """Publish one prepared candidate as the EventStore-derived index."""
        if self._staged is None:
            raise RuntimeError("event-store transaction not active")
        if not isinstance(candidate, KernelCommitCandidate):
            raise TypeError("EventStore install requires a KernelCommitCandidate")
        validated = KernelCommitCandidate.from_mapping(
            candidate.as_dict(),
            expected_commit_id=self._active_commit_id,
            expected_commit_seq=self._active_commit_seq,
        )
        commit = validated.as_dict()
        canonical_staging = json.loads(
            json.dumps(
                self._staged,
                ensure_ascii=False,
                allow_nan=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        )
        if commit["events"] != canonical_staging:
            raise RuntimeError("prepared commit does not match EventStore staging")
        if candidate.commit_id in self._commit_ids:
            raise RuntimeError("EventStore commit_id must be globally unique")
        self._commits.append(commit)
        self._commit_ids.add(candidate.commit_id)
        self._next_commit_seq = self._active_commit_seq + 1
        self._clear_transaction()
        return deepcopy(commit)

    def staged_events(self) -> tuple[dict[str, Any], ...]:
        """Return diagnostics for the active, not-yet-authoritative attempt."""
        return tuple(deepcopy(self._staged or []))

    def abandon(self) -> None:
        """Discard journal staging after the World has entered FAULTED."""
        self._clear_transaction()

    def _clear_transaction(self) -> None:
        self._staged = None
        self._active_commit_id = ""
        self._active_commit_seq = -1

    def events(self) -> tuple[dict[str, Any], ...]:
        """Return the flattened event view derived from commit envelopes."""
        return tuple(
            deepcopy(event)
            for commit in self._commits
            for event in commit.get("events", ())
        )

    def commits(self) -> tuple[dict[str, Any], ...]:
        return tuple(_copy_json_rows(self._commits))

    def tail(self, after_commit_seq: int) -> tuple[dict[str, Any], ...]:
        # restore/install enforce contiguous, zero-based sequence numbers.
        return tuple(_copy_json_rows(self._commits[max(0, after_commit_seq + 1):]))

    @property
    def position(self) -> int:
        return self._next_commit_seq - 1

    def causal_chain(self, chain_id: str) -> tuple[dict[str, Any], ...]:
        return tuple(
            deepcopy(row)
            for commit in self._commits
            for row in commit.get("events", ())
            if row.get("causal_chain_id") == chain_id
        )

    def snapshot(self) -> dict[str, Any]:
        return {
            "schema_id": self.schema_id,
            "next_commit_seq": self._next_commit_seq,
            "commits": _copy_json_rows(self._commits),
        }

    def restore(self, state: dict[str, Any]) -> None:
        if not isinstance(state, dict) or set(state) != {
            "schema_id",
            "next_commit_seq",
            "commits",
        }:
            raise ValueError("invalid event store snapshot")
        if state["schema_id"] != self.schema_id:
            raise ValueError("unsupported event store snapshot schema")
        if not isinstance(state["commits"], list):
            raise ValueError("event store commits must be a list")
        next_commit_seq = state["next_commit_seq"]
        if (
            not isinstance(next_commit_seq, int)
            or isinstance(next_commit_seq, bool)
            or next_commit_seq < 0
        ):
            raise ValueError("event store next_commit_seq must be non-negative")
        if next_commit_seq != len(state["commits"]):
            raise ValueError("event store position does not match commit count")
        commits: list[dict[str, Any]] = []
        commit_ids: set[str] = set()
        previous_world_sec = 0
        for expected_seq, row in enumerate(state["commits"]):
            candidate = KernelCommitCandidate.from_mapping(
                row,
                expected_commit_seq=expected_seq,
            )
            if candidate.commit_id in commit_ids:
                raise ValueError("event store commit_id must be unique")
            if candidate.world_sec < previous_world_sec:
                raise ValueError("event store commit world_sec moved backwards")
            commit_ids.add(candidate.commit_id)
            previous_world_sec = candidate.world_sec
            commits.append(candidate.as_dict())
        self._commits = commits
        self._commit_ids = commit_ids
        self._next_commit_seq = next_commit_seq
        self._clear_transaction()
