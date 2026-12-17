import importlib.metadata
import importlib.util
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from harbor.environments.lifeworld.local_carrier import LocalHostCarrier as EcsEnvironment
from harbor.environments.lifeworld.environment import LifeWorldCuaEnvironment
from harbor.environments.lifeworld.file_artifacts import (
    ArtifactSnapshotError,
    require_extractors,
    require_pdf_extractors,
)
from harbor.models.trial.outcome import EvaluatorFaultError


def _without_pypdf(monkeypatch):
    real = importlib.util.find_spec
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *args, **kwargs: (
            None if name == "pypdf" else real(name, *args, **kwargs)
        ),
    )


def _with_pinned_pypdf(monkeypatch):
    real_find, real_version = importlib.util.find_spec, importlib.metadata.version
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *args, **kwargs: (
            object() if name == "pypdf" else real_find(name, *args, **kwargs)
        ),
    )
    monkeypatch.setattr(
        importlib.metadata,
        "version",
        lambda name: "5.9.0" if name == "pypdf" else real_version(name),
    )


def test_controller_requires_pypdf(monkeypatch):
    _without_pypdf(monkeypatch)
    with pytest.raises(ArtifactSnapshotError, match="pypdf==5.9.0"):
        require_pdf_extractors()


def test_controller_requires_the_pinned_pypdf_version(monkeypatch):
    real = importlib.metadata.version
    monkeypatch.setattr(
        importlib.metadata,
        "version",
        lambda name: "6.0.0" if name == "pypdf" else real(name),
    )
    monkeypatch.setattr(
        importlib.util,
        "find_spec",
        lambda name, *args, **kwargs: object() if name == "pypdf" else None,
    )
    with pytest.raises(ArtifactSnapshotError, match="pinned"):
        require_pdf_extractors()


def test_non_pdf_extraction_does_not_require_pdf_dependencies(monkeypatch):
    _without_pypdf(monkeypatch)
    require_extractors([{"format": "text"}])


async def test_missing_controller_tools_prevent_ecs_allocation(monkeypatch):
    _without_pypdf(monkeypatch)
    start = AsyncMock()
    monkeypatch.setattr(EcsEnvironment, "start", start)
    environment = LifeWorldCuaEnvironment.__new__(LifeWorldCuaEnvironment)
    environment._kwargs = {}
    environment._runtime_ingress = None
    with pytest.raises(EvaluatorFaultError, match="pypdf") as caught:
        await environment.start(force_build=False)
    start.assert_not_awaited()
    assert caught.value.failure.code == "controller_dependency_missing"
    assert caught.value.failure.owner == "evaluator"
    assert caught.value.failure.phase == "environment_setup"


async def test_installed_controller_tools_allow_environment_start(monkeypatch):
    _with_pinned_pypdf(monkeypatch)
    start = AsyncMock()
    monkeypatch.setattr(EcsEnvironment, "start", start)
    carrier = SimpleNamespace(provision=AsyncMock())
    create_carrier = Mock(return_value=carrier)
    monkeypatch.setattr(
        "harbor.environments.lifeworld.native_carrier.NativeCarrier", create_carrier
    )
    environment = LifeWorldCuaEnvironment.__new__(LifeWorldCuaEnvironment)
    environment._kwargs = {}
    environment._runtime_ingress = None
    environment._host_carrier = SimpleNamespace(start=start)
    environment._engine = SimpleNamespace(start=AsyncMock(), stop=AsyncMock())
    environment._prepare_native_computer = AsyncMock()

    await environment.start(force_build=False)

    start.assert_awaited_once_with(False)
    create_carrier.assert_called_once_with(environment)
    carrier.provision.assert_awaited_once_with()
    environment._engine.start.assert_awaited_once_with()
    assert environment._engine_watch_active is True
    environment._prepare_native_computer.assert_awaited_once_with()
    environment._engine.stop.assert_not_awaited()


