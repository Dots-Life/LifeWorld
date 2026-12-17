"""One durable save boundary for the trusted HTTP Engine lifecycle.

An acknowledged save contains every new Kernel commit and the matching complete
non-journal owner state. Recovery joins those exact cuts; it does not execute
commands, redeliver effects, or roll back a failed live World. Full snapshots
remain an export contract, not a file rewritten on every HTTP request.
"""

from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from typing import Any

from .durability import DurabilityFormatError, WorldDurabilityJournal
from .state_cut import (
    WORLD_STATE_CUT_KIND,
    WORLD_STATE_DELTA_KIND,
    assemble_state_cut,
    expand_state_delta,
)


# Explicit resource limits, shared by writers and recovery; no partial loading.
_LIMITS = dict(
    segment_max_bytes=512 * 1024 * 1024,
    record_max_bytes=512 * 1024 * 1024,
    checkpoint_max_bytes=1024 * 1024 * 1024,
)


class WorldStateStore:
    """Exclusive writer. Caller holds the complete World lifecycle lock."""

    def __init__(self, journal: WorldDurabilityJournal, *, state: dict):
        state = deepcopy(state)
        self.journal = journal
        self.cursor = state["kernel"]["event_offset"]
        self.assembly = state["assembly_digest"]
        self._state = {
            **state,
            "kernel": {
                key: value
                for key, value in state["kernel"].items()
                if key != "event_store"
            },
        }
        self._cuts_since_checkpoint = (
            journal.head_sequence - journal.checkpoint_sequence
        )
        self.saved_actor_revision = -1
        # I-17: notified after each durable cut replaces ``_state``.
        import threading

        self.changed = threading.Condition()

    @classmethod
    def create(cls, root: Path, snapshot: dict[str, Any]) -> "WorldStateStore":
        journal = WorldDurabilityJournal.create(
            root,
            initial_state=snapshot,
            initial_world_sec=snapshot["world_sec"],
            **_LIMITS,
        )
        store = cls(journal, state=snapshot)
        store._remember_actor_revision(snapshot)
        return store

    @classmethod
    def open(cls, root: Path) -> tuple["WorldStateStore", dict[str, Any]]:
        journal = WorldDurabilityJournal.open(root, **_LIMITS)
        try:
            state = cls._recover(journal)
            store = cls(journal, state=state)
            store._remember_actor_revision(state)
            return store, state
        except BaseException:
            journal.close()
            raise

    @staticmethod
    def _recover(journal: WorldDurabilityJournal) -> dict[str, Any]:
        from ..kernel.event_store import EventStore

        recovery = journal.recovery()
        state = recovery.checkpoint.state
        if state["world_sec"] != recovery.checkpoint.journal_world_sec:
            raise DurabilityFormatError(
                "World checkpoint time differs from its journal anchor"
            )
        history = state["kernel"].pop("event_store")
        # This full verification occurs only on recovery/export, not every save.
        checked = EventStore()
        checked.restore(history)
        commits = history["commits"]
        identifiers = {row["commit_id"] for row in commits}
        assembly = state["assembly_digest"]
        for record in recovery.tail:
            if record.kind not in {WORLD_STATE_CUT_KIND, WORLD_STATE_DELTA_KIND}:
                raise DurabilityFormatError(
                    "HTTP World recovery requires complete lifecycle cuts"
                )
            cut = record.payload
            if record.kind == WORLD_STATE_DELTA_KIND:
                try:
                    cut = expand_state_delta(
                        cut, state, sequence=record.sequence, world_sec=record.world_sec
                    )
                except (TypeError, ValueError) as error:
                    raise DurabilityFormatError(str(error)) from error
            if cut["after_commit_seq"] != len(commits) - 1:
                raise DurabilityFormatError(
                    "World state cut journal prefix does not match"
                )
            if cut["state"]["assembly_digest"] != assembly:
                raise DurabilityFormatError("World state cut changes its Task assembly")
            for row in cut["commits"]:
                if row["commit_id"] in identifiers:
                    raise DurabilityFormatError(
                        "duplicate commit_id across World state cuts"
                    )
                if commits and row["world_sec"] < commits[-1]["world_sec"]:
                    raise DurabilityFormatError(
                        "World state cut commit time moved backwards"
                    )
                identifiers.add(row["commit_id"])
                commits.append(row)
            state = cut["state"]
        if state["kernel"]["event_offset"] != len(commits) - 1:
            raise DurabilityFormatError("World checkpoint journal is incomplete")
        return assemble_state_cut(state, commits)

    def snapshot(self) -> dict[str, Any]:
        """Export the last fsynced cut, without wall sync or new business work."""
        return self._recover(self.journal)

    @property
    def native_world_sec(self) -> int | None:
        """Read the native ingress watermark without acquiring the World gate.

        Saves replace this detached state only after the journal append is
        durable. Capturing one reference keeps the owner and second at the same
        recoverable cut even while another thread persists the next cut.
        """
        state = self._state
        return state["world_sec"] if state["native_clock"] is not None else None

    def pending_user_messages(self, after_sequence: int) -> dict[str, Any]:
        """Read the outbox and its timestamp from one already durable cut.

        Polling a notification must not acquire the business gate or publish
        an Actor decision whose enclosing World save has not completed.
        """
        if type(after_sequence) is not int or after_sequence < 0:
            raise ValueError("after_sequence must be a nonnegative integer")
        state = self._state
        actors = state["actors"]
        if actors is None:
            raise ValueError("user messages require an Actor runtime")
        # v3.6 I-21: an answer whose native question tool is still waiting
        # belongs to that tool result. The controller's native inbox polls this
        # durable view, so the hold must apply here too (an in-memory-only hold
        # let OpenCode receive the same answer twice). A hold lapses at its
        # recorded world second, matching the runtime's own fallback.
        holds = actors.get("tool_holds") or {}
        now = state["world_sec"]
        return {
            "messages": deepcopy(
                [
                    row
                    for row in actors["message_outbox"]
                    if row["sequence"] > after_sequence
                    and row["status"] == "pending"
                    and row["deliver_after_sec"] <= now
                    and not (
                        row.get("question_id") in holds
                        and now <= holds[row["question_id"]]
                    )
                ]
            ),
            "world_time": state["datetime"],
        }

    def _remember_actor_revision(self, state: dict[str, Any]) -> None:
        actors = state["actors"]
        self.saved_actor_revision = (
            actors["persistence_revision"] if actors is not None else -1
        )

    def needs_semantic_save(self, world: Any) -> bool:
        """Return whether a live owner changed since the last durable cut.

        Native clock movement is deliberately excluded.  Kernel commits and
        Actor persistence revisions track command and Actor work. Delivery-only
        changes have no such cursor; native settlement must separately preserve
        reached event boundaries before using this clock-only save shortcut.
        """
        actors = world.actor_runtime
        actor_revision = actors.persistence_revision if actors is not None else -1
        return (
            world.kernel.event_store.position != self.cursor
            or actor_revision != self.saved_actor_revision
            or self.needs_component_save(world)
        )

    def needs_component_save(self, world: Any) -> bool:
        from ..kernel.component_faults import active_incidents, saved_incidents

        return active_incidents(world) != saved_incidents(self._state)

    def needs_clock_save(self, world: Any) -> bool:
        """Return whether the native control clock differs from this cut."""
        state = self._state
        return any(
            current != state[key]
            for key, current in (
                ("world_sec", world.clock.seconds()),
                ("datetime", world.clock.iso()),
                ("settled_to", world._settled_to),
                ("native_clock", world.native_clock),
            )
        )

    def save(self, world: Any, *, preview_paused: bool | None = None) -> frozenset[str]:
        """Persist one complete cut and return its changed top-level owners."""
        world.kernel.ensure_healthy()
        try:
            cut = world.persistence_cut(self.cursor)
            if cut["state"]["assembly_digest"] != self.assembly:
                raise ValueError(
                    "cannot save a different Task assembly into this World store"
                )
            if preview_paused is not None:
                cut["state"]["development_preview"] = {"paused": preview_paused}
            state = cut["state"]
            if self._state.keys() - state.keys():
                raise ValueError("a live World cannot remove a durable state owner")
            # Compare detached complete owner snapshots. No mutation counters
            # are guessed, and every changed owner (Actor, scheduler, outbox,
            # application, RNG, etc.) remains part of the same durable cut.
            changes = {
                key: value
                for key, value in state.items()
                if key in {"world_sec", "datetime", "settled_to", "native_clock"}
                or key not in self._state
                or value != self._state[key]
            }
            self.journal.append(
                kind=WORLD_STATE_DELTA_KIND,
                correlation_id=f"world-cut:{self.journal.head_sequence + 1}",
                world_sec=cut["state"]["world_sec"],
                payload={
                    "after_commit_seq": cut["after_commit_seq"],
                    "base_sequence": self.journal.head_sequence,
                    "changes": changes,
                    "commits": cut["commits"],
                },
            )
            self._state = state
            self.cursor = cut["state"]["kernel"]["event_offset"]
            self._remember_actor_revision(cut["state"])
            with self.changed:
                self.changed.notify_all()
            self._cuts_since_checkpoint += 1
            if self._cuts_since_checkpoint >= 16:
                snapshot = assemble_state_cut(
                    {**state, "kernel": dict(state["kernel"])},
                    list(world.kernel.event_store.commits()),
                )
                self.journal.write_checkpoint(snapshot)
                self._cuts_since_checkpoint = 0
            return frozenset(changes)
        except Exception as error:
            world.kernel.mark_fault(
                "persistence_failure", "world_state_save", exc=error
            )
            raise

    def close(self) -> None:
        self.journal.close()
