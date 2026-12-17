"""Serialize complete World lifecycles at the process boundary.

The Kernel already serializes individual commits.  A request, however, is a
larger unit: synchronize wall time, run an App command, settle its immediate
effects, and persist a stable snapshot.  Two HTTP threads must never interleave
those phases or both plan a simulation process from the same tick.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, asdict
import json
import logging
import sys
from threading import RLock
from time import monotonic, sleep
from typing import Any, Callable, Iterator, TypeVar


T = TypeVar("T")


class LifecycleCancelled(ConnectionError):
    """An owner disappeared before its World transaction could start."""


@dataclass(frozen=True)
class LifecycleSample:
    sequence: int
    operation: str
    started_world_sec: int
    finished_world_sec: int
    elapsed_ms: float
    queued_ms: float
    ok: bool


class WorldRuntimeCoordinator:
    """One re-entrant, observable gate around a World instance."""

    def __init__(
        self,
        world: Any,
        *,
        sample_limit: int = 512,
        logger: logging.Logger | None = None,
    ):
        self.world = world
        self._logger = logger or logging.getLogger(__name__)
        self._lock = RLock()
        self._sequence = 0
        self._sample_limit = max(1, int(sample_limit))
        self._samples: list[LifecycleSample] = []

    @contextmanager
    def lifecycle(
        self, operation: str, *, cancelled: Callable[[], bool] | None = None
    ) -> Iterator[None]:
        queued_at = monotonic()
        # Cancellation is only an admission decision. Once admitted, the whole
        # transaction still commits and persists even if its HTTP peer leaves.
        # A dead peer must not retain a request thread/socket throughout a long
        # native cut waiting for Actor inference.
        if cancelled is None:
            self._lock.acquire()
        else:
            while True:
                if cancelled():
                    raise LifecycleCancelled("World request owner disconnected")
                if self._lock.acquire(timeout=0.1):
                    break
        try:
            if cancelled is not None and cancelled():
                raise LifecycleCancelled("World request owner disconnected")
            acquired_at = monotonic()
            # First request through this gate is first contact with the world, so
            # this is where wall-clock flow begins. Every entry point -- read,
            # execute, sync, advance -- passes through here, so the scenario
            # cannot start without someone actually looking at it, and the time
            # spent building the world or waiting for an operator is not charged
            # to the world.
            self.world.clock.start()
            self._sequence += 1
            sequence = self._sequence
            before = self.world.clock.seconds()
            started = monotonic()
            ok = False
            try:
                yield
                ok = True
            finally:
                sample = LifecycleSample(
                    sequence=sequence,
                    operation=str(operation),
                    started_world_sec=before,
                    finished_world_sec=self.world.clock.seconds(),
                    elapsed_ms=round((monotonic() - started) * 1000, 3),
                    queued_ms=round((acquired_at - queued_at) * 1000, 3),
                    ok=ok,
                )
                self._samples.append(sample)
                del self._samples[: -self._sample_limit]
                if (
                    not sample.ok
                    or sample.elapsed_ms >= 250
                    or sample.queued_ms >= 250
                    or sample.finished_world_sec != sample.started_world_sec
                ):
                    payload = json.dumps(
                        {
                            "event": "lifeworld_runtime_lifecycle",
                            **asdict(sample),
                            "advanced_sec": (
                                sample.finished_world_sec - sample.started_world_sec
                            ),
                        },
                        ensure_ascii=False,
                    )
                    self._logger.debug("%s", payload)
                    print(payload, file=sys.stderr, flush=True)
        finally:
            self._lock.release()

    def sync(self) -> list[Any]:
        with self.lifecycle("sync"):
            return self.world.sync()

    def execute(self, operation: str, callback: Callable[[], T]) -> T:
        """Run one request from wall sync through immediate settlement."""
        with self.lifecycle(operation):
            self.world.sync()
            result = callback()
            self.world.sync()
            return result

    def read(self, operation: str, callback: Callable[[], T]) -> T:
        with self.lifecycle(operation):
            self.world.sync()
            return callback()

    def advance_by(self, seconds: int) -> int:
        if getattr(self.world, "native_clock", None) is not None:
            raise RuntimeError("native clock owner is the only source of World time")
        if isinstance(seconds, bool) or not isinstance(seconds, int):
            raise TypeError("advance duration must be an integer number of seconds")
        if seconds < 0:
            raise ValueError("advance duration cannot be negative")
        before: int | None = None
        target: int | None = None
        while True:
            with self.lifecycle("virtual_sleep"):
                if before is None:
                    self.world.sync()
                    before = self.world.clock.seconds()
                    target = before + seconds
                assert target is not None
                settled_before = self.world._settled_to
                # The requested deadline stays fixed, but inference yields this
                # lifecycle lock. Wall time and other requests can then expose
                # and persist a later instant. Catch up to that observed time
                # before completing the wait; resuming at the stale deadline
                # would rebase the clock behind an already acknowledged cut.
                settlement_target = max(target, self.world.clock.seconds())
                self.world.settle_until(settlement_target, max_moments=32)
                current = self.world._settled_to
                pending_inference = (
                    self.world.actor_runtime is not None
                    and self.world.actor_runtime.has_pending_inference()
                )
            if current >= target and not pending_inference:
                return current - before
            if not pending_inference:
                if current <= settled_before:
                    raise RuntimeError("world settlement slice made no progress")
                # Yield between fully settled instants so an App request can
                # observe committed progress instead of timing out behind an
                # entire day/year of work. No event or mechanism is skipped.
                sleep(0)
                continue
            if not self.world.actor_runtime.wait_for_pending_inference():
                raise RuntimeError(
                    "world settlement reported pending Actor inference without an active call"
                )

    def snapshot(self) -> dict[str, Any]:
        with self.lifecycle("snapshot"):
            return self.world.snapshot()

    def samples(self) -> list[dict[str, Any]]:
        with self._lock:
            return [asdict(sample) for sample in self._samples]
