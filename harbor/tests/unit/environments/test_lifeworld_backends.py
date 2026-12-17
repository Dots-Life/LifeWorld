"""Unit tests for LifeWorld infrastructure backend plugin extension points (I-1)."""

from __future__ import annotations

import pytest

from harbor.environments.lifeworld.backends import (
    BackendResolutionError,
    ENTRY_POINT_GROUPS,
    list_registered_backends,
    resolve_backend,
    validate_backend_contract,
)
from harbor.environments.lifeworld.docker_engine_runtime import DockerEngineRuntime
from harbor.environments.lifeworld.engine_artifact_store import EngineArtifactStore
from harbor.environments.lifeworld.local_carrier import LocalHostCarrier


class _DummyEngine:
    name = "dummy"
    public_url = None
    started = False

    async def start(self): ...
    async def assert_running_identity(self, *, timeout_sec=10): ...
    async def request_privileged(self, method, path, body=None, *, timeout_sec=30, streaming=False): ...
    async def capture_world_snapshot(self, output_path, *, timeout_sec=120): ...
    async def read_logs(self, *, container="engine"): ...
    async def stop(self, *, delete): ...


class _BrokenPlugin:
    pass


def test_builtin_implementations_satisfy_contracts() -> None:
    validate_backend_contract("engine_backend", DockerEngineRuntime)
    validate_backend_contract("host_carrier", LocalHostCarrier)
    validate_backend_contract("artifact_store", EngineArtifactStore)


def test_resolve_builtin_and_import_path() -> None:
    resolved_builtin = resolve_backend(
        "engine_backend",
        "docker",
        builtins={"docker": lambda: DockerEngineRuntime},
    )
    assert resolved_builtin is DockerEngineRuntime

    resolved_import = resolve_backend(
        "engine_backend",
        f"{__name__}:_DummyEngine",
    )
    assert resolved_import is _DummyEngine


def test_resolve_backend_fails_closed_on_unknown_or_incomplete() -> None:
    with pytest.raises(BackendResolutionError, match="unsupported engine_backend"):
        resolve_backend("engine_backend", "nonexistent-cloud", builtins={"docker": DockerEngineRuntime})

    with pytest.raises(BackendResolutionError, match="missing required methods"):
        resolve_backend("engine_backend", f"{__name__}:_BrokenPlugin")

    with pytest.raises(BackendResolutionError, match="unknown backend extension kind"):
        resolve_backend("not_a_kind", "docker")


def test_resolve_backend_discovers_entry_point_plugin(monkeypatch: pytest.MonkeyPatch) -> None:
    class _FakeEP:
        name = "kubernetes"
        value = "fake_plugin:KubernetesEngine"

        def load(self):
            return _DummyEngine

    class _FakeEPs:
        def select(self, *, group: str):
            if group == ENTRY_POINT_GROUPS["engine_backend"]:
                return [_FakeEP()]
            return []

    monkeypatch.setattr("importlib.metadata.entry_points", lambda: _FakeEPs())
    assert "kubernetes" in list_registered_backends("engine_backend", builtins={"docker": DockerEngineRuntime})
    loaded = resolve_backend("engine_backend", "kubernetes", builtins={"docker": DockerEngineRuntime})
    assert loaded is _DummyEngine
