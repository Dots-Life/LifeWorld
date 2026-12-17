import pytest


def test_cli_requires_task_package(monkeypatch):
    from lifeworld import cli

    monkeypatch.delenv("LIFEWORLD_TASK_PACKAGE", raising=False)
    with pytest.raises(SystemExit, match="LIFEWORLD_TASK_PACKAGE is required"):
        cli._load()


def test_stdio_entrypoint_requires_task_package():
    from lifeworld.server.entrypoint import load_world

    with pytest.raises(SystemExit, match="--task-package"):
        load_world(None, None, 42, None)


def test_http_engine_requires_exactly_one_declared_environment(monkeypatch):
    from lifeworld.server.http_api import EngineState

    monkeypatch.delenv("LIFEWORLD_TASK_PACKAGE", raising=False)
    monkeypatch.delenv("LIFEWORLD_WORKSPACE_SPEC", raising=False)
    with pytest.raises(RuntimeError, match="Exactly one"):
        EngineState()
    monkeypatch.setenv("LIFEWORLD_TASK_PACKAGE", "/task")
    monkeypatch.setenv("LIFEWORLD_WORKSPACE_SPEC", "/workspace")
    with pytest.raises(RuntimeError, match="Exactly one"):
        EngineState()
