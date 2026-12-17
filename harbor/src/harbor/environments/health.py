"""Controller-side health supervision for an active environment execution."""

from __future__ import annotations

import asyncio
import sys
from collections.abc import Awaitable, Callable, Sequence
from typing import TypeVar

from harbor.models.trial.outcome import EvaluatorFaultError

HealthCheck = Callable[[], Awaitable[None]]
_Result = TypeVar("_Result")
HEALTH_INTERVAL_SEC = 5.0


async def run_with_health_checks(
    operation: Awaitable[_Result],
    *,
    checks: Sequence[HealthCheck],
    on_failure: Callable[[BaseException], None] | None = None,
    on_stopped: Callable[[], None] | None = None,
    on_unjoined: Callable[[asyncio.Task], None] | None = None,
    shutdown_timeout_sec: float = 5.0,
) -> _Result:
    """Preserve the operation's result; cancel it if a required service fails.

    Checks use host time and own their transport deadlines. Each has a separate
    monitor, so a slow service cannot conceal another service's failure.
    """
    if not checks:
        return await operation

    async def monitor(check: HealthCheck) -> None:
        while True:
            await check()
            await asyncio.sleep(HEALTH_INTERVAL_SEC)

    operation_task = asyncio.ensure_future(operation)
    monitors = tuple(
        asyncio.create_task(
            monitor(check),
            name=f"execution-health:{index}:"
            + getattr(check, "__qualname__", type(check).__qualname__),
        )
        for index, check in enumerate(checks)
    )
    tasks = (operation_task, *monitors)
    health_failed = False
    try:
        completed, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in monitors:
            if task in completed:
                try:
                    await task
                except Exception as error:
                    health_failed = True
                    if on_failure is not None:
                        on_failure(error)
                    raise
        return await operation_task
    finally:
        primary_error = sys.exception()
        for task in tasks:
            if not task.done():
                task.cancel()
        deadline = asyncio.get_running_loop().time() + shutdown_timeout_sec
        completed, pending = set(), set(tasks)
        interrupted = False
        while pending:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                newly_completed, pending = await asyncio.wait(
                    pending, timeout=remaining
                )
                completed.update(newly_completed)
            except asyncio.CancelledError:
                # Repeated stop requests cannot discard the registry of native
                # execution and health tasks. Keep the original join deadline.
                interrupted = True
        for task in completed:
            if not task.cancelled():
                task.exception()
        for task in pending:
            if on_unjoined is not None:
                on_unjoined(task)
        if health_failed and not pending and on_stopped is not None:
            on_stopped()
        if pending:
            error = EvaluatorFaultError(
                "Execution health supervision did not stop within its cancellation deadline; "
                + "pending: "
                + ", ".join(sorted(task.get_name() for task in pending)),
                code="execution_health_shutdown_timeout",
                phase="post_agent_environment",
            )
            if primary_error is None:
                raise error
            primary_error.add_note(str(error))

        if interrupted and primary_error is None:
            raise asyncio.CancelledError
