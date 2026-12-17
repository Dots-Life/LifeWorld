import asyncio
import contextlib
import os
import time
from collections.abc import Awaitable
from typing import Protocol, TypeVar

T = TypeVar("T")


class ActiveTimeTimeoutError(asyncio.TimeoutError):
    pass


class DisabledPauseClock:
    @property
    def enabled(self) -> bool:
        return False

    def is_paused(self) -> bool:
        return False


class AgentPauseClock(Protocol):
    @property
    def enabled(self) -> bool:
        raise NotImplementedError

    def is_paused(self) -> bool:
        raise NotImplementedError


_agent_pause_clock: AgentPauseClock = DisabledPauseClock()


def set_agent_pause_clock(clock: AgentPauseClock) -> None:
    global _agent_pause_clock
    _agent_pause_clock = clock


def get_agent_pause_clock() -> AgentPauseClock:
    return _agent_pause_clock


async def wait_for_active_time(
    awaitable: Awaitable[T],
    timeout_sec: float | None,
    pause_clock: AgentPauseClock,
    *,
    poll_sec: float | None = None,
    max_wall_sec: float | None = None,
    logger=None,
) -> T:
    """Like asyncio.wait_for, but paused time does not consume timeout_sec."""

    if timeout_sec is None:
        return await awaitable

    if not pause_clock.enabled:
        return await asyncio.wait_for(awaitable, timeout=timeout_sec)

    if poll_sec is None:
        poll_sec = float(os.environ.get("SAMPLE_PARKING_ACTIVE_TIMEOUT_POLL_SEC", "1"))
    if max_wall_sec is None:
        max_wall_sec = float(
            os.environ.get("SAMPLE_PARKING_ACTIVE_TIMEOUT_MAX_WALL_SEC", "0")
        )

    task = asyncio.ensure_future(awaitable)
    start_wall = time.monotonic()
    last_tick = start_wall
    remaining = float(timeout_sec)
    was_paused = pause_clock.is_paused()

    if logger is not None:
        logger.info(
            "Agent active-time timeout enabled: timeout=%ss initially_paused=%s",
            timeout_sec,
            was_paused,
        )

    try:
        while True:
            now = time.monotonic()
            if not was_paused:
                remaining -= now - last_tick
            last_tick = now

            is_paused = pause_clock.is_paused()
            if is_paused != was_paused and logger is not None:
                logger.info(
                    "Agent timeout pause state changed: paused=%s remaining_active_timeout=%.1fs",
                    is_paused,
                    max(remaining, 0.0),
                )
            was_paused = is_paused

            if max_wall_sec and now - start_wall > max_wall_sec:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                raise ActiveTimeTimeoutError(
                    f"Agent execution exceeded max wall time {max_wall_sec} seconds while active-time timeout was enabled"
                )

            if remaining <= 0:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
                raise ActiveTimeTimeoutError

            wait_timeout = poll_sec if is_paused else min(remaining, poll_sec)
            done, _ = await asyncio.wait({task}, timeout=wait_timeout)
            if task in done:
                return await task
    except BaseException:
        if not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        raise
