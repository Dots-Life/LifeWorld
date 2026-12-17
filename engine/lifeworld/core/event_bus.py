"""The EventBus — the heart of the LifeWorld engine.

Everything in the world communicates through the bus. Systems and apps publish
events; subscribers react to events by (optionally) publishing more events. The
bus guarantees:

1. **Deterministic ordering.** Events are processed in (time, seq) order via a
   FIFO queue. A subscriber that publishes during handling has its new events
   appended after all currently-queued events, giving a stable breadth-first
   cascade.

2. **Causal tracing.** Every event carries a ``causal_chain_id`` (the root
   trigger) and ``parent_event_id`` (the direct cause). Publishing from within a
   handler automatically inherits the parent's chain id, so a full cascade tree
   can be reconstructed from the flat log.

3. **Dispatch diagnostics.** A bounded recent trace is exposed through
   ``self.log``; the active transaction also retains bounded evidence for
   Kernel failure diagnostics. Only EventStore's successful commit journal is
   authoritative and replayable.

Subscriber priority: handlers for a given event type run in ascending
``priority`` (lower first). This lets, e.g., the payment system reject a payment
(priority 0) before the calendar system writes a booking (priority 10).

The bus is synchronous and single-threaded by design — determinism first.
Performance scaling (Redis pub/sub) is a later concern; see the design docs.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable
from dataclasses import dataclass

from .clock import WorldClock
from .events import Event
from .event_contracts import EventContractRegistry


# A handler takes the triggering event and may publish more events via the bus.
Handler = Callable[[Event], None]


@dataclass
class _Subscription:
    event_type: str
    handler: Handler
    priority: int
    subscriber_name: str
    owner_system: str


class EventBus:
    """Synchronous, deterministic publish/subscribe event bus."""

    def __init__(
        self,
        clock: WorldClock,
        contracts: EventContractRegistry,
        keep_log: bool = True,
        *,
        max_log_events: int = 2048,
        max_events_per_commit: int = 4096,
    ):
        self._clock = clock
        self.contracts = contracts
        self._subs: dict[str, list[_Subscription]] = {}
        self._queue: deque[Event] = deque()
        self._draining = False
        self._seq_counter = 0
        self._chain_counter = 0
        self._event_counter = 0
        if max_log_events < 1:
            raise ValueError("max_log_events must be positive")
        if max_events_per_commit < 1:
            raise ValueError("max_events_per_commit must be positive")
        self.keep_log = keep_log
        self.max_log_events = max_log_events
        self.max_events_per_commit = max_events_per_commit
        # ``log`` is a bounded diagnostics view, never the authoritative
        # journal. The EventStore owns committed history.
        self.log: list[Event] = []
        self._transaction_events: list[Event] = []
        self._last_transaction_events: list[Event] = []
        # The event currently being dispatched — used to auto-inherit causal
        # metadata when a handler publishes downstream events.
        self._current: Event | None = None
        self._active_commit_id = ""
        self._active_commit_seq = -1
        self._replaying = False
        self.before_handler = None

    # ---- subscription ----

    def subscribe(
        self,
        event_type: str,
        handler: Handler,
        *,
        priority: int = 10,
        subscriber_name: str = "anonymous",
    ) -> None:
        """Register a handler for an event type.

        Args:
            event_type: The event type name to listen for (see events.py).
            handler: Called with the event when one of this type is dispatched.
            priority: Lower runs first among handlers of the same event type.
            subscriber_name: For logging/debugging.
        """
        bound_owner = getattr(handler, "__self__", None)
        owner_system = getattr(bound_owner, "name", "")
        if type(owner_system) is not str:
            owner_system = ""
        sub = _Subscription(
            event_type, handler, priority, subscriber_name, owner_system
        )
        self._subs.setdefault(event_type, []).append(sub)
        # Keep handlers sorted by priority so dispatch order is deterministic.
        self._subs[event_type].sort(key=lambda s: (s.priority, s.subscriber_name))

    def subscription_owners(self) -> dict[str, tuple[str, ...]]:
        """Project event type to bound System owners, never handlers or storage."""
        return {
            event_type: tuple(
                sorted(
                    {
                        subscription.owner_system
                        for subscription in subscriptions
                        if subscription.owner_system
                    }
                )
            )
            for event_type, subscriptions in sorted(self._subs.items())
        }

    def subscribe_all(
        self, handler: Handler, *, priority: int = 10, subscriber_name: str = "logger"
    ) -> None:
        """Subscribe to every event type (used by loggers / comms system)."""
        self.subscribe("*", handler, priority=priority, subscriber_name=subscriber_name)

    # ---- publishing ----

    def publish(
        self,
        event: Event,
        *,
        new_chain: bool = False,
    ) -> Event:
        """Enqueue an event for dispatch and stamp it with bus metadata.

        If called from inside a handler, the new event inherits the currently
        dispatching event's ``causal_chain_id`` and points its
        ``parent_event_id`` at it — unless ``new_chain`` forces a fresh root.

        Returns the stamped event. The actual dispatch happens when the queue is
        drained (either immediately if not already draining, or after the
        current drain completes).
        """
        if self._replaying and self._current is not None:
            return event
        event = self.contracts.normalize(event)
        parent = self._current
        if new_chain or parent is None:
            chain_id = f"chain_{self._chain_counter}"
            self._chain_counter += 1
            parent_id = None
        else:
            chain_id = parent.causal_chain_id
            parent_id = parent.event_id

        event_id = f"evt_{self._event_counter}"
        sequence = self._seq_counter
        self._event_counter += 1
        self._seq_counter += 1
        stamped = event.with_meta(
            event_id=event_id,
            seq=sequence,
            at_sec=self._clock.seconds(),
            datetime=self._clock.iso(),
            causal_chain_id=chain_id,
            parent_event_id=parent_id,
            commit_id=self._active_commit_id,
            commit_seq=self._active_commit_seq,
        )
        self._queue.append(stamped)

        # If we're the outermost publish call, drain the queue now. Nested
        # publishes (from handlers) just enqueue and return — the outer drain
        # loop will pick them up, giving a deterministic breadth-first cascade.
        if not self._draining:
            self._drain()
        return stamped

    def _drain(self) -> None:
        self._draining = True
        try:
            while self._queue:
                event = self._queue.popleft()
                self._record_dispatch(event)
                self._dispatch(event)
        finally:
            self._draining = False
            self._current = None

    def _dispatch(self, event: Event) -> None:
        prev = self._current
        self._current = event
        try:
            # Type-specific handlers, then wildcard handlers.
            for sub in self._subs.get(event.type, []):
                if self.before_handler is not None:
                    self.before_handler(sub.handler, event)
                sub.handler(event)
            for sub in self._subs.get("*", []):
                if self.before_handler is not None:
                    self.before_handler(sub.handler, event)
                sub.handler(event)
        finally:
            self._current = prev

    def begin_commit(self, commit_id: str, commit_seq: int) -> None:
        if self._active_commit_id:
            raise RuntimeError("nested event bus commit")
        self._active_commit_id = commit_id
        self._active_commit_seq = commit_seq
        self._transaction_events.clear()

    def end_commit(self) -> None:
        self._last_transaction_events = list(self._transaction_events)
        self._transaction_events.clear()
        self._active_commit_id = ""
        self._active_commit_seq = -1

    def abandon_commit(self) -> None:
        """Discard unpublished dispatch; the Kernel restores enrolled owners."""
        self._last_transaction_events = list(self._transaction_events)
        self._transaction_events.clear()
        self._queue.clear()
        self._draining = False
        self._current = None
        self._active_commit_id = ""
        self._active_commit_seq = -1

    @property
    def in_transaction(self) -> bool:
        return bool(self._active_commit_id)

    @property
    def is_dispatching(self) -> bool:
        return self._draining or self._current is not None

    @property
    def attempt_event_count(self) -> int:
        """Number of events dispatched by the current/most recent commit."""
        events = (
            self._transaction_events
            if self._active_commit_id
            else self._last_transaction_events
        )
        return len(events)

    def attempt_events(self) -> tuple[Event, ...]:
        """Return complete evidence for the current/most recent transaction."""
        events = (
            self._transaction_events
            if self._active_commit_id
            else self._last_transaction_events
        )
        return tuple(events)

    def _record_dispatch(self, event: Event) -> None:
        if self.keep_log:
            self.log.append(event)
            if len(self.log) > self.max_log_events:
                del self.log[: len(self.log) - self.max_log_events]
        if not self._active_commit_id:
            return
        self._transaction_events.append(event)
        if len(self._transaction_events) > self.max_events_per_commit:
            raise RuntimeError(
                "event cascade exceeded per-commit limit; complete attempted trace retained"
            )

    def dispatch_existing(self, event: Event) -> None:
        """Replay a committed event without assigning new identity or time."""
        event = self.contracts.normalize(event)
        self._seq_counter = max(self._seq_counter, event.seq + 1)
        if event.event_id and event.event_id.startswith("evt_"):
            self._event_counter = max(
                self._event_counter, int(event.event_id.removeprefix("evt_")) + 1
            )
        if event.causal_chain_id and event.causal_chain_id.startswith("chain_"):
            self._chain_counter = max(
                self._chain_counter,
                int(event.causal_chain_id.removeprefix("chain_")) + 1,
            )
        self._queue.append(event)
        previous = self._replaying
        self._replaying = True
        try:
            if not self._draining:
                self._drain()
        finally:
            self._replaying = previous

    # ---- introspection ----

    def chain(self, causal_chain_id: str) -> list[Event]:
        """Return all events belonging to one causal chain, in order."""
        return [e for e in self.log if e.causal_chain_id == causal_chain_id]

    def new_chain_id(self) -> str:
        chain_id = f"chain_{self._chain_counter}"
        self._chain_counter += 1
        return chain_id

    def snapshot_counters(self) -> dict[str, int]:
        return {
            "sequence": self._seq_counter,
            "chain": self._chain_counter,
            "event": self._event_counter,
        }

    def restore_counters(self, state: dict[str, int]) -> None:
        self._seq_counter = int(state.get("sequence", self._seq_counter))
        self._chain_counter = int(state.get("chain", self._chain_counter))
        self._event_counter = int(state.get("event", self._event_counter))

    def clear_log(self) -> None:
        self.log.clear()
