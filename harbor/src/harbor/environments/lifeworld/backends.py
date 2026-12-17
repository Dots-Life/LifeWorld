"""Standard plugin extension points for LifeWorld infrastructure backends.

The open-source LifeWorld repository ships only single-machine built-ins
(``docker`` World Engine, ``local`` HostCarrier, local ``EngineArtifactStore``,
and local ``Runner`` scheduler). External cluster/cloud repositories register
additional implementations via Python ``importlib.metadata.entry_points`` under
the ``lifeworld.*`` groups or by explicit ``module.path:ClassName`` import path.

Resolution is strictly fail-closed: unknown names, ambiguous entry points,
import errors, or targets missing required interface attributes raise
``BackendResolutionError`` immediately with no silent fallback.
"""

from __future__ import annotations

import importlib
from importlib import metadata as importlib_metadata
from pathlib import Path
from typing import Any, Mapping, Protocol, runtime_checkable

ENTRY_POINT_GROUPS: dict[str, str] = {
    "engine_backend": "lifeworld.engine_backends",
    "host_carrier": "lifeworld.host_carriers",
    "artifact_store": "lifeworld.artifact_stores",
    "trial_scheduler": "lifeworld.trial_schedulers",
    "deployment_hook": "lifeworld.deployment_hooks",
    "trial_launcher": "lifeworld.trial_launchers",
}


class BackendResolutionError(ValueError):
    """Raised when a requested infrastructure backend plugin cannot be resolved."""


@runtime_checkable
class EngineBackend(Protocol):
    """World Engine runtime lifecycle & privileged RPC boundary."""

    name: str
    public_url: str | None

    @property
    def started(self) -> bool: ...

    async def start(self) -> None: ...

    async def assert_running_identity(self, *, timeout_sec: float = 10) -> None: ...

    async def request_privileged(
        self,
        method: str,
        path: str,
        body: Any = None,
        *,
        timeout_sec: float | None = 30,
        streaming: bool = False,
    ) -> Any: ...

    async def capture_world_snapshot(
        self, output_path: Path, *, timeout_sec: float = 120
    ) -> dict[str, Any]: ...

    async def read_logs(self, *, container: str = "engine") -> str: ...

    async def stop(self, *, delete: bool) -> None: ...


@runtime_checkable
class HostCarrier(Protocol):
    """Guest sandbox host carrier lifecycle & root command delivery boundary."""

    kind: str

    @property
    def control_host(self) -> str: ...

    async def start(self, force_build: bool) -> None: ...

    def resolve_start_timeout_sec(self, default: float) -> float: ...

    def runtime_metadata(self) -> dict[str, Any]: ...

    def taint(self) -> None: ...

    async def command(self, script: str, timeout: float) -> str: ...

    async def connect(self, value: dict[str, Any]) -> dict[str, Any]: ...

    async def stop(self, delete: bool) -> None: ...


@runtime_checkable
class ArtifactStore(Protocol):
    """Task artifact staging, verification, lease recovery, and release boundary."""

    def staging_directory(self, environment_dir: Path) -> Path: ...

    def publish(self, artifact: Any) -> Any: ...

    def has_run(self) -> bool: ...

    def recover_if_stale(self) -> bool: ...

    def release(self) -> None: ...


@runtime_checkable
class TrialScheduler(Protocol):
    """Experiment/trial execution scheduling boundary."""

    async def stop_trial(self, trial_id: str) -> Any: ...

    def active_concurrency_count(self, experiment_id: str | None = None) -> int: ...


@runtime_checkable
class PlatformDeploymentHook(Protocol):
    """Platform runtime bootstrap and single-owner lease boundary."""

    def prepare_runtime(self, manifest: dict[str, Any]) -> dict[str, Any]: ...

    def acquire_ownership(self) -> None: ...

    def renew_ownership(self) -> None: ...

    def release_ownership(self) -> None: ...


_REQUIRED_METHODS: dict[str, tuple[str, ...]] = {
    "engine_backend": (
        "start",
        "assert_running_identity",
        "request_privileged",
        "capture_world_snapshot",
        "read_logs",
        "stop",
    ),
    "host_carrier": (
        "start",
        "resolve_start_timeout_sec",
        "runtime_metadata",
        "taint",
        "command",
        "connect",
        "stop",
    ),
    "artifact_store": (
        "staging_directory",
        "publish",
        "has_run",
        "recover_if_stale",
        "release",
    ),
    "trial_scheduler": ("stop_trial", "active_concurrency_count"),
    "deployment_hook": (
        "prepare_runtime",
        "acquire_ownership",
        "renew_ownership",
        "release_ownership",
    ),
    "trial_launcher": (
        "compile_command",
        "patch_trial_config",
        "trial_command",
        "rejudge_command",
        "cleanup_cell",
    ),
}


