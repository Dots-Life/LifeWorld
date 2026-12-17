"""The contract between a CUA desktop sandbox and a benchmark.

``CuaNexEnvironment`` owns everything that is true of any computer-use
benchmark: creating the sandbox, exposing desktop services, provisioning the
agent's MCP runtime, and bridging guest services to host loopback. A
``BenchmarkDriver`` owns everything that is true of one benchmark: preparing the
initial state and grading the result.

Adding a benchmark therefore means registering a driver, not subclassing the
environment.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any, ClassVar

from harbor.environments.base import BaseEnvironment
from harbor_cua.imports import import_object

__all__ = [
    "BenchmarkDriver",
    "BenchmarkScore",
    "DriverContext",
    "ServiceEndpoint",
    "benchmark_driver_names",
    "load_benchmark_driver",
    "register_benchmark_driver",
    "resolve_benchmark_driver",
]


@dataclass(frozen=True)
class ServiceEndpoint:
    """A guest service reachable from the host over plain loopback."""

    http_url: str
    websocket_url: str
    port: int


@dataclass(frozen=True)
class BenchmarkScore:
    """A graded trial: the reward plus whatever the grader printed.

    The log is carried explicitly so it reaches the trial's verifier output; a
    bare float would leave an empty test-stdout.txt and push anyone debugging a
    zero score into the benchmark's own artifacts.
    """

    score: float
    log: str = ""


@dataclass(frozen=True)
class DriverContext:
    """Everything a driver may use for one trial.

    ``host_services`` is populated when the driver runs trusted code on the
    Harbor host; ``guest_services`` holds the guest-local URLs for drivers that
    run inside the sandbox instead.
    """

    environment: BaseEnvironment
    task_dir: Path
    metadata: Mapping[str, Any]
    guest_services: Mapping[str, str]
    host_services: Mapping[str, ServiceEndpoint]
    screen_width: int
    screen_height: int
    client_password: str
    host_artifact_dir: Path
    guest_artifact_dir: str
    agent_dir: Path
    setup_timeout_sec: int
    #: Copy a file the agent runtime wrote in the guest's ``/logs/agent`` to the
    #: host and return its path, or ``None`` when it was never written. Lets a
    #: driver read agent-reported signals (e.g. a structured termination record)
    #: without the CUA layer having to interpret them.
    sync_agent_file: Callable[[str], Awaitable[Path | None]]

    def host_service(self, name: str) -> ServiceEndpoint:
        try:
            return self.host_services[name]
        except KeyError:
            available = ", ".join(sorted(self.host_services)) or "<none>"
            raise KeyError(
                f"Host service {name!r} was not bridged; available: {available}"
            ) from None


class BenchmarkDriver(ABC):
    """Prepares and grades one benchmark inside a CUA desktop sandbox."""

    name: ClassVar[str]

    def __init__(
        self,
        *,
        task_dir: Path,
        metadata: Mapping[str, Any],
        options: Mapping[str, Any],
    ) -> None:
        self.task_dir = task_dir
        self.metadata = dict(metadata)
        self.options = dict(options)

    def extra_services(self) -> Mapping[str, int]:
        """Guest ports this benchmark needs beyond the standard desktop ones."""
        return {}

    def guest_env(self) -> Mapping[str, str]:
        """Env vars that must be present in the sandbox for the whole trial."""
        return {}

    def runtime_metadata(self) -> Mapping[str, str]:
        """Benchmark-specific provenance to record on the trial result.

        Values must be non-secret and already stringified: the CUA layer copies
        them into ``environment.kwargs``, which training pipelines persist next
        to the reward.
        """
        return {}

    def agent_instruction(self) -> str | None:
        """Return an instruction resolved during setup, if the task has one."""
        return None

    def agent_phase_count(self) -> int:
        """Return how many sequential agent invocations this task requires."""
        return 1

    async def advance_agent_phase(
        self,
        ctx: DriverContext,
        *,
        stop_after_current: bool = False,
    ) -> str | None:
        """Evaluate one agent phase and prepare the next instruction, if any.

        ``stop_after_current`` lets an agent timeout or process failure preserve
        the current desktop score without starting work that can no longer run.
        """
        return None

    async def finalize_agent_phases(self, ctx: DriverContext) -> None:
        """Finalize scores already evaluated by a cancelled phase transition."""
        return

    async def prepare_agent_phase(
        self, ctx: DriverContext, *, instruction: str
    ) -> None:
        """Refresh instruction-scoped services before the next agent phase."""

        return

    def agent_runtime_assets(self) -> Mapping[str, Path]:
        """Return driver-owned directories to upload below the MCP asset root."""
        return {}

    async def prepare_agent_runtime(self, ctx: DriverContext) -> None:
        """Install task-specific agent services after benchmark setup.

        Most benchmarks need no additional service.  The hook exists for narrow
        capabilities whose configuration is resolved by setup but consumed by
        an agent-facing MCP process.
        """
        return

    def user_simulator_enabled(self) -> bool:
        """Whether this task owns a prepared natural-turn user simulator."""
        return False

    async def agent_turn_terminated(self, ctx: DriverContext) -> bool:
        """Return whether a benchmark-native terminal signal ends this turn."""

        return False

    async def resolve_user_turn(self, ctx: DriverContext, message: str) -> str | None:
        """Answer a natural agent turn, or return ``None`` when it is final."""
        raise RuntimeError(f"{self.name} has no natural-turn user simulator")

    async def answer_user_question(self, ctx: DriverContext, question: str) -> str:
        """Answer an explicit tool call to a benchmark-owned user simulator."""
        raise RuntimeError(f"{self.name} has no explicit user-question simulator")

    async def record_agent_termination(self, ctx: DriverContext, action: str) -> None:
        """Persist a profile-recognized natural-text terminal action."""
        raise RuntimeError(f"{self.name} has no natural-text termination protocol")

    async def close(self) -> None:
        """Release host-side resources owned by this trial's driver."""
        return

    @abstractmethod
    async def setup(self, ctx: DriverContext) -> None:
        """Put the sandbox into this task's initial state."""

    @abstractmethod
    async def evaluate(
        self,
        ctx: DriverContext,
        *,
        verifier_env: Mapping[str, str] | None = None,
    ) -> BenchmarkScore:
        """Grade the sandbox's final state."""


