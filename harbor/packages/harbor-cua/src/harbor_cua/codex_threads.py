"""Codex child-thread ownership from native parent receipts, independent of RPC.

A child can notify before its parent's spawn result. Such notifications are
quarantined only while an owned spawn is in flight; they never establish their
own ownership. No method here sends or waits for a request on the reader.
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass

from harbor_cua.native_rpc import NativeProtocolError


@dataclass
class _PendingNotification:
    event: dict
    received_at: float
    size: int


class CodexThreadOwnership:
    MAX_PENDING_SPAWNS = 64
    MAX_PENDING_EVENTS = 128
    MAX_PENDING_BYTES = 1024 * 1024
    MAX_PENDING_THREADS = 32
    PENDING_SECONDS = 30.0

    def __init__(self):
        self.parents = {}
        self.spawn_owners = {}
        self.spawns = {}
        self.finished_spawns = {}
        self.closed_turns = set()
        self.pending = []
        self.pending_bytes = 0

    @property
    def deadline(self):
        return (
            self.pending[0].received_at + self.PENDING_SECONDS if self.pending else None
        )

    def check_expired(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise NativeProtocolError("Codex child-thread ownership receipt timed out")

    @staticmethod
    def _identity(value, field):
        if not isinstance(value, str) or not value:
            raise NativeProtocolError("Codex invalid " + field)
        return value

    def _thread(self, event):
        params = event.get("params") or {}
        thread_id = params.get("threadId")
        if event["method"] == "thread/started":
            thread = params.get("thread") or {}
            nested = self._identity(thread.get("id"), "thread identity")
            if thread_id is not None and thread_id != nested:
                raise NativeProtocolError("Codex conflicting thread identities")
            thread_id = nested
        if thread_id is not None:
            self._identity(thread_id, "thread identity")
        return thread_id

    def _check_parent(self, parent, child, *, root):
        if child == root or child == parent:
            raise NativeProtocolError("Codex child thread conflicts with its parent")
        if child in self.parents and self.parents[child] != parent:
            raise NativeProtocolError("Codex child thread has conflicting parents")

    def _bind(self, parent, child, *, root, owned):
        self._check_parent(parent, child, root=root)
        self.parents[child] = parent
        owned.add(child)

    def _apply(self, event, *, root, owned):
        """Return false for an unowned notification, without applying its data."""
        params = event.get("params") or {}
        thread_id = self._thread(event)
        if event["method"] == "thread/started":
            parent = params["thread"].get("parentThreadId")
            if parent is not None:
                self._identity(parent, "parent thread identity")
                if parent in owned:
                    self._bind(parent, thread_id, root=root, owned=owned)
                elif thread_id in owned:
                    raise NativeProtocolError(
                        "Codex child thread has an unowned parent"
                    )
        if thread_id is not None and thread_id not in owned:
            return False
        item = params.get("item") or {}
        if (
            event["method"] in {"item/started", "item/completed"}
            and item.get("type") == "collabAgentToolCall"
            and item.get("tool") == "spawnAgent"
        ):
            if thread_id not in owned or item.get("senderThreadId") != thread_id:
                raise NativeProtocolError("Codex spawn sender does not own its event")
            turn = self._identity(params.get("turnId"), "spawn turn identity")
            key = (thread_id, self._identity(item.get("id"), "spawn item identity"))
            receivers = item.get("receiverThreadIds")
            if (
                not isinstance(receivers, list)
                or any(not isinstance(child, str) or not child for child in receivers)
                or len(set(receivers)) != len(receivers)
            ):
                raise NativeProtocolError("Codex invalid spawn receiver identities")
            status = item.get("status")
            if event["method"] == "item/started":
                if status != "inProgress" or key in self.finished_spawns:
                    raise NativeProtocolError("Codex spawn start is not in progress")
                if (thread_id, turn) in self.closed_turns:
                    raise NativeProtocolError("Codex spawn belongs to a closed turn")
                previous = self.spawns.get(key)
                if previous is not None and previous != turn:
                    raise NativeProtocolError("Codex spawn changed its parent turn")
                if previous is None and len(self.spawns) >= self.MAX_PENDING_SPAWNS:
                    raise NativeProtocolError("Codex pending spawn limit exceeded")
                self.spawns[key] = turn
            else:
                if status not in {"completed", "failed"}:
                    raise NativeProtocolError("Codex spawn receipt is not terminal")
                receipt = (turn, status, tuple(receivers))
                if key in self.finished_spawns:
                    if self.finished_spawns[key] != receipt:
                        raise NativeProtocolError(
                            "Codex spawn receipt changed ownership"
                        )
                    return True
                if self.spawns.get(key) != turn:
                    raise NativeProtocolError(
                        "Codex spawn receipt has no matching start"
                    )
                # Failure status describes execution, not thread ownership:
                # a created child may already have errored. Its parent's
                # explicit receiver receipt still owns that child's events.
                # Validate the entire receipt before granting any identity.
                for child in receivers:
                    previous = self.spawn_owners.get(child)
                    if previous is not None and previous != key:
                        raise NativeProtocolError("Codex spawn reused another child")
                    self._check_parent(thread_id, child, root=root)
                for child in receivers:
                    self._bind(thread_id, child, root=root, owned=owned)
                    self.spawn_owners[child] = key
                self.spawns.pop(key)
                self.finished_spawns[key] = receipt
        if event["method"] == "turn/completed":
            turn = (params.get("turn") or {}).get("id")
            self.closed_turns.add((thread_id, turn))
            for key, active_turn in list(self.spawns.items()):
                if key[0] == thread_id and active_turn == turn:
                    self.spawns.pop(key)
        return True

    def observe(self, event, *, root, owned):
        self.check_expired()
        # start()/resume() binds the root from its own RPC response. A fast
        # root thread/started notification can precede that caller resuming.
        if root is None:
            return [event]
        self.parents.setdefault(root, None)
        if not self._apply(event, root=root, owned=owned):
            if not self.spawns:
                raise NativeProtocolError("Codex event belongs to another thread")
            size = len(json.dumps(event).encode("ascii"))
            threads = {self._thread(row.event) for row in self.pending}
            threads.add(self._thread(event))
            if (
                len(self.pending) >= self.MAX_PENDING_EVENTS
                or self.pending_bytes + size > self.MAX_PENDING_BYTES
                or len(threads) > self.MAX_PENDING_THREADS
            ):
                raise NativeProtocolError(
                    "Codex unowned notification buffer limit exceeded"
                )
            self.pending.append(_PendingNotification(event, time.monotonic(), size))
            self.pending_bytes += size
            return []
        ready = [event]
        # Restart at the oldest notification after every admission. A newly
        # owned child may itself have already spawned another child; scanning
        # from the start preserves each child's turn/error ordering.
        while self.pending:
            for index, row in enumerate(self.pending):
                if self._apply(row.event, root=root, owned=owned):
                    self.pending.pop(index)
                    self.pending_bytes -= row.size
                    ready.append(row.event)
                    break
            else:
                break
        if self.pending and not self.spawns:
            raise NativeProtocolError(
                "Codex events remain unowned after their spawn operations ended"
            )
        return ready

    def close_error(self):
        if self.pending:
            return NativeProtocolError(
                "Codex closed with unowned child-thread notifications"
            )
        return None

    def clear(self):
        self.pending.clear()
        self.pending_bytes = 0
        self.spawns.clear()
