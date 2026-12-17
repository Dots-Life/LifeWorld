"""Benchmark-neutral declarations for a CUA desktop runtime."""

from __future__ import annotations

from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from harbor_cua.imports import import_object


@dataclass(frozen=True, slots=True)
class RuntimeService:
    name: str
    guest_port: int
    protocol: str = "tcp"

    def __post_init__(self) -> None:
        if not self.name or self.guest_port < 1 or self.guest_port > 65535:
            raise ValueError(f"Invalid runtime service: {self!r}")


class CuaRuntimeProfile(ABC):
    """Describes the guest runtime, never benchmark task semantics."""

    profile_id: str

    @abstractmethod
    def revision(self) -> str: ...

    @abstractmethod
    def validate_task(self, task: Any) -> None: ...

    @abstractmethod
    def services(self) -> tuple[RuntimeService, ...]: ...

    def command(self) -> list[str] | None:
        return None

    def container_env(self) -> Mapping[str, str]:
        return {}

    def default_client_password(self, task_metadata: Mapping[str, Any]) -> str:
        """Return the guest credential for this runtime when a Job omits it.

        Credential conventions belong to the runtime/image contract, not to the
        benchmark-neutral Environment.  A Job-level ``client_password`` still
        takes precedence over this default.
        """

        return "password"

    def use_default_storage(self) -> bool:
        return True

    async def post_create(self, environment: Any) -> None:
        return None

    @abstractmethod
    async def wait_ready(self, environment: Any, timeout_sec: float) -> None: ...

    @abstractmethod
    async def provision_agent_runtime(self, environment: Any) -> None: ...

    @abstractmethod
    async def probe_agent_runtime(self, environment: Any) -> None: ...

    async def bridge_service(self, name: str, port: int, environment: Any) -> Any:
        return await environment.get_host_endpoint(port)

    def metadata(self) -> Mapping[str, Any]:
        return {}

    def runtime_metadata(self, environment: Any) -> Mapping[str, Any]:
        """Return environment-specific provenance without mutable profile state."""
        return self.metadata()


def load_runtime_profile(import_path: str) -> CuaRuntimeProfile:
    value = import_object(import_path)
    if isinstance(value, type) and issubclass(value, CuaRuntimeProfile):
        value = value()
    if not isinstance(value, CuaRuntimeProfile):
        raise TypeError(
            f"{import_path!r} resolved to {type(value).__name__}, expected CuaRuntimeProfile"
        )
    if not value.profile_id:
        raise ValueError(f"Runtime profile {import_path!r} has an empty profile_id")
    services = value.services()
    names = [service.name for service in services]
    ports = [service.guest_port for service in services]
    if len(names) != len(set(names)) or len(ports) != len(set(ports)):
        raise ValueError(f"Runtime profile {value.profile_id!r} has duplicate services")
    return value


__all__ = ["CuaRuntimeProfile", "RuntimeService", "load_runtime_profile"]
