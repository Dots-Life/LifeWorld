"""Configure the default executor used by Harbor's blocking async adapters."""

import asyncio
import logging
import os
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor

DEFAULT_EXEC_THREADS = 512
_LOOP_EXECUTOR_MARKER = "_harbor_observed_default_executor"
logger = logging.getLogger(__name__)


def executor_thread_count(default_max_workers: int | None = None) -> int | None:
    """Return an explicit process-level size, or preserve the loop default."""

    raw_value = os.environ.get("HARBOR_EXEC_THREADS", default_max_workers)
    if raw_value is None:
        return None
    try:
        value = int(raw_value)
    except ValueError as error:
        raise ValueError("HARBOR_EXEC_THREADS must be a positive integer") from error
    if value <= 0:
        raise ValueError("HARBOR_EXEC_THREADS must be a positive integer")
    return value


def _default_executor(loop: asyncio.AbstractEventLoop) -> object | None:
    return getattr(loop, "_default_executor", None)


def _executor_max_workers(executor: object) -> int:
    max_workers = getattr(executor, "_max_workers", None)
    if not isinstance(max_workers, int) or max_workers <= 0:
        raise RuntimeError(
            "The running event loop already has a default executor whose "
            "worker cap cannot be determined"
        )
    return max_workers


def configure_default_executor(
    loop: asyncio.AbstractEventLoop | None = None,
    *,
    default_max_workers: int | None = None,
) -> int | None:
    """Configure an unowned event loop and return its effective worker cap.

    Harbor uses asyncio.to_thread() for blocking SDK, filesystem, and pod-exec
    work. Set HARBOR_EXEC_THREADS to opt in to a larger pool; an unset value
    leaves the caller or Python default unchanged. A small pool can serialize calls below a
    rollout worker's configured episode concurrency. Threads remain lazy: this
    value is a cap, not the number created at startup.

    A Python API caller owns its running loop. If that loop already has a default
    executor, Harbor preserves it rather than orphaning a pool with in-flight
    work. Callers that require a specific cap must configure the loop before any
    component submits blocking work.
    """

    loop = loop or asyncio.get_running_loop()
    requested_max_workers = executor_thread_count(default_max_workers)
    current_executor = _default_executor(loop)
    if requested_max_workers is None:
        return (
            _executor_max_workers(current_executor)
            if current_executor is not None
            else None
        )
    observed_executor = getattr(loop, _LOOP_EXECUTOR_MARKER, None)

    if current_executor is not None:
        effective_max_workers = _executor_max_workers(current_executor)
        if current_executor is not observed_executor:
            if observed_executor is None:
                logger.warning(
                    "Preserving caller-owned asyncio executor with "
                    "max_workers=%d; Harbor requested %d",
                    effective_max_workers,
                    requested_max_workers,
                )
            else:
                logger.warning(
                    "The caller replaced the default asyncio executor after "
                    "Harbor observed it; effective max_workers=%d",
                    effective_max_workers,
                )
            setattr(loop, _LOOP_EXECUTOR_MARKER, current_executor)
        return effective_max_workers

    executor = ThreadPoolExecutor(
        max_workers=requested_max_workers,
        thread_name_prefix="harbor-exec",
    )
    try:
        loop.set_default_executor(executor)
    except Exception:
        executor.shutdown(wait=False, cancel_futures=True)
        raise
    setattr(loop, _LOOP_EXECUTOR_MARKER, executor)
    logger.info(
        "Configured Harbor asyncio executor: loop_id=%d max_workers=%d",
        id(loop),
        requested_max_workers,
    )
    return requested_max_workers


def new_event_loop(
    loop_factory: Callable[[], asyncio.AbstractEventLoop] = asyncio.new_event_loop,
) -> asyncio.AbstractEventLoop:
    """Create an event loop whose default executor follows Harbor policy."""

    loop = loop_factory()
    try:
        configure_default_executor(loop)
    except Exception:
        loop.close()
        raise
    return loop