def _load_import_path(spec: str, *, kind: str) -> Any:
    module_path, attr_name = spec.split(":", 1)
    module_path = module_path.strip()
    attr_name = attr_name.strip()
    if not module_path or not attr_name:
        raise BackendResolutionError(
            f"invalid {kind} import path {spec!r}; expected 'module.path:ClassName'"
        )
    try:
        module = importlib.import_module(module_path)
    except Exception as exc:
        raise BackendResolutionError(
            f"failed to import {kind} module {module_path!r}: {exc}"
        ) from exc
    if not hasattr(module, attr_name):
        raise BackendResolutionError(
            f"{kind} attribute {attr_name!r} not found in {module_path!r}"
        )
    return getattr(module, attr_name)


def _discover_entry_points(group: str) -> dict[str, list[Any]]:
    eps = importlib_metadata.entry_points()
    selected = (
        eps.select(group=group)
        if hasattr(eps, "select")
        else eps.get(group, ())
    )
    grouped: dict[str, list[Any]] = {}
    for ep in selected:
        grouped.setdefault(ep.name, []).append(ep)
    return grouped


def list_registered_backends(
    kind: str,
    *,
    builtins: Mapping[str, Any] | None = None,
) -> list[str]:
    """Return sorted built-in and entry-point plugin names for ``kind``."""
    if kind not in ENTRY_POINT_GROUPS:
        raise BackendResolutionError(f"unknown backend extension kind: {kind!r}")
    names = set(builtins or ())
    names.update(_discover_entry_points(ENTRY_POINT_GROUPS[kind]))
    return sorted(names)


def validate_backend_contract(kind: str, target: Any) -> Any:
    """Verify that a resolved backend class or object implements required methods."""
    required = _REQUIRED_METHODS.get(kind)
    if required is None:
        raise BackendResolutionError(f"unknown backend extension kind: {kind!r}")
    missing = [name for name in required if not hasattr(target, name)]
    if missing:
        raise BackendResolutionError(
            f"{kind} plugin {target!r} is missing required methods: {', '.join(missing)}"
        )
    return target


def resolve_backend(
    kind: str,
    spec: str,
    *,
    builtins: Mapping[str, Any] | None = None,
) -> Any:
    """Resolve a built-in name, installed entry point, or ``module:Class`` spec."""
    if kind not in ENTRY_POINT_GROUPS:
        raise BackendResolutionError(f"unknown backend extension kind: {kind!r}")
    name = str(spec or "").strip()
    if not name:
        raise BackendResolutionError(f"{kind} name must be non-empty")

    if builtins and name in builtins:
        resolved = builtins[name]
        if callable(resolved) and not isinstance(resolved, type):
            # Support lazy built-in loader functions returning the class.
            resolved = resolved()
        return validate_backend_contract(kind, resolved)

    if ":" in name:
        return validate_backend_contract(kind, _load_import_path(name, kind=kind))

    group = ENTRY_POINT_GROUPS[kind]
    matches = _discover_entry_points(group).get(name, [])
    if not matches:
        available = list_registered_backends(kind, builtins=builtins)
        raise BackendResolutionError(
            f"unsupported {kind} {name!r}; registered: {available} "
            "(or pass 'module.path:ClassName')"
        )
    if len(matches) > 1:
        raise BackendResolutionError(
            f"ambiguous {kind} entry point {name!r} in group {group!r}: "
            f"{[getattr(ep, 'value', str(ep)) for ep in matches]}"
        )
    try:
        loaded = matches[0].load()
    except Exception as exc:
        raise BackendResolutionError(
            f"failed to load {kind} entry point {name!r} ({group}): {exc}"
        ) from exc
    return validate_backend_contract(kind, loaded)


__all__ = [
    "ArtifactStore",
    "BackendResolutionError",
    "ENTRY_POINT_GROUPS",
    "EngineBackend",
    "HostCarrier",
    "PlatformDeploymentHook",
    "TrialScheduler",
    "list_registered_backends",
    "resolve_backend",
    "validate_backend_contract",
]