_DRIVERS: dict[str, type[BenchmarkDriver]] = {}


def register_benchmark_driver(driver: type[BenchmarkDriver]) -> type[BenchmarkDriver]:
    """Register a driver under its ``name``; usable as a decorator.

    Re-registering the same class is a no-op so module reimports are harmless;
    re-registering a different class under one name is an error.
    """
    name = getattr(driver, "name", "")
    if not name:
        raise ValueError(f"{driver.__name__} must define a non-empty name")
    existing = _DRIVERS.get(name)
    if existing is not None and existing is not driver:
        raise ValueError(
            f"Benchmark driver {name!r} is already registered to {existing.__name__}"
        )
    _DRIVERS[name] = driver
    return driver


def benchmark_driver_names() -> tuple[str, ...]:
    return tuple(sorted(_DRIVERS))


def resolve_benchmark_driver(name: str) -> type[BenchmarkDriver]:
    driver = _DRIVERS.get(name)
    if driver is None:
        known = ", ".join(benchmark_driver_names()) or "<none>"
        raise ValueError(
            f"Unknown benchmark {name!r}; registered drivers: {known}. "
            "A task declares its benchmark in task.toml [metadata].benchmark, and "
            "the module providing that driver must be importable."
        )
    return driver


def load_benchmark_driver(
    metadata: Mapping[str, Any],
) -> type[BenchmarkDriver]:
    """Resolve the current task's explicit Driver contract."""
    benchmark = str(metadata.get("benchmark") or "").strip()
    if not benchmark:
        raise ValueError("task metadata must declare a non-empty benchmark")
    import_path = str(metadata.get("benchmark_driver_import_path") or "").strip()
    if not import_path:
        raise ValueError("task metadata must declare benchmark_driver_import_path")
    value = import_object(import_path)
    if not isinstance(value, type) or not issubclass(value, BenchmarkDriver):
        raise TypeError(
            f"Benchmark Driver {import_path!r} is not a BenchmarkDriver class"
        )
    if value.name != benchmark:
        raise ValueError(
            f"Benchmark Driver name mismatch: metadata={benchmark!r}, "
            f"driver={value.name!r}"
        )
    return value
