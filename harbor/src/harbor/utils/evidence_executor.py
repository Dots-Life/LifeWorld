"""Keep bulky evidence work out of the controller's DNS/lifecycle executor."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import contextvars
from functools import partial
import hashlib
import json
import os
from pathlib import Path
import signal
import sys
from weakref import WeakKeyDictionary

from harbor.models.trial.outcome import EvaluatorFaultError, TrialFailure

_observations = ThreadPoolExecutor(
    max_workers=8, thread_name_prefix="trial-observation"
)
_evidence = ThreadPoolExecutor(max_workers=16, thread_name_prefix="trial-live-io")
_clocks = ThreadPoolExecutor(max_workers=4, thread_name_prefix="trial-clock")
_verifiers = ThreadPoolExecutor(max_workers=32, thread_name_prefix="trial-verifier")
_export_slots = WeakKeyDictionary()


def export_process_limit() -> int:
    """Bound memory-heavy workers while respecting the controller's CPU budget."""
    configured = os.environ.get("HARBOR_MODEL_EXPORT_PROCESSES")
    if configured is not None:
        if not configured.isdecimal() or not 1 <= int(configured) <= 64:
            raise ValueError("HARBOR_MODEL_EXPORT_PROCESSES must be between 1 and 64")
        return int(configured)
    cpus = (
        len(os.sched_getaffinity(0))
        if hasattr(os, "sched_getaffinity")
        else os.cpu_count() or 1
    )
    # The affinity mask does not include a container's CFS bandwidth quota.
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
        if quota != "max":
            cpus = min(cpus, max(1, int(quota) // int(period)))
    except FileNotFoundError:
        try:
            quota = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_quota_us").read_text())
            period = int(Path("/sys/fs/cgroup/cpu/cpu.cfs_period_us").read_text())
            if quota > 0:
                cpus = min(cpus, max(1, quota // period))
        except FileNotFoundError:
            pass
    # Leave one core for lifecycle/health work; operators can explicitly size
    # larger hosts after measuring per-worker peak memory.
    return min(8, max(1, cpus - 1))


async def _reap_export(process, communication) -> None:
    # The leader can exit before descendants close inherited output pipes.
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass

    async def join(operation):
        while not operation.done():
            try:
                await asyncio.shield(operation)
            except asyncio.CancelledError:
                continue
            except Exception:
                break

    await join(communication)
    failed = communication.cancelled() or communication.exception() is not None
    # A failed capture TaskGroup has stopped its readers. Drain the killed
    # child's bounded pipe buffers before wait(): asyncio subprocess wait can
    # otherwise remain stuck behind a paused, unread StreamReader transport.
    cleanup = asyncio.create_task(process.communicate() if failed else process.wait())
    await join(cleanup)
    if cleanup.cancelled() or cleanup.exception() is not None:
        # A persistently broken StreamReader also breaks communicate(). Close
        # the subprocess pipes so a paused transport cannot hold wait() open.
        # This is teardown of a process group already sent SIGKILL, never a
        # reason to release its capacity before the child watcher reaps it.
        process._transport.close()
    reaped = asyncio.create_task(process.wait())
    await join(reaped)
    reaped.result()


async def _capture_export(process):
    async def read(stream):
        content = bytearray()
        overflow = False
        while chunk := await stream.read(8192):
            remaining = 65536 - len(content)
            content.extend(chunk[:remaining])
            if len(chunk) > remaining:
                overflow = True
                try:
                    os.killpg(process.pid, signal.SIGKILL)
                except ProcessLookupError:
                    pass
        return bytes(content), overflow

    async with asyncio.TaskGroup() as group:
        stdout = group.create_task(read(process.stdout))
        stderr = group.create_task(read(process.stderr))
        group.create_task(process.wait())
    out, out_overflow = stdout.result()
    err, err_overflow = stderr.result()
    return out, err, out_overflow or err_overflow


async def model_evidence_process(
    trial: str,
    output: Path,
    *,
    agent_timed_out: bool,
    gateway_state: Path | None = None,
    judge_gateway_states: tuple[Path, ...] = (),
    scoring_timeout_sec: float | None = None,
) -> dict:
    """Export in a fresh interpreter; never pickle live controller/Trial state.

    Capacity waiting is cancellable. Once started, the worker stays owned until
    it exits or is killed and reaped, including cancellation during spawn.
    """
    loop = asyncio.get_running_loop()
    slots = _export_slots.get(loop)
    if slots is None:
        slots = _export_slots[loop] = asyncio.Semaphore(export_process_limit())
    async with slots:
        launch = asyncio.create_task(
            asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "harbor.environments.lifeworld.model_evidence_worker",
                trial,
                str(output),
                "1" if agent_timed_out else "0",
                json.dumps(
                    {
                        "judge_gateway_states": [
                            str(path) for path in judge_gateway_states
                        ],
                        "scoring_timeout_sec": scoring_timeout_sec,
                    }
                ),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                start_new_session=True,
                env={**os.environ, "LIFEWORLD_MODEL_GATEWAY_STATE": str(gateway_state)}
                if gateway_state is not None
                else None,
            )
        )
        cancelled = False
        while not launch.done():
            try:
                await asyncio.shield(launch)
            except asyncio.CancelledError:
                cancelled = True
        process = launch.result()
        communication = asyncio.create_task(_capture_export(process))
        try:
            if cancelled:
                raise asyncio.CancelledError
            stdout, stderr, overflow = await asyncio.shield(communication)
        except (Exception, asyncio.CancelledError):
            await _reap_export(process, communication)
            raise
        if process.returncode or overflow:
            raise EvaluatorFaultError(
                f"Model evidence worker failed (exit={process.returncode}, "
                f"output_overflow={overflow}, stderr_sha256={hashlib.sha256(stderr).hexdigest()})",
                code="model_evidence_worker_failed",
                phase="model_evidence",
            )
        try:
            result = json.loads(stdout)
            if not isinstance(result, dict) or result.get("trial") != trial:
                raise ValueError("worker receipt has the wrong trial identity")
            if scoring_timeout_sec is not None:
                from harbor.lifeworld_support.trial_evidence import read_identity_document as _archive_identity
                from harbor.environments.lifeworld.judge_recovery import _digest
                from harbor.models.verifier.result import VerifierResult

                scored = _archive_identity(
                    output.parent / "verifier/judge-result.json", 64 * 1024 * 1024
                )
                if scored.get("trial") != trial or result.get(
                    "score_digest"
                ) != _digest(scored):
                    raise ValueError(
                        "Judge worker result differs from its owned receipt"
                    )
                verifier = VerifierResult.model_validate(scored["verifier"])
                return {"trial": trial, "verifier": verifier.model_dump(mode="json")}
            if not isinstance(result["failures"], list):
                raise ValueError("worker receipt has invalid failures")
            for failure in result["failures"]:
                TrialFailure.model_validate(failure)
            if result["usage"] is not None and not isinstance(result["usage"], dict):
                raise ValueError("worker receipt has invalid usage")
            if result["usage_error"] is not None and not isinstance(
                result["usage_error"], str
            ):
                raise ValueError("worker receipt has invalid usage failure")
            return result
        except (ValueError, TypeError, KeyError) as error:
            raise EvaluatorFaultError(
                "Model evidence worker returned an invalid receipt",
                code="model_evidence_worker_failed",
                phase="model_evidence",
            ) from error


async def judge_scoring_process(
    trial: str, output: Path, *, timeout_sec: float
) -> dict:
    """Use the existing kill-and-reap owner for bounded read-only scoring."""
    if timeout_sec <= 0:
        raise ValueError("Judge continuation timeout must be positive")
    return await asyncio.wait_for(
        model_evidence_process(
            trial,
            output,
            agent_timed_out=False,
            scoring_timeout_sec=timeout_sec,
        ),
        timeout=timeout_sec + 30,
    )


async def _run(executor, function, *args, on_cancel=None):
    submitted = executor.submit(
        partial(contextvars.copy_context().run, function, *args)
    )
    operation = asyncio.wrap_future(submitted)
    cancelled = False
    while not operation.done():
        try:
            await asyncio.shield(operation)
        except asyncio.CancelledError:
            cancelled = True
            if on_cancel is not None:
                on_cancel()
            # Only the concurrent Future can prove the work never started.
            # Cancelling its asyncio wrapper alone could abandon a running
            # evidence writer while falsely reporting a completed shutdown.
            if submitted.cancel():
                operation.cancel()
                raise
    result = operation.result()
    if cancelled:
        raise asyncio.CancelledError
    return result


async def observation_io(function, *args):
    return await _run(_observations, function, *args)


async def evidence_io(function, *args):
    return await _run(_evidence, function, *args)


async def clock_io(function, *args):
    # A few hundred bytes of telemetry must not wait behind a different
    # Trial's trajectory conversion/export or occupy its DNS/lifecycle pool.
    return await _run(_clocks, function, *args)


async def verifier_io(function, *args, on_cancel=None):
    # Long Judge requests must not occupy clock, lifecycle, or artifact lanes.
    # A queued cancellation is removed; started work stays owned until joined.
    return await _run(_verifiers, function, *args, on_cancel=on_cancel)
