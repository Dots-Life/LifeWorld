"""World clock — whole seconds since a fixed epoch.

Time is measured in integer seconds. Seconds, rather than the hourly ticks this
used to run on, because a world where every delivery, every underwriting
decision and every cancellation lands exactly on the hour reads as a
simulation. An insurer comes back at 14:23:07 on a Thursday, not at 15:00:00
sharp.

Integer seconds rather than floats: the whole engine is snapshot/restored
through JSON, and float drift across a save/load cycle would let two runs of
the same seed diverge.

Formal runtime uses ``frozen`` storage driven exclusively by the native clock
owner. Guest execution and kernel waits provide the passage of time; application
HTTP requests cannot start a second wall-clock source.

``wall`` remains an explicit development-preview mode. Its start and transfer
to native ownership are deliberate lifecycle operations, not runtime fallbacks.
Both modes settle the same predeclared business events in chronological order.
"""

from __future__ import annotations

import time
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone, tzinfo
from threading import RLock
from typing import Iterator
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

MODE_FROZEN = "frozen"
MODE_WALL = "wall"
DEFAULT_TIMEZONE = "Asia/Shanghai"


def resolve_timezone(name: str | tzinfo) -> tzinfo:
    """Resolve the explicit IANA timezone used by one World."""
    if isinstance(name, tzinfo):
        return name
    value = str(name).strip()
    if not value:
        raise ValueError("timezone name must not be empty")
    try:
        return ZoneInfo(value)
    except ZoneInfoNotFoundError as exc:
        raise ValueError(f"unknown IANA timezone: {value!r}") from exc


def parse_world_datetime(
    value: datetime | str,
    *,
    label: str = "datetime",
) -> datetime:
    """Parse an absolute world timestamp and reject naive values."""
    if isinstance(value, datetime):
        moment = value
    else:
        text = str(value).strip()
        if not text:
            raise ValueError(f"{label} must not be empty")
        try:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError(f"invalid {label}: {value!r}") from exc
    if moment.tzinfo is None or moment.utcoffset() is None:
        raise ValueError(f"{label} must be timezone-aware")
    return moment


