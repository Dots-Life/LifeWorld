import asyncio
from dataclasses import dataclass
import json
import logging
import math
import os
import sys
import traceback
import uuid
from collections.abc import Awaitable, Callable, Coroutine
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from tenacity import (
    retry,
    retry_if_exception_type,
    stop_after_attempt,
    wait_exponential,
)

from harbor.agents.factory import AgentFactory
from harbor.agents.installed.base import (
    AgentAPIError,
    NativeAgentAPIError,
    BaseInstalledAgent,
    NonZeroAgentExitCodeError,
)
from harbor.environments.cua.cua_client import CuaCommandError, CuaTransportError
from harbor.environments.factory import EnvironmentFactory
from harbor.environments.health import run_with_health_checks
from harbor.environments.lifeworld.gateway_health import (
    require_model_gateway,
)
from harbor.environments.lifeworld.runtime_capabilities import (
    BUILD_MANIFEST_FILENAME,
    CAPABILITY_CATALOG_SCHEMA_ID,
    EXPLICIT_FINAL_MESSAGE,
    RUN_PLAN_FILENAME,
    SHARED_MODEL_SERVICE,
    TRAJECTORY_SYNC,
    ResolvedRunPlan,
    RuntimeCapabilityError,
    RuntimeCapabilityProvider,
    load_capability_catalog,
    load_task_runtime_contract,
    resolve_run_plan,
    write_run_plan,
)
from harbor.lifeworld_support.human_operator import HumanOperatorProvider
from harbor.manual.outcome import ManualOutcome
from harbor.manual.session import ManualSession
from harbor.models.agent.context import AgentContext
from harbor.models.agent.name import AgentName
from harbor.models.environment_type import EnvironmentType
from harbor.models.task.task import Task
from harbor.models.trial.config import ArtifactConfig, TrialConfig
from harbor.models.trial.paths import EnvironmentPaths, TrialPaths
from harbor.models.trial.outcome import (
    WorldEngineFaultError,
    REWARD_SUPPRESSING_STATUSES,
    STATUS_SEVERITY,
    ClassifiedTrialError,
    CleanupPendingError,
    EvidenceFaultError,
    EvaluatorFaultError,
    ModelServiceFaultError,
    TrialFailure,
    deterministic_model_failure,
    upstream_model_failure,
    idle_wait_from_world_idle,
    TrialStatus,
)
from harbor.models.trial.result import (
    AgentInfo,
    ExceptionInfo,
    TimingInfo,
    TrialResult,
)
from harbor.tasks.client import TaskClient
from harbor.trial.hooks import TrialEvent, TrialHookEvent
from harbor.trial.lifecycle import (
    TrialLifecycleEventState,
    TrialLifecycleIdentity,
    TrialLifecyclePhase,
    TrialLifecycleRecorder,
    TrialLifecycleTerminalResult,
)
from harbor.trial.live_artifacts import LiveArtifactMirror
from harbor.utils.verification import verification_budget
from harbor.trial.pause_clock import (
    AgentPauseClock,
    DisabledPauseClock,
    get_agent_pause_clock,
    wait_for_active_time,
)
from harbor.utils.async_log import close_trial_handler, make_trial_queue_handler
from harbor.utils.asyncio_executor import configure_default_executor
from harbor.utils.logger import logger
from harbor.verifier.verifier import Verifier
from harbor.utils.cleanup import cleanup_budget


class AgentSetupTimeoutError(asyncio.TimeoutError):
    pass


class AgentTimeoutError(asyncio.TimeoutError):
    reason = "agent_timeout"


class WorldDeadlineError(AgentTimeoutError):
    reason = "world_deadline"

    def __init__(self, receipt):
        self.receipt = receipt
        super().__init__(
            f"Task simulated world deadline reached: {receipt['world_time_ns']}"
        )


class AgentRuntimeError(RuntimeError):
    pass


def _agent_execution_error(error: Exception) -> Exception:
    if isinstance(error, ExceptionGroup):
        causes = tuple(_agent_execution_error(cause) for cause in error.exceptions)
        return causes[0] if len(causes) == 1 else error.derive(causes)
    if isinstance(
        error,
        (
            AgentTimeoutError,
            NonZeroAgentExitCodeError,
            ClassifiedTrialError,
            AgentRuntimeError,
        ),
    ):
        return error
    if isinstance(error, (CuaTransportError, CuaCommandError)):
        return EvaluatorFaultError(
            f"agent execution control transport failed: {error}",
            code="agent_control_transport_failed",
            phase="agent_execution",
        )
    return AgentRuntimeError(f"Agent runtime failed: {type(error).__name__}: {error}")


def _exception_leaves(error: BaseException) -> tuple[BaseException, ...]:
    if isinstance(error, BaseExceptionGroup):
        return tuple(
            leaf for cause in error.exceptions for leaf in _exception_leaves(cause)
        )
    return (error,)


class VerifierTimeoutError(asyncio.TimeoutError):
    pass


class EnvironmentStartTimeoutError(asyncio.TimeoutError):
    pass


class ControllerOperationTimeoutError(TimeoutError):
    """A controller-owned phase exceeded its operation deadline.
    ``cancellation_joined`` distinguishes a cooperative timeout from an
    external operation which ignored cancellation. The controller never waits
    without a second, bounded cancellation deadline.
    """

    def __init__(self, *, cancellation_joined: bool):
        super().__init__("controller operation timed out")
        self.cancellation_joined = cancellation_joined


class ControllerIsolationLostError(RuntimeError):
    pass


