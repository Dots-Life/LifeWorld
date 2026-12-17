from __future__ import annotations

import importlib.util
from pathlib import Path
import subprocess

import pytest

spec = importlib.util.spec_from_file_location(
    "gateway_runtime",
    Path(__file__).resolve().parents[1] / "harbor/scripts/ensure_model_gateway_runtime.py",
)
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


def test_fresh_machine_ignores_broken_shared_venv_and_syncs_locked_local_runtime(
    tmp_path, monkeypatch
):
    root = tmp_path / "source"
    (root / ".venv/bin").mkdir(parents=True)
    (root / ".venv/bin/python").symlink_to("/missing/other-machine/python")
    (root / "uv.lock").write_text("locked dependencies")
    (root / "pyproject.toml").write_text("project metadata")
    monkeypatch.delenv("LIFEWORLD_MODEL_PROXY_PYTHON", raising=False)
    monkeypatch.setenv("LIFEWORLD_MODEL_RUNTIME_CACHE", str(tmp_path / "local-cache"))
    monkeypatch.setattr(module.shutil, "which", lambda name: "/usr/bin/uv")
    monkeypatch.setattr(module.socket, "gethostname", lambda: "machine-b")
    calls = []

    def sync(command, **kwargs):
        calls.append((command, kwargs))
        if "-c" in command:
            return
        interpreter = Path(kwargs["env"]["UV_PROJECT_ENVIRONMENT"]) / "bin/python"
        interpreter.parent.mkdir(parents=True)
        interpreter.write_text("#!/bin/sh\nexit 0\n")
        interpreter.chmod(0o755)

    monkeypatch.setattr(module.subprocess, "run", sync)
    interpreter = module.ensure_runtime(root)
    assert interpreter.is_relative_to(tmp_path / "local-cache/machine-b")
    assert "--frozen" in calls[0][0] and "proxy-runtime" in calls[0][0]
    assert (root / ".venv/bin/python").is_symlink()
    assert not (root / ".venv/bin/python").exists()


def test_explicit_broken_interpreter_fails_without_substitution(tmp_path, monkeypatch):
    monkeypatch.setenv("LIFEWORLD_MODEL_PROXY_PYTHON", str(tmp_path / "missing"))
    with pytest.raises(RuntimeError, match="explicit LIFEWORLD_MODEL_PROXY_PYTHON"):
        module.ensure_runtime(tmp_path)


def test_failed_dependency_sync_does_not_return_a_runtime(tmp_path, monkeypatch):
    for name in ("uv.lock", "pyproject.toml"):
        (tmp_path / name).write_text("fixture")
    monkeypatch.delenv("LIFEWORLD_MODEL_PROXY_PYTHON", raising=False)
    monkeypatch.setenv("LIFEWORLD_MODEL_RUNTIME_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(module.shutil, "which", lambda name: "/usr/bin/uv")

    def fail(command, **kwargs):
        raise subprocess.CalledProcessError(1, command)

    monkeypatch.setattr(module.subprocess, "run", fail)
    with pytest.raises(subprocess.CalledProcessError):
        module.ensure_runtime(tmp_path)


def test_missing_uv_bootstraps_a_pinned_tool_without_touching_system_packages(
    tmp_path, monkeypatch
):
    for name in ("uv.lock", "pyproject.toml"):
        (tmp_path / name).write_text("fixture")
    monkeypatch.delenv("LIFEWORLD_MODEL_PROXY_PYTHON", raising=False)
    monkeypatch.setenv("LIFEWORLD_MODEL_RUNTIME_CACHE", str(tmp_path / "cache"))
    monkeypatch.setattr(module.shutil, "which", lambda name: None)
    calls = []

    def install(command, **kwargs):
        calls.append(command)
        if "-c" in command:
            return
        if "pip" in command:
            target = Path(command[command.index("--target") + 1]) / "uv"
            target.mkdir(parents=True)
            (target / "__main__.py").write_text("fixture")
        else:
            interpreter = Path(kwargs["env"]["UV_PROJECT_ENVIRONMENT"]) / "bin/python"
            interpreter.parent.mkdir(parents=True)
            interpreter.write_text("fixture")
            interpreter.chmod(0o755)
            assert "bootstrap-uv-0.12.6" in kwargs["env"]["PYTHONPATH"]

    monkeypatch.setattr(module.subprocess, "run", install)
    assert module.ensure_runtime(tmp_path).is_file()
    assert "uv==0.12.6" in calls[0] and "--target" in calls[0]
    assert calls[1][:3] == [module.sys.executable, "-m", "uv"]