class WorldClock:
    """Integer-second clock anchored at a fixed epoch.

    Args:
        epoch: The datetime corresponding to world second 0.
        mode: ``frozen`` (moves only via ``skip``) or ``wall`` (tracks real time).
        rate: Wall-mode multiplier — world seconds per real second. 1.0 keeps
            the world in step with reality.
        monotonic: Injectable time source, so tests can drive wall mode without
            actually sleeping.
    """

    def __init__(
        self,
        epoch: datetime | None = None,
        mode: str = MODE_FROZEN,
        rate: float = 1.0,
        monotonic=time.monotonic,
        timezone_name: str | tzinfo = DEFAULT_TIMEZONE,
    ):
        if mode not in (MODE_FROZEN, MODE_WALL):
            raise ValueError(f"unknown clock mode: {mode!r}")
        self.timezone = resolve_timezone(timezone_name)
        explicit_epoch = epoch or datetime(2026, 1, 1, 0, 0, 0, tzinfo=self.timezone)
        self.epoch = parse_world_datetime(explicit_epoch, label="world epoch")
        self.mode = mode
        self.rate = rate
        self._monotonic = monotonic
        self._lock = RLock()
        # World seconds at the anchor, plus the real-time reading it was taken
        # at. Every skip re-anchors, so real time elapsed before a jump is
        # never counted twice.
        self._base = 0
        self._anchor = monotonic()
        # In wall mode the clock does not begin until someone actually looks at
        # the world. Building it takes seconds and an Engine can sit ready before
        # anyone connects; anchoring at construction charged all of that to world
        # time, so a premise declared to begin at the epoch was already in the
        # past by the time it was scheduled -- and whether a task compiled at all
        # depended on how fast the host was. Starting on first contact is also
        # what a person expects: the scenario begins when they arrive, not when
        # the machine was provisioned.
        self._started = mode != MODE_WALL

    def start(self) -> None:
        """Begin wall-clock flow now, if it has not already begun.

        Idempotent, so every entry point can call it without coordinating: the
        first one wins and later calls are free.
        """
        with self._lock:
            if self._started:
                return
            self._anchor = self._monotonic()
            self._started = True

    def freeze(self) -> None:
        """Transfer this clock to an explicit native owner at its current cut."""
        with self._lock:
            current = self.seconds()
            self.mode = MODE_FROZEN
            self._base = current
            self._anchor = self._monotonic()
            self._started = True

    def resume_wall(self) -> None:
        """Start wall time at the current instant after explicit preview setup."""
        with self._lock:
            self._base = self.seconds()
            self._anchor = self._monotonic()
            self.mode = MODE_WALL
            self._started = True

    @property
    def started(self) -> bool:
        return self._started

    # ---- reading ----

    def seconds(self) -> int:
        """Current world time, in whole seconds since the epoch."""
        with self._lock:
            if self.mode == MODE_FROZEN or not self._started:
                return self._base
            elapsed = (self._monotonic() - self._anchor) * self.rate
            # max(0, ...) so rounding can never walk the clock backwards.
            return self._base + max(0, int(elapsed))

    @contextmanager
    def settlement_target(self) -> Iterator[int]:
        """Freeze one lifecycle at a sampled second without losing wall time.

        Settlement temporarily repositions the public clock at earlier discrete
        event moments. In wall mode, restore the sampled sub-second remainder
        and all real time spent settling when the lifecycle exits. Otherwise,
        polling more often than once per second can repeatedly discard the
        remainder and prevent a one-second timer from ever becoming due.
        """
        if self.mode == MODE_FROZEN:
            yield self.seconds()
            return

        if not self._started:
            # Settling before the clock has started must not start it. Building
            # the world settles its initial state, and charging that to world
            # time is exactly what this defers.
            with self._lock:
                yield self._base
            return

        with self._lock:
            sampled_at = self._monotonic()
            elapsed = max(0.0, (sampled_at - self._anchor) * self.rate)
            whole_elapsed = int(elapsed)
            target = self._base + whole_elapsed
            remainder = elapsed - whole_elapsed
        try:
            yield target
        finally:
            with self._lock:
                restored_at = self._monotonic()
                settlement_elapsed = max(0.0, (restored_at - sampled_at) * self.rate)
                carried = remainder + settlement_elapsed
                whole_carried = int(carried)
                self._base = target + whole_carried
                if self.rate > 0:
                    fractional = carried - whole_carried
                    self._anchor = restored_at - fractional / self.rate
                else:
                    self._anchor = restored_at

    def now(self) -> datetime:
        return self.at(self.seconds())

    def iso(self) -> str:
        return self.now().isoformat()

    def parse_datetime(
        self, value: datetime | str, *, label: str = "datetime"
    ) -> datetime:
        """Parse a timezone-aware timestamp at the domain boundary."""
        return parse_world_datetime(value, label=label)

    def at(self, seconds: int) -> datetime:
        """The datetime of an absolute world second."""
        return (
            self.epoch.astimezone(timezone.utc) + timedelta(seconds=int(seconds))
        ).astimezone(self.epoch.tzinfo)

    def iso_at(self, seconds: int) -> str:
        return self.at(seconds).isoformat()

    def sec_of(self, moment: datetime) -> int:
        """The absolute world second of a datetime. Inverse of ``at``."""
        moment = self.parse_datetime(moment)
        return int(
            (
                moment.astimezone(timezone.utc) - self.epoch.astimezone(timezone.utc)
            ).total_seconds()
        )

    # ---- moving ----

    def skip(self, seconds: int) -> int:
        """Jump the clock forward. Returns the new world second.

        The only way time moves in frozen mode, and the only way it moves
        faster than reality in wall mode. Both uses are engine-internal: the
        agent has no tool that reaches this.
        """
        if seconds < 0:
            raise ValueError("cannot move the world clock backwards")
        with self._lock:
            self._base = self.seconds() + int(seconds)
            self._anchor = self._monotonic()
            # A deliberate jump means the scenario is under way, so wall flow
            # begins here if it had not already. Otherwise a `sleep` before any
            # observation would advance the clock and then leave it frozen.
            self._started = True
            return self._base

    def skip_to(self, target_seconds: int) -> int:
        """Jump forward to an absolute world second (no-op if already past)."""
        with self._lock:
            return self.skip(max(0, int(target_seconds) - self.seconds()))

    @contextmanager
    def pinned(self, seconds: int) -> Iterator[None]:
        """Hold the clock at one exact world second for the caller's duration.

        A settlement moment is a discrete instant: every timer due at it must
        observe the same reading. In wall mode ``rebase`` only re-anchors, so the
        clock kept drifting while the moment's handlers ran -- a handler that
        took longer than one world second left the clock past the instant being
        settled, and the next moment's positioning check fail-stopped the whole
        world with "clock is not positioned at settlement moment".

        Real time spent inside is not lost: the elapsed span is carried onto the
        base when the pin releases, exactly as ``settlement_target`` does, so a
        slow settlement does not buy the agent free world time.
        """
        with self._lock:
            previous_mode = self.mode
            previous_base = self._base
            self._base = int(seconds)
            self._anchor = self._monotonic()
            self.mode = MODE_FROZEN
            pinned_at = self._anchor
        try:
            yield
        finally:
            with self._lock:
                self.mode = previous_mode
                if previous_mode != MODE_FROZEN:
                    elapsed = max(0.0, (self._monotonic() - pinned_at) * self.rate)
                    whole = int(elapsed)
                    # Restore the wall anchor without suppressing handler errors.
                    self._base = max(previous_base, int(seconds) + whole)
                    if self.rate > 0:
                        self._anchor = self._monotonic() - (elapsed - whole) / self.rate
                    else:
                        self._anchor = self._monotonic()

    def rebase(self, seconds: int) -> None:
        """Set the clock to an absolute world second (used when restoring)."""
        with self._lock:
            self._base = int(seconds)
            self._anchor = self._monotonic()
            # A restored world resumes where it left off, so it is already
            # running -- it must not silently freeze until someone touches it.
            self._started = True