def _positive_timeout_from_env(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except ValueError as error:
        raise ValueError(f"{name} must be a positive finite number") from error
    if not math.isfinite(value) or value <= 0:
        raise ValueError(f"{name} must be a positive finite number")
    return value


def _consume_background_task_result(task: asyncio.Task[Any]) -> None:
    if task.cancelled():
        return
    try:
        task.exception()
    except asyncio.CancelledError:
        pass


TrialHookCallback = Callable[[TrialHookEvent], Awaitable[None]]

_LIFECYCLE_HEARTBEAT_INTERVAL_SECONDS = 15.0
_LIFECYCLE_STALE_AFTER_SECONDS = 60.0
_MANUAL_OUTCOME_FILENAME = "outcome.json"

_CONTROLLER_RUNTIME_CAPABILITIES = frozenset(
    {
        EXPLICIT_FINAL_MESSAGE,
        SHARED_MODEL_SERVICE,
        TRAJECTORY_SYNC,
    }
)


def _atomic_write_text(path: Path, value: str) -> None:
    """Durably replace one Trial metadata artifact."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        directory = os.open(path.parent, os.O_RDONLY)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)
    finally:
        temporary.unlink(missing_ok=True)


# The native deadline receipt is frozen inside the guest; host polling only
# learns of it. Each probe is a bridge /status round trip, so a 0.25s cadence
# across ~100 concurrent Trials saturated the shared controller event loop.
TERMINATION_PROBE_INTERVAL_SEC = 2.0


async def _wait_for_agent_execution(
    agent_run: Awaitable[None],
    timeout_sec: float | None,
    pause_clock: AgentPauseClock,
    log: logging.Logger,
    *,
    on_timeout: Callable[[], None] | None = None,
    on_cleanup_error: Callable[[Exception], None] | None = None,
    on_stopped: Callable[[], None] | None = None,
    termination_probe: Callable[[], Awaitable[dict | None]] | None = None,
    agent_termination_probe: Callable[[], Awaitable[dict | None]] | None = None,
    wall_timeout_sec: float | None = None,
    on_world_deadline: Callable[[dict], None] | None = None,
    on_unjoined: Callable[[asyncio.Task], None] | None = None,
    cancellation_join_timeout_sec: float = 5.0,
    terminal_cancellation_grace_sec: float = 0.0,
    on_slow_cancellation: Callable[[dict], None] | None = None,
) -> None:
    """Run the agent until it ends or an agent-owned terminal limit fires.

    ``terminal_cancellation_grace_sec`` extends the cancellation join only when
    this function itself raised the agent-owned terminal outcome (world
    deadline or wall/active timeout). That outcome is already fenced by its
    termination receipt, so a slow native close is controller latency, not a
    new outcome: it is reported through ``on_slow_cancellation`` and the
    unjoined task is retained through ``on_unjoined``. Without such a receipt
    an unjoined task remains an ``agent_cancellation_timeout`` fault.
    """
    timeout_unit = "active seconds" if pause_clock.enabled else "seconds"
    message = f"Agent execution timed out after {timeout_sec} {timeout_unit}"

    async def await_agent_run() -> None:
        await agent_run

    agent_task = asyncio.create_task(await_agent_run())
    wall_started = asyncio.get_running_loop().time()

    async def watch_limits():
        while True:
            remaining = (
                None
                if wall_timeout_sec is None
                else wall_timeout_sec
                - (asyncio.get_running_loop().time() - wall_started)
            )
            if remaining is not None and remaining <= 0:
                return {"reason": "agent_timeout"}
            try:
                async with asyncio.timeout(remaining):
                    # A native terminal receipt is an agent-owned completion
                    # fence.  Poll it before the world deadline so a result
                    # that has already been accepted cannot be replaced by a
                    # deadline observed during transport/session cleanup.
                    receipt = (
                        await agent_termination_probe()
                        if agent_termination_probe is not None
                        else None
                    )
                    if receipt is None:
                        receipt = (
                            await termination_probe()
                            if termination_probe is not None
                            else None
                        )
            except TimeoutError:
                if (
                    wall_timeout_sec is None
                    or asyncio.get_running_loop().time() - wall_started
                    < wall_timeout_sec
                ):
                    raise
                return {"reason": "agent_timeout"}
            if receipt is not None:
                return receipt
            if (
                wall_timeout_sec is not None
                and asyncio.get_running_loop().time() - wall_started >= wall_timeout_sec
            ):
                return {"reason": "agent_timeout"}
            await asyncio.sleep(TERMINATION_PROBE_INTERVAL_SEC)

    async def wait_execution():
        completed, _ = await asyncio.wait(
            {agent_task, limit_task}, return_when=asyncio.FIRST_COMPLETED
        )
        # The native fence precedes process exit. Re-read it when an adapter
        # reports SIGKILL before the host observer has seen the receipt.
        receipt = (
            limit_task.result()
            if limit_task in completed
            else (await termination_probe() if termination_probe is not None else None)
        )
        nonlocal terminal_receipt
        if receipt is not None:
            if receipt.get("reason") == "agent_terminal":
                # A completed native result is already durably fenced.  Let
                # the adapter finish its bounded transport cleanup instead of
                # converting that receipt into a timeout.
                await agent_task
                return
            if receipt["reason"] == "world_deadline":
                # The deadline and the final native result can become visible
                # to the controller in either order.  Re-read the durable
                # agent fence before attributing the trial to the world.  A
                # terminal receipt already recorded by the agent wins; a
                # result produced after the deadline is still fenced by the
                # normal world-deadline path.
                agent_receipt = (
                    await agent_termination_probe()
                    if agent_termination_probe is not None
                    else None
                )
                if agent_receipt is not None:
                    await agent_task
                    return
                if on_world_deadline is not None:
                    on_world_deadline(receipt)
                terminal_receipt = WorldDeadlineError(receipt)
                raise terminal_receipt
            if on_timeout is not None:
                on_timeout()
            terminal_receipt = AgentTimeoutError(
                f"Agent execution reached the {wall_timeout_sec}s wall limit"
            )
            raise terminal_receipt
        await agent_task

    # Set only once the agent-owned terminal receipt has been recorded.
    terminal_receipt: AgentTimeoutError | None = None
    limit_task = asyncio.create_task(watch_limits())
    execution_task = asyncio.create_task(wait_execution())
    try:
        if pause_clock.enabled:
            await wait_for_active_time(
                asyncio.shield(execution_task),
                timeout_sec,
                pause_clock,
                logger=log,
            )
        else:
            await asyncio.wait_for(asyncio.shield(execution_task), timeout=timeout_sec)
    except AgentTimeoutError:
        raise
    except TimeoutError as error:
        if agent_task.done() and not agent_task.cancelled():
            raise
        if on_timeout is not None:
            on_timeout()
        terminal_receipt = AgentTimeoutError(message)
        raise terminal_receipt from error
    finally:
        primary_error = sys.exception()
        tasks = (execution_task, limit_task, agent_task)
        for task in tasks:
            if not task.done():
                task.cancel()
        loop = asyncio.get_running_loop()
        cancelled_at = loop.time()
        deadline = cancelled_at + cancellation_join_timeout_sec
        fenced_terminal = (
            terminal_receipt is not None and primary_error is terminal_receipt
        )
        extended = False
        completed, pending = set(), set(tasks)
        interrupted = False
        while pending:
            remaining = deadline - loop.time()
            if remaining <= 0:
                if (
                    fenced_terminal
                    and not extended
                    and terminal_cancellation_grace_sec > 0
                ):
                    extended = True
                    deadline += terminal_cancellation_grace_sec
                    continue
                break
            try:
                done, pending = await asyncio.wait(pending, timeout=remaining)
                completed.update(done)
            except asyncio.CancelledError:
                interrupted = True
        for task in completed:
            if task is not agent_task:
                _consume_background_task_result(task)
        for task in pending:
            if on_unjoined is not None:
                on_unjoined(task)
            else:
                task.add_done_callback(_consume_background_task_result)
        if fenced_terminal and (extended or pending):
            diagnostic = {
                "code": "agent_cancellation_slow",
                "terminal_reason": terminal_receipt.reason,
                "cancellation_join_timeout_sec": cancellation_join_timeout_sec,
                "terminal_cancellation_grace_sec": terminal_cancellation_grace_sec,
                "joined": not pending,
                "join_delay_sec": None if pending else loop.time() - cancelled_at,
                "pending_tasks": sorted(task.get_name() for task in pending),
            }
            log.warning(
                "Agent execution was slow to stop after %s: %s",
                terminal_receipt.reason,
                diagnostic,
            )
            if on_slow_cancellation is not None:
                try:
                    on_slow_cancellation(diagnostic)
                except Exception as evidence_error:
                    primary_error.add_note(
                        "Cannot record slow agent cancellation: "
                        f"{type(evidence_error).__name__}: {evidence_error}"
                    )
                    log.exception("Cannot persist slow agent cancellation")
        if pending and not fenced_terminal:
            raise EvaluatorFaultError(
                "Agent execution did not stop within its cancellation deadline",
                code="agent_cancellation_timeout",
                phase="post_agent_environment",
            ) from primary_error
        if pending:
            # The agent-owned terminal outcome stands and propagates when this
            # finally block ends. The retained task is owned by the Trial,
            # which joins or kills it during environment teardown.
            primary_error.add_note(
                "Agent execution had not stopped after its cancellation "
                "deadline and grace; the controller retained it for teardown"
            )
        else:
            await _finish_joined_agent_execution(
                agent_task,
                primary_error,
                log,
                on_cleanup_error=on_cleanup_error,
                on_stopped=on_stopped,
                interrupted=interrupted,
            )


async def _finish_joined_agent_execution(
    agent_task: asyncio.Task,
    primary_error: BaseException | None,
    log: logging.Logger,
    *,
    on_cleanup_error: Callable[[Exception], None] | None,
    on_stopped: Callable[[], None] | None,
    interrupted: bool,
) -> None:
    try:
        await agent_task
    except asyncio.CancelledError:
        pass
    except Exception as cleanup_error:
        if primary_error is None:
            raise
        if cleanup_error is not primary_error:
            primary_error.add_note(
                "Agent cancellation cleanup also failed: "
                f"{type(cleanup_error).__name__}: {cleanup_error}"
            )
            log.exception("Agent cancellation cleanup failed")
            if on_cleanup_error is not None:
                try:
                    on_cleanup_error(cleanup_error)
                except Exception as evidence_error:
                    primary_error.add_note(
                        "Cleanup evidence could not be saved: "
                        f"{type(evidence_error).__name__}: {evidence_error}"
                    )
                    log.exception("Cannot persist agent cleanup failure")
    if on_stopped is not None:
        try:
            on_stopped()
        except Exception as evidence_error:
            if primary_error is None:
                raise
            primary_error.add_note(f"Cannot record execution stop: {evidence_error}")
            log.exception("Cannot persist execution stop")
    if interrupted and primary_error is None:
        raise asyncio.CancelledError


@dataclass
class ExecutionObservers:
    label: str
    mirror_stop: asyncio.Event | None = None
    mirror_task: asyncio.Task[None] | None = None
    message_stop: asyncio.Event | None = None
    message_task: asyncio.Task[None] | None = None
    mirror_progress: Callable[[], object] | None = None


class Trial:
    """
    Runs a trial of a given agent on an environment.

    1. Initializes the environment.
    2. Runs the agent on the environment.
    3. Verifies the results.
    4. Saves the results.
    5. Cleans up the environment.
    6. Uploads the results.
    """

    _AGENT_SETUP_TIMEOUT_SEC = 360

    def _mark_failure(self, failure: TrialFailure) -> None:
        if failure in self.result.failures:
            return
        self.result.failures.append(failure)
        current = self.result.status or TrialStatus.SCORED
        if STATUS_SEVERITY[failure.status] >= STATUS_SEVERITY[current]:
            self.result.status = failure.status
        if self.result.status == TrialStatus.WORLD_ENGINE_FAULTED:
            self._settle_world_incident()
            self.result.status = self._model_service_headline(self.result.failures)

    _WORLD_INCIDENT_MARKERS = ("world engine faulted; incident=", "World runtime failed:")

    def _settle_world_incident(self) -> None:
        """A faulted World makes every later Engine/Guest failure a consequence.

        Once the World kernel records an incident, privileged requests answer
        ``world engine faulted; incident=...`` and the guest settlement and
        native bridge fail after it (v3.6 I-9: a plugin fault surfaced as a
        Guest ``/claim-output`` HTTP 500). The incident is deterministic for
        this World, so no World failure of this trial is retryable, and the
        incident is listed first so it is the headline cause.
        """
        failures = self.result.failures
        incident = next(
            (
                f
                for f in failures
                if f.status == TrialStatus.WORLD_ENGINE_FAULTED
                and any(marker in (f.message or "") for marker in self._WORLD_INCIDENT_MARKERS)
            ),
            None,
        )
        if incident is None:
            return
        settled = [
            f.model_copy(update={"retryable": False})
            if f.status == TrialStatus.WORLD_ENGINE_FAULTED and f.retryable
            else f
            for f in failures
        ]
        head = next(f for f in settled if f.message == incident.message and f.code == incident.code)
        self.result.failures[:] = [head] + [f for f in settled if f is not head]

    @staticmethod
    def _model_service_headline(failures) -> TrialStatus:
        """Name a native-wrapped upstream model failure as a model-service fault.

        A harness that reports a provider 5xx through its native protocol is
        recorded as ``native_harness_protocol_failed``; the model gateway
        records the same request as ``model_delivery_unrecovered``. When those
        are the only World Engine failures, the model service owns the trial
        (v3.6 I-7).
        """
        world = [f for f in failures if f.status == TrialStatus.WORLD_ENGINE_FAULTED]
        delivery = any(
            f.status == TrialStatus.MODEL_SERVICE_FAULTED
            and f.code == "model_delivery_unrecovered"
            for f in failures
        )
        if (
            delivery
            and world
            and all(
                f.code == "native_harness_protocol_failed"
                and upstream_model_failure(f.message)
                for f in world
            )
        ):
            rest = [
                f.status for f in failures if f.status != TrialStatus.WORLD_ENGINE_FAULTED
            ]
            return max(rest, key=STATUS_SEVERITY.__getitem__)
        return TrialStatus.WORLD_ENGINE_FAULTED

    def _track_unjoined_controller_task(self, task: asyncio.Task[None]) -> None:
        self._unjoined_controller_tasks.add(task)

        def task_finished(completed: asyncio.Task[None]) -> None:
            self._unjoined_controller_tasks.discard(completed)
            _consume_background_task_result(completed)

        task.add_done_callback(task_finished)

    async def _run_controller_operation(
        self,
        operation: Coroutine[Any, Any, None],
        *,
        timeout_sec: float,
        task_name: str,
        defer_caller_cancellation: bool = False,
        progress: Callable[[], object] | None = None,
        progress_ceiling_sec: float | None = None,
    ) -> None:
        """Run one external operation with bounded timeout cancellation.

        ``asyncio.wait_for`` can wait forever when its target ignores
        cancellation. A Trial controller cannot: after the operation deadline
        it gets one short cancellation-join window. Cleanup-owned operations
        defer caller cancellation until teardown finishes, without extending
        the operation's original absolute deadline.

        With ``progress``, ``timeout_sec`` is an idle limit: any change in the
        observed value restarts it, up to ``progress_ceiling_sec`` in total.
        """

        loop = asyncio.get_running_loop()
        started = loop.time()
        deadline = started + timeout_sec
        ceiling = (
            started + max(timeout_sec, progress_ceiling_sec)
            if progress is not None and progress_ceiling_sec is not None
            else deadline
        )
        last_progress = progress() if progress is not None else None
        finished_at: float | None = None

        async def timed_operation() -> None:
            nonlocal finished_at
            try:
                await operation
            finally:
                finished_at = loop.time()

        task = asyncio.create_task(timed_operation(), name=task_name)
        completed: set[asyncio.Task[None]] = set()
        while not completed:
            now = asyncio.get_running_loop().time()
            if progress is not None and now >= deadline:
                current = progress()
                if current != last_progress and deadline < ceiling:
                    last_progress = current
                    deadline = min(ceiling, now + timeout_sec)
            remaining = deadline - now
            if remaining <= 0:
                break
            try:
                completed, _ = await asyncio.wait(
                    {task},
                    timeout=remaining if progress is None else min(remaining, 30.0),
                )
            except asyncio.CancelledError:
                if defer_caller_cancellation:
                    self._controller_cancellation_deferred = True
                    continue
                task.cancel()
                completed, _ = await asyncio.wait(
                    {task}, timeout=self._phase_cancellation_join_timeout_sec
                )
                if not completed:
                    self._track_unjoined_controller_task(task)
                raise
        if completed:
            if finished_at is not None and finished_at <= deadline:
                task.result()
                return
            # A blocked event loop can deliver completion and the deadline
            # together. Late completion is still a timeout, never success.
            _consume_background_task_result(task)
            raise ControllerOperationTimeoutError(cancellation_joined=True)

        task.cancel()
        completed, _ = await asyncio.wait(
            {task}, timeout=self._phase_cancellation_join_timeout_sec
        )
        cancellation_joined = bool(completed)
        if completed:
            _consume_background_task_result(task)
        else:
            self._track_unjoined_controller_task(task)
        raise ControllerOperationTimeoutError(cancellation_joined=cancellation_joined)

    def _retain_termination_receipt(self, path, receipt, task) -> None:
        pending = getattr(self, "_pending_termination_receipts", None)
        if pending is None:
            pending = self._pending_termination_receipts = {}
        if path not in pending:
            pending[path] = (receipt, set())
        stored, owners = pending[path]
        if stored is not receipt:
            raise RuntimeError("controller termination receipt ownership changed")
        owners.add(task)

    def _record_joined_termination_receipts(self) -> None:
        # A timeout may expire before native shutdown completes. Evidence still
        # requires the actual join; provider removal alone never supplies one.
        if self._unjoined_controller_tasks:
            return
        pending = getattr(self, "_pending_termination_receipts", {})
        for path, (receipt, owners) in list(pending.items()):
            if not owners or not all(task.done() for task in owners):
                continue
            if receipt["controller_joined_at"] is None:
                receipt["controller_joined_at"] = datetime.now(UTC).timestamp()
                _atomic_write_text(path, json.dumps(receipt))
            del pending[path]

    async def _join_unjoined_controller_tasks_after_shutdown(self) -> bool:
        pending = set(self._unjoined_controller_tasks)
        if not pending:
            self._record_joined_termination_receipts()
            return True
        for task in pending:
            task.cancel()
        deadline = (
            asyncio.get_running_loop().time()
            + self._phase_cancellation_join_timeout_sec
        )
        completed: set[asyncio.Task[None]] = set()
        while pending:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                newly_completed, pending = await asyncio.wait(
                    pending,
                    timeout=remaining,
                )
                completed.update(newly_completed)
            except asyncio.CancelledError:
                self._controller_cancellation_deferred = True
        for task in completed:
            self._unjoined_controller_tasks.discard(task)
            _consume_background_task_result(task)
        if pending:
            self._logger.critical(
                "%d controller operations survived provider shutdown",
                len(pending),
            )
            return False
        self._record_joined_termination_receipts()
        return True

    def _phase_deadline(self, operation_timeout_sec: float) -> float:
        return operation_timeout_sec + self._phase_cancellation_join_timeout_sec

    async def _after_agent_execution_with_timeout(
        self,
        *,
        label: str,
        mirror_stop: asyncio.Event | None = None,
        mirror_task: asyncio.Task[None] | None = None,
        message_stop: asyncio.Event | None = None,
        message_task: asyncio.Task[None] | None = None,
        mirror_progress: Callable[[], object] | None = None,
    ) -> None:
        timeout_sec = self._after_agent_execution_timeout_sec
        # A mirror drain that keeps copying evidence is slow storage, not a
        # fault: the timeout then bounds idle time, under a hard ceiling, so a
        # long but advancing drain never forces a whole-trial retry.
        ceiling_sec = (
            max(timeout_sec, self._after_agent_execution_ceiling_sec)
            if mirror_progress is not None
            else timeout_sec
        )
        await self._transition_lifecycle(
            TrialLifecycleEventState.AGENT_COMPLETED,
            TrialLifecyclePhase.POST_AGENT_ENVIRONMENT,
            timeout_seconds=self._phase_deadline(ceiling_sec),
        )

        stage = "environment hook"

        def drain_progress() -> object:
            # Only the drain advances this; other stages keep a fixed budget.
            if stage != "live artifact mirror drain" or mirror_progress is None:
                return None
            return mirror_progress()

        async def record_stage(name: str) -> None:
            nonlocal stage
            stage = name
            payload = (
                json.dumps(
                    {
                        "phase": "post_agent_environment",
                        "stage": stage,
                        "observed_at": datetime.now(UTC).isoformat(),
                    }
                )
                + "\n"
            )

            def append() -> None:
                with (self._trial_paths.trial_dir / "controller-stages.jsonl").open(
                    "a"
                ) as stream:
                    stream.write(payload)

            await asyncio.to_thread(append)

        async def stop_background_tasks() -> None:
            if mirror_stop is not None:
                mirror_stop.set()
            if message_stop is not None:
                message_stop.set()
            tasks = {
                task
                for task in (mirror_task, message_task)
                if task is not None and not task.done()
            }
            if not tasks:
                return
            for task in tasks:
                task.cancel()
            completed, pending = await asyncio.wait(
                tasks,
                timeout=self._phase_cancellation_join_timeout_sec,
            )
            for task in completed:
                _consume_background_task_result(task)
            for task in pending:
                self._track_unjoined_controller_task(task)

        async def finalize_post_agent() -> None:
            nonlocal stage
            failure: BaseException | None = None
            try:
                await record_stage("environment hook")
                await self._environment.after_agent_execution()
            except asyncio.CancelledError:
                raise
            except BaseException as error:
                failure = error

            if mirror_stop is not None:
                mirror_stop.set()
            if message_stop is not None:
                message_stop.set()
            if mirror_task is not None:
                await record_stage("live artifact mirror drain")
                try:
                    await mirror_task
                except asyncio.CancelledError:
                    raise
                except BaseException as error:
                    if failure is None or isinstance(error, ClassifiedTrialError):
                        failure = error

            if message_task is not None:
                await record_stage("live message shutdown")
                try:
                    await message_task
                except asyncio.CancelledError:
                    raise
                except BaseException as error:
                    if failure is None or isinstance(error, ClassifiedTrialError):
                        failure = error
            if failure is None and self._agent is not None:
                await record_stage("final observation boundary")
                try:
                    await asyncio.to_thread(self._agent.finalize_observations)
                except asyncio.CancelledError:
                    raise
                except BaseException as error:
                    if failure is None or isinstance(error, ClassifiedTrialError):
                        failure = error

            if self._runtime_capability_is_bound(TRAJECTORY_SYNC):
                await record_stage("final agent trajectory sync")
                try:
                    if self._agent is not None:
                        from harbor.utils.evidence_executor import observation_io

                        await observation_io(self._agent.sync_observations)
                    await self._environment.drain_agent_trajectory(
                        self._trial_paths.agent_dir
                    )
                except asyncio.CancelledError:
                    raise
                except BaseException as error:
                    if failure is None or isinstance(error, ClassifiedTrialError):
                        failure = error
            if failure is not None:
                raise failure
            await record_stage("complete")

        try:
            await self._run_controller_operation(
                finalize_post_agent(),
                timeout_sec=timeout_sec,
                task_name=f"post-agent-environment:{self.config.trial_name}",
                progress=drain_progress if mirror_progress is not None else None,
                progress_ceiling_sec=ceiling_sec,
            )
        except ControllerOperationTimeoutError as error:
            await stop_background_tasks()
            raise EvaluatorFaultError(
                f"{label} {stage} timed out after {timeout_sec:g} seconds"
                + (" without progress" if mirror_progress is not None else ""),
                code="post_agent_environment_timeout",
                phase="post_agent_environment",
            ) from error
        except asyncio.CancelledError:
            await stop_background_tasks()
            raise
        except ClassifiedTrialError:
            raise
        except Exception as error:
            raise EvaluatorFaultError(
                f"{label} {stage} failed: {type(error).__name__}: {error}",
                code="post_agent_environment_failed",
                phase="post_agent_environment",
            ) from error

    async def _finalize_agent_artifacts_with_timeout(self) -> None:
        if self._agent_artifacts_attempted:
            return
        self._agent_artifacts_attempted = True
        timeout_sec = self._after_agent_artifacts_timeout_sec
        await self._transition_lifecycle(
            TrialLifecycleEventState.AGENT_COMPLETED,
            TrialLifecyclePhase.AGENT_ARTIFACTS,
            timeout_seconds=self._phase_deadline(timeout_sec),
        )

        stage = "agent log download"

        async def finalize_agent_artifacts() -> None:
            nonlocal stage
            await self._maybe_download_logs(
                source_dir=EnvironmentPaths.agent_dir.as_posix(),
                target_dir=self._trial_paths.agent_dir,
            )
            stage = "agent host-context population"
            await self._maybe_populate_agent_context_async()
            stage = "post-agent artifact hook"
            await self._environment.after_agent_artifacts()

        try:
            await self._run_controller_operation(
                finalize_agent_artifacts(),
                timeout_sec=timeout_sec,
                task_name=f"agent-artifacts:{self.config.trial_name}",
            )
        except ControllerOperationTimeoutError as error:
            raise EvaluatorFaultError(
                f"{stage} timed out after {timeout_sec:g} seconds",
                code="post_agent_artifacts_timeout",
                phase="post_agent_artifacts",
            ) from error
        except ClassifiedTrialError:
            raise
        except Exception as error:
            raise EvaluatorFaultError(
                f"{stage} failed: {type(error).__name__}: {error}",
                code="post_agent_artifacts_failed",
                phase="post_agent_artifacts",
            ) from error

    def _record_lifecycle_failure(
        self,
        error: BaseException,
        *,
        code: str,
        phase: str,
        message: str | None = None,
    ) -> None:
        if isinstance(error, BaseExceptionGroup):
            for cause in _exception_leaves(error):
                self._record_lifecycle_failure(cause, code=code, phase=phase)
            return
        if isinstance(error, ClassifiedTrialError):
            failure = error.failure
        elif isinstance(error, AgentAPIError):
            failure = ModelServiceFaultError(
                str(error),
                code="agent_api_error",
                retryable=not deterministic_model_failure(str(error)),
            ).failure
        else:
            failure = TrialFailure(
                status=TrialStatus.EVALUATOR_FAULTED,
                code=code,
                owner="evaluator",
                phase=phase,
                message=message or f"{type(error).__name__}: {error}",
                retryable=True,
            )
        self._mark_failure(failure)
        if self.result.exception_info is None:
            self.result.exception_info = ExceptionInfo.from_exception(error)

    async def _attribute_native_api_failure(self, error):
        root = os.environ.get("LIFEWORLD_MODEL_GATEWAY_STATE")
        if (
            not isinstance(error, NativeAgentAPIError)
            or self._run_plan is None
            or not root
        ):
            return error
        from harbor.environments.lifeworld.model_failure_attribution import (
            read_model_output_failure,
        )

        try:
            proof = await asyncio.to_thread(
                read_model_output_failure,
                Path(root),
                self.config.trial_name,
                error.native_failure,
            )
        except Exception:
            logger.debug("Native API failure attribution unavailable", exc_info=True)
            return error
        if proof is None:
            return error
        try:
            await asyncio.to_thread(
                _atomic_write_text,
                self._trial_paths.trial_dir / "agent-failure-attribution.json",
                json.dumps(proof, ensure_ascii=False, allow_nan=False),
            )
        except (OSError, ValueError, TypeError):
            self._record_lifecycle_failure(
                EvidenceFaultError(
                    "Cannot persist native failure attribution evidence",
                    code="agent_failure_attribution_unwritten",
                ),
                code="agent_failure_attribution_unwritten",
                phase="agent_execution",
            )
            return error
        return ClassifiedTrialError(
            TrialFailure(
                status=TrialStatus.AGENT_FAILED,
                code="agent_model_output_rejected",
                owner="agent",
                phase="agent_execution",
                message="Native terminal retry chain contains only verified model-output tool rejections",
                retryable=False,
            )
        )

    def _adopt_verifier_outcome(self) -> None:
        verifier = self.result.verifier_result
        if verifier is None:
            return
        for failure in verifier.failures:
            self._mark_failure(failure)
        if self.result.status is None and verifier.status is not None:
            self.result.status = verifier.status

    def _publish_complete_scorecard_outcome(self) -> None:
        verifier = self.result.verifier_result
        if verifier is None or verifier.score_breakdown is None:
            return
        failures = list(verifier.failures)
        for failure in self.result.failures:
            if failure not in failures:
                failures.append(failure)
        status = max(
            (failure.status for failure in failures),
            key=lambda value: STATUS_SEVERITY[value],
            default=verifier.status or TrialStatus.SCORED,
        )
        verifier.status = status
        verifier.failures = failures
        scorecard = dict(verifier.score_breakdown)
        evaluation_disabled = scorecard.get("evaluation_mode") == "none"
        if status in REWARD_SUPPRESSING_STATUSES or evaluation_disabled:
            verifier.rewards = None
        scorecard["status"] = status.value
        # "valid" means the scorecard describes a real, comparable attempt.
        # A failed agent attempt still is one; an abandoned or expired session
        # is not, for a different reason than a fault -- which the status field
        # keeps distinct.
        scorecard["valid"] = (
            not evaluation_disabled and status not in REWARD_SUPPRESSING_STATUSES
        )
        if not scorecard["valid"]:
            scorecard["task_success"] = None
        scorecard["failures"] = [
            failure.model_dump(mode="json") for failure in failures
        ]
        aggregation = dict(scorecard.get("aggregation") or {})
        reward_published = verifier.rewards is not None
        suppressing_failures = [
            failure
            for failure in failures
            if failure.status in REWARD_SUPPRESSING_STATUSES
        ]
        if (
            not reward_published
            and not suppressing_failures
            and not evaluation_disabled
        ):
            raise RuntimeError(
                "reward suppression requires an infrastructure fault "
                "or an operator abandon/expiry"
            )
        aggregation["reward_published"] = reward_published
        aggregation["reward_not_published_reason"] = (
            None
            if reward_published
            else {
                "status": max(
                    (failure.status for failure in suppressing_failures),
                    key=lambda value: STATUS_SEVERITY[value],
                    default=TrialStatus.UNSCORED,
                ).value,
                "failure_codes": [failure.code for failure in suppressing_failures],
            }
        )
        scorecard["aggregation"] = aggregation
        verifier.score_breakdown = scorecard
        _atomic_write_text(
            self._trial_paths.score_breakdown_path,
            json.dumps(scorecard, ensure_ascii=False, indent=2),
        )

    def _negotiate_runtime_capabilities(self) -> None:
        """Resolve the one formal Run Plan before any provider side effect.

        Manual runs negotiate too. Returning early for them was not a
        simplification but a hole: the Run Plan is what binds the model services
        a trial needs, records which surface was run, and proves the environment
        supplies what the Task requires. Skipping it let an operator spend an
        hour on a flagship whose judge model was never resolved, and find out
        only when scoring failed with the work already spent.
        """

        manual = self.config.interaction.mode == "manual"
        catalog_id = self._environment.runtime_capability_catalog()
        task_root = self._task.task_dir
        has_build_manifest = (
            task_root is not None and (task_root / BUILD_MANIFEST_FILENAME).is_file()
        )
        if catalog_id is None:
            if has_build_manifest:
                raise RuntimeCapabilityError(
                    "runtime_contract_invalid",
                    "LifeWorld task requires a formal capability-aware environment",
                )
            return
        if catalog_id != CAPABILITY_CATALOG_SCHEMA_ID:
            raise RuntimeCapabilityError(
                "runtime_contract_invalid",
                f"environment requested unsupported capability catalog {catalog_id!r}",
            )
        # A person is the acting role in a manual trial: not an agent, but a
        # provider that can truthfully state what a human at a desktop supplies.
        actor: Any = HumanOperatorProvider() if manual else self._agent
        if actor is None:
            raise RuntimeCapabilityError(
                "runtime_contract_invalid",
                "formal capability negotiation requires an acting provider",
            )
        if task_root is None:
            raise RuntimeCapabilityError(
                "runtime_contract_invalid",
                "formal LifeWorld trials require a materialized task package",
            )

        catalog = load_capability_catalog()
        # Product interfaces are bound to the compiled Task before providers start.
        contract = load_task_runtime_contract(
            task_root,
            task_name=self._task.name,
            catalog=catalog,
            verifier_enabled=not self.config.verifier.disable,
        )
        if any(
            self._task.config.metadata.get("lifeworld_task_" + suffix)
            != getattr(contract, field)
            for field, suffix in (
                ("task_id", "id"),
                ("release_id", "release_id"),
                ("version", "version"),
            )
        ):
            raise RuntimeCapabilityError(
                "runtime_contract_invalid",
                "task metadata identity does not match the LifeWorld build",
            )
        # An agent may only run a surface it has been certified on. Inferring this
        # from whatever the agent happens to support at runtime would let an
        # uncertified combination produce a publishable score.
        certified = actor.supported_interfaces()
        if not set(contract.interfaces).issubset(certified):
            role = "operator" if manual else "agent"
            raise RuntimeCapabilityError(
                "runtime_contract_invalid",
                f"{role} is not certified for product interfaces "
                f"{sorted(set(contract.interfaces) - certified)}; "
                f"it supports {sorted(certified)}",
            )
        try:
            guest_user = self._environment.runtime_guest_user()
        except (TypeError, ValueError) as error:
            raise RuntimeCapabilityError(
                "runtime_contract_invalid",
                f"LifeWorld runtime guest identity is invalid: {error}",
            ) from error
        expected_guest_user = contract.guest_runtime["user"]
        task_agent_user = self._task.config.agent.user
        if (
            type(guest_user) is not str
            or guest_user != expected_guest_user
            or type(task_agent_user) is not str
            or task_agent_user != expected_guest_user
        ):
            raise RuntimeCapabilityError(
                "runtime_contract_invalid",
                "task, build, and environment guest identities diverge",
            )
        expected_working_directory = contract.guest_runtime["working_directory"]
        configured_working_directory = (
            self.config.interaction.shell_working_directory
            if manual
            else self.config.agent.kwargs.get("working_directory")
        )
        if (
            type(configured_working_directory) is not str
            or configured_working_directory != expected_working_directory
        ):
            raise RuntimeCapabilityError(
                "runtime_contract_invalid",
                "working_directory is not bound to the LifeWorld build",
            )
        expected_internet = contract.agent_runtime.get("allow_internet")
        if self._task.config.environment.allow_internet is not expected_internet:
            raise RuntimeCapabilityError(
                "runtime_contract_invalid",
                "task internet policy is not bound to the LifeWorld build",
            )

        providers = (
            RuntimeCapabilityProvider(
                role="agent",
                implementation=actor.import_path(),
                capabilities=actor.runtime_capabilities(),
            ),
            RuntimeCapabilityProvider(
                role="controller",
                implementation="harbor.trial.trial:Trial",
                capabilities=_CONTROLLER_RUNTIME_CAPABILITIES,
            ),
            RuntimeCapabilityProvider(
                role="environment",
                implementation=(
                    f"{type(self._environment).__module__}:"
                    f"{type(self._environment).__name__}"
                ),
                capabilities=self._environment.runtime_capabilities(),
            ),
        )
        plan = resolve_run_plan(
            contract,
            providers,
            catalog,
            controller_requirements=frozenset()
            if manual
            else frozenset({TRAJECTORY_SYNC}),
        )
        actor.bind_runtime_capabilities(plan.capabilities_for("agent"))
        if manual:
            assert isinstance(actor, HumanOperatorProvider)
            self._operator = actor
        self._environment.bind_runtime_capabilities(
            plan.capabilities_for("environment")
        )
        if plan.is_bound(SHARED_MODEL_SERVICE):
            bind_world_models = getattr(
                self._environment, "bind_world_model_services", None
            )
            if not callable(bind_world_models):
                raise RuntimeCapabilityError(
                    "runtime_contract_invalid",
                    "model.service.shared has no world model binding consumer",
                )
            try:
                if not manual:
                    from harbor.environments.lifeworld.model_gateway import (
                        principal_service,
                    )

                    agent = self._agent
                    service = actor.model_service_config()
                    if agent is None or service is None:
                        raise ValueError("an agent and model service are required")
                    service = principal_service(
                        service,
                        trial=self.config.trial_name,
                        role="agent",
                        interface=contract.interface,
                    )
                    agent.bind_model_service(service)
                bind_world_models()
            except (TypeError, ValueError) as error:
                raise RuntimeCapabilityError(
                    "runtime_contract_invalid",
                    f"model.service.shared binding is invalid: {error}",
                ) from error
        gateway_provenance = None
        if gateway_state := os.environ.get("LIFEWORLD_MODEL_GATEWAY_STATE"):
            gateway_provenance = json.loads(
                (Path(gateway_state) / "provenance.json").read_text()
            )
        write_run_plan(
            self._trial_paths.trial_dir / RUN_PLAN_FILENAME,
            plan,
            catalog,
            model_gateway=gateway_provenance,
        )
        self._run_plan = plan

    def __init__(self, config: TrialConfig, *, _task: Task | None = None):
        """Deprecated. Use ``await Trial.create(config)`` instead."""
        if _task is None:
            raise ValueError(
                "Instantiating Trial directly is deprecated. "
                "Use `await Trial.create(config)` instead."
            )
        if config.interaction.mode == "manual":
            config = config.model_copy(deep=True)
            environment_kwargs = dict(config.environment.kwargs)
            recording_value = environment_kwargs.get("desktop_recording")
            if isinstance(recording_value, dict):
                recording = dict(recording_value)
            else:
                recording = {}
            recording.setdefault("enabled", False)
            recording.setdefault("terminal_panel", False)
            recording.setdefault("live_preview_interval_sec", 1.0)
            environment_kwargs["desktop_recording"] = recording
            config.environment.kwargs = environment_kwargs

        self.config = config
        self.job_id = config.job_id
        self._after_agent_execution_timeout_sec = _positive_timeout_from_env(
            "HARBOR_AFTER_AGENT_EXECUTION_TIMEOUT_SEC",
            900.0,
        )
        self._after_agent_execution_ceiling_sec = _positive_timeout_from_env(
            "HARBOR_AFTER_AGENT_EXECUTION_CEILING_SEC",
            4 * 3600.0,
        )
        self._after_agent_artifacts_timeout_sec = _positive_timeout_from_env(
            "HARBOR_AFTER_AGENT_ARTIFACTS_TIMEOUT_SEC",
            900.0,
        )
        self._artifact_collection_timeout_sec = _positive_timeout_from_env(
            "HARBOR_ARTIFACT_COLLECTION_TIMEOUT_SEC",
            900.0,
        )
        self._phase_cancellation_join_timeout_sec = _positive_timeout_from_env(
            "HARBOR_PHASE_CANCELLATION_JOIN_TIMEOUT_SEC",
            5.0,
        )
        self._agent_cancellation_timeout_sec = _positive_timeout_from_env(
            "HARBOR_AGENT_CANCELLATION_TIMEOUT_SEC", 60.0
        )
        # Extra join window used only after an agent-owned terminal receipt
        # (world deadline / wall timeout) has fenced the agent. R135 native
        # closes after a world deadline joined in ~61-64 s: the guest fast-
        # forward sleep and the harness force-close are both shielded native
        # transactions that run back to back.
        self._agent_terminal_cancellation_grace_sec = _positive_timeout_from_env(
            "HARBOR_AGENT_TERMINAL_CANCELLATION_GRACE_SEC", 120.0
        )
        self._before_cleanup_hook_timeout_sec = _positive_timeout_from_env(
            "HARBOR_BEFORE_CLEANUP_HOOK_TIMEOUT_SEC",
            60.0,
        )
        self._environment_stop_timeout_sec = _positive_timeout_from_env(
            "HARBOR_ENVIRONMENT_STOP_TIMEOUT_SEC",
            600.0,
        )
        self._end_hook_timeout_sec = _positive_timeout_from_env(
            "HARBOR_END_HOOK_TIMEOUT_SEC",
            60.0,
        )
        self._result_persistence_timeout_sec = _positive_timeout_from_env(
            "HARBOR_RESULT_PERSISTENCE_TIMEOUT_SEC",
            60.0,
        )
        self._are_agent_logs_downloaded = False
        self._agent_context_postprocessed = False
        self._agent_artifacts_attempted = False
        self._artifact_collection_attempted = False
        self._agent_terminal_observed = False
        self._agent_evidence_frozen = False

        self._hooks: dict[TrialEvent, list[TrialHookCallback]] = {
            event: [] for event in TrialEvent
        }

        self._task = _task
        self._trial_paths = TrialPaths(trial_dir=self.trial_dir)
        self._trial_paths.mkdir()

        self._log_handler: logging.Handler | None = None
        self._init_logger()

        extra_kwargs = {}
        if (
            config.agent.name == AgentName.ORACLE.value
            and self._task._task_dir is not None
        ):
            extra_kwargs = {
                "task_dir": self._task._task_dir,
                "trial_paths": self._trial_paths,
            }
        if self._task.config.environment.mcp_servers:
            extra_kwargs["mcp_servers"] = self._task.config.environment.mcp_servers
        if self._task.config.environment.skills_dir:
            extra_kwargs["skills_dir"] = self._task.config.environment.skills_dir

        if config.agent.kwargs and "hint" in config.agent.kwargs:
            hint_content = self._task.load_hint(config.agent.kwargs.get("hint", "hint"))
            if hint_content:
                extra_kwargs["hint_content"] = hint_content
            else:
                self._logger.warning(
                    f"Hint file not found for version: {config.agent.kwargs['hint']}"
                )

        self._run_plan: ResolvedRunPlan | None = None
        # Set only for manual trials: the acting provider is a person, so there
        # is no agent object to hold the bound capabilities.
        self._operator: HumanOperatorProvider | None = None
        self._manual_outcome: ManualOutcome | None = None
        self._manual_session_observers: list[Callable[[ManualSession], None]] = []
        # The live-message sink for a manual trial, set once the session exists.
        self._manual_session: ManualSession | None = None
        self.human_evaluation = None
        if config.interaction.evaluation_mode == "human":
            from harbor.lifeworld_support.human_evaluation import HumanEvaluation

            self.human_evaluation = HumanEvaluation(self)
        self._agent = None
        if config.interaction.mode == "agent":
            self._agent = AgentFactory.create_agent_from_config(
                config.agent,
                logs_dir=self._trial_paths.agent_dir,
                logger=self._logger,
                **extra_kwargs,
            )

        self._environment = EnvironmentFactory.create_environment_from_config(
            config=config.environment,
            environment_dir=self._task.paths.environment_dir,
            environment_name=self._task.name,
            session_id=self.config.trial_name,
            trial_paths=self._trial_paths,
            task_env_config=self._task.config.environment,
            logger=self._logger,
        )
        try:
            self._negotiate_runtime_capabilities()
        except BaseException:
            self._close_logger_handler()
            raise

        _agent_base_timeout = (
            config.agent.override_timeout_sec or self._task.config.agent.timeout_sec
        )
        _agent_floor = config.agent.min_timeout_sec
        _agent_cap = config.agent.max_timeout_sec or float("inf")
        _agent_multiplier = (
            config.agent_timeout_multiplier
            if config.agent_timeout_multiplier is not None
            else config.timeout_multiplier
        )
        if _agent_base_timeout is not None:
            _agent_timeout = _agent_base_timeout
            if _agent_floor is not None:
                _agent_timeout = max(_agent_timeout, _agent_floor)
            self._agent_timeout_sec: float | None = (
                min(_agent_timeout, _agent_cap) * _agent_multiplier
            )
        else:
            self._agent_timeout_sec = None
        wall_cap = self._environment.execution_wall_timeout_sec()
        if wall_cap is not None:
            self._agent_timeout_sec = min(self._agent_timeout_sec or wall_cap, wall_cap)

        self._verifier_timeout_sec = min(
            config.verifier.override_timeout_sec
            or self._task.config.verifier.timeout_sec,
            config.verifier.max_timeout_sec or float("inf"),
        ) * (
            config.verifier_timeout_multiplier
            if config.verifier_timeout_multiplier is not None
            else config.timeout_multiplier
        )

        self._agent_setup_timeout_sec = (
            config.agent.override_setup_timeout_sec
            if config.agent.override_setup_timeout_sec is not None
            else self._AGENT_SETUP_TIMEOUT_SEC
        ) * (
            config.agent_setup_timeout_multiplier
            if config.agent_setup_timeout_multiplier is not None
            else self.config.timeout_multiplier
        )

        self._environment_build_timeout_sec = (
            self._environment.resolve_start_timeout_sec(
                self._task.config.environment.build_timeout_sec
                * (
                    config.environment_build_timeout_multiplier
                    if config.environment_build_timeout_multiplier is not None
                    else self.config.timeout_multiplier
                )
            )
        )

        self._result: TrialResult | None = None
        self._lifecycle_recorder: TrialLifecycleRecorder | None = None
        self._lifecycle_heartbeat_task: asyncio.Task[None] | None = None
        self._prepared = False
        self._agent_setup_failed = False
        self._unjoined_controller_tasks: set[asyncio.Task[None]] = set()
        self._cancel_requested = False
        self._controller_cancellation_deferred = False
        self._finalization_task: asyncio.Task[None] | None = None
        self._pending_post_agent: ExecutionObservers | None = None

    @property
    def result(self) -> TrialResult:
        if self._result is None:
            raise RuntimeError("Trial result accessed before initialization")
        return self._result

    def _runtime_capability_is_bound(self, capability: str) -> bool:
        return self._run_plan is not None and self._run_plan.is_bound(capability)

    async def _lifecycle_heartbeat_loop(self) -> None:
        while True:
            await asyncio.sleep(_LIFECYCLE_HEARTBEAT_INTERVAL_SECONDS)
            recorder = self._lifecycle_recorder
            if recorder is None:
                raise RuntimeError("lifecycle recorder disappeared while active")
            try:
                await asyncio.to_thread(recorder.heartbeat)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                self._record_lifecycle_failure(
                    error,
                    code="lifecycle_heartbeat_failed",
                    phase="lifecycle_observability",
                )
                self._logger.error(
                    "Lifecycle heartbeat failed for %s: %s",
                    self.config.trial_name,
                    error,
                    exc_info=True,
                )
                return

    async def _transition_lifecycle(
        self,
        state: TrialLifecycleEventState,
        phase: TrialLifecyclePhase,
        *,
        timeout_seconds: float | None = None,
        terminal_result: TrialLifecycleTerminalResult | None = None,
        occurred_at: datetime | None = None,
    ) -> bool:
        recorder = self._lifecycle_recorder
        if recorder is None:
            raise RuntimeError(
                "lifecycle transition attempted before lifecycle initialization"
            )
        try:
            await asyncio.to_thread(
                recorder.transition,
                state,
                phase,
                timeout_seconds=timeout_seconds,
                terminal_result=terminal_result,
                occurred_at=occurred_at,
            )
            return True
        except Exception as error:  # noqa: BLE001
            self._record_lifecycle_failure(
                error,
                code="lifecycle_transition_failed",
                phase="lifecycle_observability",
            )
            self._logger.error(
                "Lifecycle transition to %s/%s failed for %s: %s",
                state.value,
                phase.value,
                self.config.trial_name,
                error,
                exc_info=True,
            )
            return False

    async def _stop_lifecycle_heartbeat(self) -> None:
        task, self._lifecycle_heartbeat_task = (
            self._lifecycle_heartbeat_task,
            None,
        )
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    def _init_logger(self):
        self._logger = logger.getChild(f"{__name__}.{self.config.trial_name}")
        file_handler = logging.FileHandler(self._trial_paths.log_path, delay=True)
        file_handler.setLevel(logging.DEBUG)
        # Non-blocking: the logger only holds a QueueHandler that enqueues into a
        # process-wide in-memory queue. The real write() to log_path (on slow
        # 3fs) happens on a background QueueListener thread, so the asyncio event
        # loop thread never blocks on disk I/O while emitting a record.
        self._logger.addHandler(make_trial_queue_handler(file_handler))
        # The trial owns its file handler. Do not synchronously duplicate every
        # record through the job/global handlers and console capture.
        self._logger.propagate = False
        self._log_handler = file_handler

    def _close_logger_handler(self) -> None:
        if self._log_handler is not None:
            for handler in list(self._logger.handlers):
                self._logger.removeHandler(handler)
            # Enqueue a close sentinel; the background thread closes the file
            # only after all of this trial's buffered records are written.
            close_trial_handler(self._log_handler)
            self._log_handler = None

    def add_hook(self, event: TrialEvent, hook: TrialHookCallback) -> None:
        """Add an async hook to be called when the specified event occurs."""
        self._hooks[event].append(hook)

    async def _invoke_hooks(self, event: TrialEvent) -> None:
        """Invoke all hooks registered for the given event."""
        hook_event = TrialHookEvent(
            event=event,
            trial_id=self.config.trial_name,
            task_name=self._task.name,
            config=self.config,
            result=self._result,
        )
        for hook in self._hooks[event]:
            await hook(hook_event)

    @classmethod
    async def create(cls, config: TrialConfig) -> "Trial":
        configure_default_executor(
            default_max_workers=EnvironmentFactory.default_executor_threads(
                config.environment
            )
        )
        task = await cls._load_task(config)
        return await asyncio.to_thread(cls, config, _task=task)

    @classmethod
    async def _load_task(cls, config: TrialConfig) -> Task:
        if config.task.is_inline_task():
            inline = config.task.inline
            if inline is None:
                raise ValueError("inline task kind requires inline task data")
            return await asyncio.to_thread(
                Task.from_inline,
                task_id=inline.task_id,
                instruction=inline.instruction,
                docker_image=inline.docker_image,
                build_context=inline.build_context,
                tests_dir=inline.tests_dir,
                cpus=inline.cpus,
                memory_mb=inline.memory_mb,
                storage_mb=inline.storage_mb,
                agent_timeout_sec=inline.agent_timeout_sec,
                verifier_timeout_sec=inline.verifier_timeout_sec,
                build_timeout_sec=inline.build_timeout_sec,
                metadata=inline.metadata,
            )
        elif config.task.is_git_task() or config.task.is_package_task():
            client = TaskClient()
            task_id = config.task.get_task_id()

            task_dir = (
                await client.download_tasks(
                    task_ids=[task_id],
                    overwrite=config.task.overwrite,
                    output_dir=config.task.download_dir,
                )
            ).paths[0]

            return await asyncio.to_thread(cls._load_local_task, task_dir)
        else:
            if config.task.path is None:
                raise ValueError("Task path must be set for a local task.")
            return await asyncio.to_thread(cls._load_local_task, config.task.path)

    @staticmethod
    def _load_local_task(task_dir: Path) -> Task:
        from harbor.environments.lifeworld.task_input_cache import local_task_root

        return Task(task_dir=local_task_root(task_dir))

    @property
    def trial_dir(self) -> Path:
        return self.config.trial_dir

    async def capture_operator_frame(self):
        """Read the live desktop without agent actions, input, or time advancement."""
        from harbor.manual.action_space import DesktopActionSpace

        cua = getattr(self._environment, "cua", None)
        if cua is None:
            raise RuntimeError("The runtime does not expose a desktop")
        return await DesktopActionSpace(cua).capture_native_frame()

    def on_manual_session_ready(
        self, callback: Callable[[ManualSession], None]
    ) -> None:
        """Be told when a human-operated session becomes operable.

        A manual trial does not return until the operator finishes, so a caller
        that needs to hand them a console cannot wait on the trial. This fires at
        the one moment that matters: the Engine is up, the desktop is ready, and
        the session will accept actions.
        """
        self._manual_session_observers.append(callback)

    async def resume_development_preview(self) -> dict[str, Any]:
        """Start an explicitly paused manual world, including Task acceptance.

        Scoring and start-on-open are independent: enabling a verifier must not
        prevent a developer from opening their Task. Record inspection remains
        restricted separately to unscored development worlds.
        """
        engine_env = self.config.environment.kwargs.get("engine_env") or {}
        if (
            self.config.interaction.mode != "manual"
            or engine_env.get("LIFEWORLD_PREVIEW_PAUSED") != "1"
        ):
            raise RuntimeError("development activation requires a paused manual Trial")
        resume = getattr(self._environment, "resume_development_preview", None)
        if resume is None:
            raise RuntimeError(
                "environment does not support paused development previews"
            )
        return await resume()

    async def development_package_records(
        self, query: dict[str, str]
    ) -> dict[str, Any]:
        if self.config.interaction.mode != "manual" or not self.config.verifier.disable:
            raise RuntimeError("development evidence requires an unscored manual Trial")
        read = getattr(self._environment, "development_package_records", None)
        if read is None:
            raise RuntimeError("environment does not support package evidence")
        return await read(query)

    async def development_preview_logs(self) -> str:
        if self.config.interaction.mode != "manual" or not self.config.verifier.disable:
            raise RuntimeError("development logs require an unscored manual Trial")
        read = getattr(self._environment, "development_preview_logs", None)
        if read is None:
            raise RuntimeError("environment does not support development logs")
        return await read()

    def _announce_manual_session(self, session: ManualSession) -> None:
        # Also the delivery sink from here on: a proactive message that arrives
        # before the session exists is left for the next poll rather than lost.
        self._manual_session = session
        for observer in self._manual_session_observers:
            try:
                observer(session)
            except Exception:  # noqa: BLE001
                # An observer is a bystander. Its failure must not take down a
                # session an operator is about to be handed.
                self._logger.warning("manual session observer failed", exc_info=True)

    async def _setup_environment(self) -> None:
        await self._transition_lifecycle(
            TrialLifecycleEventState.RUNNING,
            TrialLifecyclePhase.ENVIRONMENT_SETUP,
            timeout_seconds=self._environment_build_timeout_sec,
        )
        await self._invoke_hooks(TrialEvent.ENVIRONMENT_START)

        self.result.environment_setup = TimingInfo(started_at=datetime.now(UTC))

        try:
            await self._start_environment_with_retry()
        finally:
            runtime_metadata = self._environment.runtime_metadata()
            if runtime_metadata:
                env_kwargs = dict(self.result.config.environment.kwargs)
                env_kwargs.update(runtime_metadata)
                self.result.config.environment.kwargs = env_kwargs
            self.result.environment_setup.finished_at = datetime.now(UTC)

    @retry(
        reraise=True,
        stop=stop_after_attempt(2),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=retry_if_exception_type(EnvironmentStartTimeoutError),
    )
    async def _start_environment_with_retry(self) -> None:
        self._environment.bind_participant_budget(
            phase="environment_setup", timeout_sec=self._environment_build_timeout_sec
        )
        try:
            await asyncio.wait_for(
                self._environment.start(
                    force_build=self.config.environment.force_build
                ),
                timeout=self._environment_build_timeout_sec,
            )
        except TimeoutError as e:
            if self._environment_build_timeout_sec is None:
                message = (
                    "Environment start hit an internal provider timeout "
                    "(outer timeout disabled)"
                )
            else:
                message = (
                    "Environment start timed out after "
                    f"{self._environment_build_timeout_sec} seconds"
                )
            raise EnvironmentStartTimeoutError(message) from e

    async def _setup_agent(self) -> None:
        if self._agent is None:
            raise RuntimeError("agent setup requested in manual interaction mode")
        await self._transition_lifecycle(
            TrialLifecycleEventState.RUNNING,
            TrialLifecyclePhase.AGENT_SETUP,
            timeout_seconds=self._agent_setup_timeout_sec,
        )
        self.result.agent_setup = TimingInfo(started_at=datetime.now(UTC))
        try:
            self._environment.bind_participant_budget(
                phase="agent_setup", timeout_sec=self._agent_setup_timeout_sec
            )
            await asyncio.wait_for(
                self._agent.presetup(environment=self._environment),
                timeout=self._agent_setup_timeout_sec,
            )
            self._environment.bind_participant_budget(
                phase="agent_setup", timeout_sec=self._agent_setup_timeout_sec
            )
            await asyncio.wait_for(
                self._agent.setup(environment=self._environment),
                timeout=self._agent_setup_timeout_sec,
            )
        except TimeoutError as e:
            if getattr(self._agent, "SETUP_TIMEOUT_IS_INFRASTRUCTURE", False) is True:
                raise WorldEngineFaultError(
                    "Preinstalled native harness setup timed out before agent execution",
                    code="native_harness_setup_timeout",
                    phase="agent_setup",
                ) from e
            raise AgentSetupTimeoutError(
                f"Agent setup timed out after {self._agent_setup_timeout_sec} seconds"
            ) from e
        finally:
            self.result.agent_setup.finished_at = datetime.now(UTC)

    async def _sync_agent_observations(
        self, stop: asyncio.Event, *, manual: bool = False
    ) -> None:
        """Synchronize evidence; native CUA owns all user input and its lifecycle."""
        if not self._runtime_capability_is_bound(TRAJECTORY_SYNC):
            await stop.wait()
            return
        last_usage_sync = 0.0
        from harbor.utils.evidence_executor import evidence_io, observation_io

        while not stop.is_set():
            if not manual and self._agent is not None:
                await observation_io(self._agent.sync_observations)
            await self._environment.sync_agent_trajectory(self._trial_paths.agent_dir)
            if asyncio.get_running_loop().time() - last_usage_sync >= 10:
                from harbor.environments.lifeworld.model_gateway import (
                    sync_gateway_usage,
                )

                await evidence_io(
                    sync_gateway_usage,
                    self.config.trial_name,
                    self._trial_paths.trial_dir / "model-usage.json",
                )
                last_usage_sync = asyncio.get_running_loop().time()
            try:
                await asyncio.wait_for(stop.wait(), timeout=0.1)
            except TimeoutError:
                pass

    async def _execute_agent(self) -> None:
        if self._agent is None:
            raise RuntimeError("agent execution requested in manual interaction mode")
        await self._invoke_hooks(TrialEvent.AGENT_START)

        self.result.agent_execution = TimingInfo(started_at=datetime.now(UTC))

        artifacts = self._agent.live_artifacts()
        mirror_stop = asyncio.Event()
        mirror = LiveArtifactMirror(
            artifacts=artifacts,
            reader=getattr(self._environment, "read_file_range", None),
            root=self._trial_paths.agent_dir,
            logger=self._logger,
        )
        mirror_task = asyncio.create_task(
            mirror.run(mirror_stop),
            name=f"live-artifacts:{self.config.trial_name}",
        )
        message_stop = asyncio.Event()
        message_task = asyncio.create_task(
            self._sync_agent_observations(message_stop),
            name=f"agent-observations:{self.config.trial_name}",
        )

        try:
            self.result.agent_result = AgentContext()

            await self._environment.before_agent_execution()

            pause_clock = get_agent_pause_clock()
            execution_deadline_seconds = (
                self._agent_timeout_sec
                if self._agent_timeout_sec is not None
                and math.isfinite(self._agent_timeout_sec)
                and self._agent_timeout_sec > 0
                and not pause_clock.enabled
                else None
            )
            await self._transition_lifecycle(
                TrialLifecycleEventState.RUNNING,
                TrialLifecyclePhase.AGENT_EXECUTION,
                timeout_seconds=execution_deadline_seconds,
            )
            wall_limit = self._environment.execution_wall_timeout_sec()
            participant_limit = execution_deadline_seconds
            if wall_limit is not None:
                participant_limit = min(participant_limit or wall_limit, wall_limit)
            self._environment.bind_participant_budget(
                phase="agent_execution", timeout_sec=participant_limit
            )
            terminal_observer_binder = getattr(
                self._agent, "bind_live_terminal_observer", None
            )
            evidence_freezer = getattr(
                self._environment, "freeze_evidence_high_water", None
            )
            if callable(terminal_observer_binder) and callable(evidence_freezer):

                async def observe_terminal_boundary(stage: str) -> None:
                    if stage == "terminal_observed":
                        if self._agent_terminal_observed:
                            return
                        transitioned = await self._transition_lifecycle(
                            TrialLifecycleEventState.AGENT_COMPLETED,
                            TrialLifecyclePhase.TERMINAL_OBSERVED,
                        )
                        if not transitioned:
                            raise EvaluatorFaultError(
                                "terminal observation could not be persisted",
                                code="terminal_observation_persistence_failed",
                                phase="lifecycle_observability",
                            )
                        self._agent_terminal_observed = True
                        return
                    if stage == "evidence_high_water":
                        if self._agent_evidence_frozen:
                            return
                        if not self._agent_terminal_observed:
                            raise RuntimeError(
                                "evidence high-water cannot precede terminal observation"
                            )
                        try:
                            await evidence_freezer()
                        except ClassifiedTrialError:
                            raise
                        except Exception as error:
                            raise EvaluatorFaultError(
                                "terminal evidence high-water capture failed: "
                                f"{type(error).__name__}: {error}",
                                code="evidence_high_water_failed",
                                phase="evidence_collection",
                            ) from error
                        self._agent_evidence_frozen = True
                        return
                    raise ValueError(f"unknown terminal boundary stage: {stage!r}")

                terminal_observer_binder(observe_terminal_boundary)
            agent_run = self._agent.run(
                instruction=self._task.instruction,
                environment=self._environment,
                context=self.result.agent_result,
            )

            termination = None

            def agent_idle_wait(requested_at: float) -> bool:
                # I-1: a real-time limit that fires while the controller is
                # fast-forwarding an idle world is a budget ending, not a hang.
                path = self._trial_paths.agent_dir / "world-idle.jsonl"
                try:
                    lines = [
                        json.loads(line)
                        for line in path.read_text().splitlines()[-64:]
                        if line.strip()
                    ]
                    written = path.stat().st_mtime
                except (OSError, ValueError):
                    return False
                return idle_wait_from_world_idle(
                    lines, requested_at=requested_at, cancelled_at=written
                )

            def record_agent_timeout() -> None:
                nonlocal termination
                if self._run_plan is None:
                    return
                requested_at = datetime.now(UTC).timestamp()
                termination = {
                    "trial": self.config.trial_name,
                    "principal": "agent",
                    "reason": "agent_timeout",
                    "requested_at": requested_at,
                    "controller_joined_at": None,
                    "idle_wait": agent_idle_wait(requested_at),
                }
                _atomic_write_text(
                    self._trial_paths.trial_dir / "agent-termination.json",
                    json.dumps(termination),
                )

            def record_agent_stopped() -> None:
                if termination is not None:
                    termination["controller_joined_at"] = datetime.now(UTC).timestamp()
                    if termination.get("reason") == "agent_timeout":
                        # The fast-forward's own cancellation is written after
                        # the request; re-read so it is attributed correctly.
                        termination["idle_wait"] = termination.get(
                            "idle_wait"
                        ) or agent_idle_wait(termination["requested_at"])
                    _atomic_write_text(
                        self._trial_paths.trial_dir / "agent-termination.json",
                        json.dumps(termination),
                    )

            def record_world_deadline(receipt) -> None:
                record_agent_timeout()
                if termination is not None:
                    termination.update(reason="world_deadline", world=receipt)
                    _atomic_write_text(
                        self._trial_paths.trial_dir / "agent-termination.json",
                        json.dumps(termination),
                    )

            def retain_unjoined_agent(task) -> None:
                self._track_unjoined_controller_task(task)
                if termination is not None:
                    self._retain_termination_receipt(
                        self._trial_paths.trial_dir / "agent-termination.json",
                        termination,
                        task,
                    )

            def record_cleanup_error(error: Exception) -> None:
                _atomic_write_text(
                    self._trial_paths.trial_dir / "agent-cleanup-failure.json",
                    ExceptionInfo.from_exception(error).model_dump_json(indent=2),
                )

            def record_slow_cancellation(diagnostic: dict) -> None:
                self._record_slow_agent_cancellation(diagnostic, termination)

            agent_task = asyncio.create_task(
                _wait_for_agent_execution(
                    agent_run,
                    self._agent_timeout_sec,
                    pause_clock,
                    self._logger,
                    on_timeout=record_agent_timeout,
                    on_cleanup_error=record_cleanup_error,
                    on_stopped=record_agent_stopped,
                    termination_probe=self._environment.execution_termination,
                    agent_termination_probe=getattr(
                        self._environment, "agent_execution_termination", None
                    ),
                    wall_timeout_sec=self._environment.execution_wall_timeout_sec(),
                    on_world_deadline=record_world_deadline,
                    on_unjoined=retain_unjoined_agent,
                    cancellation_join_timeout_sec=self._agent_cancellation_timeout_sec,
                    terminal_cancellation_grace_sec=getattr(
                        self, "_agent_terminal_cancellation_grace_sec", 0.0
                    ),
                    on_slow_cancellation=record_slow_cancellation,
                ),
                name=f"agent-execution:{self.config.trial_name}",
            )
            try:
                completed, _ = await asyncio.wait(
                    {agent_task, message_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                if message_task in completed:
                    message_error = message_task.exception()
                    if message_error is None:
                        message_error = EvaluatorFaultError(
                            "live-message pump stopped before agent execution ended",
                            code="message_pump_stopped",
                            phase="agent_message_delivery",
                        )
                    await self._cancel_agent_task(agent_task)
                    raise message_error
                await agent_task
            except asyncio.CancelledError:
                stop_receipt = {
                    "trial": self.config.trial_name,
                    "principal": "agent",
                    "reason": "controller_cancelled",
                    "requested_at": datetime.now(UTC).timestamp(),
                    "controller_joined_at": None,
                }
                stop_path = self._trial_paths.trial_dir / "controller-termination.json"
                _atomic_write_text(stop_path, json.dumps(stop_receipt))
                self._retain_termination_receipt(stop_path, stop_receipt, agent_task)
                await self._cancel_agent_task(agent_task)
                self._record_joined_termination_receipts()
                raise
            except Exception as error:
                normalized = _agent_execution_error(error)
                if normalized is error:
                    raise
                raise normalized from error
        finally:
            self.result.agent_execution.finished_at = datetime.now(UTC)
            try:
                self._adopt_session_settlement()
            except (OSError, ValueError) as error:
                self._logger.warning("session settlement receipt unreadable: %s", error)
            # Execution health supervises native execution, not the bounded
            # evidence drain. The outer controller finishes these observers
            # after its health monitors have joined.
            self._pending_post_agent = ExecutionObservers(
                label="post-agent",
                mirror_stop=mirror_stop,
                mirror_task=mirror_task,
                message_stop=message_stop,
                message_task=message_task,
                mirror_progress=lambda: mirror.progress,
            )

    def _adopt_session_settlement(self) -> None:
        """I-17: surface how execution ended and the agent's last work time.

        ``quiescence.json`` exists only when a Trial settled by session
        quiescence; the outcome is a normal completion, not a failure.
        """
        path = self._trial_paths.trial_dir / "quiescence.json"
        if not path.is_file():
            return
        receipt = json.loads(path.read_text())
        if self.result.agent_result is None:
            self.result.agent_result = AgentContext()
        context = self.result.agent_result
        context.metadata = {
            **(context.metadata or {}),
            "session_settlement": {
                key: receipt.get(key)
                for key in (
                    "settlement_reason",
                    "settled_at",
                    "settled_at_world_time_ns",
                    "agent_last_activity_world_time_ns",
                    "agent_last_activity_host_time",
                    "evaluations",
                )
            },
        }

    def _record_slow_agent_cancellation(
        self, diagnostic: dict, termination: dict | None
    ) -> None:
        """Persist a slow stop after an agent-owned terminal receipt.

        A join inside the terminal grace is controller latency and never an
        outcome. Only a task still running after the cancellation deadline and
        its grace is a real hang: the scored evidence cannot be finalized while
        it runs, so the attempt is a retryable evaluator fault.
        """
        _atomic_write_text(
            self._trial_paths.trial_dir / "agent-cancellation-diagnostic.json",
            json.dumps(diagnostic),
        )
        if termination is not None:
            termination["cancellation"] = diagnostic
            _atomic_write_text(
                self._trial_paths.trial_dir / "agent-termination.json",
                json.dumps(termination),
            )
        if diagnostic.get("joined"):
            return
        self._record_lifecycle_failure(
            EvaluatorFaultError(
                "Agent execution did not stop within its cancellation deadline "
                f"and terminal grace after {diagnostic.get('terminal_reason')}",
                code="agent_cancellation_timeout",
                phase="post_agent_environment",
            ),
            code="agent_cancellation_timeout",
            phase="post_agent_environment",
        )

    async def _cancel_agent_task(self, task) -> None:
        task.cancel()
        deadline = asyncio.get_running_loop().time() + self._phase_deadline(
            self._agent_cancellation_timeout_sec
        )
        completed = set()
        while not completed:
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            try:
                completed, _ = await asyncio.wait({task}, timeout=remaining)
            except asyncio.CancelledError:
                self._controller_cancellation_deferred = True
        if completed:
            _consume_background_task_result(task)
        else:
            self._track_unjoined_controller_task(task)
            self._record_lifecycle_failure(
                EvaluatorFaultError(
                    "Agent execution ignored controller cancellation",
                    code="agent_cancellation_timeout",
                    phase="post_agent_environment",
                ),
                code="agent_cancellation_timeout",
                phase="post_agent_environment",
            )

    async def _execute_manual(self) -> None:
        await self._invoke_hooks(TrialEvent.AGENT_START)
        self.result.agent_execution = TimingInfo(started_at=datetime.now(UTC))
        self.result.agent_result = AgentContext()
        # ManualSession owns its user input; this task only synchronizes evidence.
        message_stop = asyncio.Event()
        message_task = asyncio.create_task(
            self._sync_agent_observations(message_stop, manual=True),
            name=f"agent-observations:{self.config.trial_name}",
        )
        try:
            await self._environment.before_agent_execution()
            cua = getattr(self._environment, "cua", None)
            if cua is None:
                raise RuntimeError(
                    "manual interaction requires an environment with controller-side CUA"
                )
            shell_user = self._task.config.agent.user
            if shell_user is None or str(shell_user) in {"0", "root"}:
                raise RuntimeError(
                    "manual interaction requires the task agent user to be an "
                    "unprivileged persona account"
                )
            session = ManualSession(
                cua=cua,
                environment=self._environment,
                shell_user=shell_user,
                agent_dir=self._trial_paths.agent_dir,
                session_dir=self._trial_paths.trial_dir / "manual",
                session_id=self.config.trial_name,
                app_interfaces=self._run_plan.app_interfaces
                if self._run_plan is not None
                else None,
                instruction=self._task.instruction,
                config=self.config.interaction,
                logger=self._logger,
                # Only a Task that declares the explicit final message needs the
                # operator's closing report; the Run Plan is what says so.
                requires_final_report=(
                    self._operator is not None
                    and self._operator.runtime_capability_is_bound(
                        EXPLICIT_FINAL_MESSAGE
                    )
                ),
            )
            timeout_sec = self.config.interaction.timeout_sec
            wall_cap = self._environment.execution_wall_timeout_sec()
            if wall_cap is not None:
                timeout_sec = min(timeout_sec or wall_cap, wall_cap)
            execution_deadline_seconds = (
                float(timeout_sec)
                if timeout_sec is not None
                and math.isfinite(timeout_sec)
                and timeout_sec > 0
                else None
            )
            await self._transition_lifecycle(
                TrialLifecycleEventState.RUNNING,
                TrialLifecyclePhase.AGENT_EXECUTION,
                timeout_seconds=execution_deadline_seconds,
            )
            wall_limit = self._environment.execution_wall_timeout_sec()
            participant_limit = execution_deadline_seconds
            if wall_limit is not None:
                participant_limit = min(participant_limit or wall_limit, wall_limit)
            self._environment.bind_participant_budget(
                phase="agent_execution", timeout_sec=participant_limit
            )
            # Announced after the lifecycle transition, so an observer that hands
            # the session to an operator cannot do so before the trial considers
            # itself running.
            start_manual = getattr(self._environment, "start_manual_execution", None)
            if start_manual is not None:
                await start_manual()
            self._announce_manual_session(session)
            try:
                await _wait_for_agent_execution(
                    session.run(),
                    timeout_sec,
                    DisabledPauseClock(),
                    self._logger,
                    termination_probe=self._environment.execution_termination,
                    agent_termination_probe=getattr(
                        self._environment, "agent_execution_termination", None
                    ),
                    wall_timeout_sec=wall_cap,
                )
            except WorldDeadlineError as error:
                session.expire("task simulated world deadline reached")
                _atomic_write_text(
                    self._trial_paths.trial_dir / "agent-termination.json",
                    json.dumps(
                        {
                            "principal": "operator",
                            "reason": "world_deadline",
                            "world": error.receipt,
                        }
                    ),
                )
            except AgentTimeoutError:
                # A human running out of wall-clock is an expiry, not an
                # agent failure: the old AgentTimeoutError put "the operator
                # ran out of time" into the capability statistics.
                session.expire(
                    f"the operator session exceeded its {timeout_sec:g} "
                    "second wall-clock budget"
                )
            self._manual_outcome = session.outcome
            if session.outcome is None:
                raise EvaluatorFaultError(
                    "the manual session ended without recording an outcome",
                    code="manual_outcome_missing",
                    phase="agent_execution",
                )
            self._logger.info(
                "manual session ended kind=%s actions=%d",
                session.outcome.kind.value,
                session.action_count,
            )
            _atomic_write_text(
                self._trial_paths.trial_dir / "manual" / _MANUAL_OUTCOME_FILENAME,
                json.dumps(
                    {
                        "schema_id": "harbor.manual-outcome",
                        "trial_name": self.config.trial_name,
                        **session.outcome.as_dict(),
                        "action_count": session.action_count,
                        "last_activity_at": session.last_activity_at.isoformat().replace(
                            "+00:00", "Z"
                        ),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            )
            terminal_error = session.outcome.to_trial_error()
            if terminal_error is not None:
                # Raised after the outcome is durably on disk, so a crash while
                # classifying cannot lose the reason the session ended.
                raise terminal_error
        finally:
            self.result.agent_execution.finished_at = datetime.now(UTC)
            finish_manual = getattr(self._environment, "finish_manual_execution", None)
            if finish_manual is not None:
                await finish_manual()
            self._pending_post_agent = ExecutionObservers(
                label="post-manual",
                message_stop=message_stop,
                message_task=message_task,
            )

    async def _run_verification(self) -> None:
        timeout_sec = (
            self.config.interaction.human_review_timeout_sec
            if self.human_evaluation is not None
            else self._verifier_timeout_sec
        )
        await self._transition_lifecycle(
            TrialLifecycleEventState.AGENT_COMPLETED,
            TrialLifecyclePhase.VERIFICATION,
            timeout_seconds=self._phase_deadline(timeout_sec),
        )

        stage = "agent log upload"

        async def run_verification() -> None:
            nonlocal stage
            await self._maybe_upload_agent_logs()
            stage = "verification-start hook"
            await self._invoke_hooks(TrialEvent.VERIFICATION_START)
            stage = "verifier execution"
            self.result.verifier = TimingInfo(started_at=datetime.now(UTC))
            try:
                if self.human_evaluation is not None:
                    from harbor.models.verifier.result import VerifierResult

                    blocking = [
                        failure
                        for failure in self.result.failures
                        if failure.status in REWARD_SUPPRESSING_STATUSES
                    ]
                    if blocking:
                        status = max(
                            (failure.status for failure in blocking),
                            key=STATUS_SEVERITY.__getitem__,
                        )
                        self.result.verifier_result = VerifierResult(
                            status=status,
                            failures=list(self.result.failures),
                            score_breakdown={
                                "schema_id": "lifeworld.scorecard",
                                "evaluation_mode": "human",
                                "status": status.value,
                                "valid": False,
                                "normalized_score": None,
                                "human_evaluation_skipped": "运行未到达可验收终态",
                            },
                        )
                    else:
                        self.result.verifier_result = await self.human_evaluation.run()
                else:
                    await self._verify_with_retry()
            finally:
                self.result.verifier.finished_at = datetime.now(UTC)
            self._publish_complete_scorecard_outcome()
            self._adopt_verifier_outcome()

        try:
            with verification_budget(timeout_sec):
                await self._run_controller_operation(
                    run_verification(),
                    timeout_sec=timeout_sec,
                    task_name=f"verification:{self.config.trial_name}",
                )
        except ControllerOperationTimeoutError as error:
            if self.human_evaluation is not None:
                from harbor.models.trial.outcome import OperatorLeaseExpiredError

                raise OperatorLeaseExpiredError(
                    "人工验收超过时限，沙箱已回收",
                    code="human_evaluation_timeout",
                    phase="verification",
                ) from error
            raise VerifierTimeoutError(
                f"{stage} timed out after {timeout_sec:g} seconds"
            ) from error
        except (ClassifiedTrialError, VerifierTimeoutError):
            raise
        except Exception as error:
            raise EvaluatorFaultError(
                f"{stage} failed: {type(error).__name__}: {error}",
                code="verification_phase_failed",
                phase="verification",
            ) from error

    @retry(
        reraise=True,
        stop=stop_after_attempt(1),
        wait=wait_exponential(multiplier=1, min=1, max=10),
        retry=retry_if_exception_type(VerifierTimeoutError),
    )
    async def _verify_with_retry(self) -> None:
        try:
            # An environment may own grading instead of the tests/test.sh
            # contract, for a task family whose scorer cannot be a shell script
            # in the container. Returning None (every environment but those)
            # falls through to the standard Verifier.
            self.result.verifier_result = await asyncio.wait_for(
                self._environment.verify(
                    task=self._task,
                    trial_paths=self._trial_paths,
                    override_env=self.config.verifier.env or None,
                ),
                timeout=self._verifier_timeout_sec,
            )
            if self.result.verifier_result is not None:
                return

            verifier = Verifier(
                task=self._task,
                trial_paths=self._trial_paths,
                environment=self._environment,
                override_env=self.config.verifier.env or None,
            )

            self.result.verifier_result = await asyncio.wait_for(
                verifier.verify(),
                timeout=self._verifier_timeout_sec,
            )
        except TimeoutError as e:
            raise VerifierTimeoutError(
                f"Verifier execution timed out after {self._verifier_timeout_sec} seconds"
            ) from e

    async def _cleanup_and_finalize(self) -> None:
        # A stop request can be repeated by the operator and cleanup scheduler.
        # Keep one owner for the entire teardown, including lifecycle fsyncs;
        # shielding only external operations leaves gaps between those calls.
        # Individual phase deadlines and isolation checks remain authoritative.
        if self._finalization_task is None:
            self._finalization_task = asyncio.create_task(
                self._finalize_run(),
                name=f"trial-finalization:{self.config.trial_name}",
            )
        task = self._finalization_task
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                self._controller_cancellation_deferred = True
        task.result()

    async def _finalize_run(self) -> None:
        await self._transition_lifecycle(
            TrialLifecycleEventState.TEARDOWN,
            TrialLifecyclePhase.BEFORE_CLEANUP_HOOK,
            timeout_seconds=self._phase_deadline(self._before_cleanup_hook_timeout_sec),
        )

        hook_stage = "cancel hook" if self._cancel_requested else "before-cleanup hook"

        async def invoke_cleanup_hooks() -> None:
            nonlocal hook_stage
            if self._cancel_requested:
                await self._invoke_hooks(TrialEvent.CANCEL)
            hook_stage = "before-cleanup hook"
            await self._invoke_hooks(TrialEvent.BEFORE_CLEANUP)

        try:
            before_cleanup_timeout = self._before_cleanup_hook_timeout_sec
            await self._run_controller_operation(
                invoke_cleanup_hooks(),
                timeout_sec=before_cleanup_timeout,
                task_name=f"before-cleanup-hooks:{self.config.trial_name}",
                defer_caller_cancellation=True,
            )
        except asyncio.CancelledError:
            logger.warning(
                "%s interrupted for %s; environment cleanup will still run",
                hook_stage,
                self.config.trial_name,
            )
        except ControllerOperationTimeoutError:
            fault = EvaluatorFaultError(
                f"{hook_stage} timed out after {before_cleanup_timeout:g} seconds",
                code="before_cleanup_hook_timeout",
                phase="before_cleanup_hook",
            )
            self._record_lifecycle_failure(
                fault,
                code=fault.failure.code,
                phase=fault.failure.phase,
            )
            logger.warning(
                "%s timed out for %s",
                hook_stage,
                self.config.trial_name,
            )
        except Exception as error:  # noqa: BLE001
            self._record_lifecycle_failure(
                error,
                code="before_cleanup_hook_failed",
                phase="before_cleanup_hook",
                message=f"{hook_stage} failed: {type(error).__name__}: {error}",
            )
            logger.warning(
                "%s failed for %s: %s",
                hook_stage,
                self.config.trial_name,
                error,
            )

        await self._transition_lifecycle(
            TrialLifecycleEventState.TEARDOWN,
            TrialLifecyclePhase.ENVIRONMENT_CLEANUP,
            timeout_seconds=self._phase_deadline(self._environment_stop_timeout_sec),
        )
        stop_timeout = self._environment_stop_timeout_sec
        try:
            with cleanup_budget(stop_timeout):
                await self._run_controller_operation(
                    self._environment.stop(delete=self.config.environment.delete),
                    timeout_sec=stop_timeout,
                    task_name=f"environment-stop:{self.config.trial_name}",
                    defer_caller_cancellation=True,
                )
        except CleanupPendingError as error:
            # The exact owned resource is deleting. Keep the task's score and
            # any genuine execution/evidence failures, while retaining a
            # durable obligation for the existing resource recovery path.
            self.result.cleanup_pending = True
            self.result.cleanup_error = str(error)
            self.result.cleanup_resource_uid = error.resource_uid
            # Provider teardown uses finally blocks. A pending Engine delete
            # must not hide an earlier native/evidence shutdown failure.
            primary = error.__context__
            while isinstance(primary, CleanupPendingError):
                primary = primary.__context__
            if primary is not None:
                self._record_lifecycle_failure(
                    primary,
                    code="environment_cleanup_failed",
                    phase="environment_cleanup",
                )
            logger.warning(
                "Resource deletion pending for %s: %s", self.config.trial_name, error
            )
        except asyncio.CancelledError:
            fault = EvaluatorFaultError(
                "Environment cleanup was interrupted by controller cancellation",
                code="environment_cleanup_interrupted",
                phase="environment_cleanup",
            )
            self._record_lifecycle_failure(
                fault,
                code=fault.failure.code,
                phase=fault.failure.phase,
            )
            logger.warning(
                "Environment cleanup interrupted for %s; final join will run",
                self.config.trial_name,
            )
        except ControllerOperationTimeoutError as error:
            fault = EvaluatorFaultError(
                f"Environment cleanup timed out after {stop_timeout:g} seconds",
                code="environment_cleanup_timeout",
                phase="environment_cleanup",
            )
            self._record_lifecycle_failure(
                fault,
                code=fault.failure.code,
                phase=fault.failure.phase,
            )
            if not error.cancellation_joined:
                cancellation_fault = EvaluatorFaultError(
                    "Environment cleanup ignored controller cancellation",
                    code="environment_cleanup_cancellation_timeout",
                    phase="environment_cleanup",
                )
                self._record_lifecycle_failure(
                    cancellation_fault,
                    code=cancellation_fault.failure.code,
                    phase=cancellation_fault.failure.phase,
                )
            logger.warning(
                "Environment cleanup timed out for %s",
                self.config.trial_name,
            )
        except ClassifiedTrialError as error:
            self._record_lifecycle_failure(
                error,
                code=error.failure.code,
                phase=error.failure.phase,
            )
            logger.warning(
                "Environment cleanup classified as %s for %s: %s",
                error.failure.status.value,
                self.config.trial_name,
                error,
            )
        except Exception as error:  # noqa: BLE001
            self._record_lifecycle_failure(
                error,
                code="environment_cleanup_failed",
                phase="environment_cleanup",
            )
            logger.warning(
                "Environment cleanup failed for %s: %s",
                self.config.trial_name,
                error,
            )
        else:
            self.result.cleanup_finished_at = datetime.now(UTC)

        isolation_intact = await self._join_unjoined_controller_tasks_after_shutdown()
        if not isolation_intact:
            isolation_error = ControllerIsolationLostError(
                "controller operations survived environment shutdown"
            )
            self._record_lifecycle_failure(
                isolation_error,
                code="controller_isolation_lost",
                phase="environment_cleanup",
            )

        if (
            isolation_intact
            and self._run_plan is not None
            and os.environ.get("LIFEWORLD_MODEL_GATEWAY_STATE")
        ):
            from harbor.environments.lifeworld.judge_recovery import pending_scoring

            scoring_pending = pending_scoring(
                self._trial_paths.trial_dir, self.config.trial_name
            )
            await self._transition_lifecycle(
                TrialLifecycleEventState.TEARDOWN,
                TrialLifecyclePhase.MODEL_EVIDENCE,
                timeout_seconds=self._artifact_collection_timeout_sec,
            )
            # Collect only after native sessions have stopped. Local evidence
            # work must finish before terminal persistence; result rewrites
            # must never collect or export these large records again.
            try:
                if scoring_pending:
                    # The same frozen attempt owns unfinished read-only rubric
                    # work. The existing evidence lane resumes it before export;
                    # no second Agent/World execution is admitted.
                    self._defer_model_evidence(
                        "judge_scoring_pending",
                        "Judge scoring awaits continuation on frozen Trial evidence",
                    )
                else:
                    await self._run_controller_operation(
                        self._collect_model_evidence(),
                        timeout_sec=self._artifact_collection_timeout_sec,
                        task_name=f"model-evidence:{self.config.trial_name}",
                        defer_caller_cancellation=True,
                    )
            except ControllerOperationTimeoutError as error:
                self._defer_model_evidence(
                    "model_evidence_collection_timeout",
                    "Model evidence export exceeded its controller deadline",
                )
                if not error.cancellation_joined:
                    isolation_intact = False
                    self._record_lifecycle_failure(
                        ControllerIsolationLostError(
                            "model evidence export remains active"
                        ),
                        code="controller_isolation_lost",
                        phase="model_evidence",
                    )
            except Exception as error:
                self._defer_model_evidence("model_evidence_worker_failed", str(error))

        await self._transition_lifecycle(
            TrialLifecycleEventState.TEARDOWN,
            TrialLifecyclePhase.RESULT_PERSISTENCE,
            timeout_seconds=self._result_persistence_timeout_sec,
        )
        self.result.finished_at = datetime.now(UTC)
        # This local atomic fsync is the physical durability boundary. A worker
        # thread blocked in a failed filesystem cannot be killed safely and no
        # alternate path could honestly persist the same terminal artifact.
        # The lifecycle deadline therefore exposes the stall as hung instead
        # of inventing an in-memory or second-path fallback.
        await asyncio.to_thread(self._write_result)

        rewrite_result = False
        await self._transition_lifecycle(
            TrialLifecycleEventState.TEARDOWN,
            TrialLifecyclePhase.END_HOOK,
            timeout_seconds=(
                self._phase_deadline(self._end_hook_timeout_sec)
                + self._result_persistence_timeout_sec
            ),
        )
        try:
            end_hook_timeout = self._end_hook_timeout_sec
            await self._run_controller_operation(
                self._invoke_hooks(TrialEvent.END),
                timeout_sec=end_hook_timeout,
                task_name=f"end-hooks:{self.config.trial_name}",
                defer_caller_cancellation=True,
            )
        except asyncio.CancelledError:
            fault = EvaluatorFaultError(
                "End hooks were interrupted by controller cancellation",
                code="end_hook_interrupted",
                phase="end_hook",
            )
            self._record_lifecycle_failure(
                fault,
                code=fault.failure.code,
                phase=fault.failure.phase,
            )
            rewrite_result = True
            logger.warning("End hooks interrupted for %s", self.config.trial_name)
        except ControllerOperationTimeoutError:
            fault = EvaluatorFaultError(
                f"End hooks timed out after {end_hook_timeout:g} seconds",
                code="end_hook_timeout",
                phase="end_hook",
            )
            self._record_lifecycle_failure(
                fault,
                code=fault.failure.code,
                phase=fault.failure.phase,
            )
            rewrite_result = True
            logger.warning("End hooks timed out for %s", self.config.trial_name)
        except Exception as error:  # noqa: BLE001
            self._record_lifecycle_failure(
                error,
                code="end_hook_failed",
                phase="end_hook",
            )
            rewrite_result = True
            logger.warning(
                "End hooks failed for %s: %s",
                self.config.trial_name,
                error,
            )
        if rewrite_result:
            # The rewrite is part of END_HOOK's published deadline and has the
            # same unavoidable local-filesystem boundary as initial persistence.
            await asyncio.to_thread(self._write_result)

        end_tasks_joined = await self._join_unjoined_controller_tasks_after_shutdown()
        if not end_tasks_joined and isolation_intact:
            isolation_intact = False
            isolation_error = ControllerIsolationLostError(
                "end-hook operation survived controller cancellation"
            )
            self._record_lifecycle_failure(
                isolation_error,
                code="controller_isolation_lost",
                phase="end_hook",
            )
            await asyncio.to_thread(self._write_result)
        await self._stop_lifecycle_heartbeat()
        if not isolation_intact:
            raise ControllerIsolationLostError(
                "refusing terminal lifecycle transition after controller isolation loss"
            )
        if self.result.finished_at is None:
            raise RuntimeError("terminal trial result is missing finished_at")
        terminal_at = datetime.now(UTC)
        transitioned = await self._transition_lifecycle(
            TrialLifecycleEventState.TERMINAL,
            TrialLifecyclePhase.COMPLETE,
            terminal_result=TrialLifecycleTerminalResult(
                status=self.result.status,
                failure_codes=list(
                    dict.fromkeys(failure.code for failure in self.result.failures)
                ),
                finished_at=self.result.finished_at,
            ),
            occurred_at=terminal_at,
        )
        if not transitioned:
            await asyncio.to_thread(self._write_result)

    async def record_pending_cleanup_failure(self, error: ClassifiedTrialError) -> None:
        """A later cleanup attempt may discover a real fault after scoring."""
        if not self.result.cleanup_pending or self.result.finished_at is None:
            raise RuntimeError(
                "late cleanup failure requires a committed pending receipt"
            )
        self._record_lifecycle_failure(
            error, code=error.failure.code, phase=error.failure.phase
        )
        await asyncio.to_thread(self._publish_complete_scorecard_outcome)
        await self._persist_cleanup_result()

    async def _persist_cleanup_result(self) -> None:
        if self.result.finished_at is None:
            raise RuntimeError("cleanup reconciliation requires a committed result")
        await asyncio.to_thread(self._write_result)
        terminal = TrialLifecycleTerminalResult(
            status=self.result.status,
            failure_codes=list(dict.fromkeys(row.code for row in self.result.failures)),
            finished_at=self.result.finished_at,
        )
        recorder = self._lifecycle_recorder
        if (
            recorder is not None
            and recorder.snapshot().current_event.state
            is TrialLifecycleEventState.TERMINAL
        ):
            await asyncio.to_thread(recorder.reconcile_terminal_result, terminal)
        else:
            await self._transition_lifecycle(
                TrialLifecycleEventState.TERMINAL,
                TrialLifecyclePhase.COMPLETE,
                terminal_result=terminal,
                occurred_at=datetime.now(UTC),
            )

    async def reconcile_controller_shutdown(self) -> None:
        """Called only after owned physical resources have been removed."""
        if not await self._join_unjoined_controller_tasks_after_shutdown():
            raise ControllerIsolationLostError("controller operations remain active")
        if self.result.finished_at is None:
            if self.result.agent_execution is not None:
                raise ControllerIsolationLostError(
                    "trial result has not been persisted"
                )
            # activate() may have been cancelled before its first instruction.
            # Physical cleanup alone cannot seal its prepared initial result.
            from harbor.models.trial.outcome import OperatorAbandonedError

            await self.discard_prepared(
                OperatorAbandonedError(
                    "Preview stopped before agent activation",
                    code="development_preview_stopped",
                    phase="environment_setup",
                )
            )
            return
        # A retained worker may have finished writing usage or error evidence
        # after the first failed result. Join it before committing that evidence.
        if self.result.cleanup_pending:
            self.result.cleanup_pending = False
            self.result.cleanup_error = None
            self.result.cleanup_finished_at = datetime.now(UTC)
        await self._persist_cleanup_result()

    async def _maybe_download_logs(self, source_dir: str, target_dir: Path) -> None:
        if self.config.interaction.mode == "manual":
            return
        if self._are_agent_logs_downloaded:
            return
        if self._agent is not None and self._agent.CONTROLLER_OWNED_LOGS is True:
            # The live mirror owns these logs. A desktop-writable directory must
            # never overwrite observations, input receipts, or final delivery.
            self._are_agent_logs_downloaded = True
            return
        if self._environment.is_mounted:
            # Files are directly accessible via volume mount but may be owned
            # by the in-container user on Linux.  Fix permissions before the
            # host process reads them (e.g. for trajectory conversion).
            await self._environment.prepare_logs_for_host()
            self._are_agent_logs_downloaded = True
            return

        await self._environment.download_dir(
            source_dir=source_dir,
            target_dir=target_dir,
        )
        self._are_agent_logs_downloaded = True

    def _maybe_populate_agent_context(self) -> None:
        trajectory_missing = not (
            self._trial_paths.agent_dir / "trajectory.json"
        ).is_file()
        if (
            not self._agent_context_postprocessed
            and self.result.agent_result is not None
            and isinstance(self._agent, BaseInstalledAgent)
            and (
                self.result.agent_result.is_empty(exclude_metadata=True)
                or (
                    self._runtime_capability_is_bound(TRAJECTORY_SYNC)
                    and trajectory_missing
                )
            )
        ):
            self._agent_context_postprocessed = True
            self._agent.populate_context_post_run(self.result.agent_result)

    async def _maybe_populate_agent_context_async(self) -> None:
        await asyncio.to_thread(self._maybe_populate_agent_context)

    async def _maybe_upload_agent_logs(self) -> None:
        """Upload locally-generated agent logs back to the environment.

        For non-mounted environments, populate_context_post_run may generate
        files (e.g. trajectory.json) that the verifier needs to access inside
        the environment. This uploads the agent log directory back so those
        files are available. This can be disabled through
        JobConfig.upload_agent_logs_for_verifier when the verifier does not
        consume host-generated agent files.
        """
        if (
            not self.config.upload_agent_logs_for_verifier
            or not self._environment.verifier_requires_uploaded_agent_logs
        ):
            return

        if self._environment.is_mounted:
            return

        await self._environment.upload_dir(
            source_dir=self._trial_paths.agent_dir,
            target_dir=EnvironmentPaths.agent_dir.as_posix(),
        )

    async def _maybe_download_sidecar_dump(self) -> None:
        """Download sidecar dump from the environment (best-effort).

        For non-mounted environments (K8s), downloads directly from the sidecar
        container via exec.
        For mounted environments (Docker), the directory is already bind-mounted.
        """
        if not getattr(self._environment, "_use_sidecar", False):
            return
        if self._environment.is_mounted:
            return

        try:
            sidecar_dir = self._trial_paths.sidecar_dump_dir
            await asyncio.to_thread(sidecar_dir.mkdir, parents=True, exist_ok=True)
            await self._environment.download_sidecar_dir(
                source_dir=EnvironmentPaths.sidecar_dump_dir.as_posix(),
                target_dir=sidecar_dir,
            )
        except Exception:
            self._logger.debug(
                "Sidecar dump dir not found or download failed (best-effort)"
            )

    async def _download_artifacts(self) -> None:
        """Download artifacts from the environment (best-effort, never fails the trial).

        Collects artifacts from two sources:
        1. Convention directory /logs/artifacts/ - auto-collected if it exists.
           Skipped for mounted environments (Docker) since it's volume-mounted.
        2. Config-driven paths from self.config.artifacts - always downloaded,
           even for mounted environments (arbitrary paths not under /logs/).
        """
        artifacts_dir = self._trial_paths.artifacts_dir
        manifest: list[dict[str, Any]] = []
        await asyncio.to_thread(
            self._trial_paths.artifacts_manifest_path.unlink, missing_ok=True
        )

        # 1. Convention directory /logs/artifacts/
        #    Skip download for mounted envs (Docker) -- already on disk via volume mount.
        #    For non-mounted envs, attempt download (silently skip if dir doesn't exist).
        if not self._environment.is_mounted:
            try:
                await asyncio.to_thread(
                    artifacts_dir.mkdir, parents=True, exist_ok=True
                )
                await self._environment.download_dir(
                    source_dir=EnvironmentPaths.artifacts_dir.as_posix(),
                    target_dir=artifacts_dir,
                )
                contains_files = await asyncio.to_thread(
                    lambda: any(
                        path.is_file()
                        for path in artifacts_dir.rglob("*")
                        if path != self._trial_paths.artifacts_manifest_path
                    )
                )
                if contains_files:
                    manifest.append(
                        {
                            "source": EnvironmentPaths.artifacts_dir.as_posix(),
                            "destination": "artifacts",
                            "type": "directory",
                            "status": "ok",
                        }
                    )
            except Exception:
                self._logger.debug(
                    "Convention artifacts dir not found or download failed (best-effort)"
                )
                manifest.append(
                    {
                        "source": EnvironmentPaths.artifacts_dir.as_posix(),
                        "destination": "artifacts",
                        "type": "directory",
                        "status": "failed",
                    }
                )

        # 2. Config-driven paths (always download, even for mounted envs,
        #    since these are arbitrary paths not under /logs/)
        for artifact in self.config.artifacts:
            # Normalize: str -> ArtifactConfig(source=str)
            if isinstance(artifact, str):
                artifact = ArtifactConfig(source=artifact)

            source = artifact.source
            dest_rel = artifact.destination or Path(source).name

            await asyncio.to_thread(artifacts_dir.mkdir, parents=True, exist_ok=True)
            target = artifacts_dir / dest_rel

            # Probe the environment to determine if source is a directory.
            # Fall back to suffix heuristic if the probe fails.
            is_dir: bool | None = None
            try:
                is_dir = await self._environment.is_dir(source, user="root")
            except Exception:
                is_dir = not Path(source).suffix

            try:
                if is_dir:
                    await asyncio.to_thread(target.mkdir, parents=True, exist_ok=True)
                    await self._environment.download_dir(
                        source_dir=source, target_dir=target
                    )
                    manifest.append(
                        {
                            "source": source,
                            "destination": f"artifacts/{dest_rel}",
                            "type": "directory",
                            "status": "ok",
                        }
                    )
                else:
                    await asyncio.to_thread(
                        target.parent.mkdir, parents=True, exist_ok=True
                    )
                    await self._environment.download_file(
                        source_path=source, target_path=target
                    )
                    manifest.append(
                        {
                            "source": source,
                            "destination": f"artifacts/{dest_rel}",
                            "type": "file",
                            "status": "ok",
                        }
                    )
            except Exception:
                self._logger.warning(
                    f"Failed to download artifact '{source}' (best-effort)"
                )
                manifest.append(
                    {
                        "source": source,
                        "destination": f"artifacts/{dest_rel}",
                        "type": "directory" if is_dir else "file",
                        "status": "failed",
                    }
                )

        # Write manifest if any artifacts were collected
        if manifest:
            try:
                await asyncio.to_thread(self._write_artifacts_manifest, manifest)
            except Exception:
                self._logger.warning("Failed to write artifacts manifest (best-effort)")

    async def _collect_artifacts_with_timeout(self) -> None:
        if self._artifact_collection_attempted:
            return
        self._artifact_collection_attempted = True
        timeout_sec = self._artifact_collection_timeout_sec
        await self._transition_lifecycle(
            TrialLifecycleEventState.AGENT_COMPLETED,
            TrialLifecyclePhase.ARTIFACT_COLLECTION,
            timeout_seconds=self._phase_deadline(timeout_sec),
        )

        stage = "sidecar artifact collection"

        async def collect_artifacts() -> None:
            nonlocal stage
            await self._maybe_download_sidecar_dump()
            stage = "configured artifact collection"
            await self._download_artifacts()

        try:
            await self._run_controller_operation(
                collect_artifacts(),
                timeout_sec=timeout_sec,
                task_name=f"artifact-collection:{self.config.trial_name}",
            )
        except ControllerOperationTimeoutError as error:
            raise EvaluatorFaultError(
                f"{stage} timed out after {timeout_sec:g} seconds",
                code="artifact_collection_timeout",
                phase="artifact_collection",
            ) from error
        except ClassifiedTrialError:
            raise
        except Exception as error:
            raise EvaluatorFaultError(
                f"{stage} failed: {type(error).__name__}: {error}",
                code="artifact_collection_failed",
                phase="artifact_collection",
            ) from error

    def _build_initial_result(self) -> TrialResult:
        self._trial_paths.trial_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_text(
            self._trial_paths.config_path, self.config.model_dump_json(indent=4)
        )

        return TrialResult(
            trial_name=self.config.trial_name,
            task_name=self._task.name,
            task_id=self.config.task.get_task_id(),
            started_at=datetime.now(UTC),
            # Runtime metadata belongs in the persisted result, not in the
            # reusable TrialConfig. Sharing the model instance here caused a
            # retry to carry the previous sandbox ID into its next attempt and
            # made a later jobs resume treat completed trials as missing.
            config=self.config.model_copy(deep=True),
            task_checksum=self._task.checksum,
            trial_uri=self._trial_paths.trial_dir.expanduser().resolve().as_uri(),
            agent_info=(
                self._agent.to_agent_info()
                if self._agent is not None
                else AgentInfo(name="human", version="1.0")
            ),
            interaction_mode=self.config.interaction.mode,
            source=self.config.task.source,
        )

    def _adopt_model_usage(self, usage: dict[str, Any]) -> None:
        context = self.result.agent_result
        if context is None:
            context = self.result.agent_result = AgentContext()
        cache_parts = [
            usage[key] for key in ("cache_read_tokens", "cache_creation_tokens")
        ]
        input_parts = [usage["input_tokens"], *cache_parts]
        context.n_input_tokens = (
            sum(input_parts)
            if all(value is not None for value in input_parts)
            else None
        )
        context.n_cache_tokens = (
            sum(cache_parts)
            if all(value is not None for value in cache_parts)
            else None
        )
        context.n_output_tokens = usage["output_tokens"]
        context.cost_usd = usage["cost_usd"]
        context.metadata = {**(context.metadata or {}), "model_usage": usage}
        context.metadata.pop("model_usage_error", None)

    def _defer_model_evidence(self, code: str, cause: str) -> None:
        from harbor.lifeworld_support.trial_evidence import defer_export

        defer_export(
            self.result,
            self._trial_paths.trial_dir,
            os.environ["LIFEWORLD_MODEL_GATEWAY_STATE"],
            code,
            cause,
        )
        self._record_lifecycle_failure(
            EvaluatorFaultError(
                cause, code=code, phase="model_evidence", retryable=False
            ),
            code=code,
            phase="model_evidence",
        )
        self._publish_complete_scorecard_outcome()
        if self.result.verifier_result is not None:
            self.result.verifier_result.rewards = None
        for name in ("reward.txt", "reward.json"):
            (self._trial_paths.verifier_dir / name).unlink(missing_ok=True)

    async def _collect_model_evidence(self) -> None:
        if self._run_plan is not None and os.environ.get(
            "LIFEWORLD_MODEL_GATEWAY_STATE"
        ):
            from harbor.utils.evidence_executor import model_evidence_process

            receipt = await model_evidence_process(
                self.config.trial_name,
                self._trial_paths.trial_dir / "model-gateway",
                agent_timed_out=any(
                    failure.code in {"agent_timeout", "world_deadline"}
                    and failure.owner == "agent"
                    for failure in self.result.failures
                ),
            )
            if receipt["usage"] is not None:
                self._adopt_model_usage(receipt["usage"])
            if receipt["usage_error"] is not None:
                context = self.result.agent_result
                if context is None:
                    context = self.result.agent_result = AgentContext()
                context.n_input_tokens = context.n_cache_tokens = (
                    context.n_output_tokens
                ) = None
                context.cost_usd = None
                context.metadata = {
                    **(context.metadata or {}),
                    "model_usage_error": receipt["usage_error"],
                }
                context.metadata.pop("model_usage", None)
            for failure in receipt["failures"]:
                self._record_lifecycle_failure(
                    ClassifiedTrialError(TrialFailure.model_validate(failure)),
                    code="model_trace_collection_failed",
                    phase="model_inference",
                )
            if receipt["failures"]:
                if self.result.verifier_result is not None:
                    self.result.verifier_result.rewards = None
                for name in ("reward.txt", "reward.json"):
                    (self._trial_paths.verifier_dir / name).unlink(missing_ok=True)
                self._publish_complete_scorecard_outcome()

    def _write_result(self) -> None:
        _atomic_write_text(
            self._trial_paths.result_path, self.result.model_dump_json(indent=4)
        )

    def _write_artifacts_manifest(self, manifest: list[dict[str, Any]]) -> None:
        _atomic_write_text(
            self._trial_paths.artifacts_manifest_path, json.dumps(manifest, indent=2)
        )

    async def _write_exception_traceback(self) -> None:
        info = self.result.exception_info
        text = info.exception_traceback if info is not None else traceback.format_exc()
        await asyncio.to_thread(
            _atomic_write_text, self._trial_paths.exception_message_path, text
        )

    async def _initialize_run_result(self) -> None:
        if self._result is not None:
            return

        self._result = await asyncio.to_thread(self._build_initial_result)
        model_info = self.result.agent_info.model_info
        identity = TrialLifecycleIdentity(
            result_id=self.result.id,
            trial_name=self.result.trial_name,
            task_name=self.result.task_name,
            source=self.result.source,
            agent_name=self.result.agent_info.name,
            model_provider=model_info.provider if model_info is not None else None,
            model_name=model_info.name if model_info is not None else None,
        )
        if self.result.started_at is None:
            raise RuntimeError("initial trial result is missing started_at")
        self._lifecycle_recorder = await asyncio.to_thread(
            TrialLifecycleRecorder,
            self._trial_paths.lifecycle_path,
            identity=identity,
            started_at=self.result.started_at,
            stale_after_seconds=_LIFECYCLE_STALE_AFTER_SECONDS,
        )
        self._lifecycle_heartbeat_task = asyncio.create_task(
            self._lifecycle_heartbeat_loop(),
            name=f"trial-lifecycle-heartbeat:{self.config.trial_name}",
        )

        await self._invoke_hooks(TrialEvent.START)

    async def prepare(self) -> None:
        """Prepare the environment and agent, stopping just before agent execution."""
        await self._initialize_run_result()
        if self._prepared:
            return

        if self._runtime_capability_is_bound(SHARED_MODEL_SERVICE):
            await require_model_gateway()
        await self._setup_environment()
        await self._environment.run_healthcheck()
        self._environment.default_user = self._task.config.agent.user
        if self._agent is not None:
            try:
                await self._setup_agent()
            except Exception as error:  # noqa: BLE001
                self._agent_setup_failed = True
                self.result.exception_info = ExceptionInfo.from_exception(error)
                code = (
                    "agent_setup_timeout"
                    if isinstance(error, AgentSetupTimeoutError)
                    else "agent_setup_error"
                )
                if isinstance(error, ClassifiedTrialError):
                    self._mark_failure(error.failure)
                else:
                    self._mark_failure(
                        TrialFailure(
                            status=TrialStatus.AGENT_FAILED,
                            code=code,
                            owner="agent",
                            phase="agent_setup",
                            message=str(error),
                            retryable=False,
                        )
                    )
                await self._write_exception_traceback()
            self.result.agent_info = self._agent.to_agent_info()
        self._prepared = True

    async def _run_after_prepare(self) -> None:
        try:
            self._environment.default_user = self._task.config.agent.user
            _before_agent_timeout = int(
                os.environ.get("HARBOR_BEFORE_AGENT_TIMEOUT_SEC", "3600")
            )
            await self._transition_lifecycle(
                TrialLifecycleEventState.RUNNING,
                TrialLifecyclePhase.BEFORE_AGENT,
                timeout_seconds=float(_before_agent_timeout),
            )
            self._environment.bind_participant_budget(
                phase="before_agent", timeout_sec=float(_before_agent_timeout)
            )
            try:
                await asyncio.wait_for(
                    self._environment.before_agent(), timeout=_before_agent_timeout
                )
            except TimeoutError:
                _sid = getattr(self._environment, "sandbox_id", None)
                raise RuntimeError(
                    f"before_agent() timed out after {_before_agent_timeout}s (sandbox={_sid})"
                )
            if not self._agent_setup_failed:
                if self.config.interaction.mode == "manual":
                    execution = self._execute_manual()
                else:
                    execution = self._execute_agent()
                checks = self._environment.execution_health_checks()
                if self._runtime_capability_is_bound(SHARED_MODEL_SERVICE):
                    checks = (*checks, require_model_gateway)
                termination = None

                def health_failed(error):
                    nonlocal termination
                    if (
                        self._run_plan is None
                        or self.config.interaction.mode == "manual"
                    ):
                        return
                    failure = (
                        error.failure
                        if isinstance(error, ClassifiedTrialError)
                        else None
                    )
                    termination = {
                        "trial": self.config.trial_name,
                        "principal": "agent",
                        "reason": "runtime_health_failed",
                        "failure_code": failure.code
                        if failure is not None
                        else type(error).__name__,
                        "requested_at": datetime.now(UTC).timestamp(),
                        "controller_joined_at": None,
                    }
                    _atomic_write_text(
                        self._trial_paths.trial_dir / "health-termination.json",
                        json.dumps(termination),
                    )

                def health_stopped():
                    if termination is not None:
                        termination["controller_joined_at"] = datetime.now(
                            UTC
                        ).timestamp()
                        _atomic_write_text(
                            self._trial_paths.trial_dir / "health-termination.json",
                            json.dumps(termination),
                        )

                def health_unjoined(task):
                    self._track_unjoined_controller_task(task)
                    if termination is not None:
                        self._retain_termination_receipt(
                            self._trial_paths.trial_dir / "health-termination.json",
                            termination,
                            task,
                        )
                    self._record_lifecycle_failure(
                        EvaluatorFaultError(
                            "Execution health supervision ignored controller cancellation",
                            code="execution_health_shutdown_timeout",
                            phase="post_agent_environment",
                        ),
                        code="execution_health_shutdown_timeout",
                        phase="post_agent_environment",
                    )

                await run_with_health_checks(
                    execution,
                    checks=checks,
                    on_failure=health_failed,
                    on_stopped=health_stopped,
                    on_unjoined=health_unjoined,
                    # The execution wrapper joins the native close under its
                    # own grace, then gets one controller join window. Health
                    # must not expire before either child deadline.
                    shutdown_timeout_sec=(
                        self._agent_cancellation_timeout_sec
                        + getattr(self, "_agent_terminal_cancellation_grace_sec", 0.0)
                        + 2 * self._phase_cancellation_join_timeout_sec
                    ),
                )

        except AgentTimeoutError as e:
            self.result.exception_info = ExceptionInfo.from_exception(e)
            self._mark_failure(
                TrialFailure(
                    status=TrialStatus.AGENT_FAILED,
                    code=e.reason,
                    owner="agent",
                    phase="agent_execution",
                    message=str(e),
                    retryable=False,
                )
            )
            await self._write_exception_traceback()
            await self._invoke_hooks(TrialEvent.AGENT_TIMEOUT)

        except (
            NonZeroAgentExitCodeError,
            AgentRuntimeError,
            ClassifiedTrialError,
            ExceptionGroup,
        ) as e:
            self.result.exception_info = ExceptionInfo.from_exception(e)
            for cause in _exception_leaves(e):
                cause = await self._attribute_native_api_failure(cause)
                if isinstance(cause, (ClassifiedTrialError, AgentAPIError)):
                    self._record_lifecycle_failure(
                        cause, code="agent_execution_failed", phase="agent_execution"
                    )
                else:
                    self._mark_failure(
                        TrialFailure(
                            status=TrialStatus.AGENT_FAILED,
                            code=cause.reason
                            if isinstance(cause, AgentTimeoutError)
                            else "agent_runtime_error",
                            owner="agent",
                            phase="agent_execution",
                            message=f"{type(cause).__name__}: {cause}",
                            retryable=False,
                        )
                    )
            await self._write_exception_traceback()
        if self._current_lifecycle_phase() in {
            TrialLifecyclePhase.AGENT_EXECUTION,
            TrialLifecyclePhase.TERMINAL_OBSERVED,
        }:
            await self._finish_agent_execution_observers()
        if self._unjoined_controller_tasks:
            # A cancelled execution may still be exporting evidence. Shut down
            # its environment before any further observation or verification.
            return
        await self._finalize_agent_artifacts_with_timeout()

        self._environment.default_user = None

        if not self.config.verifier.disable:
            self._environment.default_user = self._task.config.verifier.user
            try:
                await self._run_verification()
            finally:
                self._environment.default_user = None

        await self._collect_artifacts_with_timeout()

    def lifecycle_progress(self) -> dict:
        if self._lifecycle_recorder is None:
            return {}
        event = self._lifecycle_recorder.snapshot().current_event
        progress = {
            "lifecycle_state": event.state.value,
            "lifecycle_phase": event.phase.value,
            "phase_started_at": event.occurred_at.isoformat(),
            "phase_deadline_at": event.deadline_at.isoformat()
            if event.deadline_at
            else None,
        }
        tracker = getattr(self, "_activity_tracker", None)
        if tracker is None:
            from harbor.trial.activity import ActivityTracker

            tracker = self._activity_tracker = ActivityTracker(self.trial_dir)
        try:
            activity = tracker.last_activity()
        except Exception:  # noqa: BLE001 - observability must never fail progress
            activity = None
        if activity is not None:
            progress["last_activity_at"] = activity.isoformat()
        return progress

    def _current_lifecycle_phase(self) -> TrialLifecyclePhase | None:
        if self._lifecycle_recorder is None:
            return None
        return self._lifecycle_recorder.snapshot().current_event.phase

    async def _finish_agent_execution_observers(self) -> None:
        observers = self._pending_post_agent or ExecutionObservers("interrupted agent")
        self._pending_post_agent = None
        if self._unjoined_controller_tasks:
            for stop in (observers.mirror_stop, observers.message_stop):
                if stop is not None:
                    stop.set()
            for task in (observers.mirror_task, observers.message_task):
                if task is not None and not task.done():
                    task.cancel()
                    self._track_unjoined_controller_task(task)
            return
        await self._after_agent_execution_with_timeout(
            label=observers.label,
            mirror_stop=observers.mirror_stop,
            mirror_task=observers.mirror_task,
            message_stop=observers.message_stop,
            message_task=observers.message_task,
            mirror_progress=observers.mirror_progress,
        )

    async def _attempt_post_agent_outputs(self) -> None:
        if self._unjoined_controller_tasks:
            if self._pending_post_agent is not None:
                await self._finish_agent_execution_observers()
            return
        phase = self._current_lifecycle_phase()
        if phase in {
            TrialLifecyclePhase.AGENT_EXECUTION,
            TrialLifecyclePhase.TERMINAL_OBSERVED,
        }:
            # Interrupted execution still crosses the owned environment hook.
            # Jumping straight to artifacts violates the lifecycle graph and
            # can collect a snapshot before native input has been retired.
            await self._finish_agent_execution_observers()
            if self._unjoined_controller_tasks:
                return
            phase = self._current_lifecycle_phase()
        if not self._agent_artifacts_attempted and phase in {
            TrialLifecyclePhase.BEFORE_AGENT,
            TrialLifecyclePhase.AGENT_EXECUTION,
            TrialLifecyclePhase.POST_AGENT_ENVIRONMENT,
        }:
            try:
                await self._finalize_agent_artifacts_with_timeout()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                self._record_lifecycle_failure(
                    error,
                    code="post_agent_artifacts_failed",
                    phase="post_agent_artifacts",
                )

        phase = self._current_lifecycle_phase()
        if not self._artifact_collection_attempted and phase in {
            TrialLifecyclePhase.AGENT_ARTIFACTS,
            TrialLifecyclePhase.VERIFICATION,
        }:
            try:
                await self._collect_artifacts_with_timeout()
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001
                self._record_lifecycle_failure(
                    error,
                    code="artifact_collection_failed",
                    phase="artifact_collection",
                )

    async def discard_prepared(self, reason: str | BaseException) -> None:
        """Clean up a prepared trial that will never be executed."""
        await self._initialize_run_result()
        if isinstance(reason, BaseException) and not isinstance(
            reason, asyncio.CancelledError
        ):
            self._record_lifecycle_failure(
                reason, code="trial_preparation_failed", phase="environment_setup"
            )
            await self._write_exception_traceback()
        elif self.result.exception_info is None:
            self.result.exception_info = ExceptionInfo.from_exception(
                reason if isinstance(reason, BaseException) else RuntimeError(reason)
            )
        try:
            await self._cleanup_and_finalize()
        finally:
            self._close_logger_handler()

    @property
    def is_prepared(self) -> bool:
        """Whether the environment is up and this trial is waiting to be run."""
        return self._prepared

    async def activate(self) -> TrialResult:
        """Run a trial whose environment was prepared earlier.

        ``run()`` is prepare-then-execute in one call, which forces the wait for
        an operator to happen either before the four minutes of environment
        setup -- so claiming a task means waiting for a VM -- or after the World
        Engine has started, so the world ages while the task sits in a queue.
        Neither is acceptable: the first is unusable, the second makes two
        operators' runs incomparable because they met different worlds.

        Splitting the call lets a pool pay setup up front and start the Engine
        only once someone has claimed the task, which is what keeps world age at
        claim time equal across the pool. Preparation has already happened, so
        this shares ``run()``'s body rather than duplicating its error handling.
        """
        if not self._prepared:
            raise RuntimeError(
                "activate() requires a prepared trial; call prepare() first"
            )
        return await self.run()

    async def run(self) -> TrialResult:
        from harbor.lifeworld_support.trial_evidence import trial_evidence_owner

        with trial_evidence_owner(self.config.trial_dir):
            return await self._run_owned()

    async def _run_owned(self) -> TrialResult:
        try:
            await self.prepare()
            await self._run_after_prepare()

        except asyncio.CancelledError as e:
            self._logger.debug(f"Trial {self.config.trial_name} cancelled")
            self._cancel_requested = True
            if self._result is None:
                raise
            if self.result.exception_info is None:
                self.result.exception_info = ExceptionInfo.from_exception(e)
                await self._write_exception_traceback()

            await self._attempt_post_agent_outputs()

            raise e

        except Exception as e:
            self._logger.debug(f"Trial {self.config.trial_name} failed: {e}")
            if self._result is None:
                raise
            if isinstance(e, VerifierTimeoutError):
                self._mark_failure(
                    TrialFailure(
                        status=TrialStatus.EVALUATOR_FAULTED,
                        code="verifier_timeout",
                        owner="evaluator",
                        phase="verification",
                        message=str(e),
                        retryable=True,
                    )
                )
            else:
                self._record_lifecycle_failure(
                    e, code="trial_orchestration_error", phase="trial_orchestration"
                )

            if self.result.exception_info is None:
                self.result.exception_info = ExceptionInfo.from_exception(e)
                await self._write_exception_traceback()

            await self._attempt_post_agent_outputs()

        finally:
            try:
                if self._result is not None and self._lifecycle_recorder is not None:
                    await self._cleanup_and_finalize()
            finally:
                self._close_logger_handler()
            if self._controller_cancellation_deferred:
                raise asyncio.CancelledError

        return self.result
