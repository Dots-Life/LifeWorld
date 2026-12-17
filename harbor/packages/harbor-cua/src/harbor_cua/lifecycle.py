"""Backend-neutral CUA benchmark and runtime lifecycle."""

from __future__ import annotations

import math
import shlex
from collections.abc import Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

from harbor.environments.base import (
    HOST_RESULT_VALIDATOR_SCHEMA_V1,
    BaseEnvironment,
    HostVerification,
)
from harbor_cua.driver import (
    BenchmarkDriver,
    DriverContext,
    ServiceEndpoint,
    load_benchmark_driver,
)
from harbor_cua.runtime_profile import CuaRuntimeProfile, load_runtime_profile


def effective_driver_metadata(
    task_metadata: Mapping[str, Any], options: Mapping[str, Any]
) -> dict[str, Any]:
    """Merge an explicit Job Driver contract into a legacy task contract."""
    metadata = dict(task_metadata)
    for key, label in (
        ("benchmark", "benchmark"),
        ("benchmark_driver_import_path", "benchmark Driver"),
    ):
        job_value = str(options.get(key) or "").strip()
        task_value = str(metadata.get(key) or "").strip()
        if job_value and task_value and job_value != task_value:
            raise ValueError(
                f"CUA {label} mismatch: task={task_value!r}, job={job_value!r}"
            )
        if not task_value and job_value:
            metadata[key] = job_value
    return metadata


class CuaDriverMixin(BaseEnvironment):
    """Share CUA runtime and BenchmarkDriver behavior across environment backends."""

    supports_separate_verifier: ClassVar[bool] = False
    DEFAULT_RUNTIME_PROFILE_IMPORT_PATH: ClassVar[str | None] = None
    # Python API and prefetch callers need the same policy as CUA CLI launchers.
    default_executor_threads: ClassVar[int | None] = 512
    _kwargs: dict[str, Any]
    envs: dict[str, str]

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        self._cua_layer_initialized = False
        super().__init__(*args, **kwargs)

    def set_task_context(
        self,
        *,
        metadata: Mapping[str, Any],
        name: str,
        instruction: str,
        is_inline: bool,
    ) -> None:
        super().set_task_context(
            metadata=metadata, name=name, instruction=instruction, is_inline=is_inline
        )
        if not self._cua_layer_initialized:
            self._init_cua_layer()
            self._cua_layer_initialized = True

    def _host_result_validation_mode(self) -> str:
        """Read the Job-owned policy; task metadata cannot opt out of validation."""
        mode = self._kwargs.get("host_result_validation_mode", "task_tests")
        if mode not in ("task_tests", "host_only"):
            raise ValueError(
                "host_result_validation_mode must be 'task_tests' or 'host_only', "
                f"got {mode!r}"
            )
        return mode

    def _validate_host_result_with_task_tests(self) -> bool:
        mode = self._host_result_validation_mode()
        validator_schema = self._task_metadata().get("host_result_validator_schema")
        if not self.task_is_inline and validator_schema is not None:
            if validator_schema != HOST_RESULT_VALIDATOR_SCHEMA_V1:
                raise ValueError(
                    f"Unsupported host_result_validator_schema: {validator_schema!r}"
                )
            return mode == "task_tests"
        return False

    def _init_cua_layer(self) -> None:
        self._host_result_validation_mode()
        metadata = effective_driver_metadata(self._task_metadata(), self._kwargs)
        profile_path = str(
            self._kwargs.get("cua_runtime_profile_import_path")
            or metadata.get("cua_runtime_profile_import_path")
            or self.DEFAULT_RUNTIME_PROFILE_IMPORT_PATH
            or ""
        ).strip()
        if not profile_path:
            raise ValueError("cua_runtime_profile_import_path is required")
        self._runtime_profile: CuaRuntimeProfile = load_runtime_profile(profile_path)
        declared_runtime_profile = str(
            metadata.get("cua_runtime_profile") or ""
        ).strip()
        configured_compatible_profiles = self._kwargs.get(
            "cua_compatible_task_runtime_profiles", ()
        )
        if isinstance(configured_compatible_profiles, str):
            configured_compatible_profiles = (configured_compatible_profiles,)
        compatible_task_runtime_profiles = {
            str(profile).strip()
            for profile in configured_compatible_profiles
            if str(profile).strip()
        }
        if (
            declared_runtime_profile
            and declared_runtime_profile != self._runtime_profile.profile_id
            and declared_runtime_profile not in compatible_task_runtime_profiles
        ):
            raise ValueError(
                "CUA runtime profile mismatch: "
                f"task={declared_runtime_profile!r}, "
                f"installed={self._runtime_profile.profile_id!r}"
            )
        mcp_servers = {
            server.name: server.model_dump(mode="json")
            for server in self.task_env_config.mcp_servers
        }
        self._runtime_profile.validate_task(
            SimpleNamespace(metadata=metadata, mcp_servers=mcp_servers)
        )
        runtime_env = {
            str(key): str(value)
            for key, value in self._runtime_profile.container_env().items()
        }
        self.envs.update(runtime_env)
        self._persistent_env.update(runtime_env)
        self._screen_width = int(self._kwargs.get("screen_width", 1920))
        self._screen_height = int(self._kwargs.get("screen_height", 1080))
        default_client_password = self._runtime_profile.default_client_password(
            metadata
        )
        self._client_password = str(
            self._kwargs.get("client_password", default_client_password)
        )
        self._setup_timeout_sec = int(
            self._kwargs.get(
                "task_setup_timeout_sec", metadata.get("setup_timeout_sec", 900)
            )
        )
        self._initialize_cua_backend(metadata)

        driver_cls = load_benchmark_driver(metadata)
        self._driver: BenchmarkDriver = driver_cls(
            task_dir=self._task_dir(),
            metadata=metadata,
            options={
                **self._kwargs,
                "_harbor_task_name": self.task_name,
                "_harbor_task_instruction": self.task_instruction,
                "_harbor_task_is_inline": self.task_is_inline,
            },
        )
        self._agent_runtime_assets = dict(self._driver.agent_runtime_assets())
        runtime_services = {
            service.name: service.guest_port
            for service in self._runtime_profile.services()
        }
        extra_services = {
            str(name): int(port) for name, port in self._driver.extra_services().items()
        }
        overlap = set(runtime_services).intersection(extra_services)
        if overlap:
            raise ValueError(
                f"Benchmark services replace runtime services: {sorted(overlap)}"
            )
        self._service_ports = {**runtime_services, **extra_services}
        driver_env = {str(k): str(v) for k, v in self._driver.guest_env().items()}
        self.envs.update(driver_env)
        self._persistent_env.update(driver_env)
        self._host_services: dict[str, ServiceEndpoint] | None = None

    def _initialize_cua_backend(self, metadata: Mapping[str, Any]) -> None:
        """Initialize backend-only CUA state after the runtime profile is loaded."""

    def _task_dir(self) -> Path:
        return Path(self.environment_dir).resolve().parent

    def _task_metadata(self) -> dict[str, Any]:
        return dict(self.task_metadata)

    async def before_agent(self) -> None:
        await self._runtime_profile.provision_agent_runtime(self)
        ctx = await self._driver_context()
        await self._driver.setup(ctx)
        instruction = self._driver.agent_instruction()
        if instruction is not None:
            instruction = instruction.strip()
            if not instruction:
                raise ValueError(f"{self._driver.name} resolved an empty instruction")
            self.task_instruction = instruction
        await self._driver.prepare_agent_runtime(ctx)
        await self._runtime_profile.probe_agent_runtime(self)

    def agent_phase_count(self) -> int:
        count = self._driver.agent_phase_count()
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise ValueError(f"Invalid agent phase count: {count!r}")
        return count

    async def advance_agent_phase(
        self, *, stop_after_current: bool = False
    ) -> str | None:
        ctx = await self._driver_context()
        instruction = await self._driver.advance_agent_phase(
            ctx, stop_after_current=stop_after_current
        )
        if instruction is not None:
            instruction = instruction.strip()
            if not instruction:
                raise ValueError(
                    f"{self._driver.name} resolved an empty phase instruction"
                )
            self.task_instruction = instruction
            await self._driver.prepare_agent_phase(ctx, instruction=instruction)
        return instruction

    async def finalize_agent_phases(self) -> None:
        await self._driver.finalize_agent_phases(await self._driver_context())

    def agent_sudo_password(self) -> str:
        """Return the sandbox login password only to the in-process agent setup."""
        return self._client_password

    def user_simulator_enabled(self) -> bool:
        """Whether the benchmark prepared a natural-turn user simulator."""
        return self._driver.user_simulator_enabled()

    async def agent_turn_terminated(self) -> bool:
        """Check a benchmark terminal signal before parsing an agent result."""

        terminated = await self._driver.agent_turn_terminated(
            await self._driver_context()
        )
        if not isinstance(terminated, bool):
            raise TypeError(
                f"{self._driver.name} returned a non-boolean terminal state"
            )
        return terminated

    async def resolve_user_turn(self, message: str) -> str | None:
        """Delegate one natural agent ending to the benchmark driver."""
        return await self._driver.resolve_user_turn(
            await self._driver_context(), message
        )

    async def answer_user_question(self, question: str) -> str:
        """Delegate one explicit agent tool call to the benchmark driver."""
        return await self._driver.answer_user_question(
            await self._driver_context(), question
        )

    async def record_agent_termination(self, action: str) -> None:
        """Delegate a profile-recognized terminal marker to the benchmark."""
        await self._driver.record_agent_termination(
            await self._driver_context(), action
        )

    async def agent_service_endpoint(self, name: str) -> ServiceEndpoint:
        """Return one benchmark/runtime service without exposing backend internals."""
        services = await self._ensure_host_services()
        try:
            return services[name]
        except KeyError:
            available = ", ".join(sorted(services)) or "<none>"
            raise KeyError(
                f"Agent service {name!r} is unavailable; available: {available}"
            ) from None

    async def _pre_stop_hook(self) -> None:
        try:
            sidecar_exists = await self.exec("test -d /logs/sidecar")
            if sidecar_exists.return_code == 0:
                self.trial_paths.sidecar_dump_dir.mkdir(parents=True, exist_ok=True)
                await self.download_dir(
                    "/logs/sidecar", self.trial_paths.sidecar_dump_dir
                )
        except Exception as error:  # noqa: BLE001 - cleanup remains best effort
            self.logger.warning(
                "Model gateway sidecar collection failed; continuing cleanup: %s",
                error,
            )
        try:
            await self._driver.close()
        except Exception as error:  # noqa: BLE001 - teardown must not leak an environment
            self.logger.warning(
                "Benchmark driver teardown failed; continuing environment cleanup: %s",
                error,
            )
        parent_hook = getattr(super(), "_pre_stop_hook", None)
        if parent_hook is not None:
            await parent_hook()

    async def run_host_verification(
        self, *, verifier_env: Mapping[str, str] | None = None
    ) -> HostVerification | None:
        validate_with_task_tests = self._validate_host_result_with_task_tests()
        result = await self._driver.evaluate(
            await self._driver_context(), verifier_env=verifier_env
        )
        score = result.score
        if isinstance(score, bool) or not isinstance(score, (int, float)):
            raise TypeError(f"{self._driver.name} returned non-numeric score {score!r}")
        score = float(score)
        if not math.isfinite(score) or not 0.0 <= score <= 1.0:
            raise ValueError(
                f"{self._driver.name} returned score outside [0, 1]: {score}"
            )
        return HostVerification(
            rewards={"reward": score},
            stdout=result.log,
            validate_with_task_tests=validate_with_task_tests,
        )

    def runtime_metadata(self) -> dict[str, str]:
        metadata = super().runtime_metadata()
        metadata.update(
            {
                "benchmark": self._driver.name,
                "cua_runtime_profile": self._runtime_profile.profile_id,
                "cua_runtime_revision": self._runtime_profile.revision(),
                "cua_enabled_mcp_servers": ",".join(
                    server.name for server in self.task_env_config.mcp_servers
                ),
            }
        )
        metadata.update(
            {k: str(v) for k, v in self._runtime_profile.runtime_metadata(self).items()}
        )
        metadata.update({k: str(v) for k, v in self._driver.runtime_metadata().items()})
        metadata.update(self._backend_runtime_metadata())
        metadata["host_result_validation_mode"] = self._host_result_validation_mode()
        metadata["host_result_validation_effective_mode"] = (
            "task_tests"
            if self._validate_host_result_with_task_tests()
            else "host_only"
        )
        return metadata

    def _backend_runtime_metadata(self) -> dict[str, str]:
        return {}

    async def _driver_context(self) -> DriverContext:
        return DriverContext(
            environment=self,
            task_dir=self._task_dir(),
            metadata=self._task_metadata(),
            guest_services={
                name: f"http://127.0.0.1:{port}"
                for name, port in self._service_ports.items()
            },
            host_services=await self._ensure_host_services(),
            screen_width=self._screen_width,
            screen_height=self._screen_height,
            client_password=self._client_password,
            host_artifact_dir=self.trial_paths.artifacts_dir / self._driver.name,
            guest_artifact_dir="/logs/artifacts/" + self._driver.name,
            agent_dir=self.trial_paths.agent_dir,
            setup_timeout_sec=self._setup_timeout_sec,
            sync_agent_file=self._sync_agent_file,
        )

    async def _ensure_host_services(self) -> dict[str, ServiceEndpoint]:
        if self._host_services is not None:
            return self._host_services
        services: dict[str, ServiceEndpoint] = {}
        for name, port in sorted(self._service_ports.items()):
            bridge = await self._runtime_profile.bridge_service(name, port, self)
            if bridge is None:
                continue
            services[name] = ServiceEndpoint(
                http_url=bridge.http_url,
                websocket_url=bridge.websocket_url,
                port=bridge.port,
            )
        self._host_services = services
        return services

    async def _sync_agent_file(self, name: str) -> Path | None:
        if Path(name).name != name:
            raise ValueError(f"Agent artifact name must be a basename: {name!r}")
        local = self.trial_paths.agent_dir / name
        if local.is_file():
            return local
        remote = f"/logs/agent/{name}"
        exists = await self.exec(f"test -f {shlex.quote(remote)}")
        if exists.return_code != 0:
            return None
        local.parent.mkdir(parents=True, exist_ok=True)
        await self.download_file(remote, local)
        return local if local.is_file() else None


__all__ = ["CuaDriverMixin", "effective_driver_metadata"]
